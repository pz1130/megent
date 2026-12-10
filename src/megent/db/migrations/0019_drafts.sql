-- 0019_drafts.sql（阶段 1 Task 22）："关于你"初稿和"我的档案"
CREATE TABLE drafts (
  id TEXT PRIMARY KEY,                     -- d_ + 8 位十六进制
  kind TEXT NOT NULL CHECK (kind IN ('draft', 'profile')),
  run_id TEXT,
  file_path TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('open', 'closing', 'closed')),
                                           -- closing：你点了"看完了"、确认已经记下，后面几步还没做完（启动时补做，Task 23）
  card_id TEXT,
  finish TEXT,                             -- closing 时：{"accepted": n, "guesses": m, "done": ["sketch", "told", "exam"]}
  created_at TEXT NOT NULL
);
CREATE TABLE draft_items (
  draft_id TEXT NOT NULL REFERENCES drafts(id),
  number TEXT NOT NULL,                    -- "3.2"
  record_id TEXT NOT NULL,
  record_version INTEGER NOT NULL,         -- 生成时这条记录的版本；你改回来的文件只对版本没变的条目生效
  text TEXT NOT NULL,                      -- 生成时这一条的文字（核对你改过的文件用）
  PRIMARY KEY (draft_id, number)
);
