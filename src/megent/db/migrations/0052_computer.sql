-- 阶段 4：这台 Mac 的占用、下载记账、点过的按钮
CREATE TABLE computer_hold (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  task_id TEXT,
  drawer TEXT CHECK (drawer IN ('work', 'personal')),
  token TEXT,
  state TEXT NOT NULL DEFAULT 'free' CHECK (state IN ('free', 'held', 'takeover', 'handing_back')),
  since TEXT,
  last_used_at TEXT,
  takeover_at TEXT,
  refusals INTEGER NOT NULL DEFAULT 0
);
INSERT INTO computer_hold (id, state) VALUES (1, 'free');
CREATE TABLE computer_hold_log (            -- 每段占用（含接手、交还中），下载归属按文件出生时间对这张表
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  drawer TEXT NOT NULL CHECK (drawer IN ('work', 'personal')),
  from_ts REAL NOT NULL,                    -- clock() 的秒数
  to_ts REAL                                -- NULL = 还占着
);
CREATE INDEX computer_hold_log_drawer ON computer_hold_log(drawer, from_ts);
CREATE TABLE computer_downloads (
  drawer TEXT NOT NULL CHECK (drawer IN ('work', 'personal')),
  inode INTEGER NOT NULL,
  name TEXT NOT NULL,
  task_id TEXT,
  complete INTEGER NOT NULL DEFAULT 0,
  seen_at TEXT NOT NULL,
  fetched_at TEXT,
  PRIMARY KEY (drawer, inode)
);
CREATE INDEX computer_downloads_task ON computer_downloads(task_id);
CREATE TABLE computer_presses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  app TEXT NOT NULL,
  url TEXT,
  label TEXT NOT NULL,
  action TEXT NOT NULL,
  via TEXT NOT NULL CHECK (via IN ('direct', 'approved')),
  at TEXT NOT NULL
);
CREATE INDEX computer_presses_task ON computer_presses(task_id);
