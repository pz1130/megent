CREATE TABLE mail_folders (
  account TEXT NOT NULL,
  name TEXT NOT NULL,                                     -- 服务器上的名字（已解码）
  role TEXT NOT NULL CHECK (role IN ('inbox', 'sent', 'drafts', 'archive', 'trash', 'other')),
  uidvalidity INTEGER,
  last_uid INTEGER NOT NULL DEFAULT 0,
  reindex INTEGER NOT NULL DEFAULT 0,                     -- 1：全文索引重建过，下次同步把表里的邮件重新取正文进索引（Task 24）
  PRIMARY KEY (account, name)
);
CREATE TABLE mail_messages (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,                  -- 全文索引的 rowid；也是给 agent 看的邮件编号
  account TEXT NOT NULL,
  folder TEXT NOT NULL,
  uidvalidity INTEGER NOT NULL,                           -- 取这封时文件夹的 UIDVALIDITY；邮箱重建后同一个 uid 可能是另一封（RFC 9051）
  uid INTEGER NOT NULL,
  message_id TEXT,                                        -- 规范化（去掉尖括号、小写）
  in_reply_to TEXT,
  refs TEXT NOT NULL DEFAULT '[]',
  subject TEXT NOT NULL,
  from_addr TEXT NOT NULL,
  to_addrs TEXT NOT NULL,                                 -- JSON 数组
  cc_addrs TEXT NOT NULL DEFAULT '[]',
  sent_at TEXT NOT NULL,                                  -- Date 头换成 UTC
  has_attachments INTEGER NOT NULL DEFAULT 0,
  gone INTEGER NOT NULL DEFAULT 0,                        -- 服务器上已经没了
  synced_at TEXT NOT NULL,
  UNIQUE (account, folder, uidvalidity, uid)              -- 邮件的身份是这四样；只有 uid 不够
);
CREATE INDEX mail_messages_mid ON mail_messages(account, message_id);
CREATE VIRTUAL TABLE mail_fts USING fts5(subject, people, body, content='', contentless_delete=1, detail=full,
                                         tokenize='porter unicode61');
INSERT INTO mail_fts(mail_fts, rank) VALUES ('secure-delete', 1);

-- A reused account name must not expose another mailbox's cached messages.
CREATE TABLE mail_cache_accounts (
  account TEXT PRIMARY KEY,
  identity TEXT NOT NULL
);
