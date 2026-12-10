-- 0026_inbox.sql（Task 10）
CREATE TABLE task_inbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  channel TEXT NOT NULL,
  external_id TEXT NOT NULL,
  text TEXT NOT NULL,                                     -- 已脱敏
  files TEXT NOT NULL DEFAULT '[]',                       -- 已放进任务工作目录的文件名
  orig_files TEXT NOT NULL DEFAULT '[]',                  -- 和 files 一一对应：你发来时的文件名（放进工作目录时 place_inside 可能改成 名-2.扩展名）
  sent_at REAL,
  route TEXT NOT NULL,                                    -- 附录 H 的归属理由码
  status TEXT NOT NULL CHECK (status IN ('unread', 'read', 'moved', 'rerouted', 'dropped')),
  entry_id INTEGER,                                       -- 读过以后，对话历史里那条 USER_MESSAGE
  read_generation INTEGER,
  created_at TEXT NOT NULL
);
CREATE INDEX task_inbox_unread ON task_inbox(task_id, status, id);
