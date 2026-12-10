-- 0018_import.sql（阶段 1 Task 21）：首次导入
CREATE TABLE import_runs (
  id TEXT PRIMARY KEY,                     -- im_ + 8 位十六进制
  state TEXT NOT NULL,                     -- 见 Task 21 的状态表
  inventory TEXT NOT NULL,                 -- JSON：盘点清单（Task 18 的 Inventory.to_json）
  selection TEXT,                          -- JSON：你确认的选择（Task 18 的 Selection.to_json）
  estimate TEXT,                           -- JSON：{"input_tokens", "output_tokens", "cost": number | null, "currency"}
  trial_estimate TEXT,
  card_id TEXT,                            -- 当前在等你点的那张卡
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE import_files (
  run_id TEXT NOT NULL REFERENCES import_runs(id),
  rel_path TEXT NOT NULL,
  source_no INTEGER NOT NULL,
  phase TEXT NOT NULL CHECK (phase IN ('trial', 'full')),
  status TEXT NOT NULL CHECK (status IN ('pending', 'parsed', 'extracted', 'failed', 'held_out', 'skipped',
                                         'superseded', 'paused')),
                                           -- superseded：同一组里不是最新的那一版，不提取（Task 21）；paused：见 materials.status
  material_id TEXT,
  error TEXT,
  PRIMARY KEY (run_id, rel_path)
);
CREATE INDEX import_files_status ON import_files(run_id, phase, status);
CREATE TABLE import_chunks (               -- 每份材料怎么分组、每组对哪个提取作业：分一次就存下，恢复时照用，不重新分组、不新建作业
  run_id TEXT NOT NULL REFERENCES import_runs(id),
  material_id TEXT NOT NULL,
  group_no INTEGER NOT NULL,
  chunk_ids TEXT NOT NULL,                 -- JSON 数组：这一组的段落编号
  job_id TEXT NOT NULL,                    -- extraction_jobs.id
  status TEXT NOT NULL CHECK (status IN ('pending', 'done')),
  PRIMARY KEY (run_id, material_id, group_no)
);
CREATE TABLE secret_findings (             -- 材料里的秘密：只记位置和种类
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  loc TEXT NOT NULL,
  kind TEXT NOT NULL,
  at TEXT NOT NULL
);
