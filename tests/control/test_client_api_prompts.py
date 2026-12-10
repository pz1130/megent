import pytest
from megent.control.client_api import API_VERSION, CLIENT_METHODS
from megent.prompts import catalog
from megent.rpc.protocol import RpcError

NEW = {"prompts.list", "prompts.get", "prompts.save", "prompts.use", "prompts.set_use", "prompts.discard",
       "prompts.retest"}


def test_version_four_and_methods():
    assert API_VERSION == 14 and NEW <= CLIENT_METHODS


async def test_list_shape(api3, settings):
    r = await api3.call("prompts.list")
    assert [g["id"] for g in r["groups"]] == ["task", "bg"]
    task = r["groups"][0]
    assert [s["id"] for s in task["sections"]] == ["body"]
    rows = [row for g in r["groups"] for s in g["sections"] for row in s["items"]]
    assert len(rows) == 31 and not any(row["edited"] for row in rows)
    from megent.prompts import CURRENT_TASK_PROMPT
    assert r["task"]["latest"] == CURRENT_TASK_PROMPT and r["task"]["state"] == "same"
    settings.set("prompts.task_version", CURRENT_TASK_PROMPT)
    r = await api3.call("prompts.list")
    assert r["task"]["current"] == r["task"]["latest"] and r["task"]["state"] == "same"


async def test_get_save_and_history(api3):
    d = await api3.call("prompts.get", {"item_id": "bg.route"})
    assert [p["name"] for p in d["parts"]] == ["system", "user"]
    assert d["parts"][1]["placeholders"] == ["tasks", "text"]
    parts = {p["name"]: p["text"] for p in d["parts"]}
    parts["system"] += "\n多一句。"
    r = await api3.call("prompts.save", {"item_id": "bg.route", "parts": parts,
                                             "base_version": d["editing_version"]})
    assert r == {"ok": True, "version": "route-2.u1"}
    d2 = await api3.call("prompts.get", {"item_id": "bg.route"})
    assert d2["editing_version"] == "route-2.u1"
    assert [h["version"] for h in d2["history"]] == ["route-2.u1", "route-2"]
    old = await api3.call("prompts.get", {"item_id": "bg.route", "version": "route-2"})
    assert "多一句" not in old["parts"][0]["text"]
    assert ("prompts.changed", {}) in api3.pushed


async def test_save_rejects_bad_placeholders(api3):
    d = await api3.call("prompts.get", {"item_id": "bg.route"})
    r = await api3.call("prompts.save", {"item_id": "bg.route",
                                             "parts": {"system": "x $", "user": "没占位符"},
                                             "base_version": d["editing_version"]})
    assert r["ok"] is False
    errs = {e["part"]: e for e in r["errors"]}
    assert errs["system"]["syntax"] is True and errs["user"]["missing"] == ["tasks", "text"]


async def test_conflict(api3):
    d = await api3.call("prompts.get", {"item_id": "bg.route"})
    parts = {p["name"]: p["text"] for p in d["parts"]}
    await api3.call("prompts.save", {"item_id": "bg.route", "parts": parts, "base_version": "route-2"})
    r = await api3.call("prompts.save", {"item_id": "bg.route", "parts": parts, "base_version": "route-2"})
    assert r == {"ok": False, "reason_key": "prompts.conflict"}


async def test_use_default_and_unknown(api3):
    assert (await api3.call("prompts.use", {"item_id": "bg.route", "version": "default"}))["ok"]
    with pytest.raises(RpcError):
        await api3.call("prompts.use", {"item_id": "bg.route", "version": "route-2.u7"})


async def test_save_warning(api3):
    d = await api3.call("prompts.get", {"item_id": "bg.sketch"})
    assert d["save_warning"] == "保存后，现有的速写会重新生成"
    assert (await api3.call("prompts.get", {"item_id": "bg.route"}))["save_warning"] is None


async def test_task_item_reports_pending_status(api3):
    d = await api3.call("prompts.get", {"item_id": "task.how_like_user.shared"})
    await api3.call("prompts.save", {"item_id": "task.how_like_user.shared", "parts": {"text": "（系统说明）快交付。"},
                                         "base_version": d["editing_version"]})
    st = (await api3.call("prompts.list"))["task"]
    assert st["latest"] != st["current"]
    assert st["state"] == "testing"                  # api3 的 recheck 是空的，换版检查不会自己跑


# Prompt handlers do not need a listening agent socket. Keep their unit tests
# independent of the runner integration fixture (and macOS socket permissions).
from types import SimpleNamespace
from tests.control.test_client_api import env
from megent.prompts.book import PromptBook
from megent.eval.rollout import Rollouts
from megent.harness.budget import Budget
from tests.eval.test_rollout import FakeExam

@pytest.fixture
def api3(env, conn, settings):
    call, cards, *_ = env
    book = PromptBook(conn, settings)
    call.api.prompts = book
    call.api.rollouts = Rollouts(conn, settings, FakeExam(settings, {}), Budget(conn, settings),
                                cards, call.api.notifier, book=book)
    return SimpleNamespace(call=call, pushed=call.pushed, api=call.api, book=book)

@pytest.mark.parametrize("method", ["prompts.set_use", "prompts.discard", "prompts.retest"])
async def test_prompt_activation_blocked_in_quarantine(api3, settings, method):
    settings.set("system.quarantine", True)
    with pytest.raises(RpcError, match="quarantine"):
        await api3.call(method, {"version": "stage2-1"})

@pytest.mark.parametrize("params", [
    {"item_id": "missing"}, {"item_id": "bg.route", "version": "missing"},
])
async def test_unknown_item_or_version_is_invalid_params(api3, params):
    with pytest.raises(RpcError) as e:
        await api3.call("prompts.get", params)
    assert e.value.code == -32602

async def test_wrong_part_names_and_types_are_rejected(api3):
    for parts in ({"bad": "x"}, {"system": 42, "user": "x"}):
        with pytest.raises(RpcError) as e:
            await api3.call("prompts.save", {"item_id": "bg.route", "parts": parts,
                                            "base_version": "route-2"})
        assert e.value.code == -32602


@pytest.mark.parametrize("status,state", [("estimating", "asking_cost"), ("running", "testing"),
    ("superseded", "testing"), ("applied", "testing"), ("waiting_you", "waiting_you"),
    ("kept", "not_applied"), ("failed", "failed")])
async def test_task_status_reports_rollout_state(api3, conn, status, state):
    d = await api3.call("prompts.get", {"item_id": "task.how_like_user.shared"})
    await api3.call("prompts.save", {"item_id": "task.how_like_user.shared", "parts": {"text": "快交付。"},
                                    "base_version": d["editing_version"]})
    st = (await api3.call("prompts.list"))["task"]
    conn.execute("INSERT INTO rollouts(kind,current,candidate,status,created_at) VALUES ('prompt',?,?,?,'x')",
                 (st["current"], st["latest"], status))
    assert (await api3.call("prompts.list"))["task"]["state"] == state

async def test_set_use_discard_and_retest(api3, conn, settings):
    from megent.prompts import CURRENT_TASK_PROMPT
    settings.set("prompts.task_version", "stage1-1")
    await api3.call("prompts.set_use", {"version": CURRENT_TASK_PROMPT})
    assert settings.get("prompts.task_latest") is None      # 选内置那套 = 跟着程序走，不钉死名字
    conn.execute("INSERT INTO rollouts(kind,current,candidate,status,created_at) VALUES ('prompt','stage1-1',?,'kept','x')",
                 (CURRENT_TASK_PROMPT,))
    assert await api3.call("prompts.retest") == {"ok": True}
    assert conn.execute("SELECT status FROM rollouts ORDER BY id DESC LIMIT 1").fetchone()[0] == "failed"
    assert await api3.call("prompts.discard") == {"ok": False}   # 没有用户改动可丢
    d = await api3.call("prompts.get", {"item_id": "task.how_like_user.shared"})
    await api3.call("prompts.save", {"item_id": "task.how_like_user.shared", "parts": {"text": "快交付。"},
                                    "base_version": d["editing_version"]})
    assert await api3.call("prompts.discard") == {"ok": True}
    st = (await api3.call("prompts.list"))["task"]
    assert st["latest"] == CURRENT_TASK_PROMPT and st["state"] == "testing"
    assert await api3.call("prompts.discard") == {"ok": False}
    with pytest.raises(RpcError):
        await api3.call("prompts.set_use", {"version": "unknown"})


@pytest.mark.parametrize("item_id", ["bg.exam_write", "bg.exam_score", "bg.exam_judge"])
async def test_exam_templates_warn_about_baseline(api3, item_id):
    d = await api3.call("prompts.get", {"item_id": item_id})
    assert d["save_warning"] == "保存后，下次考试要先重新跑一轮基线，会花钱"


async def test_set_use_rejects_legacy_sets(api3):
    for legacy in ("stage0-1", "stage1-1", "stage2-1", "stage2-2"):
        with pytest.raises(RpcError) as e:
            await api3.call("prompts.set_use", {"version": legacy})
        assert e.value.code == -32602


async def test_used_sets_hide_legacy(api3, tasks, history, settings):
    from megent.prompts import CURRENT_TASK_PROMPT
    tasks.create(history.new_session("p"), "老活", "client", prompt_version="stage1-1")
    tasks.create(history.new_session("p"), "新活", "client", prompt_version=CURRENT_TASK_PROMPT)
    st = (await api3.call("prompts.list"))["task"]
    assert st["current"] == CURRENT_TASK_PROMPT
    assert [u["version"] for u in st["used_sets"]] == [CURRENT_TASK_PROMPT]


@pytest.mark.parametrize("status,state", [("kept", "not_applied"), ("failed", "failed")])
async def test_builtin_upgrade_shows_real_state(api3, conn, settings, status, state):
    from megent.prompts import CURRENT_TASK_PROMPT
    settings.set("prompts.task_version", "stage1-1")
    assert settings.get("prompts.task_latest") is None
    conn.execute("INSERT INTO rollouts(kind,current,candidate,status,created_at) VALUES ('prompt','stage1-1',?,?,'x')",
                 (CURRENT_TASK_PROMPT, status))
    st = (await api3.call("prompts.list"))["task"]
    assert st["state"] == state and st["latest"] == CURRENT_TASK_PROMPT
    assert api3.api.rollouts.retest() is True
