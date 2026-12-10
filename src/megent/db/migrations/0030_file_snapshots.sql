-- 0030_file_snapshots.sql（Task 17）
CREATE TABLE file_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  reason TEXT NOT NULL CHECK (reason IN ('start', 'before_tool', 'before_undo')),
  tool_call_id INTEGER,
  manifest TEXT NOT NULL,                                 -- {"相对路径": "sha256"}
  created_at TEXT NOT NULL,
  UNIQUE (task_id, seq)
);
