-- 0031_jobs.sql（Task 18）
-- 编号按任务各自从 j1 起，所以主键是 (task_id, id)；附录 B 写的 id 单独做主键，第二个任务的 j1 会撞上
CREATE TABLE bg_jobs (
  id TEXT NOT NULL,                                       -- "j" + 递增数字，按任务各自编号：j1、j2……
  task_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  tool_call_id INTEGER,
  status TEXT NOT NULL CHECK (status IN ('running', 'done', 'stopped', 'lost')),
  exit_code INTEGER,
  output_path TEXT NOT NULL,                              -- 任务目录 jobs/ 下的文件
  started_at TEXT NOT NULL,
  ended_at TEXT,
  PRIMARY KEY (task_id, id)
);
