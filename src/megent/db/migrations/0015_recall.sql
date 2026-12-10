CREATE TABLE context_ledger (
  task_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('memory', 'history', 'material')),
  object_id TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY (task_id, kind, object_id)
);
CREATE TABLE recall_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT,
  layer TEXT NOT NULL CHECK (layer IN ('1', '3')),
  origin TEXT NOT NULL,
  hits TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE INDEX recall_log_task ON recall_log(task_id);
