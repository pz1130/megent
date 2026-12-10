-- 0029_caps.sql（Task 15）
CREATE TABLE cap_events (
  task_id TEXT NOT NULL,
  cap TEXT NOT NULL CHECK (cap IN ('cost', 'minutes', 'tool_calls')),
  limit_value REAL NOT NULL,                              -- 当时的上限；继续时翻倍以后是新的一行
  level INTEGER NOT NULL CHECK (level IN (80, 100)),
  at TEXT NOT NULL,
  PRIMARY KEY (task_id, cap, limit_value, level)
);
