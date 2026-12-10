-- Let-go autonomy cards per drawer & scene, plus per-task outcome streak signals.
CREATE TABLE letgo (
  id TEXT PRIMARY KEY,
  drawer TEXT NOT NULL CHECK (drawer IN ('work', 'personal')),
  task_type TEXT NOT NULL,
  audience TEXT NOT NULL,
  purpose TEXT NOT NULL,
  language TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('proposed', 'active', 'declined', 'never', 'revoked')),
  card_id TEXT,
  samples TEXT NOT NULL,
  created_at TEXT NOT NULL,
  decided_at TEXT,
  revoked_at TEXT
);

CREATE UNIQUE INDEX letgo_scene ON letgo(drawer, task_type, audience, purpose, language)
  WHERE status IN ('proposed', 'active', 'never');

CREATE TABLE letgo_signals (
  task_id TEXT PRIMARY KEY,
  drawer TEXT NOT NULL,
  scene TEXT NOT NULL,
  clean INTEGER NOT NULL,
  source TEXT NOT NULL,
  excerpt TEXT NOT NULL DEFAULT '',
  at TEXT NOT NULL
);

CREATE INDEX letgo_signals_scene ON letgo_signals(drawer, scene, at);
