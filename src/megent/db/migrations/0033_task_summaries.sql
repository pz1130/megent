-- 0033_task_summaries.sql（Task 20）
CREATE TABLE task_summaries (
  task_id TEXT PRIMARY KEY REFERENCES tasks(id),
  drawer TEXT NOT NULL CHECK (drawer IN ('bank', 'personal')),
  project TEXT,
  schedule_id TEXT,
  done TEXT NOT NULL,                                     -- 做了什么
  stopped_at TEXT NOT NULL,                               -- 停在哪里
  open_points TEXT NOT NULL,                              -- 还有什么没定
  source_entry_ids TEXT NOT NULL,                         -- 依据的对话记录编号
  input_entry_ids TEXT NOT NULL DEFAULT '[]',             -- 写摘要时喂给模型的全部对话记录编号（忘掉时按它删）
  template_version TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX task_summaries_project ON task_summaries(drawer, project, created_at);
CREATE INDEX task_summaries_schedule ON task_summaries(schedule_id, created_at);
