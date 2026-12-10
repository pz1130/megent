-- 0024_plans.sql（Task 7）
CREATE TABLE task_plans (
  task_id TEXT PRIMARY KEY REFERENCES tasks(id),
  version INTEGER NOT NULL,
  steps TEXT NOT NULL,                                    -- [{"text": str, "done": bool}]
  updated_at TEXT NOT NULL
);
ALTER TABLE outgoing ADD COLUMN purpose TEXT;             -- progress / plan / delivery / question / notice，没有就 null
CREATE TABLE progress_marks (
  task_id TEXT NOT NULL,
  mark INTEGER NOT NULL,                                  -- 0 = 开工计划；25 / 50 / 75 = 进度汇报
  plan_version INTEGER NOT NULL,
  outgoing_id INTEGER,
  at TEXT NOT NULL,
  PRIMARY KEY (task_id, mark)
);
