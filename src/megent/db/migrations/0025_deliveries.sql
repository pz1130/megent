-- 0025_deliveries.sql（Task 9）
CREATE TABLE deliveries (
  task_id TEXT PRIMARY KEY REFERENCES tasks(id),
  verified TEXT NOT NULL,                                 -- [{"text", "records": [int]}]，核对后的
  unverified TEXT NOT NULL,                               -- [{"text", "why"}]，why 是附录 H 的理由码或 null
  not_done TEXT NOT NULL,                                 -- [{"text", "reason"}]
  files TEXT NOT NULL,                                    -- [{"path": 工作目录里的相对路径, "fingerprint": sha256, "stored": 定稿副本的绝对路径}]
  nothing_to_do TEXT,
  outgoing_id INTEGER,
  created_at TEXT NOT NULL
);
