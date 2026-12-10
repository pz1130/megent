-- 0022_tasks_v2.sql（Task 1）
ALTER TABLE tasks ADD COLUMN origin TEXT NOT NULL DEFAULT 'user' CHECK (origin IN ('user', 'scheduled', 'followup'));
ALTER TABLE tasks ADD COLUMN schedule_id TEXT;              -- 定时任务的某一次（Task 32）
ALTER TABLE tasks ADD COLUMN follows_task TEXT;             -- 接着做的新任务：接的是哪个（Task 10、11）
ALTER TABLE tasks ADD COLUMN paused_from TEXT;              -- 暂停前的状态：queued / running / waiting_answer
ALTER TABLE tasks ADD COLUMN pause_by TEXT CHECK (pause_by IN ('user', 'system'));
ALTER TABLE tasks ADD COLUMN pause_reason TEXT;             -- 附录 H 的暂停理由码
ALTER TABLE tasks ADD COLUMN resume_priority INTEGER NOT NULL DEFAULT 0;   -- 排队优先：2 你回答、你说继续以后（可以用留给你的名额）；1 服务重启后自动接着做（只优先排队，不能用留给你的名额）
ALTER TABLE tasks ADD COLUMN caps TEXT NOT NULL DEFAULT '{}';              -- {"cost": 数, "minutes": 数, "tool_calls": 数}
ALTER TABLE tasks ADD COLUMN work_model TEXT;               -- 第一次运行时的 "<provider>/<model>"（Task 36）
ALTER TABLE tasks ADD COLUMN delivered_at TEXT;
ALTER TABLE tasks ADD COLUMN nudged INTEGER NOT NULL DEFAULT 0;            -- 没交付就结束、提醒过几次（Task 9）
ALTER TABLE tasks ADD COLUMN stuck_after INTEGER NOT NULL DEFAULT 0;       -- 卡住检测只看编号大于它的工具记录（Task 13）
CREATE TABLE task_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  generation INTEGER NOT NULL,
  lane TEXT NOT NULL CHECK (lane IN ('work', 'reserved')),
  started_at REAL NOT NULL,
  last_seen_at REAL,                                      -- 运行中每 RUN_HEARTBEAT_S 秒写一次；崩溃后按它收尾
  ended_at REAL,
  end_reason TEXT                                         -- 附录 H 的运行结束理由码
);
CREATE INDEX task_runs_task ON task_runs(task_id, id);
