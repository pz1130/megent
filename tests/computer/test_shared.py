# tests/computer/test_shared.py
import hashlib

import pytest

from megent.harness import limits
from megent.harness.actions import OUTBOUND_KINDS, canonical_content, content_sha256


def test_limits():
    assert limits.COMPUTER_SCREENSHOT_MAX_W == 1280 and limits.COMPUTER_HUMAN_GRACE_S == 5.0
    assert limits.COMPUTER_CROP_LEVEL == 24 and limits.COMPUTER_CROP_MAX_DIFF == 0.03
    assert limits.COMPUTER_IDLE_RELEASE_MIN == 10 and limits.COMPUTER_REFUSALS_MAX == 3
    assert limits.COMPUTER_EVENT_TAG == 0x4D45474E and limits.COMPUTER_ACT_BLOCK_PX == 8
    assert limits.COMPUTER_HANDBACK_WAIT_S == 30.0 and limits.COMPUTER_DL_AMBIGUOUS_S == 30.0


def test_settings(settings):
    from megent.settings import CLIENT_WRITABLE_KEYS, InvalidSetting
    assert settings.get("computer.enabled") is False
    assert settings.get("computer.browser") == "com.google.Chrome"
    assert settings.get("computer.apps") == [] and settings.get("models.vision") == []
    settings.set("computer.apps", [{"bundle_id": "com.microsoft.Excel", "name": "Excel", "drawers": ["work"]}])
    settings.set("models.vision", [{"provider": "ds", "model": "deepseek-vl"}])
    settings.set("computer.browser", "com.google.Chrome.beta")
    with pytest.raises(InvalidSetting):
        settings.set("computer.apps", [{"bundle_id": "x", "name": "x", "drawers": []}])
    with pytest.raises(InvalidSetting):
        settings.set("computer.apps", [{"bundle_id": "x", "name": "x", "drawers": ["work"], "extra": 1}])
    with pytest.raises(InvalidSetting):
        settings.set("computer.browser", "com.apple.Safari")
    assert {"computer.apps", "models.vision"} <= CLIENT_WRITABLE_KEYS
    assert "computer.enabled" not in CLIENT_WRITABLE_KEYS and "computer.browser" not in CLIENT_WRITABLE_KEYS


def test_paths(home):
    assert home.computer_socket == home.run_dir / "computer.sock"
    assert home.computer_dir == home.home / "computer"
    assert home.browser_dir("work") == home.home / "computer" / "browser" / "work"
    assert home.downloads_dir("personal") == home.home / "computer" / "downloads" / "personal"


def test_migration(conn):
    assert conn.execute("SELECT state FROM computer_hold WHERE id=1").fetchone()[0] == "free"
    sql = conn.execute("SELECT sql FROM sqlite_schema WHERE name='actions'").fetchone()[0]
    assert "'computer_act'" in sql and "'computer_upload'" in sql
    idx = conn.execute("SELECT sql FROM sqlite_schema WHERE name='actions_outbound'").fetchone()[0]
    assert "'computer_act'" in idx and "'computer_upload'" in idx
    for name in ("actions_unsettled", "actions_business"):
        assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (name,)).fetchone()
    conn.execute("INSERT INTO computer_downloads (drawer, inode, name, seen_at) VALUES ('work', 7, 'a.pdf', 'x')")
    conn.execute("INSERT INTO computer_presses (task_id, app, label, action, via, at) "
                 "VALUES ('t1', 'Chrome', '下载', 'click', 'direct', 'x')")
    conn.execute("INSERT INTO computer_hold_log (task_id, drawer, from_ts) VALUES ('t1', 'work', 1.0)")


def test_actions_accept_computer_kinds(conn):
    from megent.harness.actions import ActionLedger
    ledger = ActionLedger(conn)
    aid = ledger.prepare_outbound("t1", 1, "computer_act", "", {"app": "a"},
                                  {"app": "a", "action": "click"}, None, "client", record_id=1)
    assert ledger.get(aid)["kind"] == "computer_act"


def test_kinds():
    assert {"computer_act", "computer_upload"} <= set(OUTBOUND_KINDS)
    c = canonical_content("computer_upload", {"app": "a", "url": "u", "file": "f", "sha256": "h", "reason": "r"})
    assert c == {"app": "a", "url": "u", "file": "f", "sha256": "h"}
    a = canonical_content("computer_act", {"app": "a", "action": "click", "x": 1, "y": 2,
                                           "crop_sha256": None, "reason": "r"})
    assert a == {"app": "a", "action": "click", "x": 1, "y": 2, "crop_sha256": None}


def test_payload_hash_covers_image_and_upload_bytes(home):
    from megent.harness.payloads import PayloadMissing, Payloads
    p = Payloads(home)
    act = {"app": "Chrome", "action": "click", "x": 1, "y": 2,
           "shot_sha256": hashlib.sha256(b"s").hexdigest(), "raw_sha256": hashlib.sha256(b"r").hexdigest(),
           "crop_sha256": hashlib.sha256(b"c").hexdigest()}
    p.write(5, act, {"shot.png": b"s", "raw.png": b"r", "crop.png": b"c"})
    first = p.sha256("computer_act", 5)
    assert first == content_sha256("computer_act", act)
    (home.outbound_dir / "5" / "crop.png").write_bytes(b"C")
    assert p.sha256("computer_act", 5) != first
    (home.outbound_dir / "5" / "crop.png").unlink()
    assert p.sha256("computer_act", 5) == content_sha256("computer_act", {**act, "crop_sha256": None})
    (home.outbound_dir / "5" / "raw.png").unlink()
    with pytest.raises(PayloadMissing):
        p.sha256("computer_act", 5)

    up = {"app": "Chrome", "url": "u", "file": "a.pdf", "name": "a.pdf",
          "sha256": hashlib.sha256(b"pdf").hexdigest(), "size": 3, "shot_sha256": hashlib.sha256(b"s").hexdigest()}
    p.write(6, up, {"shot.png": b"s", "upload.bin": b"pdf"})
    first = p.sha256("computer_upload", 6)
    assert first == content_sha256("computer_upload", up)
    (home.outbound_dir / "6" / "upload.bin").write_bytes(b"pdx")
    assert p.sha256("computer_upload", 6) != first
    (home.outbound_dir / "6" / "upload.bin").unlink()
    with pytest.raises(PayloadMissing):
        p.sha256("computer_upload", 6)


def test_texts():
    from megent.i18n import command_matches, placeholders_of, t
    assert "ComputerPrepareAct" in t("computer.needs_prepare", "zh-Hans", why="x")
    assert command_matches("computer_handback", "交还") and command_matches("computer_takeover", "我来接手")
    assert command_matches("computer_handback", "hand it back")
    assert command_matches("computer_takeover", "I'll take it") and command_matches("computer_handback", "我弄好了")
    assert t("computer.shot", "en", w=10, h=20)
    import json
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "src" / "megent" / "i18n"
    zh = json.loads((root / "zh-Hans.json").read_text())
    en = json.loads((root / "en.json").read_text())
    keys = [k for k in zh if k.startswith("computer.") or k.startswith("cmd.computer_")]
    keys += ["approval.card.computer_act", "approval.card.computer_upload", "deliver.computer_presses",
             "reason.screen_changed", "reason.file_changed"]
    assert len(keys) > 40
    for k in keys:
        assert k in en, k
        assert placeholders_of(zh[k]) == placeholders_of(en[k]), k
