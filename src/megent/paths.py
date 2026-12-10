"""MEgent 的目录布局。所有路径都从 MEGENT_HOME 派生，测试里指向 tmp_path。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# 旧历史里曾经记录的工作目录；保留给兼容换算路径用。
LEGACY_WORKDIR = "/workspace"


@dataclass(frozen=True)
class TaskDirs:
    work: Path
    agent_cwd: Path
    jobs: Path
    home: Path
    tmp: Path
    tools: Path


@dataclass(frozen=True)
class Paths:
    home: Path
    db: Path
    run_dir: Path
    procs_dir: Path
    logs: Path
    tasks_root: Path
    lock_file: Path
    client_socket: Path
    agent_socket: Path
    import_dir: Path
    snapshots_dir: Path
    exports_dir: Path
    forget_list_file: Path
    file_snapshots_root: Path
    pkg_cache: Path
    delivered_root: Path
    returned_root: Path
    outbound_dir: Path
    connectors_dir: Path
    computer_socket: Path
    computer_dir: Path
    skills_dir: Path
    skill_drafts_dir: Path
    skill_staging_dir: Path
    plugins_dir: Path

    @classmethod
    def from_env(cls) -> "Paths":
        env = os.environ.get("MEGENT_HOME")
        if env:
            home = Path(env)
            logs = home / "logs"
        else:
            home = Path.home() / "Library" / "Application Support" / "MEgent"
            logs = Path.home() / "Library" / "Logs" / "MEgent"
        run_dir = home / "run"
        procs_dir = run_dir / "procs"
        tasks_root = home / "tasks"
        import_dir = home / "import"
        snapshots_dir = home / "snapshots"
        exports_dir = home / "exports"
        for d in (home, run_dir, procs_dir, logs, tasks_root):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(run_dir, 0o700)
        os.chmod(procs_dir, 0o700)
        file_snapshots_root = home / "file-snapshots"
        pkg_cache = home / "pkg-cache"
        delivered_root = home / "delivered"
        returned_root = home / "returned"
        outbound_dir = home / "outbound"
        skills_dir = home / "skills"
        skill_drafts_dir = home / "skill-drafts"
        skill_staging_dir = home / "skill-staging"
        plugins_dir = home.parent / (home.name + "-plugins")
        for d in (import_dir, snapshots_dir, exports_dir, file_snapshots_root, pkg_cache,
                  delivered_root, returned_root, outbound_dir, skills_dir, skill_drafts_dir,
                  skill_staging_dir, plugins_dir):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
        return cls(
            home=home,
            db=home / "megent.db",
            run_dir=run_dir,
            procs_dir=procs_dir,
            logs=logs,
            tasks_root=tasks_root,
            lock_file=run_dir / "control.lock",
            client_socket=run_dir / "client.sock",
            agent_socket=run_dir / "agent.sock",
            import_dir=import_dir,
            snapshots_dir=snapshots_dir,
            exports_dir=exports_dir,
            forget_list_file=home / "forget-list.jsonl",
            file_snapshots_root=file_snapshots_root,
            pkg_cache=pkg_cache,
            delivered_root=delivered_root,
            returned_root=returned_root,
            outbound_dir=outbound_dir,
            connectors_dir=home.parent / (home.name + "-connectors"),
            computer_socket=run_dir / "computer.sock",
            computer_dir=home / "computer",          # 不在这里建（Task 4 建）
            skills_dir=skills_dir,
            skill_drafts_dir=skill_drafts_dir,
            skill_staging_dir=skill_staging_dir,
            plugins_dir=plugins_dir,
        )

    def browser_dir(self, drawer: str) -> Path:
        """这个抽屉的浏览器实例的数据目录。"""
        return self.computer_dir / "browser" / drawer

    def downloads_dir(self, drawer: str) -> Path:
        """这个抽屉的浏览器实例的下载位置。"""
        return self.computer_dir / "downloads" / drawer

    def task_dirs(self, task_id: str) -> TaskDirs:
        base = self.tasks_root / task_id
        work = base / "work"
        agent_cwd = base / "agent_cwd"
        jobs = base / "jobs"
        home = base / "home"
        tmp = base / "tmp"
        tools = base / "tools"
        work.mkdir(parents=True, exist_ok=True)
        for d in (agent_cwd, jobs, home, tmp, tools):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
        return TaskDirs(work=work, agent_cwd=agent_cwd, jobs=jobs, home=home, tmp=tmp, tools=tools)
