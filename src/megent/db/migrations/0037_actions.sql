CREATE TABLE actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('mail_save_draft', 'mail_move')),
  account TEXT NOT NULL,
  target TEXT NOT NULL,                                   -- JSON：要做什么（不含正文；正文只存哈希）
  idem_key TEXT NOT NULL UNIQUE,                          -- 存草稿："draft:" + 内容哈希（同一个任务、账户、收件人、主题、正文、回复对象）；移动：move:<task_id>:<account>:<message_id 或 seq>:<目标文件夹>
                                                          -- 存草稿的 Message-ID 放在 target.message_id（norm_mid 后的：小写、不带尖括号），重试时接着用、写回信头时加上尖括号
  status TEXT NOT NULL CHECK (status IN ('prepared', 'sent', 'ok', 'failed', 'unknown')),
  receipt TEXT,
  attempt INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX actions_unsettled ON actions(task_id, id) WHERE status IN ('prepared', 'sent');
