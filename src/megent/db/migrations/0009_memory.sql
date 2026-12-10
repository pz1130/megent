CREATE TABLE memory_records (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,   -- 全文索引的 rowid；VACUUM 不会改它
  id TEXT NOT NULL UNIQUE,                 -- m_ + 12 位十六进制
  version INTEGER NOT NULL,
  type TEXT NOT NULL CHECK (type IN ('fact', 'preference', 'decision', 'habit')),
  tag TEXT CHECK (tag IN ('principle', 'tension')),
  content TEXT NOT NULL,
  drawer TEXT NOT NULL CHECK (drawer IN ('bank', 'personal', 'both')),
  project TEXT,
  block TEXT NOT NULL,
  sub_item TEXT,
  status TEXT NOT NULL CHECK (status IN ('guess', 'active', 'disputed', 'superseded', 'deleted', 'disabled', 'review')),
  confirmed INTEGER NOT NULL DEFAULT 0,
  context TEXT,
  not_applicable TEXT,
  terms TEXT NOT NULL DEFAULT '',
  derived_from TEXT NOT NULL DEFAULT '[]',
  supersedes TEXT,
  valid_from TEXT,
  valid_to TEXT,
  template_version TEXT,
  model TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX memory_records_drawer ON memory_records(drawer, status, block);
CREATE TABLE memory_sources (
  record_id TEXT NOT NULL REFERENCES memory_records(id),
  ord INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('entry', 'material')),
  role TEXT NOT NULL CHECK (role IN ('user', 'user_material', 'agent_confirmed', 'other_material')),
  entry_id INTEGER,
  confirm_entry_id INTEGER,
  material_id TEXT,
  chunk_id INTEGER,
  chunk_loc TEXT,
  fingerprint TEXT,
  char_start INTEGER NOT NULL,
  char_end INTEGER NOT NULL,
  PRIMARY KEY (record_id, ord)
);
CREATE INDEX memory_sources_entry ON memory_sources(entry_id);
CREATE INDEX memory_sources_material ON memory_sources(material_id);
CREATE TABLE memory_quotes (
  record_id TEXT NOT NULL REFERENCES memory_records(id),
  ord INTEGER NOT NULL,
  text TEXT NOT NULL,
  truncated INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (record_id, ord)
);
CREATE TABLE memory_requests (request_id TEXT PRIMARY KEY, record_id TEXT NOT NULL, version INTEGER NOT NULL, at TEXT NOT NULL);
CREATE TABLE memory_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  record_id TEXT NOT NULL,
  request_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  from_version INTEGER,
  to_version INTEGER NOT NULL,
  reason TEXT,
  at TEXT NOT NULL
);
CREATE TABLE index_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  target TEXT NOT NULL CHECK (target IN ('memory', 'history', 'material')),
  object_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  done_at TEXT
);
CREATE INDEX index_jobs_pending ON index_jobs(done_at, id);
CREATE VIRTUAL TABLE memory_fts USING fts5(body, terms, content='', contentless_delete=1, detail=full,
                                           tokenize='porter unicode61');
INSERT INTO memory_fts(memory_fts, rank) VALUES ('secure-delete', 1);
CREATE TABLE no_relearn (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('entry', 'material')),
  entry_id INTEGER,
  fingerprint TEXT,
  chunk_loc TEXT,
  char_start INTEGER NOT NULL,
  char_end INTEGER NOT NULL,
  rel_path TEXT,
  text_hash TEXT,
  text_len INTEGER,
  at TEXT NOT NULL
);
CREATE INDEX no_relearn_entry ON no_relearn(entry_id);
CREATE INDEX no_relearn_fp ON no_relearn(fingerprint);
CREATE INDEX no_relearn_path ON no_relearn(rel_path);
CREATE TABLE pending_forgets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  record_id TEXT NOT NULL,
  with_source INTEGER NOT NULL,
  via TEXT NOT NULL,
  n TEXT,
  created_at TEXT NOT NULL,
  done_at TEXT
);
CREATE TABLE learn_switches (
  kind TEXT NOT NULL CHECK (kind IN ('material', 'folder')),
  key TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY (kind, key)
);
