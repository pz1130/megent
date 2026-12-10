CREATE TABLE questions (
  id TEXT PRIMARY KEY,
  ask_item_id TEXT NOT NULL REFERENCES ask_items(id),
  session_id TEXT NOT NULL,
  entry_id INTEGER NOT NULL,
  text TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('asked', 'answered', 'skipped', 'later')),
  asked_at TEXT NOT NULL,
  answered_at TEXT
);
CREATE VIRTUAL TABLE question_fts USING fts5(body, content='', contentless_delete=1, detail=full,
                                             tokenize='porter unicode61');
INSERT INTO question_fts(question_fts, rank) VALUES ('secure-delete', 1);
CREATE TABLE question_fts_map (rowid INTEGER PRIMARY KEY AUTOINCREMENT, question_id TEXT NOT NULL UNIQUE);
CREATE TABLE copyme_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  session_id TEXT,
  active INTEGER NOT NULL DEFAULT 0,
  started_at TEXT,
  last_activity_at TEXT,
  question_id TEXT,
  generation INTEGER NOT NULL DEFAULT 0
);
INSERT INTO copyme_state (id, active) VALUES (1, 0);
CREATE TABLE copyme_turns (
  op_id TEXT PRIMARY KEY,
  entry_id INTEGER NOT NULL,
  generation INTEGER NOT NULL,
  question_id TEXT,
  action TEXT NOT NULL,
  job_ids TEXT NOT NULL DEFAULT '[]',
  steps TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL
);
CREATE TABLE routed_ops (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel TEXT NOT NULL,
  external_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  groups TEXT NOT NULL,
  session_id TEXT NOT NULL,
  entry_id INTEGER NOT NULL,
  files TEXT NOT NULL DEFAULT '[]',
  reply_to TEXT,
  status TEXT NOT NULL CHECK (status IN ('pending', 'done', 'failed')),
  created_at TEXT NOT NULL,
  done_at TEXT
);
