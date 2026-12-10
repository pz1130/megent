CREATE TABLE schedules (
  id TEXT PRIMARY KEY,                                    -- sc_ + 8 位十六进制
  drawer TEXT NOT NULL CHECK (drawer IN ('bank', 'personal')),
  text TEXT NOT NULL,                                     -- 你的原话（已脱敏）
  task_text TEXT NOT NULL,                                -- 每次到点要做的事（模型从原话里摘出来的）
  kind TEXT NOT NULL CHECK (kind IN ('task', 'reminder')),
  rule TEXT NOT NULL,                                     -- 附录 E.4 的规则 JSON
  status TEXT NOT NULL CHECK (status IN ('pending', 'active', 'paused', 'deleted', 'declined', 'finished', 'expired', 'merged', 'superseded')),
                                                          -- finished：一次性的跑完了（或错过了）；expired：一次性的，确认时或暂停后恢复时时间已经过了；
                                                          -- merged："改"的提议确认了，内容已经写回原来那一行；superseded："改"的提议作废了（同一版本的另一张改的卡先确认了，或原来的删了）
  est_run REAL,
  est_month REAL,
  est_currency TEXT,
  est_estimated INTEGER NOT NULL DEFAULT 1,
  next_due_at REAL,
  created_entry_id INTEGER NOT NULL,                      -- 你说那句话的对话记录
  card_id TEXT,
  replaces TEXT,                                          -- "改"的提议：要改的是哪个定时任务（确认后改的是那一行本身，编号不变）
  rev INTEGER NOT NULL DEFAULT 0,                         -- 定时任务的版本：每确认一次"改"加一
  base_rev INTEGER,                                       -- "改"的提议：出卡时原来那个的 rev；确认时对不上就作废
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE schedule_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  schedule_id TEXT NOT NULL REFERENCES schedules(id),
  due_at REAL NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('started', 'reminded', 'missed', 'skipped_overlap')),
  task_id TEXT,
  told INTEGER NOT NULL DEFAULT 0,                        -- 错过、跳过的已经告诉过你
  at TEXT NOT NULL,
  UNIQUE (schedule_id, due_at)
);
