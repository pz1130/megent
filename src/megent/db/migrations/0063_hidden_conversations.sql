-- 63：从会话列表里删掉（其实是归档）的对话。数据都还在，可以在"设置 → 存储"里恢复。
-- 删掉以后又有新动静（比如飞书里回了那件事）时，这一行自动作废、对话重新出现。
CREATE TABLE hidden_conversations (
  conv_id TEXT PRIMARY KEY,           -- 't:<最早那件事>' 或 's:<定时任务>'
  kind TEXT NOT NULL CHECK (kind IN ('task', 'schedule')),
  title TEXT NOT NULL DEFAULT '',
  hidden_at TEXT NOT NULL
);
