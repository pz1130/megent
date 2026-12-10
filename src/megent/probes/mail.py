"""核实各家邮箱（第 6.3、6.6 节"阶段 0 核实"）：发出的信是否保留我们生成的 Message-ID、
发信后是否自动存进"已发送"、服务器搜中文准不准。只是核实工具，不是邮件连接器（那在阶段 2）。"""
from __future__ import annotations

import asyncio
import imaplib
import re
import secrets
import smtplib
from dataclasses import asdict, dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from megent.mail.address import sender_address
from megent.mail.imap import (
    FALLBACK_NAMES,
    _parse_list as _parse_list,
    decode_imap_utf7 as decode_imap_utf7,
    find_sent_folder as find_sent_folder,
    imap_quote as imap_quote,
)

FALLBACK_SENT_NAMES = FALLBACK_NAMES["sent"]
NETEASE_HOSTS = ("163.com", "126.com")
CHINESE_WORD = "测试"

_MESSAGE_ID = re.compile(r"^Message-ID:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class MailAccount:
    name: str
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    username: str
    address: str | None = None


def accounts(settings) -> dict[str, MailAccount]:
    return {a["name"]: MailAccount(a["name"], a["imap_host"], a["imap_port"], a["smtp_host"], a["smtp_port"],
                                   a["username"], a.get("address")) for a in settings.get("mail.accounts")}


@dataclass
class MailProbeReport:
    account: str
    login_ok: bool
    sent_folder: str | None
    auto_saved_to_sent: bool | None
    message_id_preserved: bool | None            # 收件人收到的那封（发给自己，就是收件箱里那封）
    sent_copy_message_id_preserved: bool | None  # "已发送"里存的那封
    chinese_search_ok: bool | None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def make_message_id(username: str) -> str:
    return make_msgid(idstring="megent", domain=username.split("@")[1])


def make_probe_token() -> str:
    return "mgp" + secrets.token_hex(6)


def _find_trash(list_response: list[bytes]) -> str | None:
    for flags, name in _parse_list(list_response):
        if "\\trash" in flags.split():
            return name
    return None


def _server_text(data) -> str:
    """服务器回 NO 时附带的说明（只取头 120 个字；不会含密码，密码只在 LOGIN 里发）。"""
    for part in data or []:
        if isinstance(part, bytes):
            return part.decode(errors="replace")[:120]
    return ""


class ServerRefused(Exception):
    def __init__(self, what: str, typ: str, data):
        super().__init__(f"{what}：服务器回 {typ}（{_server_text(data)}）")


def _uids(data) -> list[bytes]:
    if not data or data[0] is None:
        return []
    return data[0].split() if isinstance(data[0], bytes) else []


def _fetched_message_id(data) -> str | None:
    for part in data or []:
        chunk = part[1] if isinstance(part, tuple) else part
        if isinstance(chunk, bytes):
            m = _MESSAGE_ID.search(chunk.decode(errors="replace"))
            if m:
                return m.group(1)
    return None


async def probe(account: MailAccount, password: str, imap_factory=imaplib.IMAP4_SSL, smtp_factory=smtplib.SMTP_SSL,
                sleep=asyncio.sleep, wait_s: int = 30) -> MailProbeReport:
    rep = MailProbeReport(account.name, False, None, None, None, None, None, [])
    # 1. IMAP 登录（网易邮箱要先发 ID 命令，不然后面的 SELECT 报 Unsafe Login）
    try:
        imap = await asyncio.to_thread(imap_factory, account.imap_host, account.imap_port)
        await asyncio.to_thread(imap.login, account.username, password)
        rep.login_ok = True
    except Exception as e:
        rep.notes.append(f"IMAP 登录失败：{type(e).__name__}")
        return rep
    if any(h in account.imap_host for h in NETEASE_HOSTS):
        try:
            imaplib.Commands["ID"] = ("AUTH",)
            await asyncio.to_thread(imap._simple_command, "ID", '("name" "MEgent" "version" "0.1")')
        except Exception as e:
            rep.notes.append(f"ID 命令失败：{type(e).__name__}")
    # 2. 找"已发送"
    sent_raw = trash_raw = None
    try:
        _typ, listing = await asyncio.to_thread(imap.list)
        sent_raw, trash_raw = find_sent_folder(listing), _find_trash(listing)
        rep.sent_folder = decode_imap_utf7(sent_raw) if sent_raw else None
        if sent_raw is None:
            rep.notes.append("没找到“已发送”文件夹")
    except Exception as e:
        rep.notes.append(f"LIST 失败：{type(e).__name__}")
    # 3. 给自己发一封信
    sender = sender_address(asdict(account))
    token, sent_id = make_probe_token(), make_message_id(sender)
    try:
        msg = EmailMessage()
        msg["From"] = msg["To"] = sender
        msg["Subject"] = f"MEgent 阶段0 测试 {token}"
        msg["Message-ID"] = sent_id
        msg["Date"] = formatdate(localtime=True)
        msg.set_content(f"MEgent probe {token}")

        def send():
            smtp = smtp_factory(account.smtp_host, account.smtp_port)
            try:
                smtp.login(account.username, password)
                smtp.send_message(msg)
            finally:
                try:
                    smtp.quit()
                except Exception:
                    pass
        await asyncio.to_thread(send)
    except Exception as e:
        rep.notes.append(f"SMTP 发信失败：{type(e).__name__}")
        await _logout(imap)
        return rep
    # 4. 等一会儿，按 token 找信（不按 Message-ID：它可能正被改写）
    await sleep(wait_s)

    async def locate(box_raw: str) -> tuple[bytes | None, bool | None]:
        """在这个文件夹里按 token 找那封信；返回 (uid, Message-ID 是否原样)。"""
        typ, _ = await asyncio.to_thread(imap.select, imap_quote(box_raw))
        if typ != "OK":
            raise RuntimeError(f"SELECT {typ}")
        typ, data = await asyncio.to_thread(imap.uid, "SEARCH", "SUBJECT", token)
        if typ != "OK":                    # imaplib 只在 BAD 时抛；NO 时 data 是服务器的说明，不能当 uid
            raise ServerRefused("SEARCH", typ, data)
        uids = _uids(data)
        if not uids:
            return None, None
        uid = uids[-1]
        typ, fetched = await asyncio.to_thread(imap.uid, "FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        got = _fetched_message_id(fetched) if typ == "OK" else None
        if got is None:
            rep.notes.append(f"{decode_imap_utf7(box_raw)} 里那封信取不到 Message-ID")
        return uid, (got == sent_id) if got is not None else None

    sent_uid = inbox_uid = None
    if sent_raw is not None:
        try:
            sent_uid, preserved = await locate(sent_raw)
            rep.auto_saved_to_sent = sent_uid is not None
            rep.sent_copy_message_id_preserved = preserved if sent_uid is not None else None
        except Exception as e:
            rep.notes.append(f"查“已发送”失败：{e if isinstance(e, ServerRefused) else type(e).__name__}")
    try:
        inbox_uid, preserved = await locate("INBOX")
        if inbox_uid is None:
            rep.notes.append(f"收件箱 {wait_s} 秒内没收到")
        else:
            rep.message_id_preserved = preserved
    except Exception as e:
        rep.notes.append(f"查收件箱失败：{e if isinstance(e, ServerRefused) else type(e).__name__}")
    # 5. 中文搜索（收件箱这时是选中的）
    if inbox_uid is not None:
        try:
            imap.literal = CHINESE_WORD.encode()
            typ, data = await asyncio.to_thread(imap.uid, "SEARCH", "CHARSET", "UTF-8", "SUBJECT")
            if typ == "OK":
                rep.chinese_search_ok = inbox_uid in _uids(data)
            else:                          # 服务器不接受 UTF-8 搜索（BADCHARSET）和"搜不准"是两回事
                rep.notes.append(f"中文搜索：服务器回 {typ}（{_server_text(data)}）")
        except Exception as e:
            rep.notes.append(f"中文搜索失败：{type(e).__name__}")
    # 6. 删掉两封测试信。只删这两封：EXPUNGE 会删掉文件夹里所有标了 \Deleted 的信，
    #  用户在别的邮件程序里"标记删除"但还没清掉的信也会被一起彻底删掉
    uidplus = "UIDPLUS" in tuple(getattr(imap, "capabilities", ()) or ())
    for box_raw, uid in ((sent_raw, sent_uid), ("INBOX", inbox_uid)):
        if box_raw is None or uid is None:
            continue
        where = decode_imap_utf7(box_raw)
        try:
            typ, data = await asyncio.to_thread(imap.select, imap_quote(box_raw))
            if typ != "OK":
                raise ServerRefused("SELECT", typ, data)
            if trash_raw is not None:
                typ, data = await asyncio.to_thread(imap.uid, "COPY", uid, imap_quote(trash_raw))
                if typ != "OK":            # 没复制到垃圾箱就不删，测试信留着
                    rep.notes.append(f"{where} 的测试信没删：COPY 到垃圾箱时服务器回 {typ}（{_server_text(data)}）")
                    continue
            typ, data = await asyncio.to_thread(imap.uid, "STORE", uid, "+FLAGS", "(\\Deleted)")
            if typ != "OK":
                raise ServerRefused("STORE", typ, data)
            if uidplus:
                typ, data = await asyncio.to_thread(imap.uid, "EXPUNGE", uid)
                if typ != "OK":
                    raise ServerRefused("UID EXPUNGE", typ, data)
                continue
            typ, data = await asyncio.to_thread(imap.uid, "SEARCH", "DELETED")
            flagged = set(_uids(data)) if typ == "OK" else None
            if flagged == {uid}:
                await asyncio.to_thread(imap.expunge)
            else:
                rep.notes.append(f"{where} 里还有别的信标着“已删除”，测试信只标了删除、没彻底删（免得连带删掉那些信）")
        except Exception as e:
            rep.notes.append(f"删测试信失败（{where}）：{e if isinstance(e, ServerRefused) else type(e).__name__}")
    await _logout(imap)
    return rep


async def _logout(imap) -> None:
    try:
        await asyncio.to_thread(imap.logout)
    except Exception:
        pass


def findings_rows(rep: MailProbeReport) -> str:
    def v(x):
        return "—" if x is None else ("是" if x is True else ("否" if x is False else str(x)))
    return (f"| {rep.account} | {v(rep.login_ok)} | {v(rep.sent_folder)} | {v(rep.auto_saved_to_sent)} "
            f"| {v(rep.message_id_preserved)} | {v(rep.sent_copy_message_id_preserved)} | {v(rep.chinese_search_ok)} "
            f"| {'；'.join(rep.notes) or '—'} |\n")


FINDINGS_HEADER = ("\n## 邮箱（Task 35 `megentctl probe-mail`）\n\n"
                   "| 账户 | 登录 | “已发送”文件夹 | 自动存进已发送 | 收到的信 Message-ID 原样 | 已发送里的 Message-ID 原样 "
                   "| 搜中文 | 备注 |\n|---|---|---|---|---|---|---|---|\n")


def append_findings(path, rep: MailProbeReport) -> None:
    """在"邮箱"一节的表格末尾加一行；还没有这一节就在文件末尾建。"""
    from pathlib import Path
    p = Path(path)
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True) if p.exists() else []
    start = next((i for i, l in enumerate(lines) if l.startswith("## 邮箱（Task 35")), None)
    if start is None:
        text = "".join(lines).rstrip("\n") + "\n" + FINDINGS_HEADER + findings_rows(rep)
        p.write_text(text, encoding="utf-8")
        return
    i = start + 1
    while i < len(lines) and not lines[i].startswith("|"):      # 跳到表格
        i += 1
    while i < len(lines) and lines[i].startswith("|"):          # 表格最后一行之后
        i += 1
    if i > 0 and not lines[i - 1].endswith("\n"):
        lines[i - 1] += "\n"
    lines.insert(i, findings_rows(rep))
    p.write_text("".join(lines), encoding="utf-8")
