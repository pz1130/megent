from email.message import EmailMessage
from megent.mail.imap import attachments, folder_roles, norm_mid, parse_message, strip_quoted

LIST = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "&XfJT0ZAB-"',
        b'(\\HasNoChildren \\Drafts) "/" "Drafts"', b'(\\HasNoChildren) "/" "Archive"',
        b'(\\HasNoChildren) "/" "&V4NXPpCuTvY-"']

def test_folder_roles_by_flag_then_name():
    roles = folder_roles(LIST)
    assert roles["INBOX"] == "inbox" and roles["已发送"] == "sent" and roles["Drafts"] == "drafts"
    assert roles["Archive"] == "archive" and roles["垃圾邮件"] == "other"

def test_parse_message_plain_html_and_attachments():
    m = EmailMessage()
    m["Message-ID"] = "<ABC@Example.com>"; m["In-Reply-To"] = "<x@y>"; m["References"] = "<w@y> <x@y>"
    m["Subject"] = "审计回复"; m["From"] = "Alex <Alex@example.org>"; m["To"] = "a@b.com, C <c@d.com>"
    m["Date"] = "Tue, 03 Nov 2026 09:00:00 +0800"
    m.set_content("你好，\n附件是底稿。")
    m.add_attachment(b"PK..", maintype="application", subtype="octet-stream", filename="底稿.xlsx")
    h = parse_message(7, m.as_bytes())
    assert (h.message_id, h.in_reply_to, h.refs) == ("abc@example.com", "x@y", ["w@y", "x@y"])
    assert h.from_addr == "alex@example.org" and h.to_addrs == ["a@b.com", "c@d.com"]
    assert h.sent_at.startswith("2026-11-03T01:00:00") and h.has_attachments and "附件是底稿" in h.body_text
    assert attachments(m.as_bytes()) == [("底稿.xlsx", b"PK..")]
    html = EmailMessage(); html["Subject"] = "x"; html.set_content("<p>只有 <b>HTML</b></p>", subtype="html")
    assert parse_message(1, html.as_bytes()).body_text == "只有 HTML"

def test_norm_mid_and_strip_quoted():
    assert norm_mid(" <A@B> ") == "a@b" and norm_mid("") is None
    assert strip_quoted("好的，周五前给你。\n\n在 2026年11月3日 王总 写道：\n> 请尽快") == "好的，周五前给你。"
    assert strip_quoted("OK.\nOn Tue, Nov 3 Wang wrote:\n> please") == "OK."


def test_special_use_precedes_fallback_and_first_special_use_wins():
    folders = [
        b'(\\HasNoChildren) "/" "Sent"',
        b'(\\Sent) "/" "Work Sent"',
        b'(\\Sent) "/" "Other Sent"',
        b'(\\Noselect) "/" "Drafts"',
    ]
    assert folder_roles(folders) == {
        "Sent": "other", "Work Sent": "sent", "Other Sent": "other", "Drafts": "other",
    }


async def test_list_literal_mailbox_names_keep_role_and_are_quoted_for_selection():
    from megent.mail.imap import ImapSession, find_sent_folder

    name = b'Folder with "quote" and \\slash'
    literal = (b'(\\Sent) "/" {%d}' % len(name), name)

    class Client:
        def list(self):
            return "OK", [b'(\\HasNoChildren) "/" "INBOX"', literal, b""]

        def select(self, name, *, readonly=False):
            assert name == r'"Folder with \"quote\" and \\slash"'
            assert readonly
            return "OK", [b"1"]

        def response(self, name):
            return name, [b"9"]

    imap = ImapSession()
    imap._imap = Client()
    listing = await imap.list_folders()
    sent = name.decode()
    assert folder_roles(listing) == {"INBOX": "inbox", sent: "sent"}
    assert find_sent_folder([literal]) == sent
    assert await imap.select(sent, readonly=True) == 9
