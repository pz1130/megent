CREATE TABLE model_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job TEXT NOT NULL,
  template_version TEXT NOT NULL,
  slot TEXT NOT NULL,
  provider TEXT,
  model TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  ok INTEGER NOT NULL,
  cause TEXT,
  at TEXT NOT NULL
);
CREATE INDEX model_calls_job ON model_calls(job);
