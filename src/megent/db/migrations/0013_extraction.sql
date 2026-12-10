CREATE TABLE extraction_jobs (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('task', 'copyme', 'material', 'remember', 'rebuild')),
  ref TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending', 'done', 'failed')),
  raw TEXT,
  result TEXT,
  created_at TEXT NOT NULL,
  done_at TEXT
);
CREATE INDEX extraction_jobs_state ON extraction_jobs(state, created_at);
CREATE TABLE forget_epoch (id INTEGER PRIMARY KEY CHECK (id = 1), n INTEGER NOT NULL);
INSERT INTO forget_epoch (id, n) VALUES (1, 0);
CREATE TABLE extract_cursor (session_id TEXT PRIMARY KEY, entry_id INTEGER NOT NULL);
CREATE TABLE extraction_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  ref TEXT NOT NULL,
  reason TEXT NOT NULL,
  record_id TEXT,
  template_version TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE INDEX extraction_log_ref ON extraction_log(ref);
CREATE TABLE summaries (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('copyme', 'noted')),
  ref TEXT NOT NULL,
  items TEXT NOT NULL,
  outgoing_id INTEGER,
  created_at TEXT NOT NULL
);
