CREATE TABLE work_notes (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,                  -- 全文索引的 rowid
  id TEXT NOT NULL UNIQUE,                                -- n_ + 12 位十六进制
  drawer TEXT NOT NULL CHECK (drawer IN ('bank', 'personal')),
  topic TEXT NOT NULL,
  content TEXT NOT NULL,
  basis TEXT NOT NULL,                                    -- [tool_calls.id]
  task_id TEXT NOT NULL,                                  -- 写下（或最后改）它的任务
  schedule_id TEXT,
  status TEXT NOT NULL CHECK (status IN ('active', 'void', 'retired', 'deleted')),
  version INTEGER NOT NULL,
  last_used_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX work_notes_drawer ON work_notes(drawer, status);
CREATE VIRTUAL TABLE note_fts USING fts5(topic, content, content='', contentless_delete=1, detail=full,
                                         tokenize='porter unicode61');
INSERT INTO note_fts(note_fts, rank) VALUES ('secure-delete', 1);   -- 同阶段 1 的 0009：secure-delete 不是建表参数，建表后这样设
CREATE TABLE note_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  note_id TEXT NOT NULL,
  kind TEXT NOT NULL,                                     -- written / updated / void / retired / deleted / used
  task_id TEXT,
  at TEXT NOT NULL
);
