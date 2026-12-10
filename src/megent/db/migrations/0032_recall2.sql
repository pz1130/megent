-- 0032_recall2.sql（Task 19）：第 ② 层要用的几处 CHECK 放宽，表要重建
ALTER TABLE recall_log RENAME TO recall_log_old;
CREATE TABLE recall_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT,
  layer TEXT NOT NULL CHECK (layer IN ('1', '2', '3')),
  origin TEXT NOT NULL,
  hits TEXT NOT NULL,
  at TEXT NOT NULL
);
INSERT INTO recall_log (id, task_id, layer, origin, hits, at) SELECT id, task_id, layer, origin, hits, at FROM recall_log_old;
DROP TABLE recall_log_old;
CREATE INDEX recall_log_task ON recall_log(task_id);
ALTER TABLE context_ledger RENAME TO context_ledger_old;
CREATE TABLE context_ledger (
  task_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('memory', 'history', 'material', 'note', 'habit', 'summary')),
  object_id TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY (task_id, kind, object_id)
);
INSERT INTO context_ledger SELECT * FROM context_ledger_old;
DROP TABLE context_ledger_old;
-- 编了号给你看的清单（"参考了哪些""看笔记""我的习惯""我的定时任务"、错过通知）：你说"第 N 条……"时按它找。
-- 不放进阶段 1 的 summaries：阶段 1 的"第 N 条不对""忘掉第 N 条"按 summaries 最新一行找，混进来会找错
CREATE TABLE numbered_lists (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('referenced', 'notes', 'habits', 'schedules', 'missed')),  -- missed：错过通知里的"第 N 个"（Task 32）
  ref TEXT,                                               -- referenced：任务编号；其余为空
  items TEXT NOT NULL,                                    -- [[编号, "memory:<id>" | "habit:<id>" | "note:<id>" | "schedule:<id>"], …]
  created_at TEXT NOT NULL
);
ALTER TABLE index_jobs RENAME TO index_jobs_old;
CREATE TABLE index_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  target TEXT NOT NULL CHECK (target IN ('memory', 'history', 'material', 'note', 'mail')),
  object_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  done_at TEXT
);
INSERT INTO index_jobs (id, target, object_id, created_at, done_at)
  SELECT id, target, object_id, created_at, done_at FROM index_jobs_old;
DROP TABLE index_jobs_old;
CREATE INDEX index_jobs_pending ON index_jobs(done_at, id);
