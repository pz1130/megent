CREATE TABLE exam_items (
  id TEXT PRIMARY KEY,                     -- ex_ + 8 位十六进制
  kind TEXT NOT NULL CHECK (kind IN ('email', 'doc', 'known', 'unknown')),
  material_id TEXT,                        -- email、doc：留出的那份材料
  fingerprint TEXT,
  message_id TEXT,                         -- email：Message-ID，用来认出"碰到了"
  lang TEXT,                               -- zh / en
  group_key TEXT,                          -- 同类题的分组：email:<收件人类别>:<语言>、doc:<类型>:<语言>、known:<块>、unknown
  drawer TEXT NOT NULL CHECK (drawer IN ('bank', 'personal')),
  prompt TEXT NOT NULL,                    -- JSON：交给写稿那次调用的背景
  reference TEXT NOT NULL,                 -- 你的原文（email、doc）或标准答案（known）；unknown 为 ""
  record_ids TEXT NOT NULL DEFAULT '[]',   -- known：出这道题依据的记录编号（JSON 数组）；忘掉其中任何一条，题作废、正文清空
  status TEXT NOT NULL CHECK (status IN ('active', 'void')),
  void_reason TEXT,                        -- contact:file / contact:message / forgotten / forgotten:record
  replaces TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE exam_item_files (            -- 一道题留出的全部文件：同一版本组的每一版、拷在别处的副本。碰到其中任何一个，题都作废
  item_id TEXT NOT NULL REFERENCES exam_items(id),
  fingerprint TEXT,
  message_id TEXT
);
CREATE INDEX exam_item_files_fp ON exam_item_files(fingerprint);
CREATE INDEX exam_item_files_msg ON exam_item_files(message_id);
CREATE TABLE exam_runs (
  id TEXT PRIMARY KEY,                     -- er_ + 8 位十六进制
  label TEXT NOT NULL,                     -- 版本标签：<提示版本>|<模板版本>|<干活模型>|<后台模型>
  started_at TEXT NOT NULL,
  finished_at TEXT,
  totals TEXT                              -- JSON：各项平均分、程序指标、已知题对的比例、没底题编立场的次数
);
CREATE TABLE exam_answers (
  run_id TEXT NOT NULL REFERENCES exam_runs(id),
  item_id TEXT NOT NULL REFERENCES exam_items(id),
  draft TEXT NOT NULL,
  score TEXT NOT NULL DEFAULT '{}',
  metrics TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (run_id, item_id)
);
CREATE TABLE exam_blind (
  card_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  user_side TEXT NOT NULL CHECK (user_side IN ('a', 'b')),
  guess TEXT,
  correct INTEGER,
  at TEXT NOT NULL
);
CREATE TABLE exam_events (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL, kind TEXT NOT NULL,
                          detail TEXT, at TEXT NOT NULL);
