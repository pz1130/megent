"""测试用的假对象（各任务共用，第一次用到的任务给出）。"""
import asyncio, json, httpx, openai
from agentscope.message import TextBlock, ThinkingBlock, ToolCallBlock
from agentscope.model import ChatResponse

def http_error(status, retry_after=None):
    headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
    resp = httpx.Response(status, headers=headers, request=httpx.Request("POST", "https://api.example/v1"))
    return openai.APIStatusError(f"http {status}", response=resp, body=None)

class ScriptedModel:
    """像 stream=True 的 ChatModelBase：await model(...) 返回一个异步生成器。
    script 里每一步：("error", exc) | ("break", partial_text) | ("break_with", (partial_text, exc))
                    | ("ok", [blocks]) | ("interrupted", [blocks])
                    | ("hang", seconds) | ("hang", (seconds, blocks))：先等 seconds 秒，再像 "ok" 一样返回 blocks
                      （没给 blocks 就是 [TextBlock(text="late")]）；等的时候被取消，cancelled 加一"""
    def __init__(self, script=()):
        self.script, self.calls, self.on_call, self.cancelled = list(script), [], None, 0
    async def __call__(self, messages, tools=None, tool_choice=None, **kw):
        self.calls.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        if self.on_call:
            self.on_call()
        kind, arg = self.script.pop(0)
        if kind == "error":
            raise arg
        if kind == "hang":
            seconds, blocks = arg if isinstance(arg, tuple) else (arg, [TextBlock(text="late")])
            try:
                await asyncio.sleep(seconds)
            except asyncio.CancelledError:
                self.cancelled += 1; raise
            kind, arg = "ok", blocks
        async def gen():
            if kind == "break":
                yield ChatResponse(content=[TextBlock(text=arg)], is_last=False)
                raise httpx.RemoteProtocolError("peer closed connection")
            if kind == "break_with":                     # 流开始后抛指定的异常（例如服务端发来的 error 事件）
                partial, exc = arg
                yield ChatResponse(content=[TextBlock(text=partial)], is_last=False)
                raise exc
            if kind == "interrupted":
                from agentscope.model._model_response import FinishedReason
                yield ChatResponse(content=arg, is_last=True, finished_reason=FinishedReason.INTERRUPTED)
                return
            yield ChatResponse(content=[TextBlock(text="…")], is_last=False)
            yield ChatResponse(content=arg, is_last=True)
        return gen()
    async def count_tokens(self, messages, tools):
        return 42

class FakeKeychain:
    """和 Keychain 一样，四个方法都是异步的。测试里要直接看存了什么，读 .data。
    pending 为真时，set、delete 抛 KeychainPending 并且不改 .data（像弹窗没人点、请求超时了）。"""
    def __init__(self, values=None, locked=False, pending=False):
        self.data, self.locked, self.pending = dict(values or {}), locked, pending
        self.on_late = None
    def _check(self, name):
        if self.locked:
            from megent.keychain import KeychainLocked
            raise KeychainLocked(name)
    async def get(self, name):
        self._check(name); return self.data.get(name)
    async def contains(self, name):
        self._check(name); return name in self.data
    def _maybe_pending(self, name):
        if self.pending:
            from megent.keychain import KeychainPending
            raise KeychainPending(name)
    async def set(self, name, value):
        self._check(name); self._maybe_pending(name); self.data[name] = value
    async def delete(self, name):
        self._check(name); self._maybe_pending(name); self.data.pop(name, None)
    async def values(self, names):
        self._check("values"); return [self.data[n] for n in names if n in self.data]
    async def aclose(self):
        pass


from agentscope.message import TextBlock
from agentscope.tool import ToolChunk
from agentscope.message import ToolResultState
from megent.tools.registry import ToolSpec

class FakeTool:
    def __init__(self, text="ok", state=ToolResultState.SUCCESS, raise_exc=None, blocks=None):
        self.text, self.state, self.raise_exc, self.calls = text, state, raise_exc, []
        self.blocks = list(blocks or [])                 # 文字之后再附的数据块
    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.raise_exc:
            raise self.raise_exc
        return ToolChunk(content=[TextBlock(text=self.text), *self.blocks], state=self.state, is_last=True)

class FakeRegistry:
    SCHEMA = {"type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]}
    def __init__(self, tool=None):
        self.tool = tool or FakeTool(); self.made = []
    def specs(self, groups):
        """六个容器工具总在；另加 groups 里开着的服务端工具（真的 Schema），没开的组照旧不列。"""
        from megent.tools.registry import TOOL_GROUPS
        from megent.tools.service_tools import SERVICE_SPECS
        names = {n for g in groups if g in TOOL_GROUPS for n in TOOL_GROUPS[g]}
        service = [s for s in SERVICE_SPECS if s.name in names]
        return [ToolSpec(n, f"{n} tool", self.SCHEMA) for n in ["Read", "Write", "Edit", "Glob", "Grep", "Bash"]] + service
    def make(self, name, backend):
        self.made.append((name, backend)); return self.tool

class FakeSandbox:
    def __init__(self): self.backend = object()


class FakeRpc:
    def __init__(self):
        self.sent, self.replies, self.closed = [], {}, asyncio.Event()
    def reply(self, method, result):
        """result 可以是值、异常，或者一个列表（按次返回）。"""
        self.replies[method] = result
    async def call(self, method, params=None, timeout=None):
        self.sent.append((method, params))
        r = self.replies.get(method)
        if isinstance(r, list):
            r = r.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r
    def last(self, method):
        return [p for m, p in self.sent if m == method][-1]
    def all(self, method):
        return [p for m, p in self.sent if m == method]


from megent.outbox import DeliveryResult, render_text

class FakeClock:
    def __init__(self, t=1_000_000.0): self.t = t
    def __call__(self): return self.t
    def advance(self, s): self.t += s

class FakeChannel:
    """像飞书：同一个 uuid 在 1 小时内只显示一次，过了 1 小时就不认了。down_until 之前整个渠道不通；
    fail_ids 里的是这条消息自己有问题；lose_reply_ids 里的是"对方收到了，但回执丢了"（下一次才正常回）。"""
    name = "feishu"; DEDUPE_S = 3600
    def __init__(self, clock=None):
        self.clock, self.down_until, self.fail_ids, self.permanent_ids = clock, 0.0, set(), set()
        self.visible, self.seen, self.attempts, self.uuids = [], {}, [], []
        self.delivered, self.reconciled, self.lose_reply_ids, self.reconcile_down = {}, [], set(), False
    async def deliver(self, item):
        self.attempts.append((item.id, self.clock() if self.clock else None))
        if self.clock and self.clock() < self.down_until:
            return DeliveryResult(ok=False, error="network down", channel_down=True)
        if item.id in self.fail_ids:
            return DeliveryResult(ok=False, error="bad message")
        if item.id in self.permanent_ids:
            return DeliveryResult(ok=False, permanent=True, error="gone")
        now = self.clock() if self.clock else 0.0
        assert item.attempt_uuid, "发件箱必须先 mark_attempt_started 定下编号"
        uuid = item.attempt_uuid; self.uuids.append(uuid)
        if uuid not in self.seen or now - self.seen[uuid] > self.DEDUPE_S:
            self.seen[uuid] = now; self.delivered[item.id] = f"om_{item.id}"
            self.visible.append(render_text(item.body) if item.kind == "text" else item.kind)
        if item.id in self.lose_reply_ids:
            self.lose_reply_ids.discard(item.id)
            return DeliveryResult(ok=False, error="timeout", channel_down=True)
        return DeliveryResult(ok=True, external_id=f"om_{item.id}")
    async def reconcile(self, item):
        self.reconciled.append(item.id)
        if self.reconcile_down:
            return DeliveryResult(ok=False, error="network down", channel_down=True)
        ext = self.delivered.get(item.id)
        return DeliveryResult(ok=True, external_id=ext) if ext else None



class FakeTaskSandbox:
    """start_delay 秒内每 0.05 秒看一眼 stopped，和真的 HostTaskSandbox 一样：启动途中被停就放弃。
    stop_fails 为真时，stop() 返回 False（像真的 HostTaskSandbox 没能确认进程已经没了）。
    stop_hangs 为真时，stop() 一直不返回，直到测试把它改成假。"""
    def __init__(self, task_id, generation, workdir, fail=False, start_delay=0.0, stop_fails=False, stop_hangs=False):
        self.task_id, self.generation, self.workdir, self.fail = task_id, generation, workdir, fail
        self.start_delay, self.stop_fails, self.stop_hangs = start_delay, stop_fails, stop_hangs
        self.started = self.stopped = False; self.backend = object()
    async def start(self):
        from megent.hostrun.backend import SandboxUnavailable
        if self.fail:
            raise SandboxUnavailable("host sandbox unavailable")
        waited = 0.0
        while True:
            if self.stopped:
                raise SandboxUnavailable("stopped during start")
            if waited >= self.start_delay:
                break
            await asyncio.sleep(0.05); waited += 0.05
        self.started = True
    async def stop(self):
        self.stopped = True
        while self.stop_hangs:
            await asyncio.sleep(0.05)
        return not self.stop_fails


from megent.channels.feishu.api import FeishuError, Page, RawMessage

class FakeFeishuApi:
    def __init__(self):
        self.sent, self.patched, self.uploaded = [], [], []
        self.uploaded_images = 0
        self.history, self.files, self.errors, self.on_page = [], {}, [], None
        self.downloaded = []
        self._n = 0
    async def send(self, receive_open_id, msg_type, content, uuid):
        if self.errors:
            raise self.errors.pop(0)
        self._n += 1
        self.sent.append({"to": receive_open_id, "msg_type": msg_type, "content": content, "uuid": uuid})
        return f"om_sent_{self._n}"
    async def patch(self, message_id, content):
        self.patched.append((message_id, content))
    async def list_messages(self, chat_id, start_time_s, page_token):
        self.last_start_time_s = start_time_s
        if self.on_page:
            await self.on_page()
        items = [m for m in self.history if m.create_time_ms // 1000 >= start_time_s]
        return Page(items=items, page_token=None, has_more=False)
    async def download(self, message_id, file_key):
        self.downloaded.append(file_key); return self.files[file_key]
    async def upload_file(self, name, data):
        self.uploaded.append((name, data)); return f"fk_{len(self.uploaded)}"
    async def upload_image(self, data):
        self.uploaded_images += 1
        return f"img_{self.uploaded_images}"

def raw(mid, ms, sender="ou_owner", sender_type="user", text="hi", chat="oc_1", msg_type="text", content=None):
    import json
    return RawMessage(mid, chat, ms, sender, sender_type, msg_type, json.dumps(content if content is not None else {"text": text}))


class UsageModel(ScriptedModel):
    """像 ScriptedModel，但最后一块带用量。"""
    def __init__(self, script=(), usage=(1000, 200)):
        super().__init__(script); self.usage = usage
    async def __call__(self, messages, tools=None, tool_choice=None, **kw):
        from agentscope.model import ChatResponse
        from agentscope.model._model_usage import ChatUsage
        gen = await super().__call__(messages, tools, tool_choice, **kw)
        usage = self.usage
        async def wrapped():
            async for c in gen:
                if c.is_last:
                    c = ChatResponse(content=c.content, is_last=True, finished_reason=c.finished_reason,
                                     usage=ChatUsage(input_tokens=usage[0], output_tokens=usage[1], time=0.1))
                yield c
        return wrapped()


import jsonschema as _jsonschema
from megent.models.background import BgResult

class FakeBg:
    """像 BackgroundModel。outputs 按调用次序给：dict（complete_json）、str（complete）或异常。"""
    def __init__(self, outputs=()):
        self.outputs, self.calls, self.cancelled = list(outputs), [], []
    async def complete_json(self, job, template_version, system, user, schema, slot=None):
        self.calls.append({"job": job, "template": template_version, "system": system, "user": user, "slot": slot})
        out = self.outputs.pop(0)
        if isinstance(out, BaseException):
            raise out
        _jsonschema.validate(out, schema)
        return out, BgResult(json.dumps(out, ensure_ascii=False), 100, 20, "p", "m")
    async def complete(self, job, template_version, system, user, slot=None):
        self.calls.append({"job": job, "template": template_version, "system": system, "user": user, "slot": slot})
        out = self.outputs.pop(0)
        if isinstance(out, BaseException):
            raise out
        return BgResult(out, 100, 20, "p", "m")
    def cancel_job(self, prefix):
        self.cancelled.append(prefix); return 0


from email.message import EmailMessage as _EmailMessage

def raw_mail(mid, subject, body, frm="alex@example.org", to="a@b.com", date="Tue, 03 Nov 2026 09:00:00 +0800"):
    m = _EmailMessage(); m["Message-ID"] = f"<{mid}>"; m["Subject"] = subject; m["From"] = frm; m["To"] = to
    m["Date"] = date; m.set_content(body); return m.as_bytes()

class FakeImap:
    """一个账户的假邮箱：folders = {名字: {"flags": "...", "uidvalidity": n, "msgs": {uid: raw}}}。"""
    def __init__(self, folders, capabilities=("MOVE",)):
        self.folders, self.caps, self.selected = folders, capabilities, None
        self.appended, self.moved, self.logins = [], [], []
        self.fail_append = None        # "before"：没存就断线；"after"：存好了、回确认前断线；"no"：服务器拒绝
        self.fail_move = None          # "after_copy"：复制到目标以后、删原邮件之前断线（只触发一次）
    async def login(self, host, port, user, password): self.logins.append(user)
    async def list_folders(self):
        from megent.mail.imap import encode_imap_utf7, imap_quote
        return [f'({f["flags"]}) "/" {imap_quote(encode_imap_utf7(n))}'.encode()
                for n, f in self.folders.items()]
    async def select(self, name, *, readonly=False):
        self.selected = name
        self.readonly = readonly
        return self.folders[name]["uidvalidity"]
    async def uids_since(self, date): return sorted(self.folders[self.selected]["msgs"])
    async def fetch_raw(self, uids): return {u: self.folders[self.selected]["msgs"][u] for u in uids}
    async def find_by_message_id(self, mid):
        from megent.mail.imap import norm_mid, parse_message
        return [u for u, r in self.folders[self.selected]["msgs"].items() if parse_message(u, r).message_id == norm_mid(mid)]
    async def existing(self, uids): return set(uids) & set(self.folders[self.selected]["msgs"])
    async def append(self, folder, data, flags="(\\Draft)"):
        import imaplib
        from megent.mail.imap import MailRejected
        if self.fail_append == "before": raise imaplib.IMAP4.abort("socket error: EOF")
        if self.fail_append == "no": raise MailRejected("NO [OVERQUOTA] mailbox full")
        msgs = self.folders[folder]["msgs"]; uid = max(msgs, default=0) + 1; msgs[uid] = data
        self.appended.append((folder, data))
        if self.fail_append == "after": raise imaplib.IMAP4.abort("socket error: EOF")
        return uid
    async def move(self, uid, dest):
        from megent.mail.imap import MailMoveUnsupported
        if "MOVE" not in self.caps and "UIDPLUS" not in self.caps: raise MailMoveUnsupported()
        msgs = self.folders[self.selected]["msgs"]
        d = self.folders[dest]["msgs"]; d[max(d, default=0) + 1] = msgs[uid]
        if self.fail_move == "after_copy":
            import imaplib
            self.fail_move = None
            raise imaplib.IMAP4.abort("socket error: EOF")
        msgs.pop(uid); self.moved.append((uid, dest))
    async def expunge_one(self, uid):
        from megent.mail.imap import MailMoveUnsupported
        if "UIDPLUS" not in self.caps: raise MailMoveUnsupported()
        self.folders[self.selected]["msgs"].pop(uid); self.expunged = getattr(self, "expunged", []) + [uid]
    async def create(self, name): self.folders[name] = {"flags": "\\HasNoChildren", "uidvalidity": 1, "msgs": {}}
    async def logout(self): pass


class ThroughGateway:
    """测试里代替工具网关：被包的方法返回的 ToolOutcome 照网关第 ④ 步的顺序走——同一个事务里先核租约、
    再 run_in_txn()（用它的 text/state 改写 outcome）、再 commit()；提交后 announce、after；
    租约失效（被停）或事务出错就只调 discard。其余属性原样转给被包的对象。"""
    def __init__(self, inner, conn, tasks, notifier, methods: tuple[str, ...]):
        self._inner, self._c, self._tasks, self._n, self._methods = inner, conn, tasks, notifier, methods

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name not in self._methods:
            return attr

        async def wrapped(lease, *a, **kw):
            return await self._through(lease, await attr(lease, *a, **kw))

        return wrapped

    async def _through(self, lease, outcome):
        from megent.db import transaction
        if outcome.run_in_txn is None and outcome.commit is None:
            return outcome
        try:
            with transaction(self._c):
                self._tasks.validate(lease)
                if outcome.run_in_txn is not None:
                    result = outcome.run_in_txn()
                    outcome.text, outcome.state = result.text, result.state
                oids = outcome.commit() if outcome.commit is not None else []
        except Exception:
            if outcome.discard:
                outcome.discard()
            return outcome
        for oid in oids:
            await self._n.announce(oid)
        if outcome.after:
            await outcome.after()
        return outcome


class FakeSmtp:
    """假发信服务器。fail：None / "connect"（连不上，信没交出去）/ "rejected"（5xx 拒收）/ "after_data"（交出去了，没等到回执）/
    "partial"（除第一个收件人外都被拒）。"""
    def __init__(self):
        self.sent, self.fail = [], None

    async def send(self, account: str, raw: bytes, sender: str, recipients: list[str]):
        """和 SmtpSender.send 同样的签名（Task 4）。"""
        if self.fail == "connect":
            from megent.mail.smtp import SmtpBeforeData
            raise SmtpBeforeData("connect")
        if self.fail == "rejected":
            from megent.mail.smtp import SmtpRejected
            raise SmtpRejected("550 mailbox unavailable")
        from megent.mail.smtp import SmtpAfterData, SmtpReceipt
        self.sent.append((sender, list(recipients), raw))
        if self.fail == "after_data":
            raise SmtpAfterData("no reply after DATA")
        refused = {r: "550 no such user" for r in recipients[1:]} if self.fail == "partial" else {}
        return SmtpReceipt("250 OK queued", refused)
