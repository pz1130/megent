CREATE TABLE outgoing (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT,
  kind TEXT NOT NULL,
  body TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  outgoing_id INTEGER NOT NULL REFERENCES outgoing(id),
  task_id TEXT,
  channel TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'void')),
  attempts INTEGER NOT NULL DEFAULT 0,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL,
  first_attempt_at REAL,                    -- 第一次真正往外发的时间；有值而 status 还是 pending，就是"结果不明"
  attempt_uuid TEXT,                        -- 现在往对方发用的编号（飞书的 uuid）；第一次往外发时定为 str(id)，只有核对确认"没发出去"后才换
  uuid_issued_at REAL,                      -- 这个编号第一次用来往外发的时间；对方按编号去重的期限从它算起
  sent_payload TEXT,                        -- 第一次往外发之前定下的实际发送内容（JSON，渠道自己定格式）；之后每次重发、超期核对都只用它
  last_error TEXT,
  void_reason TEXT,
  external_id TEXT,                         -- 对方给这条的编号；超期核对时，已经记在某一行上的编号不能再认给别的行
  created_at TEXT NOT NULL,
  sent_at TEXT
);
CREATE INDEX outbox_due ON outbox(channel, status, next_attempt_at);
CREATE INDEX outbox_external ON outbox(channel, external_id);
CREATE TABLE channel_health (
  channel TEXT PRIMARY KEY,
  consecutive_failures INTEGER NOT NULL,    -- 整个渠道不通（断网、飞书故障、还没绑定）连续几次
  next_attempt_at REAL NOT NULL DEFAULT 0,  -- 渠道不通时，整个渠道下次什么时候再试
  last_error TEXT,
  since TEXT
);
