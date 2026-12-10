"""Track and clean up every process spawned by a task across markers, descendant logs, and process groups."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import psutil

from megent.harness import limits
from megent.paths import Paths

log = logging.getLogger(__name__)

MARKER_ENV = "MEGENT_EXEC"
_START_TOLERANCE_S = 1e-3


@dataclass(frozen=True)
class ProcId:
    """Unique OS process identity using PID plus start timestamp."""

    pid: int
    started: float


def _safe_getpgid(pid: int) -> int:
    try:
        return os.getpgid(pid)
    except OSError:
        return 0


def _live_proc(pid: int, expected_started: float | None = None) -> tuple[psutil.Process, ProcId] | None:
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        started = proc.create_time()
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return None
    except psutil.AccessDenied:
        return None
    if expected_started is not None and abs(started - expected_started) > _START_TOLERANCE_S:
        return None
    return proc, ProcId(pid, started)


class ProcRegistry:
    """Tracks task process trees via env markers, descendant JSONL logs, and PGIDs."""

    def __init__(self, paths: Paths, boot_id: str, *, scan_every_s: float = limits.PROC_SCAN_EVERY_S) -> None:
        self.paths = paths
        self.boot_id = boot_id
        self.scan_every_s = scan_every_s
        self._unclean: set[str] = set()
        self._seen: dict[str, set[tuple[int, float]]] = {}

    def marker(self, task_id: str, generation: int, job: str | None = None) -> str:
        """Build the environment marker value identifying boot, task, generation, and optional job."""
        return f"{self.boot_id}:{task_id}:{generation}:{job or ''}"

    def _log_path(self, task_id: str) -> Path:
        if "/" in task_id or ".." in task_id or not task_id:
            raise ValueError(f"invalid task_id: {task_id!r}")
        return self.paths.procs_dir / f"{task_id}.jsonl"

    def _load_rows(self, task_id: str | None = None) -> dict[str, list[dict]]:
        result: dict[str, list[dict]] = {}
        if task_id is not None:
            files = [self._log_path(task_id)]
        elif self.paths.procs_dir.exists():
            files = sorted(self.paths.procs_dir.glob("*.jsonl"))
        else:
            files = []
        for path in files:
            if not path.is_file():
                continue
            tid = path.stem
            rows: list[dict] = []
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and "pid" in row and "started" in row:
                    rows.append(row)
            if rows:
                result[tid] = rows
        return result

    def _seen_for(self, task_id: str) -> set[tuple[int, float]]:
        seen = self._seen.get(task_id)
        if seen is None:
            seen = set()
            for row in self._load_rows(task_id).get(task_id, ()):
                seen.add((int(row["pid"]), round(float(row["started"]), 6)))
            self._seen[task_id] = seen
        return seen

    def _append(
        self,
        task_id: str,
        proc: ProcId,
        pgid: int = 0,
        *,
        boot: str | None = None,
        job: str | None = None,
    ) -> None:
        key = (proc.pid, round(proc.started, 6))
        seen = self._seen_for(task_id)
        if key in seen:
            return
        self.paths.procs_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.paths.procs_dir, 0o700)
        path = self._log_path(task_id)
        payload = json.dumps(
            {
                "pid": proc.pid,
                "started": proc.started,
                "pgid": int(pgid),
                "boot": boot or self.boot_id,
                "job": job,
                "at": time.time(),
            }
        )
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (payload + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        seen.add(key)

    def note_root(self, task_id: str, pid: int, *, job: str | None = None) -> ProcId:
        """Record a freshly launched command root (with pgid equal to its PID)."""
        proc = psutil.Process(pid)
        proc_id = ProcId(pid, proc.create_time())
        self._append(task_id, proc_id, pgid=pid, job=job)
        return proc_id

    async def watch(self, task_id: str, root: ProcId, *, job: str | None = None) -> None:
        """Periodically snapshot descendants of root and already-logged live processes until all exit."""
        try:
            while True:
                alive_pids: list[psutil.Process] = []
                live_root = _live_proc(root.pid, root.started)
                if live_root is not None:
                    alive_pids.append(live_root[0])
                for row in self._load_rows(task_id).get(task_id, ()):
                    if row.get("boot") != self.boot_id:
                        continue
                    if job is not None and row.get("job") != job:
                        continue
                    live_row = _live_proc(int(row["pid"]), float(row["started"]))
                    if live_row is not None and live_row[0].pid != root.pid:
                        alive_pids.append(live_row[0])
                if not alive_pids:
                    return
                for parent in alive_pids:
                    try:
                        children = parent.children(recursive=True)
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
                    for child in children:
                        try:
                            if child.status() == psutil.STATUS_ZOMBIE:
                                continue
                            cid = ProcId(child.pid, child.create_time())
                            self._append(task_id, cid, pgid=_safe_getpgid(child.pid), job=job)
                        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
                            continue
                await asyncio.sleep(self.scan_every_s)
        except asyncio.CancelledError:
            return

    def _scan(
        self,
        *,
        task_id: str | None = None,
        other_boots: bool = False,
        job: str | None = None,
    ) -> tuple[dict[str, set[ProcId]], set[str]]:
        found: dict[str, set[ProcId]] = defaultdict(set)
        unreadable: set[str] = set()
        rows_by_task = self._load_rows(task_id)

        reg_by_pid: dict[int, list[tuple[float, str]]] = defaultdict(list)
        reused_pids_by_task: dict[str, set[int]] = defaultdict(set)
        pgids_by_task: dict[str, set[int]] = defaultdict(set)
        reused_leader_pgids: dict[str, set[int]] = defaultdict(set)

        # Layer 2: recorded processes in JSONL files
        for tid, rows in rows_by_task.items():
            for row in rows:
                boot = str(row.get("boot") or "")
                if other_boots and boot == self.boot_id:
                    continue
                if job is not None and row.get("job") != job:
                    continue
                pid = int(row["pid"])
                started = float(row["started"])
                pgid = int(row.get("pgid") or 0)
                reg_by_pid[pid].append((started, tid))
                if pgid > 0:
                    pgids_by_task[tid].add(pgid)
                live = _live_proc(pid)
                if live is not None:
                    _, cur = live
                    if abs(cur.started - started) <= _START_TOLERANCE_S:
                        found[tid].add(cur)
                    else:
                        reused_pids_by_task[tid].add(pid)
                        if pgid == pid:
                            reused_leader_pgids[tid].add(pgid)

        # Layer 3 active PGID lookup
        live_pgid_to_tasks: dict[int, set[str]] = defaultdict(set)
        for tid, pgids in pgids_by_task.items():
            for pgid in pgids - reused_leader_pgids[tid]:
                try:
                    os.killpg(pgid, 0)
                    live_pgid_to_tasks[pgid].add(tid)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    # On macOS, killpg(pgid, 0) raises EPERM when the sole remaining member is a zombie.
                    try:
                        if psutil.Process(pgid).status() == psutil.STATUS_ZOMBIE:
                            live_pgid_to_tasks[pgid].add(tid)
                            continue
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                    unreadable.add(tid)
                except OSError:
                    continue

        # Layer 1 (env marker) + Layer 3 (pgid members) in one process_iter pass
        children_by_ppid: dict[int, list[ProcId]] = defaultdict(list)
        marker_seeds: list[tuple[str, ProcId]] = []
        explicit_other_task: set[int] = set()

        for proc in psutil.process_iter(["pid", "ppid", "create_time", "status"]):
            try:
                if proc.info.get("status") == psutil.STATUS_ZOMBIE:
                    continue
                pid = int(proc.info["pid"])
                ppid = int(proc.info.get("ppid") or 0)
                started = proc.info.get("create_time")
                if started is None:
                    started = proc.create_time()
                proc_id = ProcId(pid, float(started))
                if ppid > 1:
                    children_by_ppid[ppid].append(proc_id)

                if live_pgid_to_tasks:
                    pg = _safe_getpgid(pid)
                    for tid in live_pgid_to_tasks.get(pg, ()):
                        if pid not in reused_pids_by_task[tid]:
                            found[tid].add(proc_id)

                try:
                    env = proc.environ()
                except psutil.AccessDenied:
                    matched_tid = self._ancestor_registered_task(proc, reg_by_pid)
                    if matched_tid is not None:
                        unreadable.add(matched_tid)
                    continue

                marker_val = env.get(MARKER_ENV)
                if not marker_val:
                    continue
                parts = marker_val.split(":", 3)
                if len(parts) < 3:
                    continue
                boot, tid, _gen = parts[:3]
                m_job = parts[3] if len(parts) >= 4 else ""
                if task_id is not None and tid != task_id:
                    explicit_other_task.add(pid)
                    continue
                if other_boots and boot == self.boot_id:
                    explicit_other_task.add(pid)
                    continue
                if job is not None and m_job != job:
                    explicit_other_task.add(pid)
                    continue
                found[tid].add(proc_id)
                marker_seeds.append((tid, proc_id))
            except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
                continue

        # Propagate Layer 1 task ownership down to live descendants (e.g. SIP binaries like /bin/sleep whose env is {})
        if marker_seeds:
            seen_desc: set[tuple[str, int]] = {(tid, p.pid) for tid, p in marker_seeds}
            queue = list(marker_seeds)
            while queue:
                tid, parent_id = queue.pop()
                for child_id in children_by_ppid.get(parent_id.pid, ()):
                    if child_id.pid in explicit_other_task or (tid, child_id.pid) in seen_desc:
                        continue
                    seen_desc.add((tid, child_id.pid))
                    found[tid].add(child_id)
                    queue.append((tid, child_id))

        return found, unreadable

    @staticmethod
    def _ancestor_registered_task(
        proc: psutil.Process,
        reg_by_pid: dict[int, list[tuple[float, str]]],
    ) -> str | None:
        if not reg_by_pid:
            return None
        visited: set[int] = set()
        cur = proc
        for _ in range(64):
            try:
                parent = cur.parent()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                return None
            if parent is None or parent.pid in visited:
                return None
            visited.add(parent.pid)
            candidates = reg_by_pid.get(parent.pid)
            if candidates:
                try:
                    p_started = parent.create_time()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    p_started = None
                if p_started is not None:
                    for started, tid in candidates:
                        if abs(p_started - started) <= _START_TOLERANCE_S:
                            return tid
            cur = parent
        return None

    def find(self, *, task_id: str | None = None, other_boots: bool = False, job: str | None = None) -> set[ProcId]:
        """Return the set of currently running processes belonging to a task, job, or prior boots."""
        found, _ = self._scan(task_id=task_id, other_boots=other_boots, job=job)
        out: set[ProcId] = set()
        for procs in found.values():
            out.update(procs)
        return out

    async def stop(
        self,
        *,
        task_id: str | None = None,
        other_boots: bool = False,
        job: str | None = None,
        term_wait_s: float = limits.PROC_TERM_WAIT_S,
    ) -> bool:
        """Stop all processes for a task, job, or other boots, escalating SIGTERM -> SIGKILL."""
        accum_unreadable: set[str] = set()
        seen_tasks: set[str] = set()
        if task_id is not None:
            seen_tasks.add(task_id)

        for _ in range(limits.PROC_KILL_ROUNDS):
            found, unreadable = self._scan(task_id=task_id, other_boots=other_boots, job=job)
            accum_unreadable.update(unreadable)
            seen_tasks.update(found.keys())
            targets: list[tuple[str, ProcId]] = [
                (tid, proc) for tid, procs in found.items() for proc in procs
            ]
            if not targets:
                break

            log.info("Stopping %d processes across %d task(s)", len(targets), len(found))
            for tid, proc in targets:
                try:
                    os.kill(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    accum_unreadable.add(tid)

            deadline = time.monotonic() + term_wait_s
            while time.monotonic() < deadline:
                await asyncio.sleep(min(0.1, max(0.01, deadline - time.monotonic())))
                rem, rem_unreadable = self._scan(task_id=task_id, other_boots=other_boots, job=job)
                accum_unreadable.update(rem_unreadable)
                if not any(rem.values()):
                    break

            rem, rem_unreadable = self._scan(task_id=task_id, other_boots=other_boots, job=job)
            accum_unreadable.update(rem_unreadable)
            rem_targets = [(tid, proc) for tid, procs in rem.items() for proc in procs]
            if rem_targets:
                for tid, proc in rem_targets:
                    try:
                        os.kill(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        continue
                    except PermissionError:
                        accum_unreadable.add(tid)
                kill_deadline = time.monotonic() + 0.5
                while time.monotonic() < kill_deadline:
                    await asyncio.sleep(0.05)
                    after, after_unreadable = self._scan(task_id=task_id, other_boots=other_boots, job=job)
                    accum_unreadable.update(after_unreadable)
                    if not any(after.values()):
                        break

        final_found, final_unreadable = self._scan(task_id=task_id, other_boots=other_boots, job=job)
        dirty = set(accum_unreadable) | set(final_unreadable) | {
            tid for tid, procs in final_found.items() if procs
        }
        all_tasks = seen_tasks | set(self._load_rows(task_id).keys()) | dirty
        for tid in all_tasks:
            if tid in dirty:
                self._unclean.add(tid)
                log.warning("Processes unclean after stop for task %s", tid)
            else:
                if job is None and not other_boots:
                    self._unclean.discard(tid)
                self._cleanup_log(tid, other_boots=other_boots, job=job)

        return not dirty

    def _cleanup_log(self, task_id: str, *, other_boots: bool = False, job: str | None = None) -> None:
        path = self._log_path(task_id)
        if not path.exists():
            self._seen.pop(task_id, None)
            return
        if not other_boots and job is None:
            path.unlink(missing_ok=True)
            self._seen.pop(task_id, None)
            return
        kept: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            remove = (other_boots and row.get("boot") != self.boot_id) or (job is not None and row.get("job") == job)
            if not remove:
                kept.append(line)
        if kept:
            path.write_text("\n".join(kept) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
            self._seen.pop(task_id, None)
        else:
            path.unlink(missing_ok=True)
            self._seen.pop(task_id, None)

    def unclean(self) -> set[str]:
        """Return task IDs whose last stop attempt failed to confirm clean termination."""
        return set(self._unclean)
