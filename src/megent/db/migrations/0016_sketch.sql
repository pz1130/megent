CREATE TABLE sketch_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  segment TEXT NOT NULL CHECK (segment IN ('both', 'bank', 'personal')),
  ord INTEGER NOT NULL,
  text TEXT NOT NULL,
  record_ids TEXT NOT NULL,
  record_versions TEXT NOT NULL
);
CREATE TABLE sketch_meta (id INTEGER PRIMARY KEY CHECK (id = 1), generation INTEGER NOT NULL, generated_at TEXT,
                          template_version TEXT, model TEXT);
INSERT INTO sketch_meta (id, generation) VALUES (1, 0);
