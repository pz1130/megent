"""Replay redacted examples to compare background models on their own work."""
from __future__ import annotations

import json
import math
import random
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from megent.db import now_iso, transaction
from megent.harness.limits import BG_BENCH_MAX, BG_BENCH_MIN, BG_SAMPLE_KEEP
from megent.i18n import t
from megent.models.background import BackgroundModel, BadModelOutput
from megent.models.catalog import Slot
from megent.prompts.templates import load

BG_JUDGE_SCHEMA = {
    "type": "object",
    "required": ["better", "why"],
    "additionalProperties": False,
    "properties": {"better": {"enum": ["A", "B", "same"]},
                   "why": {"type": "string", "maxLength": 200}},
}


class SamplesForgotten(Exception):
    """The sample set was erased while a benchmark was running."""


def forget_epoch(conn) -> int:
    return conn.execute("SELECT n FROM forget_epoch WHERE id=1").fetchone()[0]


def drop_samples(conn) -> None:
    conn.execute("DELETE FROM bg_samples")


def store_sample(conn, epoch: int, template_version: str, system: str, user: str, schema: dict) -> None:
    with transaction(conn):
        if forget_epoch(conn) != epoch:
            return
        conn.execute("INSERT INTO bg_samples (template_version, system, user, schema, at) VALUES (?,?,?,?,?)",
                     (template_version, system, user, json.dumps(schema, ensure_ascii=False), now_iso()))
        conn.execute("DELETE FROM bg_samples WHERE template_version=? AND id NOT IN "
                     "(SELECT id FROM bg_samples WHERE template_version=? ORDER BY at DESC, id DESC LIMIT ?)",
                     (template_version, template_version, BG_SAMPLE_KEEP))


@dataclass(frozen=True)
class BenchResult:
    verdict: Literal["ok", "worse", "too_few"]
    n: int
    valid_current: int
    valid_candidate: int
    wins: int
    ties: int
    losses: int
    items: list[str]


def _excerpt(text: str, limit: int = 6000) -> str:
    if len(text) <= limit:
        return text
    marker = "\n…（中间省略）…\n"
    keep = limit - len(marker)
    return text[:keep // 2] + marker + text[-(keep - keep // 2):]


class BgBench:
    def __init__(self, conn, bg, rng: random.Random | None = None):
        self.conn, self.bg = conn, bg
        self._rng = rng if rng is not None else random.Random()

    def samples(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, template_version, system, user, schema, at FROM ("
            "SELECT *, row_number() OVER (PARTITION BY template_version ORDER BY at DESC, id DESC) AS rank"
            " FROM bg_samples) WHERE rank<=? ORDER BY rank, at DESC, id DESC LIMIT ?",
            (BG_SAMPLE_KEEP, BG_BENCH_MAX),
        ).fetchall()
        return [dict(id=i, template_version=tpl, system=system, user=user, schema=json.loads(schema), at=at)
                for i, tpl, system, user, schema, at in rows]

    def estimate_calls(self) -> int:
        return len(self.samples()) * 3

    def _check(self, epoch: int) -> None:
        if forget_epoch(self.conn) != epoch:
            raise SamplesForgotten()

    def _dispatch_guard(self, guard: Callable[[], None]) -> dict:
        return {"before_call": guard} if isinstance(self.bg, BackgroundModel) else {}

    async def _answer(self, sample: dict, side: str, choice: dict,
                      guard: Callable[[], None]) -> tuple[bool, object]:
        try:
            data, _ = await self.bg.complete_json(
                f"bench:{sample['id']}:{side}", sample["template_version"], sample["system"], sample["user"],
                sample["schema"], model_override=choice, **self._dispatch_guard(guard),
            )
        except BadModelOutput:
            return False, None
        return True, data

    async def _compare(self, sample: dict, current: object, candidate: object,
                       guard: Callable[[], None]) -> str:
        candidate_side = self._rng.choice(("A", "B"))
        a, b = (candidate, current) if candidate_side == "A" else (current, candidate)
        tpl = load("bg_judge")
        system, user = tpl.render(task_system=_excerpt(sample["system"]), task_user=_excerpt(sample["user"]),
                                  a=json.dumps(a, ensure_ascii=False), b=json.dumps(b, ensure_ascii=False))
        judged, _ = await self.bg.complete_json(f"bench:{sample['id']}:judge", tpl.version, system, user,
                                                BG_JUDGE_SCHEMA, slot=Slot.WORK, **self._dispatch_guard(guard))
        better = judged["better"]
        if better == "same":
            return "ties"
        return "wins" if better == candidate_side else "losses"

    async def run(self, current: dict, candidate: dict, *,
                  before_call: Callable[[], None] | None = None) -> BenchResult:
        epoch = forget_epoch(self.conn)

        def guard() -> None:
            self._check(epoch)
            if before_call is not None:
                before_call()

        guard()
        samples = self.samples()
        n = len(samples)
        if n < BG_BENCH_MIN:
            return BenchResult("too_few", n, 0, 0, 0, 0, 0, [])
        valid_current = valid_candidate = 0
        per_template: dict[str, Counter] = defaultdict(Counter)
        for sample in samples:
            counts = per_template[sample["template_version"]]
            guard()
            current_ok, current_data = await self._answer(sample, "cur", current, guard)
            guard()
            candidate_ok, candidate_data = await self._answer(sample, "new", candidate, guard)
            guard()
            valid_current += current_ok
            valid_candidate += candidate_ok
            if current_ok and candidate_ok:
                result = await self._compare(sample, current_data, candidate_data, guard)
                counts[result] += 1
        guard()
        wins, ties, losses = (sum(counts[k] for counts in per_template.values())
                              for k in ("wins", "ties", "losses"))
        worse = valid_candidate < valid_current or losses - wins >= max(2, math.ceil(0.2 * (wins + ties + losses)))
        items = [t("eval.bg_format", current=valid_current, candidate=valid_candidate, n=n),
                 t("eval.bg_pairs", wins=wins, ties=ties, losses=losses)]
        items += [t("eval.bg_template", template=tpl, wins=c["wins"], ties=c["ties"], losses=c["losses"])
                  for tpl, c in per_template.items()]
        return BenchResult("worse" if worse else "ok", n, valid_current, valid_candidate, wins, ties, losses, items)
