# tests/probes/test_mail_probe.py
import re
import pytest
from megent.probes.mail import make_message_id, find_sent_folder, probe, MailAccount

def test_message_id_format_and_unique():
    a, b = make_message_id("alex@example.org"), make_message_id("alex@example.org")
    assert re.fullmatch(r"<.+@example\.org>", a) and a != b

def test_find_sent_folder_by_flag_then_name():
    assert find_sent_folder([b'(\\HasNoChildren \\Sent) "/" "Sent Messages"']) == "Sent Messages"
    assert find_sent_folder([b'(\\HasNoChildren) "/" "&XfJT0ZAB-"', b'(\\HasNoChildren) "/" "Sent"']) == "Sent"
    assert find_sent_folder([b'(\\HasNoChildren) "/" "INBOX"']) is None
    assert find_sent_folder([b'(\\HasNoChildren) "/" "&XfJT0ZAB-"']) == "&XfJT0ZAB-"   # 已发送；返回原样的名字给 SELECT 用

def test_imap_names_decoded_and_quoted():
    from megent.probes.mail import decode_imap_utf7, imap_quote
    assert decode_imap_utf7("&XfJT0ZAB-") == "已发送" and decode_imap_utf7("[Gmail]/&XfJT0ZCuTvY-") == "[Gmail]/已发邮件"
    assert decode_imap_utf7("A&-B") == "A&B" and decode_imap_utf7("Sent") == "Sent"
    assert imap_quote("Sent Messages") == '"Sent Messages"' and imap_quote('a"b') == '"a\\"b"'

class FakeMailServer:
    """按搜索条件真的去找：标题里含那个词的信才算找到（原来的假对象不管条件都说"找到了"，掩盖了按 Message-ID 找信的问题）。"""
    def __init__(self, auto_save=True, rewrite=False, chinese=True, deliver=True, sent_name="Sent"):
        self.auto_save, self.rewrite, self.chinese, self.deliver = auto_save, rewrite, chinese, deliver
        self.sent_name = sent_name
        self.boxes = {"INBOX": [], sent_name: []}; self.imaps = []
    def accept(self, msg):
        item = {"subject": str(msg["Subject"]),
                "message_id": "<rewritten@server.example>" if self.rewrite else msg["Message-ID"]}
        if self.deliver: self.boxes["INBOX"].append(item)
        if self.auto_save: self.boxes[self.sent_name].append(dict(item))

class FakeIMAP:
    def __init__(self, server, host, port):
        self.server, self.host = server, host
        self.commands, self.selected, self.literal = [], None, None
        server.imaps.append(self)
    def login(self, u, p): self.commands.append("LOGIN"); return ("OK", [b""])
    def _simple_command(self, name, *args): self.commands.append(name); return ("OK", [b""])
    def list(self):
        extra = [getattr(self.server, "list_extra")] if getattr(self.server, "list_extra", None) else []
        return ("OK", [f'(\\HasNoChildren \\Sent) "/" "{self.server.sent_name}"'.encode(), b'(\\HasNoChildren) "/" "INBOX"', *extra])
    def select(self, box, readonly=False):
        name = box[1:-1] if len(box) >= 2 and box[0] == box[-1] == '"' else box
        if " " in box and name == box:                       # 像真服务器：含空格又没加引号，回 BAD
            return ("BAD", [b"SELECT command error"])
        self.selected = name; return ("OK", [str(len(self.server.boxes[name])).encode()])
    def uid(self, cmd, *args):
        box = self.server.boxes[self.selected]
        if cmd == "SEARCH":
            if args and args[0] == "CHARSET":                      # 中文搜索，词在 literal 里
                if not self.server.chinese: return ("OK", [b""])
                word = self.literal.decode()
            else:                                                   # ("SUBJECT", token)
                word = args[-1].strip('"')
            return ("OK", [b" ".join(str(i + 1).encode() for i, m in enumerate(box) if word in m["subject"])])
        if cmd == "FETCH":
            m = box[int(args[0]) - 1]
            return ("OK", [(b"1 (UID 1 BODY[HEADER.FIELDS (MESSAGE-ID)] {60}", f"Message-ID: {m['message_id']}\r\n".encode())])
        return ("OK", [b""])                                        # STORE / COPY / MOVE
    def expunge(self): return ("OK", [b""])
    def logout(self): return ("BYE", [b""])

class FakeSMTP:
    def __init__(self, server): self.server = server
    def login(self, u, p): pass
    def send_message(self, msg): self.server.accept(msg)
    def quit(self): pass

ACC = MailAccount("qq", "imap.qq.com", 993, "smtp.qq.com", 465, "alex@example.org")

async def no_sleep(s): pass

async def run(server, acc=ACC):
    return await probe(acc, "pw", imap_factory=lambda h, p: FakeIMAP(server, h, p),
                       smtp_factory=lambda h, p: FakeSMTP(server), sleep=no_sleep)

async def test_all_good():
    rep = await run(FakeMailServer())
    assert rep.login_ok and rep.sent_folder == "Sent"
    assert rep.auto_saved_to_sent is True and rep.message_id_preserved is True
    assert rep.sent_copy_message_id_preserved is True and rep.chinese_search_ok is True

async def test_sent_folder_with_space_is_quoted_for_select():
    rep = await run(FakeMailServer(sent_name="Sent Messages"))     # QQ 邮箱的叫法
    assert rep.sent_folder == "Sent Messages" and rep.auto_saved_to_sent is True

async def test_rewritten_message_id_detected_and_still_found_in_sent():
    rep = await run(FakeMailServer(rewrite=True))
    assert rep.auto_saved_to_sent is True                  # 按标记找得到，不会误判成"没存进已发送"
    assert rep.message_id_preserved is False and rep.sent_copy_message_id_preserved is False

async def test_not_auto_saved_detected():
    rep = await run(FakeMailServer(auto_save=False))
    assert rep.auto_saved_to_sent is False and rep.sent_copy_message_id_preserved is None
    assert rep.message_id_preserved is True

async def test_older_test_mail_does_not_count():
    server = FakeMailServer(auto_save=False)
    server.boxes["Sent"].append({"subject": "MEgent 阶段0 测试 mgp000000000000", "message_id": "<old@x>"})
    assert (await run(server)).auto_saved_to_sent is False   # 上次留下的测试信不算

async def test_chinese_search_failure_and_not_delivered():
    assert (await run(FakeMailServer(chinese=False))).chinese_search_ok is False
    rep = await run(FakeMailServer(deliver=False))
    assert rep.message_id_preserved is None and rep.chinese_search_ok is None
    assert any("没收到" in n for n in rep.notes)

async def test_163_sends_id_command():
    server = FakeMailServer()
    await run(server, MailAccount("163", "imap.163.com", 993, "smtp.163.com", 465, "alex@example.net"))
    assert server.imaps[0].commands[:2] == ["LOGIN", "ID"]

def test_findings_rows_go_into_the_mail_table(tmp_path):
    from megent.probes.mail import MailProbeReport, append_findings
    f = tmp_path / "f.md"; f.write_text("# 记录\n\n## 别的\n\n文字\n", encoding="utf-8")
    append_findings(f, MailProbeReport("qq", True, "Sent Messages", True, True, False, True, []))
    (lambda t: f.write_text(t + "\n## 之后加的一节\n\n内容\n", encoding="utf-8"))(f.read_text(encoding="utf-8"))
    append_findings(f, MailProbeReport("gmail", True, "[Gmail]/Sent Mail", True, True, True, None, ["收件箱 30 秒内没收到"]))
    lines = f.read_text(encoding="utf-8").splitlines()
    rows = [l for l in lines if l.startswith("| qq") or l.startswith("| gmail")]
    assert rows[0].startswith("| qq") and rows[1].startswith("| gmail")
    assert lines.index(rows[1]) == lines.index(rows[0]) + 1            # 第二行紧跟在表格里，不落到后面那一节
    assert "| 否 |" in rows[0] and "| — |" in rows[1]

def test_probe_mail_command_reports_missing_password(home, monkeypatch, capsys):
    from megent import cli
    from megent.db import connect, migrate
    from megent.settings import Settings
    c = connect(home.db); migrate(c)
    Settings(c).set("mail.accounts", [{"name": "qq", "imap_host": "imap.qq.com", "imap_port": 993,
                                       "smtp_host": "smtp.qq.com", "smtp_port": 465, "username": "alex@example.org"}])
    c.close()
    from tests.fakes import FakeKeychain
    monkeypatch.setattr("megent.keychain.Keychain", lambda *a, **kw: FakeKeychain())
    assert cli.main(["probe-mail", "--account", "qq"]) == 1
    assert "mail:qq" in capsys.readouterr().err
    assert cli.main(["probe-mail", "--account", "nope"]) == 1

# ---- Task 35 审阅：删测试信时不能连带删掉用户自己标了"已删除"的信；服务器回 NO 要记进 notes ----

class FlaggingIMAP(FakeIMAP):
    """记得每封信有没有 \\Deleted 标记；EXPUNGE 删掉所有标了的（像真服务器）。uidplus=True 时支持 UID EXPUNGE。"""
    def __init__(self, server, host, port, uidplus=False, copy_no=False, charset_no=False):
        super().__init__(server, host, port)
        self.capabilities = ("IMAP4REV1", "UIDPLUS") if uidplus else ("IMAP4REV1",)
        self.copy_no, self.charset_no = copy_no, charset_no
    def uid(self, cmd, *args):
        box = self.server.boxes[self.selected]
        if cmd == "SEARCH" and args and args[0] == "DELETED":
            return ("OK", [b" ".join(str(i + 1).encode() for i, m in enumerate(box) if m.get("deleted"))])
        if cmd == "SEARCH" and args and args[0] == "CHARSET" and self.charset_no:
            return ("NO", [b"[BADCHARSET] UTF-8 not supported"])
        if cmd == "COPY":
            return ("NO", [b"COPY failed: over quota"]) if self.copy_no else ("OK", [b""])
        if cmd == "STORE":
            box[int(args[0]) - 1]["deleted"] = True; return ("OK", [b""])
        if cmd == "EXPUNGE":
            i = int(args[0]) - 1
            if box[i].get("deleted"): box[i]["gone"] = True
            return ("OK", [b""])
        return super().uid(cmd, *args)
    def expunge(self):
        for m in self.server.boxes[self.selected]:
            if m.get("deleted"): m["gone"] = True
        return ("OK", [b""])

def users_flagged_mail(server):
    server.boxes["INBOX"].append({"subject": "Alex 自己的信", "message_id": "<own@x>", "deleted": True})
    return server.boxes["INBOX"][-1]

async def run_with(server, **kw):
    return await probe(ACC, "pw", imap_factory=lambda h, p: FlaggingIMAP(server, h, p, **kw),
                       smtp_factory=lambda h, p: FakeSMTP(server), sleep=no_sleep)

async def test_cleanup_with_uidplus_expunges_only_the_test_mail():
    server = FakeMailServer(); own = users_flagged_mail(server)
    await run_with(server, uidplus=True)
    assert not own.get("gone")                                      # 用户自己标了删除的信还在
    assert all(m.get("gone") for m in server.boxes["INBOX"] if m["subject"].startswith("MEgent"))

async def test_cleanup_without_uidplus_skips_expunge_when_other_mail_is_flagged():
    server = FakeMailServer(); own = users_flagged_mail(server)
    rep = await run_with(server, uidplus=False)
    assert not own.get("gone")
    assert any("没彻底删" in n for n in rep.notes)

async def test_copy_to_trash_refused_keeps_the_test_mail_and_says_so():
    server = FakeMailServer()
    server.boxes["Trash"] = []
    server.list_extra = b'(\\HasNoChildren \\Trash) "/" "Trash"'
    rep = await run_with(server, uidplus=True, copy_no=True)
    assert not any(m.get("deleted") for m in server.boxes["INBOX"])  # 没复制成功就不删
    assert any("COPY" in n and "NO" in n for n in rep.notes)

async def test_charset_search_refused_is_not_reported_as_wrong_results():
    rep = await run_with(FakeMailServer(), charset_no=True)
    assert rep.chinese_search_ok is None
    assert any("BADCHARSET" in n for n in rep.notes)
