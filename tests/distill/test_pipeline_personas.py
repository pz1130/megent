import asyncio
from dataclasses import replace

from megent.cards import CardService
from megent.control.client_api import ClientApi
from megent.control.health import HealthView
from megent.control.intake import Intake
from megent.distill.inventory import Selection
from megent.distill.parse import FileSnapshot, Parsed
from megent.distill.pipeline import ImportPipeline, RunState
from megent.exam.holdout import ExamBank
from megent.history.search import HistorySearch
from megent.keychain import KnownSecrets
from megent.materials.store import Segment, fingerprint_of
from megent.memory.extract import Extractor
from megent.memory.index import IndexWorker
from megent.memory.recall import Recall
from megent.memory.store import MemoryStore
from megent.outbox import Notifier, OutboxStore
from megent.personas import DEFAULT_PERSONA, PersonaStore
from megent.rpc.server import Principal
from tests.fakes import FakeBg, FakeClock

P = Principal(kind="client", pid=1)


class _FakeParse:
    def __init__(self):
        self.sandbox = self

    async def start(self):
        pass

    async def stop(self):
        return True

    async def parse(self, src, kind):
        parsed = Parsed(
            kind,
            {"creator": "小王"},
            [Segment("p1", "body", "给客户发邮件开头写王总您好")],
            None,
            False,
        )
        return replace(parsed, snapshot=FileSnapshot(fingerprint_of(src), src.stat().st_size))


class _BgReturningOne(FakeBg):
    def __init__(self, conn, settings):
        super().__init__()
        self.conn = conn
        self.settings = settings

    async def complete_json(self, job, template_version, system, user, schema, slot=None):
        from megent.models.background import BgResult
        import re

        self.calls.append({"job": job, "system": system, "user": user})
        self.conn.execute(
            "INSERT INTO model_calls (job, template_version, slot, provider, model, input_tokens, "
            "output_tokens, ok, at) VALUES (?, ?, 'background', 'anthropic', 'm', 100, 50, 1, 'now')",
            (job, template_version),
        )
        m = re.search(r"\[(c\d+)\]", user)
        cands = []
        if m:
            cands.append({
                "type": "preference",
                "tag": None,
                "content": "小王发邮件开头写王总您好",
                "block": "speaking",
                "sub_item": "speaking.audience",
                "drawer": "work",
                "project": None,
                "context": None,
                "not_applicable": None,
                "terms": ["王总您好"],
                "valid_from": None,
                "valid_to": None,
                "sources": [{"ref": m.group(1), "quote": "王总您好"}],
                "confirm_ref": None,
                "inferred": False,
                "self_description": False,
                "relation": {"kind": "new", "record_id": None, "context_old": None},
                "principle": None,
            })
        return {"candidates": cands, "skipped": []}, BgResult("{}", 100, 50, "anthropic", "m")

    def spent(self, prefix):
        from megent.models.background import spent_for

        return spent_for(self.conn, self.settings, prefix)


async def test_import_for_other_persona_isolates_materials_records_names_and_prompt(
    conn, home, settings, materials, history, tasks, checks, redactor, monkeypatch
):
    monkeypatch.setattr("megent.distill.pipeline.TRIAL_FILES", 1)
    f = home.import_dir / "资料" / "邮件规范.docx"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("dummy")

    settings.set("models.providers", [{"id": "anthropic", "kind": "anthropic", "context_size": 200000}])
    settings.set("models.slots", {"work": {"provider": "anthropic", "model": "w"}, "background": None, "screen": None})
    settings.set("profile.names", ["原名"])

    async def push(m, p):
        pass

    async def stop_all(via, request_id=None):
        pass

    async def toggle(ch, what):
        pass

    notifier = Notifier(conn, lambda: [], push, redactor=redactor, clock=FakeClock())
    cards = CardService(conn, notifier, push)
    bg = _BgReturningOne(conn, settings)
    mem = MemoryStore(conn, checks=checks)
    ex = Extractor(conn, mem, materials, bg, checks, names=lambda: settings.get("profile.names"))
    parse = _FakeParse()
    pl = ImportPipeline(
        conn,
        home,
        settings,
        materials,
        ex,
        bg,
        notifier,
        cards,
        ExamBank(conn, materials, "s"),
        Recall(conn, mem, HistorySearch(conn), materials, history),
        IndexWorker(conn),
        parse_factory=lambda run_id: parse,
        user_home=home.home / "nohome",
    )
    intake = Intake(conn, home, tasks, history, stop_all, lambda: None, push=push)
    health = HealthView(lambda: [], type("M", (), {"health_problem": lambda self: None})(), OutboxStore(conn), lambda: [])
    api = ClientApi(
        conn,
        settings,
        None,
        cards,
        notifier,
        intake,
        stop_all,
        health,
        lambda: None,
        toggle,
        KnownSecrets(),
        push=push,
        pipeline=pl,
    )

    wang = PersonaStore(conn).create("小王")
    inv_resp = await api.import_inventory(P, {})
    run_id = inv_resp["run_id"]
    src_no = inv_resp["sources"][0]["no"]
    await api.import_confirm(
        P,
        {
            "run_id": run_id,
            "selected": [src_no],
            "mine": [src_no],
            "drawers": {str(src_no): "work"},
            "names": ["小王"],
            "extra_excludes": [],
            "persona_id": wang.id,
        },
    )
    await asyncio.wait_for(pl._job, timeout=5)
    # Trial done → mark run done to verify import_prompt check
    conn.execute("UPDATE import_runs SET state=? WHERE id=?", (RunState.DONE.value, run_id))

    assert conn.execute("SELECT persona_id FROM import_runs WHERE id=?", (run_id,)).fetchone()[0] == wang.id
    mats = conn.execute("SELECT persona_id, author_class FROM materials").fetchall()
    assert mats == [(wang.id, "user")]
    assert mem.find(drawers=["work", "personal", "both"]) == []
    assert len(mem.find(drawers=["work", "personal", "both"], personas=[wang.id])) == 1
    assert settings.get("profile.names") == ["原名"]
    home_data = await api.home_get(P, {})
    assert home_data["import_prompt"] is True
