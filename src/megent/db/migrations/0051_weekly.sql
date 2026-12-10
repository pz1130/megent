-- Weekly tidy, reflection, queued proposal cards, declined fingerprints, and evidence log.
CREATE TABLE weekly_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  drawer TEXT NOT NULL CHECK (drawer IN ('work', 'personal')),
  week TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('running', 'done', 'failed')),
  tidy_done INTEGER NOT NULL DEFAULT 0,
  reflect_done INTEGER NOT NULL DEFAULT 0,
  summary_outgoing INTEGER,
  counts TEXT,
  since_at TEXT NOT NULL,
  until_at TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  UNIQUE (drawer, week)
);

CREATE TABLE tidy_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES weekly_runs(id),
  kind TEXT NOT NULL CHECK (kind IN ('merge', 'memory_update', 'note_update', 'note_void', 'note_merge',
                                     'note_retire', 'fix_ref', 'disable_ref')),
  target TEXT NOT NULL,
  before TEXT NOT NULL,
  after TEXT NOT NULL,
  basis TEXT NOT NULL DEFAULT '[]',
  undone_at TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE weekly_cards (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  drawer TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('reflect', 'tidy')),
  fingerprint TEXT NOT NULL,
  kind TEXT NOT NULL,
  evidence INTEGER NOT NULL,
  data TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('queued', 'shown', 'accepted', 'edited', 'declined', 'void')),
  run_id INTEGER REFERENCES weekly_runs(id),
  card_id TEXT,
  created_at TEXT NOT NULL,
  decided_at TEXT
);

CREATE UNIQUE INDEX weekly_cards_fp ON weekly_cards(drawer, source, fingerprint) WHERE status IN ('queued', 'shown');

CREATE TABLE weekly_declined (
  drawer TEXT NOT NULL,
  source TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  declined_at TEXT NOT NULL,
  PRIMARY KEY (drawer, source, fingerprint)
);

CREATE TABLE reflect_evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  drawer TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('draft_diff', 'correction', 'needless_question', 'stale_pref',
                                     'said_vs_did', 'exam_feedback', 'repeat_schedule')),
  ref TEXT NOT NULL,
  detail TEXT NOT NULL,
  created_at TEXT NOT NULL,
  used_run INTEGER REFERENCES weekly_runs(id),
  UNIQUE (kind, ref)
);

CREATE INDEX reflect_evidence_open ON reflect_evidence(drawer, used_run);

ALTER TABLE numbered_lists RENAME TO numbered_lists_old;
CREATE TABLE numbered_lists (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('referenced', 'notes', 'habits', 'schedules', 'missed', 'tidy')),
  ref TEXT,
  items TEXT NOT NULL,
  created_at TEXT NOT NULL
);
INSERT INTO numbered_lists (id, kind, ref, items, created_at)
  SELECT id, kind, ref, items, created_at FROM numbered_lists_old;
DROP TABLE numbered_lists_old;
