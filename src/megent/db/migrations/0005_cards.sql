-- 0005_cards.sql（Task 20）
CREATE TABLE cards (
  id TEXT PRIMARY KEY,
  task_id TEXT,
  kind TEXT NOT NULL,
  prompt TEXT NOT NULL,
  options TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('open', 'answered', 'void')),
  answered_via TEXT,
  answer TEXT,
  answered_at TEXT,
  data TEXT NOT NULL DEFAULT '{}',          -- 这张卡自己带的数据（JSON），例如绑定卡的候选账号
  created_at TEXT NOT NULL
);
CREATE TABLE card_renderings (
  card_id TEXT NOT NULL REFERENCES cards(id),
  channel TEXT NOT NULL,
  external_message_id TEXT NOT NULL,
  PRIMARY KEY (card_id, channel)
);
