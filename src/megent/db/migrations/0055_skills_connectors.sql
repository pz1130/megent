-- 阶段 5：连接器扩展（设计 §4.6）
ALTER TABLE connectors ADD COLUMN kind TEXT NOT NULL DEFAULT 'local_managed'
  CHECK (kind IN ('local_managed', 'local_command', 'remote'));
ALTER TABLE connectors ADD COLUMN added_by TEXT NOT NULL DEFAULT 'agent' CHECK (added_by IN ('user', 'agent'));
ALTER TABLE connectors ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;
ALTER TABLE connectors ADD COLUMN url TEXT;                               -- 远程：带 ${secret:…} 引用的网址
ALTER TABLE connectors ADD COLUMN auth TEXT NOT NULL DEFAULT 'none' CHECK (auth IN ('none', 'token', 'oauth'));
ALTER TABLE connectors ADD COLUMN origin TEXT NOT NULL DEFAULT 'registry' CHECK (origin IN ('registry', 'pasted', 'url'));
ALTER TABLE connectors ADD COLUMN auth_epoch INTEGER NOT NULL DEFAULT 0;  -- 授权代数（设计 §4.3 第 8 条）
ALTER TABLE connectors ADD COLUMN local_ok INTEGER NOT NULL DEFAULT 0;    -- 1：用户亲手填的本机地址（本机例外只给它）
ALTER TABLE connectors ADD COLUMN headers TEXT NOT NULL DEFAULT '[]';     -- 远程固定令牌：[{name, description, required, filled}]
ALTER TABLE connectors ADD COLUMN oauth_meta TEXT;                        -- 非机密：发现结果、client_id、回调端口
ALTER TABLE connectors ADD COLUMN paste_view TEXT;                        -- 粘贴的配置（密钥已换成引用，给界面看）
ALTER TABLE connectors ADD COLUMN last_called_at TEXT;
ALTER TABLE connectors ADD COLUMN last_error TEXT;
ALTER TABLE connectors ADD COLUMN login_notice_at TEXT;                   -- 上次发"要重新登录"的时间
UPDATE connectors SET added_by = 'user' WHERE installed_by_task IS NULL;
ALTER TABLE connector_functions ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;
ALTER TABLE approvals ADD COLUMN scope_epoch INTEGER;                     -- 同意那一刻的授权代数（只有连接器调用用）

CREATE TABLE connector_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  connector_id TEXT NOT NULL,
  at TEXT NOT NULL,
  by TEXT NOT NULL CHECK (by IN ('user', 'agent', 'system')),
  event TEXT NOT NULL CHECK (event IN ('added', 'on', 'off', 'function_on', 'function_off', 'tier',
                                       'tiers_confirmed', 'login', 'logout', 'expired', 'removed', 'error')),
  detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX connector_events_conn ON connector_events(connector_id, id);

-- 交付物格式（设计 §5.2"同类活"）：老任务为 null，不参与计数和取样
ALTER TABLE task_profiles ADD COLUMN deliverable TEXT
  CHECK (deliverable IN ('slides', 'doc', 'sheet', 'email', 'message', 'other'));

-- 技能包（设计 §5.8、§5.9）
CREATE TABLE skills (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,                  -- 全文索引的 rowid
  id TEXT NOT NULL UNIQUE,                                -- s_ + 8 位十六进制
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  origin TEXT NOT NULL CHECK (origin IN ('file', 'url', 'export')),
  origin_url TEXT,
  drawer TEXT NOT NULL CHECK (drawer IN ('work', 'personal')),
  enabled INTEGER NOT NULL DEFAULT 1,
  disabled_reason TEXT CHECK (disabled_reason IN ('user', 'tampered')),
  from_others INTEGER NOT NULL CHECK (from_others IN (0, 1)),
  has_scripts INTEGER NOT NULL,
  script_langs TEXT NOT NULL DEFAULT '[]',
  tree_sha256 TEXT NOT NULL,
  body TEXT NOT NULL,                                     -- SKILL.md 正文的检索列（SkillFind 用）
  export_id TEXT,                                         -- "也给分身用"装上的导出
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  use_count INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX skills_drawer_name ON skills(drawer, name);
CREATE VIRTUAL TABLE skill_fts USING fts5(name, description, body, content='', contentless_delete=1, detail=full,
                                          tokenize='porter unicode61');
INSERT INTO skill_fts(skill_fts, rank) VALUES ('secure-delete', 1);
CREATE TABLE skill_uses (                                 -- 不设外键：删包、替换都不影响已有的行
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  skill_id TEXT NOT NULL,
  tree_sha256 TEXT NOT NULL,
  tool TEXT NOT NULL CHECK (tool IN ('SkillRead', 'SkillCopy')),
  name TEXT NOT NULL,                                     -- 当时的快照，写入后不改
  origin TEXT NOT NULL,
  from_others INTEGER NOT NULL CHECK (from_others IN (0, 1)),
  at TEXT NOT NULL
);
CREATE INDEX skill_uses_task ON skill_uses(task_id);
CREATE TABLE skill_imports (                              -- 待确认的导入
  id TEXT PRIMARY KEY,                                    -- i_ + 8 位十六进制
  source TEXT NOT NULL CHECK (source IN ('file', 'url', 'chat')),
  url TEXT,
  task_id TEXT,                                           -- 对话里发来的：哪个任务的对话
  status TEXT NOT NULL CHECK (status IN ('url_pending', 'fetching', 'ready', 'failed', 'done', 'cancelled')),
  report TEXT NOT NULL DEFAULT '{}',
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE skill_drafts (
  id TEXT PRIMARY KEY,                                    -- d_ + 8 位十六进制
  root_task TEXT NOT NULL,
  task_id TEXT NOT NULL,                                  -- 链上最新的任务
  drawer TEXT NOT NULL CHECK (drawer IN ('work', 'personal')),
  name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK (status IN ('making', 'ready', 'failed', 'exported')),
  from_others INTEGER NOT NULL DEFAULT 0,
  replacements TEXT NOT NULL DEFAULT '[]',                -- [{file, original, placeholder, kind}]：跟草稿一起删
  flagged TEXT NOT NULL DEFAULT '[]',                     -- 模型复查标黄的 [{file, text, why}]
  removed TEXT NOT NULL DEFAULT '[]',                     -- 删掉的授权类句子 [{file, text}]
  dropped_scripts TEXT NOT NULL DEFAULT '[]',
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  expires_at TEXT                                         -- 没导出的 30 天后删；导出过的为 null
);
CREATE TABLE skill_draft_sources (
  draft_id TEXT NOT NULL REFERENCES skill_drafts(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('task', 'entry', 'note', 'habit', 'habit_obs', 'record', 'file')),
  ref TEXT NOT NULL,
  version INTEGER,
  PRIMARY KEY (draft_id, kind, ref)
);
CREATE TABLE skill_exports (
  id TEXT PRIMARY KEY,                                    -- e_ + 8 位十六进制
  draft_id TEXT,                                          -- 内部副本删了以后为 null
  name TEXT NOT NULL,
  drawer TEXT NOT NULL,
  from_others INTEGER NOT NULL,
  exported_at TEXT NOT NULL
);
CREATE TABLE skill_hints (                                -- "可以总结成技能"：同一类活只提一次，说"不用"就不再提
  drawer TEXT NOT NULL,
  task_type TEXT NOT NULL,
  deliverable TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('hinted', 'declined')),
  task_id TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY (drawer, task_type, deliverable)
);
