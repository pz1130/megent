-- 0028_budget.sql（Task 14）
ALTER TABLE model_calls ADD COLUMN task_id TEXT;
ALTER TABLE model_calls ADD COLUMN cost REAL;
ALTER TABLE model_calls ADD COLUMN currency TEXT;
ALTER TABLE model_calls ADD COLUMN estimated INTEGER NOT NULL DEFAULT 0;   -- 1：没填单价，按保守价算
CREATE TABLE model_reservations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT NOT NULL,                                    -- "task:<id>" 或 "bg:<job>"
  amount REAL NOT NULL,
  currency TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('held', 'settled', 'released')),
  month TEXT NOT NULL,                                    -- "2026-11"（本机时区）
  created_at TEXT NOT NULL,
  dispatched_at TEXT,                                     -- 请求真正发给供应商的时间；为空 = 还没发
  closed_at TEXT,
  closed_reason TEXT                                      -- crash_before_dispatch / crash_unknown（启动收尾时写）；cancelled_before_dispatch / cancelled_unknown（请求被取消时写）
);
CREATE INDEX model_reservations_open ON model_reservations(status, month);
CREATE TABLE budget_notices (month TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('warn', 'exhausted')),
                             at TEXT NOT NULL, PRIMARY KEY (month, kind));
