CREATE TABLE pkg_cache (
  cache_key TEXT PRIMARY KEY,                             -- "<source>:<规范化的包名>"
  source TEXT NOT NULL CHECK (source IN ('pypi', 'apt', 'npm', 'github')),
  spec TEXT NOT NULL,
  dir TEXT NOT NULL,                                      -- pkg_cache 下的子目录名
  size INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE task_installs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  source TEXT NOT NULL,
  spec TEXT NOT NULL,
  reason TEXT NOT NULL,
  plan_step INTEGER NOT NULL,
  cache_key TEXT NOT NULL,
  ok INTEGER NOT NULL,
  error TEXT,
  reported INTEGER NOT NULL DEFAULT 0,                    -- 1：已经在进度汇报或交付里写过
  created_at TEXT NOT NULL
);
