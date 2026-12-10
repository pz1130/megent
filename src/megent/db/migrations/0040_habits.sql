-- 0040_habits.sql（Task 29）
CREATE TABLE habit_blocks (
  drawer TEXT NOT NULL,
  task_type TEXT NOT NULL,
  audience TEXT NOT NULL,                                 -- 下面这三列 + language 就是 scene_key 的对象、用途、语言部分
  audience_value TEXT NOT NULL DEFAULT '',                -- 类别名、小写收件人，或 ''
  purpose TEXT NOT NULL,
  language TEXT NOT NULL DEFAULT '',
  aspect TEXT NOT NULL,
  scope TEXT NOT NULL CHECK (scope IN ('this', 'kind')),  -- this：拒绝了这一条；kind：不再提这类
  practice_hash TEXT NOT NULL DEFAULT '',
  at TEXT NOT NULL,
  PRIMARY KEY (drawer, task_type, audience, audience_value, purpose, language, aspect, practice_hash)
);
CREATE TABLE recipient_categories (
  drawer TEXT NOT NULL,
  recipient TEXT NOT NULL,                                -- 规范化的地址或称呼
  category TEXT NOT NULL,
  confirmed_at TEXT NOT NULL,
  PRIMARY KEY (drawer, recipient)
);
CREATE TABLE habit_skips (task_id TEXT NOT NULL, record_id TEXT NOT NULL,
                          noted INTEGER NOT NULL DEFAULT 0,    -- 1：已经告诉过正在跑的 agent
                          PRIMARY KEY (task_id, record_id));

-- Clear learning without deleting conversation history. Input before this entry is no longer evidence.
CREATE TABLE habit_learning_state (
  id INTEGER PRIMARY KEY CHECK(id=1),
  feedback_after INTEGER NOT NULL
);
INSERT INTO habit_learning_state VALUES (1,0);
