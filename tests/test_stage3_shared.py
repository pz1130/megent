# tests/test_stage3_shared.py
import json
from pathlib import Path
from megent.harness import limits
from megent.i18n import placeholders_of
from megent.settings import Settings, CLIENT_WRITABLE_KEYS, InvalidSetting
import pytest


def test_limits_have_stage3_values():
    assert limits.APPROVAL_VALID_S == 86400 and limits.LETGO_STREAK == 3
    assert limits.REFLECT_MAX_CARDS == 5 and limits.TIDY_MAX_CARDS == 3
    assert limits.STALE_PROJECT_DAYS == 60 and limits.NOTE_RETIRE_DAYS == 90 and limits.NOTES_NEAR_FULL == 135
    assert limits.REGISTRY_URL == "https://registry.modelcontextprotocol.io/v0/servers"


def test_settings_defaults_and_writability(settings):
    assert settings.get("approval.epoch") == 0 and settings.get("mail.sent_copy") == {}
    assert settings.get("weekly.at") == {"weekday": 6, "time": "20:00"}
    assert settings.get("connectors.runtime") == {"node": None, "npm": None, "uv": None}
    assert "weekly.at" in CLIENT_WRITABLE_KEYS and "connectors.runtime" in CLIENT_WRITABLE_KEYS
    assert "approval.epoch" not in CLIENT_WRITABLE_KEYS and "mail.sent_copy" not in CLIENT_WRITABLE_KEYS
    with pytest.raises(InvalidSetting):
        settings.set("weekly.at", {"weekday": 7, "time": "20:00"})
    with pytest.raises(InvalidSetting):
        settings.set("mail.sent_copy", {"qq": "maybe"})


def test_mail_account_may_carry_address(settings):
    acc = {"name": "n163", "imap_host": "imap.163.com", "imap_port": 993, "smtp_host": "smtp.163.com",
           "smtp_port": 465, "username": "alex", "drawer": "personal", "address": "alex@example.com"}
    settings.set("mail.accounts", [acc])
    with pytest.raises(InvalidSetting):
        settings.set("mail.accounts", [{**acc, "address": "not-an-address"}])


def test_paths(home):
    assert home.outbound_dir == home.home / "outbound"
    assert home.connectors_dir == home.home.parent / (home.home.name + "-connectors")


def test_i18n_keys_match_in_both_languages():
    zh = json.loads(Path("src/megent/i18n/zh-Hans.json").read_text())
    en = json.loads(Path("src/megent/i18n/en.json").read_text())
    for key in ("approval.card.send", "approval.self_done", "mail.sent_unknown", "connector.card.installed",
                "letgo.card", "weekly.tidy_line", "ledger.line", "reason.after_data", "cmd.tidy_undo"):
        assert key in zh and key in en
        assert placeholders_of(zh[key]) == placeholders_of(en[key]), key
    assert "放手卡" in zh["memory.permission_hint"] and "后面的阶段" not in zh["memory.permission_hint"]


async def test_void_with_prompt_overrides_resolved_update(conn):
    from megent.cards import CardOption, CardService
    from megent.db import transaction
    from megent.outbox import Notifier
    async def push(kind, data): pass
    notifier = Notifier(conn, lambda: ["client", "feishu"], push)
    cards = CardService(conn, notifier, push)
    seen = {}

    def in_txn(card, option):                                         # 阶段 2 的处理器签名：(card, option) -> list[int]
        seen["oid"] = cards.void_with_prompt_in_txn(card.id, {"text_key": "approval.self_done",
                                                             "params": {"at": "11-21 10:00", "first_line": "您好"}})
        return [seen["oid"]]

    cards.on_answer("t_kind", in_txn, None)
    with transaction(conn):
        cid, _ = cards.create_in_txn(None, "t_kind", {"text_key": "approval.void", "params": {"why": "x"}},
                                     [CardOption("ok", label="好")])
    cards.record_rendering(cid, "feishu", "om_1")                    # 有飞书那一份，answer_in_txn 才会入队 card.resolved_in.*
    pushed = []

    async def capture(kind, data):
        pushed.append((kind, data))

    cards.push = capture
    await cards.answer(cid, "ok", "client")
    assert conn.execute("SELECT status FROM cards WHERE id=?", (cid,)).fetchone()[0] == "void"
    assert ("card.updated", {"card_id": cid, "status": "void", "answered_via": None}) in pushed
    bodies = [json.loads(r[0]) for r in conn.execute(
        "SELECT body FROM outgoing WHERE json_extract(body,'$.card_id')=? ORDER BY id", (cid,))]
    assert not any(b.get("text_key", "").startswith("card.resolved_in.") for b in bodies)
    assert bodies[-1] == {"card_id": cid, "text_key": "approval.self_done",
                          "params": {"at": "11-21 10:00", "first_line": "您好"}}


def test_weekly_purpose_held_in_quiet_hours(conn, settings):
    from datetime import datetime
    from megent.schedules.quiet import hold_for
    settings.set("quiet.hours", {"start": "22:00", "end": "08:00"})
    night = datetime(2026, 11, 22, 23, 0).timestamp()                # 本机时区的晚上 11 点（quiet_end 用本机时区）
    assert hold_for(conn, settings, None, "weekly", night) is not None
    assert hold_for(conn, settings, None, "notice", night) is None   # 别的照旧不扣


async def test_fake_smtp_records_and_fails_on_demand():
    from tests.fakes import FakeSmtp
    s = FakeSmtp()
    r = await s.send("n163", b"raw", "alex@example.net", ["a@b.com"])
    assert s.sent == [("alex@example.net", ["a@b.com"], b"raw")] and r.refused == {}
    s.fail = "connect"
    with pytest.raises(Exception, match="connect"):
        await s.send("n163", b"raw2", "alex@example.net", ["a@b.com"])
    s.fail = "after_data"
    with pytest.raises(Exception, match="DATA"):
        await s.send("n163", b"raw3", "alex@example.net", ["a@b.com"])
    assert [x[2] for x in s.sent] == [b"raw", b"raw3"]          # after_data：服务器其实收下了
