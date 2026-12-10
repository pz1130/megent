CREATE TABLE route_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel TEXT NOT NULL,
  external_id TEXT NOT NULL,
  route TEXT NOT NULL,                                    -- 附录 H 的归属理由码
  task_id TEXT,                                           -- 归到的任务；新活就是新任务
  inbox_id INTEGER,
  candidates TEXT NOT NULL DEFAULT '[]',
  at TEXT NOT NULL
);
CREATE INDEX route_log_ext ON route_log(channel, external_id);
ALTER TABLE routed_ops ADD COLUMN page_task TEXT;                 -- 在哪个任务页面里说的
ALTER TABLE routed_ops ADD COLUMN force_new INTEGER NOT NULL DEFAULT 0;   -- "＋ 新对话"之后的第一句
-- Keep the original typed answer and attachment names for later corrections.
CREATE TABLE route_answers (
  route_id INTEGER PRIMARY KEY REFERENCES route_log(id),
  card_id TEXT NOT NULL REFERENCES cards(id),
  text TEXT NOT NULL,
  files TEXT NOT NULL,
  orig_files TEXT NOT NULL,
  sent_at REAL
);
-- Keep correction state with the receipt whose position determines channel ordering.
CREATE TABLE route_inputs (
  route_id INTEGER PRIMARY KEY REFERENCES route_log(id),
  data TEXT NOT NULL
);
