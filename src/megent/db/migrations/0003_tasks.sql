CREATE TABLE tasks (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  title TEXT NOT NULL,
  state TEXT NOT NULL,
  state_reason TEXT,
  generation INTEGER NOT NULL DEFAULT 0,
  lease_token TEXT,
  origin_channel TEXT NOT NULL,
  inbound_sent_at REAL,
  slot TEXT NOT NULL DEFAULT 'work',
  prompt_version TEXT NOT NULL DEFAULT 'stage0-1',
  open_groups TEXT NOT NULL DEFAULT '["files_and_shell"]',
  final_text TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX tasks_state ON tasks(state, created_at);
CREATE TABLE task_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  from_state TEXT, to_state TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL
);
