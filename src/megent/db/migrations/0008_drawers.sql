ALTER TABLE tasks ADD COLUMN drawer TEXT NOT NULL DEFAULT 'personal' CHECK (drawer IN ('bank', 'personal'));
ALTER TABLE tasks ADD COLUMN drawer_basis TEXT NOT NULL DEFAULT 'default'
  CHECK (drawer_basis IN ('said', 'source', 'default', 'default_noted', 'changed'));
ALTER TABLE tasks ADD COLUMN project TEXT;
ALTER TABLE sessions ADD COLUMN kind TEXT NOT NULL DEFAULT 'task' CHECK (kind IN ('task', 'copy_me', 'review'));
CREATE TABLE drawer_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  object_type TEXT NOT NULL CHECK (object_type IN ('task', 'record', 'material')),
  object_id TEXT NOT NULL,
  from_drawer TEXT NOT NULL,
  to_drawer TEXT NOT NULL,
  via TEXT NOT NULL,
  at TEXT NOT NULL
);
