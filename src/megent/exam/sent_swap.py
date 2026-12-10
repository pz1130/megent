"""考题里的邮件题换成真正发出去的邮件（第 7.12 节"怎么出题""碰到了就换题""新旧版本只在同一套题上比"）。

第一次同步完"已发送"以后，把现在的邮件题全部作废，换成 EMAILS 封你真正发出去的邮件（你写的那段正文）。
换完跑两遍基线（同一个版本标签，purpose = baseline_sent），以后新旧版本只在这套题上比。
从"已发送"出的题不进材料库：提取学不到，搜索也查不到。之后碰到了就作废，再补一封（refill_pending）。
正文和你的稿子只存在 exam_items 里，不写日志。

基线的花钱规则：每次都先出一张"跑/不跑"卡（有没有每月上限都一样），你点"跑"才派发模型调用；
实际花费超过估计的 COST_GUARD 倍，停下来问你；一遍失败到 EXAM_BASELINE_MAX_ATTEMPTS 次，停下来问你，不再每次同步都试。
"""
from __future__ import annotations

import asyncio
import imaplib
import json
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass

from megent.aio import spawn
from megent.cards import Card, CardOption
from megent.db import now_iso, transaction
from megent.exam.holdout import EMAILS, QUOTED_CHARS, ExamBank, ExamItem, lang_of
from megent.exam.run import ExamRunner
from megent.harness.budget import Budget
from megent.harness.limits import (COST_GUARD, DEFAULT_MAX_OUTPUT_TOKENS, EXAM_BASELINE_MAX_ATTEMPTS,
                                   EXAM_SENT_MIN_BODY_CHARS, EXAM_WRITE_EXTRA_CHARS)
from megent.i18n import fmt_number, t
from megent.logs import log_event
from megent.mail.imap import MailRejected, norm_mid, parse_message
from megent.mail.learn import norm_text
from megent.mail.sync import MailSync, MailUnavailable, mail_accounts
from megent.models.catalog import Slot, slot_choice
from megent.prompts.templates import load
from megent.secrets.redact import Redactor

log = logging.getLogger("megent.exam.sent_swap")

SWAP_MARK = "exam_sent_swap"                 # migration_tasks：已经换过一次
BASELINE_MARK = "exam_sent_baseline"         # 两遍都做完了，或者你点了"不跑"；各遍的标记是它加 ":1"、":2"
APPROVED_MARK = "exam_sent_approved"         # 你点了估计卡的"跑"：之后才派发模型调用
OVERRUN_OK_MARK = "exam_sent_overrun_ok"     # 花超了估计的 COST_GUARD 倍，你点了"跑"：这次基线不再为花费拦
PAUSE_MARK = "exam_sent_paused"              # 停下来等你回答（花超了，或者一遍失败到上限）：同步不再派发
FAIL_MARK = "exam_sent_baseline_fail"        # 一遍失败了几次：f"{FAIL_MARK}:{遍}:{第几次}"
CARD_KIND = "exam_estimate_sent"             # 估计卡：跑 / 不跑（和 Task 34、35 的卡各用各的 kind）
PAUSE_KIND = "exam_sent_pause"               # 停下来问你的卡，data.reason 是 "overrun"（跑/不跑）或 "failed"（再试/不跑）
PASSES = (1, 2)
TOKENS_PER_CHAR = 2                          # 输入按字数 × 2 估
PAUSE_CAUSES = frozenset({"paused", "budget"})   # 系统暂停、额度用完：没有这一遍出错，不算失败，等你处理以后接着做
_NETWORK_ERRORS = (MailUnavailable, MailRejected, imaplib.IMAP4.error, OSError)


def _domain_of(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].strip().lower() if "@" in addr else ""


def _money(amount: float, currency: str) -> str:
    return t("cost.money", amount=fmt_number(amount, decimals=2), currency=currency)


def _spread(rng: random.Random, rows: list[dict]) -> list[dict]:
    """按（收件人域名、语言）分组，组的顺序和组内顺序由 rng 定，轮流各取一条（同阶段 1 的 _round_robin）。"""
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in sorted(rows, key=lambda r: r["seq"]):
        groups.setdefault((row["domain"], row["lang"]), []).append(row)
    keys = sorted(groups)
    rng.shuffle(keys)
    for key in keys:
        rng.shuffle(groups[key])
    out: list[dict] = []
    while any(groups[key] for key in keys):
        for key in keys:
            if groups[key]:
                out.append(groups[key].pop(0))
    return out


def _rank(row: dict, domain: str, lang: str | None) -> int:
    """替换时的优先次序：同语言且同收件人域名 0，只同语言 1，其余 2。"""
    if row["lang"] != lang:
        return 2
    return 0 if row["domain"] == domain else 1


@dataclass(frozen=True)
class _Loaded:
    body: str                        # norm_text 之后的你的正文（只存在库里）
    context: tuple[str, str] | None  # 你回的那封：主题和前 QUOTED_CHARS 字；缓存里没有就是 None


class _Overrun(Exception):
    """实际花费超过估计的 COST_GUARD 倍：停在下一次模型调用之前，这一遍留着没做完。"""
    def __init__(self, spent: float) -> None:
        super().__init__("overrun")
        self.spent = spent


class SentSwap:
    MIN_BODY_CHARS = EXAM_SENT_MIN_BODY_CHARS      # 别处按类名引用它；数字本身在 limits.py

    def __init__(self, conn, settings, sync: MailSync, exam: ExamBank, runner: ExamRunner, budget: Budget,
                 cards, notifier) -> None:
        self.conn = conn
        self.settings = settings
        self.sync = sync
        self.exam = exam
        self.runner = runner
        self.budget = budget
        self.cards = cards
        self.notifier = notifier
        # 没有通知器（测试）时用不带已知密钥的脱敏器；控制服务里总是传 notifier。
        self._redactor = notifier.redactor if notifier is not None else Redactor()
        self._refill_lock = asyncio.Lock()
        self._swap_lock = asyncio.Lock()
        self._baseline_lock = asyncio.Lock()
        self._unfit: set[int] = set()    # 取过正文、太短或者核对不上的邮件（seq）；这个进程里不再下载
        if cards is not None:
            cards.on_answer(CARD_KIND, self._on_estimate, self._after_estimate)
            cards.on_answer(PAUSE_KIND, self._on_pause, self._after_pause)

    # ---- 候选 ----

    def candidates(self) -> list[dict]:
        """能换进考题的"已发送"邮件：你自己发的、还在服务器上、早于第一次导入开始的、还不是考题的。
        按（收件人域名、语言）轮流排好，随机数种子 "sent-swap"。语言按主题判断：这里只有缓存里的头信息，不取正文。"""
        cutoff = self.conn.execute("SELECT MIN(created_at) FROM import_runs").fetchone()[0] or now_iso()
        taken = self._taken()
        rows: list[dict] = []
        for account, fields in mail_accounts(self.settings).items():
            if not self.sync.cache_matches(account):
                continue
            identity = self.sync.account_identity(account)
            sender = fields["username"].strip().lower()
            found = self.conn.execute(
                "SELECT m.seq, m.folder, m.uidvalidity, m.uid, m.message_id, m.in_reply_to, m.subject, m.from_addr,"
                " m.to_addrs, m.sent_at FROM mail_messages m"
                " JOIN mail_folders f ON f.account=m.account AND f.name=m.folder"
                " WHERE m.account=? AND f.role='sent' AND m.gone=0 AND m.message_id IS NOT NULL AND m.sent_at<?"
                " ORDER BY m.seq", (account, cutoff)).fetchall()
            for (seq, folder, uidvalidity, uid, message_id, in_reply_to, subject, from_addr,
                 to_json, sent_at) in found:
                if from_addr != sender or message_id in taken:
                    continue
                to = json.loads(to_json)
                rows.append({"seq": seq, "account": account, "drawer": fields["drawer"], "folder": folder,
                             "uidvalidity": uidvalidity, "uid": uid, "message_id": message_id,
                             "identity": identity, "from_addr": from_addr,
                             "in_reply_to": in_reply_to, "subject": subject, "to": to,
                             "domain": _domain_of(to[0]) if to else "", "lang": lang_of(subject),
                             "sent_at": sent_at})
        return _spread(random.Random("sent-swap"), rows)

    def _taken(self) -> set[str]:
        """排除已有考题和用来学过你的修改的邮件。"""
        return {mid for (raw,) in self.conn.execute(
            "SELECT message_id FROM exam_items WHERE message_id IS NOT NULL"
            " UNION ALL SELECT message_id FROM exam_item_files WHERE message_id IS NOT NULL"
            " UNION ALL SELECT message_id FROM drafts_out WHERE kind='mail' AND message_id IS NOT NULL"
            " UNION ALL SELECT m.message_id FROM drafts_out d JOIN mail_messages m"
            " ON d.final_ref=CAST(m.seq AS TEXT) WHERE d.kind='mail' AND m.message_id IS NOT NULL")
            if (mid := norm_mid(raw))}

    def _epoch(self) -> int:
        return self.conn.execute("SELECT n FROM forget_epoch WHERE id=1").fetchone()[0]

    def _require_current_sources(self, rows: list[dict], epoch: int) -> None:
        """A mailbox rebind or a forget may invalidate evidence loaded in an earlier await."""
        accounts = mail_accounts(self.settings)
        if self._epoch() != epoch or self.settings.get("system.quarantine"):
            raise MailUnavailable("sent exam sources changed")
        for row in rows:
            account = row["account"]
            if (accounts.get(account, {}).get("drawer") != row["drawer"]
                    or not self.sync.cache_matches(account) or self.sync.account_identity(account) != row["identity"]
                    or not self.conn.execute(
                        "SELECT 1 FROM mail_messages m JOIN mail_folders f ON f.account=m.account AND f.name=m.folder"
                        " WHERE m.seq=? AND m.gone=0 AND f.role='sent'", (row["seq"],)
                    ).fetchone()):
                raise MailUnavailable("sent exam sources changed")

    # ---- 换题 ----

    async def swap(self) -> int:
        """换题只做一次：凑够 EMAILS 封"已发送"，作废现在的邮件题，换上这些，然后跑基线。
        换过以后只补基线缺的那几遍。凑不够、断网返回 0，下一次同步后再试。"""
        async with self._swap_lock:
            try:
                return await self._swap()
            except _NETWORK_ERRORS as exc:
                log_event(log, "exam.sent_swap_postponed", error_type=type(exc).__name__)
                return 0

    async def _swap(self) -> int:
        if self._marked(SWAP_MARK):
            if not self._marked(BASELINE_MARK):
                await self._baseline()
            return 0
        epoch = self._epoch()
        picked = await self._take(self.candidates(), EMAILS)
        if len(picked) < EMAILS:
            log_event(log, "exam.sent_swap_waiting", found=len(picked))
            return 0
        with transaction(self.conn):
            self._require_current_sources([row for row, _ in picked], epoch)
            taken = self._taken()
            if any(row["message_id"] in taken for row, _ in picked):   # 取正文的时候被别处用上了
                log_event(log, "exam.sent_swap_conflict")
                return 0
            current = [r[0] for r in self.conn.execute(
                "SELECT id FROM exam_items WHERE kind='email' AND status='active' ORDER BY rowid")]
            for item_id in current:
                self.conn.execute("UPDATE exam_items SET status='void', void_reason='swap_to_sent' WHERE id=?",
                                  (item_id,))
                self.exam.record_event(item_id, "void:swap_to_sent")
            for row, loaded in picked:
                self._write_item(row, loaded, replaces=None)
            self._mark(SWAP_MARK)
        log_event(log, "exam.sent_swap", voided=len(current), added=len(picked))
        await self._baseline()
        return len(picked)

    async def replace_one(self, item: ExamItem) -> str | None:
        """从"已发送"里挑一封补上（replaces = item.id）：同抽屉必须，同语言、同收件人域名优先。挑不到返回 None。"""
        to = item.prompt.get("to")
        domain = _domain_of(to[0]) if isinstance(to, list) and to else ""
        subject = item.prompt.get("subject")     # 语言和候选一样按主题判断，两边用同一段文字
        lang = lang_of(subject) if isinstance(subject, str) and subject else None
        pool = [row for row in self.candidates() if row["drawer"] == item.drawer]
        pool.sort(key=lambda row: _rank(row, domain, lang))
        skip: set[int] = set()
        epoch = self._epoch()
        while True:
            picked = await self._take([row for row in pool if row["seq"] not in skip], 1)
            if not picked:
                self._require_current_sources([], epoch)
                return None
            row, loaded = picked[0]
            with transaction(self.conn):
                if self._settled(item.id):      # 已经有人补过，或者已经记过"没挑到"
                    return None
                self._require_current_sources([row], epoch)
                if row["message_id"] in self._taken():
                    skip.add(row["seq"])
                    continue
                return self._write_item(row, loaded, replaces=item.id)

    async def refill_pending(self) -> int:
        """补还没了结的作废题（同一时间只跑一个：正在跑的那次会把待办做完）。返回补上了几道。
        取正文连不上就留着，下一次再补。"""
        if self._refill_lock.locked():
            return 0
        async with self._refill_lock:
            made = 0
            for item_id in self._pending():
                item = self.exam.item(item_id)
                if item is None or self._settled(item_id):
                    continue
                try:
                    new_id = await self.replace_one(item)
                except _NETWORK_ERRORS as exc:
                    log_event(log, "exam.refill_postponed", item_id=item_id, error_type=type(exc).__name__)
                    break
                if new_id is not None:
                    made += 1
                    continue
                with transaction(self.conn):
                    if not self._settled(item_id):
                        self.exam.record_event(item_id, "no_replacement", item.group_key)
                log_event(log, "exam.no_replacement", item_id=item_id)
            return made

    def _pending(self) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT item_id FROM exam_events WHERE kind='replace_pending'"
            " AND NOT EXISTS (SELECT 1 FROM exam_items n WHERE n.replaces=exam_events.item_id)"
            " AND NOT EXISTS (SELECT 1 FROM exam_events x WHERE x.item_id=exam_events.item_id"
            " AND x.kind='no_replacement')"
            " GROUP BY item_id ORDER BY MIN(id)")]

    def _settled(self, item_id: str) -> bool:
        """作废题已经了结：补上了一道（有新题的 replaces 指向它），或者记过"没挑到"。"""
        return self.conn.execute(
            "SELECT 1 FROM exam_items WHERE replaces=? UNION ALL"
            " SELECT 1 FROM exam_events WHERE item_id=? AND kind='no_replacement' LIMIT 1",
            (item_id, item_id)).fetchone() is not None

    def _write_item(self, row: dict, loaded: _Loaded, replaces: str | None) -> str:
        """把一封"已发送"记成考题。prompt 只有收件人、主题和你回的那封的前 QUOTED_CHARS 字；正文脱敏后当参考。"""
        prompt: dict = {"to": row["to"], "subject": self._redact(row["subject"])}
        if loaded.context is not None:
            subject, text = loaded.context
            prompt["context"] = self._redact(f"{subject}\n{text}")
        lang = lang_of(loaded.body)
        return self.exam.add_sent_item(
            drawer=row["drawer"], message_id=row["message_id"], lang=lang, group_key=f"sent:{row['domain']}:{lang}",
            prompt=prompt, reference=self._redact(loaded.body), source_date=row["sent_at"], replaces=replaces)

    def _redact(self, text: str) -> str:
        return self._redactor.redact(text).text

    # ---- 取正文（网络） ----

    async def _take(self, rows: list[dict], want: int) -> list[tuple[dict, _Loaded]]:
        """按 rows 的顺序取正文，取够 want 封。正文 norm_text 后不少于 EXAM_SENT_MIN_BODY_CHARS 字，并且核对过是同一封。
        查过、不合格的记在 _unfit 里，下一圈不再下载它。"""
        picked: list[tuple[dict, _Loaded]] = []
        picked_ids: set[str] = set()
        fit = [row for row in rows if row["seq"] not in self._unfit]
        step = 2 * want
        for start in range(0, len(fit), step):
            chunk = fit[start:start + step]
            loaded: dict[int, _Loaded] = {}
            for account in dict.fromkeys(row["account"] for row in chunk):
                loaded.update(await self._load(account, [row for row in chunk if row["account"] == account]))
            for row in chunk:
                got = loaded.get(row["seq"])
                if got is None or len(got.body) < EXAM_SENT_MIN_BODY_CHARS:
                    self._unfit.add(row["seq"])
                    continue
                if row["message_id"] in picked_ids:
                    continue
                picked.append((row, got))
                picked_ids.add(row["message_id"])
                if len(picked) == want:
                    return picked
        return picked

    async def _load(self, account: str, rows: list[dict]) -> dict[int, _Loaded]:
        session = await self.sync.open(account)
        try:
            bodies = await self._bodies(session, rows)
            out: dict[int, _Loaded] = {}
            for row in rows:
                if row["seq"] in bodies:
                    context = await self._context(session, row) if row["in_reply_to"] else None
                    out[row["seq"]] = _Loaded(bodies[row["seq"]], context)
            return out
        finally:
            try:
                await session.logout()
            except (imaplib.IMAP4.error, MailRejected, OSError):
                pass

    async def _bodies(self, session, rows: list[dict]) -> dict[int, str]:
        """每个文件夹选一次，取回这些邮件；UIDVALIDITY 和 Message-ID 对不上的不用。返回 seq → norm_text 后的正文。"""
        by_folder: dict[str, list[dict]] = {}
        for row in rows:
            by_folder.setdefault(row["folder"], []).append(row)
        out: dict[int, str] = {}
        for folder, group in by_folder.items():
            version = await session.select(folder, readonly=True)
            group = [row for row in group if row["uidvalidity"] == version]   # 邮箱重建过，同一个 uid 可能是别的邮件
            if not group:
                continue
            raw = await session.fetch_raw([row["uid"] for row in group])
            for row in group:
                data = raw.get(row["uid"])
                if data is None:
                    continue
                header = parse_message(row["uid"], data)
                if header.message_id != row["message_id"]:
                    continue
                if "from_addr" in row:
                    if row["from_addr"] != header.from_addr:
                        continue
                    # HTML replies flatten quoted correspondence into the same line as the author's text.
                    if not header.body_plain and (header.in_reply_to or header.refs):
                        continue
                out[row["seq"]] = norm_text(header.body_text)
        return out

    async def _context(self, session, row: dict) -> tuple[str, str] | None:
        """你回的那封（In-Reply-To 指向的、缓存里有的）：主题和前 QUOTED_CHARS 字。取不到就没有。"""
        found = self.conn.execute(
            "SELECT seq, folder, uidvalidity, uid, message_id, subject FROM mail_messages"
            " WHERE account=? AND message_id=? AND gone=0 ORDER BY seq LIMIT 1",
            (row["account"], row["in_reply_to"])).fetchone()
        if found is None:
            return None
        original = dict(zip(("seq", "folder", "uidvalidity", "uid", "message_id", "subject"), found, strict=True))
        bodies = await self._bodies(session, [original])
        if original["seq"] not in bodies:
            return None
        return original["subject"], bodies[original["seq"]][:QUOTED_CHARS]

    # ---- 基线 ----

    async def _baseline(self) -> None:
        """跑基线（见 _run_baseline）。同一时间只有一个。出错只记日志：失败次数已经由 _run_baseline 记过了。"""
        if self._baseline_lock.locked():
            return
        async with self._baseline_lock:
            try:
                await self._run_baseline()
            except Exception as exc:
                log_event(log, "exam.sent_baseline_error", error_type=type(exc).__name__)

    async def _run_baseline(self) -> None:
        """两遍基线。每次都先出一张"跑/不跑"卡（有没有每月上限都一样），你点"跑"才派发模型调用。
        每遍做完记一个标记，只跑还没标记的那几遍；一遍接着做（同一个没做完的 exam_runs），已经记过分的题不再发。
        一遍失败到 EXAM_BASELINE_MAX_ATTEMPTS 次，或者实际花费超过估计的 COST_GUARD 倍，就停下来出卡问你。"""
        if self._marked(BASELINE_MARK):
            return
        todo = [n for n in PASSES if not self._marked(f"{BASELINE_MARK}:{n}")]
        if not todo:
            self._mark(BASELINE_MARK)
            return
        if self._marked(PAUSE_MARK):                 # 停下来等你回答，同步不再派发
            return
        total, currency = self._estimate()
        if not self._marked(APPROVED_MARK):         # 没点过"跑"：先问
            await self._ask(total, currency)
            return
        label = self.runner.label()
        check = self._spend_check(label, total)
        for n in todo:
            try:
                completed = self.conn.execute(
                    "SELECT COUNT(*) FROM exam_runs WHERE label=? AND purpose='baseline_sent' AND finished_at IS NOT NULL",
                    (label,),
                ).fetchone()[0]
                if completed < n:
                    await self.runner.run(label, purpose="baseline_sent", before_call=check)
            except _Overrun as exc:
                await self._pause("overrun", "eval.paused_overrun", {
                    "spent": _money(exc.spent, currency), "estimate": _money(total, currency),
                    "factor": f"{COST_GUARD:g}"})
                return
            except Exception as exc:
                if getattr(exc, "cause", None) in PAUSE_CAUSES:
                    log_event(log, "exam.sent_baseline_paused", pass_no=n, cause=getattr(exc, "cause", ""))
                    return
                await self._failed(n, exc)
                return
            self._mark(f"{BASELINE_MARK}:{n}")
        self._mark(BASELINE_MARK)

    async def _failed(self, n: int, exc: Exception) -> None:
        """这一遍又失败了一次：记下次数。试满 EXAM_BASELINE_MAX_ATTEMPTS 次就停下来出卡问你，不再每次同步都试。"""
        attempt = self._failures(n) + 1
        self._mark(f"{FAIL_MARK}:{n}:{attempt}")
        cause = getattr(exc, "cause", None) or type(exc).__name__
        log_event(log, "exam.sent_baseline_failed", pass_no=n, attempt=attempt, cause=cause)
        if attempt >= EXAM_BASELINE_MAX_ATTEMPTS:
            await self._pause("failed", "eval.paused_failed", {"n": attempt, "cause": cause})

    def _failures(self, n: int) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM migration_tasks WHERE name GLOB ?",
                                 (f"{FAIL_MARK}:{n}:*",)).fetchone()[0]

    def _forget_failures(self) -> None:
        with transaction(self.conn):
            self.conn.execute("DELETE FROM migration_tasks WHERE name GLOB ?", (f"{FAIL_MARK}:*",))

    def _pass_estimate(self) -> tuple[float, str]:
        """一遍基线的估计花费和币种：每道题写一次、判分（或判对错）一次。
        写稿的输入 = 模板和题目，加上层一摘要和记忆的字数上限（EXAM_WRITE_EXTRA_CHARS）；
        判分的输入 = 参考正文和它写的稿子，按参考正文 × 2 字估；两边的输出都按 DEFAULT_MAX_OUTPUT_TOKENS 估。"""
        work = slot_choice(self.settings, Slot.WORK)
        background = slot_choice(self.settings, Slot.BACKGROUND)
        total = 0.0
        for item in self.exam.items():
            write_tokens = TOKENS_PER_CHAR * self._write_chars(item)
            score_tokens = TOKENS_PER_CHAR * 2 * len(item.reference)     # 参考正文和它写的稿子，长度差不多
            for choice, tokens in ((work, write_tokens), (background, score_tokens)):
                amount, _ = self.budget.cost(choice.provider_id if choice else "", tokens, DEFAULT_MAX_OUTPUT_TOKENS)
                total += amount
        return total, self.budget.currency()

    def _estimate(self) -> tuple[float, str]:
        """整套基线（两遍）的估计花费和币种：卡上显示的是这个数，超过 COST_GUARD 倍就停下来问你的也是它。"""
        per_pass, currency = self._pass_estimate()
        return per_pass * len(PASSES), currency

    @staticmethod
    def _write_chars(item: ExamItem) -> int:
        system, user = load("exam_write").render(context=json.dumps(item.prompt, ensure_ascii=False))
        return len(system) + len(user) + EXAM_WRITE_EXTRA_CHARS

    def _spend_check(self, label: str, estimate: float) -> Callable[[], None]:
        """每次模型调用之前看一眼：这个标签的基线实际花了多少，超过估计的 COST_GUARD 倍就停下来问你。"""
        def check() -> None:
            if self._marked(OVERRUN_OK_MARK):
                return
            spent = self._spent_on(label)
            if spent > estimate * COST_GUARD:
                raise _Overrun(spent)
        return check

    def _spent_on(self, label: str) -> float:
        """这个标签两遍基线已经花的钱：每个供应商的输入、输出字数，按估计用的同一套单价（Budget.price_for）算。
        不看 model_calls.cost：后台调用不一定接了预算，那一列可能是空的；字数每次都记。"""
        rows = self.conn.execute(
            "SELECT provider, SUM(input_tokens), SUM(output_tokens) FROM model_calls WHERE job IN"
            " (SELECT 'exam:' || r.id FROM exam_runs r WHERE r.label=? AND r.purpose='baseline_sent')"
            " GROUP BY provider", (label,)).fetchall()
        return sum(self.budget.price_for(provider or "").amount(tin or 0, tout or 0)
                   for provider, tin, tout in rows)

    async def _ask(self, cost: float, currency: str) -> None:
        """出一张"跑"/"不跑"的卡，金额是两遍的总额。卡还开着就不再出第二张。"""
        with transaction(self.conn):
            if self.conn.execute("SELECT 1 FROM cards WHERE kind=? AND status='open' LIMIT 1",
                                 (CARD_KIND,)).fetchone():
                return
            _, oid = self.cards.create_in_txn(
                None, CARD_KIND, {"text_key": "eval.estimate_twice", "params": {"cost": _money(cost, currency)}},
                [CardOption("run", label_key="eval.option.run"), CardOption("skip", label_key="eval.option.skip")])
        await self.notifier.announce(oid)
        await self.cards.push("home.changed", {})

    async def _pause(self, reason: str, text_key: str, params: dict) -> None:
        """停下来问你：先记住停住（同步不再派发），再出一张卡。"""
        run_label = "eval.option.retry" if reason == "failed" else "eval.option.run"
        options = [CardOption("run", label_key=run_label), CardOption("skip", label_key="eval.option.skip")]
        with transaction(self.conn):
            self._mark(PAUSE_MARK)
            _, oid = self.cards.create_in_txn(None, PAUSE_KIND, {"text_key": text_key, "params": params},
                                              options, data={"reason": reason})
        await self.notifier.announce(oid)
        await self.cards.push("home.changed", {})

    def _on_estimate(self, card: Card, option_id: str) -> list[int]:
        """卡片事务里：点"跑"就记下来，之后不再问；点"不跑"就直接记基线完成，不跑。"""
        if option_id == "run":
            self._mark(APPROVED_MARK)
        else:
            self._mark(BASELINE_MARK)
        return []

    def _after_estimate(self, card: Card, option_id: str) -> None:
        if option_id == "run":
            spawn(self._baseline(), what="sent_baseline")

    def _on_pause(self, card: Card, option_id: str) -> list[int]:
        """卡片事务里：解除停住。"跑"（花超了）以后这次基线不再为花费拦；"再试"（失败到上限）把次数清零；
        "不跑"就记基线完成，不再跑。"""
        self._unmark(PAUSE_MARK)
        if option_id == "skip":
            self._mark(BASELINE_MARK)
        elif card.data.get("reason") == "overrun":
            self._mark(OVERRUN_OK_MARK)
        else:
            self._forget_failures()
        return []

    def _after_pause(self, card: Card, option_id: str) -> None:
        if option_id == "run":
            spawn(self._baseline(), what="sent_baseline")

    # ---- 标记 ----

    def _marked(self, name: str) -> bool:
        return self.conn.execute("SELECT 1 FROM migration_tasks WHERE name=?", (name,)).fetchone() is not None

    def _mark(self, name: str) -> None:
        with transaction(self.conn):
            self.conn.execute("INSERT OR IGNORE INTO migration_tasks (name) VALUES (?)", (name,))

    def _unmark(self, name: str) -> None:
        with transaction(self.conn):
            self.conn.execute("DELETE FROM migration_tasks WHERE name=?", (name,))
