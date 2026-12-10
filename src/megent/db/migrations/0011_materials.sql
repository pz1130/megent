CREATE TABLE materials (
  id TEXT PRIMARY KEY,                     -- mt_ + 12 位十六进制
  rel_path TEXT NOT NULL,
  source_no INTEGER,
  drawer TEXT NOT NULL CHECK (drawer IN ('bank', 'personal')),
  author_class TEXT NOT NULL CHECK (author_class IN ('user', 'other', 'mixed')),
  kind TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  size INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('active', 'replaced', 'held_out', 'deleted', 'paused')),
  meta TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX materials_path ON materials(rel_path, status);
CREATE INDEX materials_fp ON materials(fingerprint);
CREATE TABLE material_chunks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  material_id TEXT NOT NULL REFERENCES materials(id),
  ord INTEGER NOT NULL,
  loc TEXT NOT NULL,
  role TEXT NOT NULL,
  author TEXT NOT NULL CHECK (author IN ('user', 'other')),
  text TEXT NOT NULL
);
CREATE INDEX material_chunks_m ON material_chunks(material_id, ord);
CREATE VIRTUAL TABLE material_fts USING fts5(body, content='', contentless_delete=1, detail=full,
                                             tokenize='porter unicode61');
INSERT INTO material_fts(material_fts, rank) VALUES ('secure-delete', 1);
