CREATE TABLE sessions (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  parent_id INTEGER REFERENCES entries(id),
  kind TEXT NOT NULL,
  role TEXT NOT NULL,
  channel TEXT,
  content TEXT NOT NULL,
  as_msg_id TEXT,
  as_block_id TEXT,
  created_at TEXT NOT NULL,
  deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX entries_session ON entries(session_id, id);
CREATE INDEX entries_block ON entries(session_id, as_block_id);
CREATE TABLE session_cursor (session_id TEXT PRIMARY KEY REFERENCES sessions(id), entry_id INTEGER REFERENCES entries(id));
