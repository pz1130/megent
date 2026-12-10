import pytest
from megent.mail.imap import ImapSession, MailMoveUnsupported

class FakeClient:
    # 假的 imaplib 客户端：INBOX 里第 5 封已经被别的客户端标了删除、还没清
    def __init__(self):
        self.box = {"INBOX": {1: set(), 5: {"\\Deleted"}}, "Archive": {}}
        self.cmds = []
    def uid(self, cmd, *args):
        c = cmd.upper(); self.cmds.append((c, *args)); src = self.box["INBOX"]
        if c in ("MOVE", "COPY"):
            dest = self.box[args[1]]; dest[len(dest) + 1] = set()
            if c == "MOVE": src.pop(int(args[0]))
        elif c == "STORE":
            src[int(args[0])].add("\\Deleted")
        elif c == "EXPUNGE":
            for u in [int(x) for x in args[0].split(",")]:
                if "\\Deleted" in src.get(u, ()): src.pop(u)
        return ("OK", [b""])
    def expunge(self):
        self.cmds.append(("PLAIN_EXPUNGE",))
        for u in [u for u, f in self.box["INBOX"].items() if "\\Deleted" in f]: self.box["INBOX"].pop(u)
        return ("OK", [None])

def session(caps):
    s = ImapSession(); s._imap = FakeClient(); s._caps = set(caps); return s

@pytest.mark.parametrize("caps", [{"IMAP4REV1", "MOVE"}, {"IMAP4REV1", "UIDPLUS"}])
async def test_move_never_expunges_other_deleted_mail(caps):
    s = session(caps)
    await s.move(1, "Archive")
    assert 1 not in s._imap.box["INBOX"] and 5 in s._imap.box["INBOX"]      # 别人标了删除的那封还在
    assert len(s._imap.box["Archive"]) == 1 and ("PLAIN_EXPUNGE",) not in s._imap.cmds
    if "MOVE" not in caps:
        assert s._imap.cmds[-1] == ("EXPUNGE", "1")

async def test_move_refused_without_move_or_uidplus():
    s = session({"IMAP4REV1"})
    with pytest.raises(MailMoveUnsupported):
        await s.move(1, "Archive")
    assert s._imap.cmds == [] and 1 in s._imap.box["INBOX"]


async def test_find_message_filters_substring_search_hits():
    class Client:
        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1 2"]
            return "OK", [
                (b"8 (BODY[HEADER.FIELDS (MESSAGE-ID)] {31}",
                 b"Message-ID: <X@Example.org>\r\n\r\n"),
                b" UID 1)",
                (b"2 (UID 2 BODY[HEADER.FIELDS (MESSAGE-ID)] {36}",
                 b"Message-ID: <prefix-X@Example.org>\r\n\r\n"),
            ]
    imap = ImapSession()
    imap._imap = Client()
    assert await imap.find_by_message_id("x@example.org") == [1]


@pytest.mark.parametrize("kind", ["no", "bad", "abort"])
async def test_imap_append_distinguishes_server_refusal_from_connection_failure(kind):
    import imaplib
    from megent.mail.imap import MailRejected

    class Client:
        def append(self, *args):
            if kind == "no":
                return "NO", [b"[OVERQUOTA] mailbox full"]
            if kind == "bad":
                raise imaplib.IMAP4.error("BAD arguments")
            raise imaplib.IMAP4.abort("socket EOF")

    imap = ImapSession()
    imap._imap = Client()
    with pytest.raises(imaplib.IMAP4.abort if kind == "abort" else MailRejected):
        await imap.append("Drafts", b"mail")


async def test_readonly_selection_passes_examine_flag_and_encodes_mailbox_name():
    class Client:
        def select(self, name, *, readonly=False):
            assert name == '"&XfJT0ZAB-"'
            assert readonly
            return "OK", [b"1"]

        def response(self, name):
            assert name == "UIDVALIDITY"
            return name, [b"9"]

    imap = ImapSession()
    imap._imap = Client()
    assert await imap.select("已发送", readonly=True) == 9


async def test_fetch_matches_literal_when_uid_follows_body_and_ignores_unrelated_response():
    class Client:
        def uid(self, command, *args):
            assert command == "FETCH"
            return "OK", [
                (b"12 (BODY[] {3}", b"abc"),
                b" UID 42)",
                (b"13 (BODY[] {3}", b"xyz"),
                b"14 (UID 43 FLAGS (\\Seen))",
            ]

    imap = ImapSession()
    imap._imap = Client()
    assert await imap.fetch_raw([42, 43]) == {42: b"abc"}
