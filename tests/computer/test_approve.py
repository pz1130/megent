# tests/computer/test_approve.py
import pytest
from dataclasses import replace
from agentscope.message import ToolResultState
from megent.computer.api import Element, Panel
from tests.computer.conftest import prep_submit, settle


async def test_card_then_click_after_approval(ap, conn):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    assert card.kind == "computer_act" and "提交" in cards.client_view(card.id)["prompt"]
    assert api.events == []
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.events[-1] == ("click", {"x": 460, "y": 320, "button": "left", "count": 1})
    assert conn.execute("SELECT via FROM computer_presses").fetchall() == [("approved",)]


async def test_page_changed_since_card_voids(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    api.elements_by_window[1][1] = Element("button", "删除账户", 400, 300, 120, 40, 1)
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.events == [] and ledger.get(card.data["action_id"])["status"] == "failed"


async def test_moved_a_little_still_matches(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    api.elements_by_window[1][1] = Element("button", "提交", 410, 310, 120, 40, 1)
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.events[-1][1]["x"] == 470 and api.events[-1][1]["y"] == 330


async def test_approved_while_takeover_waits_for_handback(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    await hold.enter_takeover(lease.task_id)
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.events == [] and ledger.get(card.data["action_id"])["status"] == "approved"
    await hold.begin_handback(lease.task_id)
    assert await act_ex.run_task(lease.task_id) == 1 and api.events[-1][0] == "click"


async def test_stale_token_after_claim_goes_back_to_approved(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    api.fail_next = "stale_token"                    # 领权之后、发事件那一刻令牌被作废
    await cards.answer(card.id, "approve", "client"); await settle()
    a = ledger.get(card.data["action_id"])
    assert a["status"] == "approved" and api.events == []


async def test_nothing_sent_retry_runs_on_sweep(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    api.fail_next = "stale_token"
    await cards.answer(card.id, "approve", "client"); await settle()
    aid = card.data["action_id"]
    assert ledger.get(aid)["status"] == "approved" and ledger.get(aid)["receipt"] == "connect"
    await act_ex.sweep()                                   # 基类只扫 receipt IS NULL；_retry_due 把它捡回来
    assert ledger.get(aid)["status"] == "ok" and api.events[-1][0] == "click"


@pytest.mark.parametrize("code", ["lost", "interrupted", "timeout"])
async def test_lost_or_interrupted_after_claim_is_unknown(ap, code):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    api.fail_next = code
    await cards.answer(card.id, "approve", "client"); await settle()
    aid = card.data["action_id"]
    assert ledger.get(aid)["status"] == "unknown"
    n = len(api.events)
    await act_ex.sweep(resume=True)
    assert len(api.events) == n                            # 绝不再点一次


async def test_window_covered_after_approval_refused(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    from dataclasses import replace
    await prep_submit(ap)
    card = cards.open_cards()[0]
    top = replace(api.windows_list[0], id=99, pid=4242, bundle_id="com.apple.Notes", z=-1)   # 别的软件盖上来
    api.windows_list.insert(0, top)
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.events == [] and ledger.get(card.data["action_id"])["status"] == "failed"


async def test_form_field_changed_after_approval_refused(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    api.elements_by_window[1].append(Element("textfield", "收件人", 100, 100, 300, 30, 1, editable=True, value="a@x.com"))
    await prep_submit(ap)
    card = cards.open_cards()[0]
    api.elements_by_window[1][-1] = Element("textfield", "收件人", 100, 100, 300, 30, 1, editable=True, value="b@x.com")
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.events == [] and ledger.get(card.data["action_id"])["status"] == "failed"


async def test_readonly_text_changed_after_approval_refused(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    api.elements_by_window[1].append(Element("statictext", "收件人：张三 6222 0001", 100, 60, 300, 20, 1))
    await prep_submit(ap)
    card = cards.open_cards()[0]
    api.elements_by_window[1][-1] = Element("statictext", "收件人：张三 6222 0007", 100, 60, 300, 20, 1)   # 只改了一个数字
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.events == [] and ledger.get(card.data["action_id"])["status"] == "failed"


def test_blocks_changed_catches_a_tiny_digit_change():
    from PIL import Image, ImageDraw
    from io import BytesIO
    from megent.computer.judge import blocks_changed
    def png(text):
        im = Image.new("RGB", (1280, 800), (255, 255, 255))
        ImageDraw.Draw(im).text((600, 400), text, fill=(0, 0, 0))
        b = BytesIO(); im.save(b, "PNG"); return b.getvalue()
    assert not blocks_changed(png("No. 6222 0001"), png("No. 6222 0001"), [])
    assert blocks_changed(png("No. 6222 0001"), png("No. 6222 0007"), [])      # 全图只变了一百多个像素
    assert not blocks_changed(png("No. 6222 0001"), png("No. 6222 0007"), [(560, 390, 200, 30)])   # 落在输入框里的不算


async def test_swapped_crop_breaks_binding(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    aid = card.data["action_id"]
    (ctx.payloads._dir(aid) / "raw.png").write_bytes(b"not the same picture")
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.events == [] and ledger.get(aid)["status"] in ("void", "failed")


async def test_error_after_events_sent_is_unknown(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    api.fail_next = "failed"
    await cards.answer(card.id, "approve", "client"); await settle()
    assert ledger.get(card.data["action_id"])["status"] == "unknown"


async def test_payment_never_prepared(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    api.elements_by_window[1][1] = Element("button", "立即支付", 400, 300, 120, 40, 1)
    res = await prep_submit(ap)
    assert res.state == ToolResultState.ERROR and cards.open_cards() == []


async def test_second_prepare_waits_for_first_card(ap):
    res = await prep_submit(ap)
    res2 = await prep_submit(ap)
    assert res2.state == ToolResultState.ERROR and "还没批" in res2.text


async def test_upload_binds_file_content(ap, home):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    work = home.task_dirs(lease.task_id).work
    work.mkdir(parents=True, exist_ok=True)
    (work / "发票.pdf").write_bytes(b"%PDF-1")
    api.panel = Panel("open", 9, 1)
    api.windows_list.append(replace(api.windows_list[0], id=9, owner=1, layer="panel"))
    await out.prepare_upload(lease, cfg, {"file": "发票.pdf", "reason": "报销要传发票", "plan_step": 1}, 8)
    card = [c for c in cards.open_cards() if c.kind == "computer_upload"][0]
    aid = card.data["action_id"]
    (ctx.payloads._dir(aid) / "upload.bin").write_bytes(b"%PDF-2 changed")   # 载荷里的副本被换
    await cards.answer(card.id, "approve", "client"); await settle()
    assert api.chosen == [] and ledger.get(aid)["status"] in ("void", "failed")


async def test_upload_uses_staged_copy_even_if_original_replaced(ap, home):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    work = home.task_dirs(lease.task_id).work
    work.mkdir(parents=True, exist_ok=True)
    (work / "发票.pdf").write_bytes(b"%PDF-1")
    api.panel = Panel("open", 9, 1)
    api.windows_list.append(replace(api.windows_list[0], id=9, owner=1, layer="panel"))
    await out.prepare_upload(lease, cfg, {"file": "发票.pdf", "reason": "报销要传发票", "plan_step": 1}, 8)
    card = [c for c in cards.open_cards() if c.kind == "computer_upload"][0]
    (work / "发票.pdf").unlink()
    (work / "发票.pdf").symlink_to("/etc/hosts")                 # 任务把原文件换成了链接
    await cards.answer(card.id, "approve", "client"); await settle()
    chosen = api.chosen[-1]
    assert str(work) not in chosen and chosen.endswith(f"/uploads/{card.data['action_id']}/发票.pdf")
    assert api.chosen_bytes[-1] == b"%PDF-1"                    # 浏览器拿到的是审批时那份字节


async def test_upload_outside_workdir_refused(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    api.panel = Panel("open", 9, 1)
    api.windows_list.append(replace(api.windows_list[0], id=9, owner=1, layer="panel"))
    res = await out.prepare_upload(lease, cfg, {"file": "../../etc/hosts", "reason": "x" * 3, "plan_step": 1}, 9)
    assert res.state == ToolResultState.ERROR and cards.open_cards() == []


async def test_sent_approval_blocks_other_mutation_and_idle_release(ap, monkeypatch):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    import asyncio
    dispatch = api.click
    started, finish = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        started.set()
        await finish.wait()
        await dispatch(*args, **kwargs)

    monkeypatch.setattr(api, "click", delayed)
    await prep_submit(ap)
    card = cards.open_cards()[0]
    await cards.answer(card.id, "approve", "client")
    await asyncio.wait_for(started.wait(), 3)
    try:
        assert ledger.get(card.data["action_id"])["status"] == "sent"
        monkeypatch.setattr(hold, "_clock", lambda: 100000)
        assert await hold.reap() == []
        res = await ctx.tools.act(lease, cfg, {"action": "click", "x": 110, "y": 100}, 8)
        assert res.state == ToolResultState.ERROR and api.events == []
    finally:
        finish.set()
    await settle()
    assert len(api.events) == 1 and not hold.pending_card(lease.task_id)


@pytest.mark.parametrize("tamper", ["target", "crop2", "frame"])
async def test_drag_integrity_covers_native_identity_and_second_crop(ap, tamper):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    import json
    await out.prepare_act(lease, cfg, {"action": "drag", "x": 409, "y": 284, "x2": 500, "y2": 500,
                          "reason": "move", "plan_step": 1}, 8)
    card = cards.open_cards()[0]
    base = ctx.payloads._dir(card.data["action_id"])
    c = ctx.payloads.read(card.data["action_id"])
    if tamper == "target":
        c["native"]["points"][1]["window"]["process_start"] = "new process"
    elif tamper == "frame":
        c["frame"][2] = 1
    else:
        (base / "crop2.png").write_bytes(b"changed")
    (base / "payload.json").write_text(json.dumps(c))
    await cards.answer(card.id, "approve", "client")
    await settle()
    assert not api.events and ledger.get(card.data["action_id"])["status"] == "void"


async def test_card_image_only_open_and_absent_after_decline(ap):
    from base64 import b64decode
    from types import SimpleNamespace
    from megent.control.client_api import ClientApi

    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    client = SimpleNamespace(cards=cards, approvals=ctx.approvals)
    await prep_submit(ap)
    card = cards.open_cards()[0]
    params = {"card_id": card.id}
    image = await ClientApi.card_image(client, None, params)
    assert b64decode(image["png"]) == ctx.payloads.read_file(card.data["action_id"], "shot.png")
    await cards.answer(card.id, "decline", "client")
    assert await ClientApi.card_image(client, None, params) == {"png": None}


async def test_racing_preparations_create_one_card(ap):
    from megent.computer.approve import prepare_act
    from tests.fakes import ThroughGateway

    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    args = {"action": "click", "x": 409, "y": 284, "reason": "send", "plan_step": 1}
    first = await prepare_act(ctx, lease, cfg, args, 8)
    second = await prepare_act(ctx, lease, cfg, args, 9)
    gateway = ThroughGateway(None, ctx.conn, ctx.tools.tasks, ctx.notifier, ())
    await gateway._through(lease, first)
    result = await gateway._through(lease, second)
    assert result.state == ToolResultState.ERROR and len(cards.open_cards()) == 1
    assert not list(ctx.payloads.staging.iterdir())


async def test_key_binds_focus_value_independently_of_other_fields(ap):
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    field = Element("textfield", "收件人", 25, 25, 100, 25, 1, editable=True, value="first", identity="to")
    api.focus = field
    api.elements_by_window[1].append(field)
    await out.prepare_act(lease, cfg, {"action": "key", "keys": "enter", "reason": "send", "plan_step": 1}, 10)
    card = cards.open_cards()[0]
    api.focus = replace(field, value="second")
    await cards.answer(card.id, "approve", "client")
    await settle()
    assert api.events == [] and ledger.get(card.data["action_id"])["receipt"] == "screen_changed"


async def test_two_picture_failures_prompt_human_handoff(ap):
    from megent.i18n import t
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    args = {"action": "click", "x": 409, "y": 284, "reason": "send", "plan_step": 1}
    for attempt in range(3):
        shot = await ctx.tools.screenshot(lease, cfg, {}, 1)
        shot.on_blocks_delivered()
        result = await out.prepare_act(lease, cfg, args, 10 + attempt)
        if attempt == 2:
            assert t("computer.keeps_changing") in result.text
            break
        card = cards.open_cards()[0]
        api.shot_color = (60*attempt, 20, 20)
        await cards.answer(card.id, "approve", "client")
        await settle()
        assert ledger.get(card.data["action_id"])["receipt"] == "screen_changed"
    assert not api.events


async def test_full_ax_result_refuses_card(ap):
    from megent.harness.limits import COMPUTER_ELEMENTS_MAX
    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    api.elements_by_window[1].extend([Element("statictext", "value", 5, 5, 1, 1, 1)] * COMPUTER_ELEMENTS_MAX)
    result = await prep_submit(ap)
    assert result.state == ToolResultState.ERROR and not cards.open_cards()


@pytest.mark.parametrize("all_tasks", [False, True])
async def test_committed_stop_erases_computer_images(ap, all_tasks):
    from megent.computer.approve import drop_stopped_payloads
    from megent.harness.approvals import void_open_actions_in_txn

    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    aid = card.data["action_id"]
    stopped = None if all_tasks else lease.task_id
    void_open_actions_in_txn(ctx.conn, stopped)
    drop_stopped_payloads(ctx, stopped)
    assert ledger.get(aid)["status"] == "void"
    assert not ctx.payloads._dir(aid).exists()


async def test_stop_preserves_inflight_until_unsent_or_terminal(ap):
    from megent.computer.approve import drop_stopped_payloads
    from megent.computer.api import HelperError
    from megent.harness.approvals import void_open_actions_in_txn

    out, ctx, act_ex, up_ex, cards, ledger, api, hold, lease, cfg, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    aid, apid = card.data["action_id"], card.data["approval_id"]
    ctx.approvals.approve_in_txn(card.id, "client")
    assert ctx.approvals.claim_in_txn(apid) is None
    void_open_actions_in_txn(ctx.conn, None)
    drop_stopped_payloads(ctx)
    assert ctx.payloads._dir(aid).exists() and ledger.get(aid)["status"] == "sent"
    assert await act_ex._send_nothing_sent(aid, apid, HelperError("stale_token"), lease.task_id) == "void"
    assert not ctx.payloads._dir(aid).exists()


async def _upload_review_card(ap):
    out, ctx, _, _, cards, _, api, _, lease, cfg, _ = ap
    work = ctx.paths.task_dirs(lease.task_id).work
    work.mkdir(parents=True, exist_ok=True)
    (work / "invoice.pdf").write_bytes(b"invoice")
    api.panel = Panel("open", 9, 1)
    api.windows_list.append(replace(api.windows_list[0], id=9, owner=1, layer="panel"))
    api.elements_by_window[1].append(Element("statictext", "Recipient A", 100, 150, 150, 20, 1))
    await out.prepare_upload(lease, cfg, {"file": "invoice.pdf", "reason": "attach invoice", "plan_step": 1}, 8)
    return cards.open_cards()[0]


@pytest.mark.parametrize("change", ["recipient", "image", "raw_tamper", "mask_tamper", "frame_tamper"])
async def test_upload_requires_reviewed_page(ap, change):
    import json

    _, ctx, _, _, cards, ledger, api, _, _, _, _ = ap
    card = await _upload_review_card(ap)
    aid = card.data["action_id"]
    if change == "recipient":
        api.elements_by_window[1][-1] = replace(api.elements_by_window[1][-1], label="Recipient B")
    elif change == "image":
        api.shot_color = (100, 200, 0)
    elif change == "raw_tamper":
        (ctx.payloads._dir(aid) / "raw.png").write_bytes(b"changed")
    else:
        binding = ctx.payloads.read(aid)
        if change == "mask_tamper":
            binding["masks"].append([0, 0, 5000, 5000])
        else:
            binding["frame"][2] *= 2
        (ctx.payloads._dir(aid) / "payload.json").write_text(json.dumps(binding))
    await cards.answer(card.id, "approve", "client")
    await settle()
    assert not api.events and not api.chosen
    assert ledger.get(aid)["status"] == ("void" if "tamper" in change else "failed")


@pytest.mark.parametrize("cause,status", [("idle", "approved"), ("human_active", "approved"), ("interrupted", "unknown")])
async def test_human_activity_aborts_handback(ap, cause, status):
    from megent.computer.api import HelperError

    _, _, executor, _, cards, ledger, api, hold, lease, _, humans = ap
    await prep_submit(ap)
    card = cards.open_cards()[0]
    await hold.enter_takeover(lease.task_id)
    await cards.answer(card.id, "approve", "client")
    await settle()
    assert await hold.begin_handback(lease.task_id)
    if cause == "idle":
        api.idle = 0
    else:
        api.fail_next = HelperError(cause, "human_active")
    assert await executor.run_task(lease.task_id) == 0
    assert hold.row().state == "takeover" and api.token is None and humans == []
    assert not await hold.finish_handback(lease.task_id)
    assert ledger.get(card.data["action_id"])["status"] == status


@pytest.mark.parametrize("loss", [False, True])
async def test_upload_cleanup_error_preserves_result_and_is_recoverable(ap, monkeypatch, loss):
    from megent.computer import approve

    _, ctx, _, executor, cards, ledger, api, _, _, _, _ = ap
    card = await _upload_review_card(ap)
    aid = card.data["action_id"]
    directory = ctx.paths.computer_dir / "uploads" / str(aid)
    remove = approve.shutil.rmtree

    def fail_named_copy(path, *args, **kwargs):
        if path == directory:
            raise PermissionError("fixture cleanup failure")
        return remove(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(approve.shutil, "rmtree", fail_named_copy)
        if loss:
            api.fail_next = "lost"
        await cards.answer(card.id, "approve", "client")
        await settle()
        assert ledger.get(aid)["status"] == ("unknown" if loss else "ok")
        assert directory.is_dir()
        await executor.sweep(resume=True)
        assert [name for name, _ in api.events] == ["choose_file"]
    approve.cleanup_uploads(ctx.paths)
    assert not directory.exists()


async def test_unsent_upload_retries_only_after_private_copy_cleanup(ap, monkeypatch):
    from megent.computer import approve

    _, ctx, _, executor, cards, ledger, api, _, _, _, _ = ap
    card = await _upload_review_card(ap)
    aid = card.data["action_id"]
    directory = ctx.paths.computer_dir / "uploads" / str(aid)
    remove = approve.shutil.rmtree

    def fail_named_copy(path, *args, **kwargs):
        if path == directory:
            raise PermissionError("fixture cleanup failure")
        return remove(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(approve.shutil, "rmtree", fail_named_copy)
        api.fail_next = "stale_token"
        await cards.answer(card.id, "approve", "client")
        await settle()
        attempt = ledger.get(aid)["attempt"]
        for _ in range(3):
            await executor.sweep(resume=True)
            action = ledger.get(aid)
            assert (action["status"], action["receipt"], action["attempt"]) == ("approved", "connect", attempt)
            assert ctx.approvals.for_id(card.data["approval_id"])["status"] == "approved"
            assert list(directory.parent.iterdir()) == [directory]
            assert list(directory.iterdir()) == [directory / "invoice.pdf"]
            assert api.events == []

    await executor.sweep(resume=True)
    await executor.sweep(resume=True)
    assert ledger.get(aid)["status"] == "ok" and not directory.exists()
    assert api.chosen_bytes == [b"invoice"]
    assert [name for name, _ in api.events] == ["choose_file"]
