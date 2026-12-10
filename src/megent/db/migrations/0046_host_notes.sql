CREATE TABLE host_notes (
  task_id TEXT PRIMARY KEY,
  workdir_noted INTEGER NOT NULL DEFAULT 0,
  folders_hash TEXT
);
