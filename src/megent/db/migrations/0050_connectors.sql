-- Local MCP connector installations and per-function permission tiers.
CREATE TABLE connectors (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  title TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('npm', 'pypi')),
  package TEXT NOT NULL,
  version TEXT NOT NULL,
  drawer TEXT NOT NULL CHECK (drawer IN ('work', 'personal')),
  status TEXT NOT NULL CHECK (status IN ('installed', 'authorized', 'removed')),
  env TEXT NOT NULL DEFAULT '[]',
  argv TEXT NOT NULL DEFAULT '[]',
  tree_sha256 TEXT,
  installed_by_task TEXT,
  installed_for_step INTEGER,
  reason TEXT,
  card_id TEXT,
  created_at TEXT NOT NULL,
  authorized_at TEXT,
  removed_at TEXT
);

CREATE UNIQUE INDEX connectors_live_name ON connectors(drawer, name) WHERE status != 'removed';

CREATE TABLE connector_functions (
  connector_id TEXT NOT NULL REFERENCES connectors(id),
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  input_schema TEXT NOT NULL,
  hints TEXT NOT NULL DEFAULT '{}',
  suggested_tier INTEGER NOT NULL CHECK (suggested_tier IN (1, 2, 3)),
  tier INTEGER CHECK (tier IN (1, 2, 3)),
  PRIMARY KEY (connector_id, name)
);
