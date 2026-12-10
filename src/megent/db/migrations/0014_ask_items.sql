CREATE TABLE ask_items (
  id TEXT PRIMARY KEY,
  block TEXT NOT NULL,
  sub_item TEXT,
  drawer TEXT NOT NULL CHECK (drawer IN ('bank', 'personal', 'both')),
  origin TEXT NOT NULL CHECK (origin IN ('guess', 'unexplained', 'stuck', 'disputed', 'said_vs_did', 'empty', 'wrong')),
  record_id TEXT,
  related_ids TEXT NOT NULL DEFAULT '[]',
  seed TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('open', 'asked', 'answered', 'skipped', 'later', 'void')),
  ask_after TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX ask_items_open ON ask_items(status, block);
