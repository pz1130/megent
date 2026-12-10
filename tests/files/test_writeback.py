# tests/files/test_writeback.py
import asyncio
import pytest
from agentscope.message import ToolResultState
from megent.files.writeback import FileWriteExecutor, undo
from tests.mail.conftest import outbound  # noqa: F401


@pytest.fixture
async def wb(outbound, settings, tmp_path):
    """Task 6 的 outbound 夹具 + 一个属于个人抽屉、可改的文件夹。"""
    env = outbound
    folder = tmp_path / "Notes"
    folder.mkdir()
    (folder / "plan.md").write_text("第一版\n")
    settings.set("files.folders", [{"path": str(folder), "drawer": "personal", "access": "write"}])
    env.folder = folder
    env.ex = FileWriteExecutor(
        env.conn, settings, env.ledger, env.approvals, env.cards, env.notifier,
        env.approvals._payloads, env.home, clock=lambda: env.clock["t"],
    )
    env.ex.register(env.cards)
    env.files.files["out/plan.md"] = "第二版\n".encode()
    return env


async def prepare(env, record_id=3, **kw):
    return await env.out.prepare_write(
        env.lease,
        env.cfg,
        {"items": [{"from": "out/plan.md", "to": str(env.folder / "plan.md")}],
         "reason": "更新计划", "plan_step": 1, **kw},
        record_id,
    )


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def test_card_shows_diff_and_writes_after_approval(wb):
    env = wb
    out = await prepare(env)
    card = env.cards.open_cards()[0]
    prompt = env.cards.client_view(card.id)["prompt"]
    assert card.kind == "file_write" and "覆盖" in prompt and "-第一版" in prompt and "+第二版" in prompt
    assert (env.folder / "plan.md").read_text() == "第一版\n"
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    assert (env.folder / "plan.md").read_text() == "第二版\n"


async def test_file_changed_while_waiting_is_not_overwritten(wb):
    env = wb
    await prepare(env)
    card = env.cards.open_cards()[0]
    (env.folder / "plan.md").write_text("Alex 自己改的\n")
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    assert (env.folder / "plan.md").read_text() == "Alex 自己改的\n"
    new = [c for c in env.cards.open_cards() if c.kind == "file_write"]
    assert len(new) == 1 and new[0].id != card.id
    assert "+第二版" in env.cards.client_view(new[0].id)["prompt"] and "-Alex 自己改的" in env.cards.client_view(new[0].id)["prompt"]


async def test_new_file_must_still_not_exist(wb):
    env = wb
    env.files.files["out/new.md"] = b"x"
    await env.out.prepare_write(
        env.lease, env.cfg,
        {"items": [{"from": "out/new.md", "to": str(env.folder / "new.md")}],
         "reason": "新建", "plan_step": 1},
        4,
    )
    card = env.cards.open_cards()[0]
    (env.folder / "new.md").write_text("别处建的")
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    assert (env.folder / "new.md").read_text() == "别处建的"


async def test_undo_restores_only_if_untouched_since(wb):
    env = wb
    await prepare(env)
    card = env.cards.open_cards()[0]
    await env.cards.answer(card.id, "approve", "client")
    await settle()
    aid = card.data["action_id"]
    assert undo(env.conn, env.home, aid)["restored"] == [str(env.folder / "plan.md")]
    assert (env.folder / "plan.md").read_text() == "第一版\n"
    await prepare(env, record_id=4)
    card2 = [c for c in env.cards.open_cards() if c.kind == "file_write"][0]
    await env.cards.answer(card2.id, "approve", "client")
    await settle()
    (env.folder / "plan.md").write_text("又改了\n")
    r = undo(env.conn, env.home, card2.data["action_id"])
    assert r["restored"] == [] and (env.folder / "plan.md").read_text() == "又改了\n"


async def test_not_an_editable_folder_refused(wb, settings):
    env = wb
    settings.set("files.folders", [{"path": str(env.folder), "drawer": "personal", "access": "read"}])
    out = await prepare(env)
    assert out.state == ToolResultState.ERROR and "不在用户允许改的文件夹里" in out.text and env.cards.open_cards() == []


async def test_symlink_in_target_refused(wb, tmp_path):
    env = wb
    outside = tmp_path / "outside"
    outside.mkdir()
    (env.folder / "link").symlink_to(outside)
    env.files.files["out/x.md"] = b"x"
    out = await env.out.prepare_write(
        env.lease, env.cfg,
        {"items": [{"from": "out/x.md", "to": str(env.folder / "link" / "x.md")}],
         "reason": "x", "plan_step": 1},
        5,
    )
    assert out.state == ToolResultState.ERROR and not (outside / "x.md").exists()
