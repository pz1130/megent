# tests/harness/test_letgo.py
import pytest
from megent.cards import CardService
from megent.drawers import Drawer
from megent.harness.actions import ActionLedger
from megent.harness.approvals import ApprovalStore
from megent.harness.letgo import LetGo, scene_of
from megent.harness.payloads import Payloads
from megent.outbox import Notifier
from tests.control.conftest import harness2  # noqa: F401


class FakeProfiler:
    def __init__(self):
        self.profiles = {}
        self.calls = 0

    def get(self, task_id):
        return self.profiles.get(task_id)

    async def ensure_id(self, task_id):
        self.calls += 1
        return self.profiles.get(task_id)


PROFILE = {
    "task_type": "email",
    "recipient": "a@x.com",
    "recipient_category": "供应商",
    "purpose": "request",
    "language": "en",
}


@pytest.fixture
def env(conn, settings, tasks, history, home):
    async def push(kind, data):
        pass

    notifier = Notifier(conn, lambda: [], push)
    cards = CardService(conn, notifier, push)
    prof = FakeProfiler()
    approvals = ApprovalStore(conn, settings, ActionLedger(conn), Payloads(home))
    lg = LetGo(conn, tasks, prof, cards, notifier, approvals)
    lg.register(cards)

    def task(title, profile=PROFILE, drawer="personal"):
        t = tasks.create(history.new_session("x"), title, "client", drawer=Drawer(drawer))
        prof.profiles[t.id] = profile
        return t.id

    return lg, cards, prof, task, settings


def test_scene_of():
    assert scene_of(PROFILE) == ("email", "供应商", "request", "en")
    assert scene_of({**PROFILE, "recipient_category": None}) == ("email", "a@x.com", "request", "en")


async def test_three_clean_in_a_row_offer_card_with_samples(env):
    lg, cards, prof, task, settings = env
    ids = [task(f"索取材料 {i}") for i in range(3)]
    assert await lg.record(ids[0], True, "approval", excerpt="Dear supplier, please send") is None
    assert await lg.record(ids[1], True, "draft", excerpt="Dear supplier, could you") is None
    cid = await lg.record(ids[2], True, "approval", excerpt="Dear supplier, kindly")
    card = cards.get(cid)
    prompt = cards.client_view(cid)["prompt"]
    assert card.kind == "letgo" and "索取材料 0" in prompt and "索取材料 2" in prompt
    assert "仍然等你点一次同意" in prompt
    assert [o.id for o in card.options] == ["accept", "later", "never"]


async def test_a_change_breaks_the_streak(env):
    lg, cards, prof, task, settings = env
    a, b, c, d = (task(f"t{i}") for i in range(4))
    await lg.record(a, True, "approval")
    await lg.record(b, False, "approval")
    assert await lg.record(c, True, "approval") is None
    assert await lg.record(d, True, "approval") is None


async def test_other_scene_or_drawer_does_not_count(env):
    lg, cards, prof, task, settings = env
    await lg.record(task("a"), True, "approval")
    await lg.record(task("b", {**PROFILE, "language": "zh"}), True, "approval")
    assert await lg.record(task("c", drawer="work"), True, "approval") is None


async def test_accept_then_ask_is_blocked_and_card_marked(env):
    lg, cards, prof, task, settings = env
    ids = [task(f"t{i}") for i in range(3)]
    for i in ids[:2]:
        await lg.record(i, True, "approval")
    cid = await lg.record(ids[2], True, "approval")
    await cards.answer(cid, "accept", "client")
    new = task("新的一封")
    assert await lg.is_let_go(new) and lg.is_let_go_sync(new)
    assert await lg.is_let_go(task("别的", {**PROFILE, "purpose": "chase"})) is False


async def test_never_means_never(env):
    lg, cards, prof, task, settings = env
    ids = [task(f"t{i}") for i in range(6)]
    for i in ids[:2]:
        await lg.record(i, True, "approval")
    cid = await lg.record(ids[2], True, "approval")
    await cards.answer(cid, "never", "client")
    for i in ids[3:]:
        assert await lg.record(i, True, "approval") is None


async def test_later_can_come_back_after_three_more(env):
    lg, cards, prof, task, settings = env
    ids = [task(f"t{i}") for i in range(6)]
    for i in ids[:2]:
        await lg.record(i, True, "approval")
    await cards.answer(await lg.record(ids[2], True, "approval"), "later", "client")
    for i in ids[3:5]:
        assert await lg.record(i, True, "approval") is None
    assert await lg.record(ids[5], True, "approval") is not None


async def test_revoke_bumps_epoch(env):
    lg, cards, prof, task, settings = env
    ids = [task(f"t{i}") for i in range(3)]
    for i in ids[:2]:
        await lg.record(i, True, "approval")
    await cards.answer(await lg.record(ids[2], True, "approval"), "accept", "client")
    before = settings.get("approval.epoch")
    assert await lg.revoke_for_task(ids[0]) == "letgo.revoked"
    assert settings.get("approval.epoch") == before + 1 and not await lg.is_let_go(ids[0])
    assert await lg.revoke_for_task(ids[0]) == "letgo.none"


async def test_same_task_reported_twice_keeps_the_change(env):
    lg, cards, prof, task, settings = env
    a = task("a")
    await lg.record(a, True, "approval")
    await lg.record(a, False, "draft")
    assert lg._conn.execute("SELECT clean FROM letgo_signals WHERE task_id=?", (a,)).fetchone()[0] == 0


async def test_ask_tool_blocked_when_let_go(harness2, conn, tasks):
    """放手以后"提问"不出卡（由程序管，不靠提示）。"""
    h = harness2

    class Always:
        async def is_let_go(self, task_id):
            return True

    h.ask.letgo = Always()
    t = await h.submit("写一封索取材料的邮件")
    out = await h.ask.tool(tasks.issue_lease(t.id), tasks.config(t.id), {"question": "要正式一点吗？"}, 1)
    assert "已经放手" in out.text
    assert [c for c in h.cards.open_cards() if c.kind == "task_question"] == []
