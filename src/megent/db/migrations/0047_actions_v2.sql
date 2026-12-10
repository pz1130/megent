-- Action ledger v2: outbound approval, void, self_done and remedied states plus content/card metadata.
CREATE TABLE actions_v2 (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('mail_save_draft', 'mail_move', 'mail_send', 'mail_trash', 'connector_call', 'file_write')),
  account TEXT NOT NULL,
  target TEXT NOT NULL,
  idem_key TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL CHECK (status IN ('prepared', 'approved', 'sent', 'ok', 'failed', 'unknown',
                                         'void', 'self_done', 'remedied')),
  receipt TEXT,
  attempt INTEGER NOT NULL DEFAULT 0,
  plan_step INTEGER,
  channel TEXT,
  content TEXT,
  content_sha256 TEXT,
  business_sha256 TEXT,
  card_id TEXT,
  sent_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
INSERT INTO actions_v2 (id, task_id, generation, kind, account, target, idem_key, status, receipt, attempt,
                        created_at, updated_at)
  SELECT id, task_id, generation, kind, account, target, idem_key, status, receipt, attempt, created_at, updated_at
  FROM actions;
DROP TABLE actions;
ALTER TABLE actions_v2 RENAME TO actions;
CREATE INDEX actions_unsettled ON actions(task_id, id) WHERE status IN ('prepared', 'approved', 'sent');
CREATE INDEX actions_outbound ON actions(sent_at) WHERE kind IN ('mail_send', 'mail_trash', 'connector_call', 'file_write');
CREATE INDEX actions_business ON actions(kind, business_sha256);
