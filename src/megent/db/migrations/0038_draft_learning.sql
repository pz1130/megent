-- 0038_draft_learning.sql（Task 26）
CREATE TABLE drafts_out (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('mail', 'file')),
  task_id TEXT NOT NULL,
  drawer TEXT NOT NULL,
  account TEXT,                                           -- mail
  message_id TEXT,                                        -- mail：我们存草稿时生成的
  in_reply_to TEXT,                                       -- mail：回的是哪封
  to_addrs TEXT NOT NULL DEFAULT '[]',
  subject TEXT,
  file_name TEXT,                                         -- file：交付的文件名
  fingerprint TEXT NOT NULL,                              -- 我们那版正文的 sha256
  body TEXT NOT NULL,                                     -- 我们那版正文（已脱敏），比完就清空
  status TEXT NOT NULL CHECK (status IN ('waiting', 'compared', 'unchanged', 'expired', 'superseded', 'ambiguous')),  -- 后两样不当证据
  final_ref TEXT,                                         -- 你那一版：mail_messages.seq 或对话记录编号
  final_body TEXT,                                        -- 你那一版的正文（已脱敏），Task 28 记完观察就清空
  observed INTEGER NOT NULL DEFAULT 0,                    -- 1：Task 28 已经记过观察
  created_at TEXT NOT NULL,
  closed_at TEXT
);
CREATE INDEX drafts_out_waiting ON drafts_out(status, kind);
CREATE TABLE file_returns (                               -- 你发回文件的比对待办（Task 26）：和建接着做的新任务同一个事务登记
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch INTEGER NOT NULL,                                 -- 同一次一起收到的文件同一批（一批里做"一对一"配对）
  followed_task TEXT NOT NULL,                            -- 跟着的那个任务（交付了草稿的）
  new_task TEXT NOT NULL,
  orig_name TEXT NOT NULL,                                -- 你发来时的文件名
  landed_name TEXT NOT NULL,                              -- 落进新任务工作目录的文件名（可能改成 "名 (2).扩展名"）
  sha256 TEXT NOT NULL,                                   -- 收到那一刻的指纹；内容在 returned_root/<前两位>/<sha256>/<文件名>，只读
  status TEXT NOT NULL CHECK (status IN ('pending', 'done', 'failed')),
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  done_at TEXT
);
CREATE INDEX file_returns_pending ON file_returns(status, batch);
