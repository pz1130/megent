-- 0007_feishu.sql（Task 26）
CREATE TABLE feishu_read_position (
  chat_id TEXT PRIMARY KEY,
  last_create_time_ms INTEGER NOT NULL,
  last_message_id TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
