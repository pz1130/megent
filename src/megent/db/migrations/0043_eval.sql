CREATE TABLE rollouts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('prompt', 'work_model', 'background_model')),
  current TEXT NOT NULL,                                  -- 现在用的：提示版本，或 "<provider>/<model>"
  candidate TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('estimating', 'running', 'waiting_you', 'applied', 'kept', 'failed', 'superseded')),
                                                          -- superseded：评测还没定，你又选了另一个模型，这次作废（Task 35）
  current_runs TEXT NOT NULL DEFAULT '[]',
  candidate_run TEXT,
  worse TEXT NOT NULL DEFAULT '[]',                       -- [[指标, 当前, 新]]
  blind_cards TEXT NOT NULL DEFAULT '[]',
  outgoing_id INTEGER,
  estimate_card_id TEXT,
  told_in_delivery INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  decided_at TEXT
);
CREATE TABLE bg_samples (                                 -- Task 35：换后台模型时让新模型重做的真实后台活
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  template_version TEXT NOT NULL,
  system TEXT NOT NULL,                                   -- 已脱敏、真正发出去的文字
  user TEXT NOT NULL,
  schema TEXT NOT NULL,                                   -- 这次调用的 JSON Schema
  at TEXT NOT NULL
);
CREATE INDEX bg_samples_tpl ON bg_samples(template_version, at);
-- forget_epoch 不在这里建：阶段 1 的 0013_extraction.sql 已经建好并初始化，计数接着用；
-- 加一也只由阶段 1 的 Forgetter._apply 做（每一行忘掉一次），阶段 2 的代码只读不加
CREATE TABLE lookup_watch (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  model TEXT NOT NULL,                                    -- 换上的干活模型
  previous TEXT NOT NULL,
  started_at TEXT NOT NULL,
  started_task_rowid INTEGER NOT NULL DEFAULT 0,
  baseline_ratio REAL,
  new_ratio REAL,
  decided TEXT CHECK (decided IN ('lookup_first', 'unchanged')),
  told_in_delivery INTEGER NOT NULL DEFAULT 0
);
