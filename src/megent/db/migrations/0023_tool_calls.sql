-- 0023_tool_calls.sql（Task 4）
CREATE TABLE tool_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,                   -- 交付里引用的"记录编号"
  task_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  call_id TEXT NOT NULL,                                  -- 模型给的工具调用编号
  tool TEXT NOT NULL,
  args_hash TEXT NOT NULL,                                -- sha256(规范化的参数 JSON)
  outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'error', 'bad_args', 'not_open', 'refused', 'pending', 'running')),
                                                          -- pending：命令转了后台还没结束（Task 18），交付里不能当"已核实"的依据
                                                          -- running：服务端工具执行前先占的编号（Task 7），执行完改成真的结果；被停、被取消、崩溃留下的删掉
  exit_code INTEGER,                                      -- 只有 Bash 有
  files_changed TEXT NOT NULL DEFAULT '[]',               -- 工作目录里变了的文件（相对路径）
  produced INTEGER NOT NULL DEFAULT 0,                    -- 1：产出了新文件或新草稿（卡住检测用）
  plan_done INTEGER,                                      -- 记这一笔时计划里勾了几步（卡住检测用；没有计划就是 null）
  entry_id INTEGER,                                       -- 对话历史里那条 TOOL_RESULT
  started_at TEXT NOT NULL,
  ended_at TEXT NOT NULL
);
CREATE INDEX tool_calls_task ON tool_calls(task_id, id);
