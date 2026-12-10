-- 0039_habit_observations.sql（Task 28）
CREATE TABLE task_profiles (
  task_id TEXT PRIMARY KEY REFERENCES tasks(id),
  task_type TEXT NOT NULL CHECK (task_type IN ('email', 'message', 'document', 'other')),
  recipient TEXT,                                         -- 收件人或对象（看得见的），没有就 null
  recipient_category TEXT,                                -- 你确认过的类别名，没有就 null
  purpose TEXT,
  language TEXT,                                          -- zh / en / mixed
  template_version TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE habit_observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  drawer TEXT NOT NULL,
  task_id TEXT,
  task_type TEXT NOT NULL,
  recipient_category TEXT,
  recipient TEXT,
  purpose TEXT,
  language TEXT,
  aspect TEXT NOT NULL CHECK (aspect IN ('format', 'length', 'tone', 'wording', 'language', 'content')),
  observed TEXT NOT NULL,                                 -- 观察到的做法（一句话）
  source TEXT NOT NULL CHECK (source IN ('feedback', 'mail_diff', 'file_diff', 'unchanged')),
  source_ref TEXT NOT NULL,                               -- 对话记录编号 / drafts_out.id
  occasion TEXT,                                          -- 哪一次活：task_id 顺着 follows_task 往上到最早那件（接着做的 B 和原来的 A 是同一次）；没有任务的为 null。证据按它数次数（Task 29）
  support_only INTEGER NOT NULL DEFAULT 0,                -- 1：没改就用了，只能支持已有习惯
  supports_habit TEXT,                                    -- 支持的已有习惯（memory_records.id）
  against_habit TEXT,                                     -- 和哪条已有习惯相反
  used_in_card TEXT,                                      -- 已经用在哪张卡上
  template_version TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX habit_obs_ctx ON habit_observations(drawer, task_type, recipient_category, purpose, language, aspect);
-- habits 表也在这里建（Task 28 第 1、3、4 步要把"这个场合下已有的习惯"交给模型，第 2 步要查套用过的习惯）；Task 29 才开始往里写
CREATE TABLE habits (
  record_id TEXT PRIMARY KEY,                             -- memory_records.id，type='habit'
  drawer TEXT NOT NULL,
  task_type TEXT NOT NULL,
  audience TEXT NOT NULL DEFAULT 'all' CHECK (audience IN ('recipient', 'category', 'all')),  -- 只对这个收件人 / 这一类 / 不分对象
  recipient TEXT,                                         -- audience = 'recipient' 时：哪个收件人（小写邮箱或名字）
  recipient_category TEXT,                                -- audience = 'category' 时：哪一类
  purpose TEXT NOT NULL DEFAULT 'other',                  -- megent.habits.scene.PURPOSES 之一
  language TEXT,                                          -- zh / en / mixed；aspect = 'language' 的为 null（不分语言）
  aspect TEXT NOT NULL,
  evidence INTEGER NOT NULL,
  counter_examples INTEGER NOT NULL DEFAULT 0,
  paused INTEGER NOT NULL DEFAULT 0,                      -- 你说"停用这条"
  last_used_at TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX habit_obs_feedback ON habit_observations(source_ref) WHERE source='feedback';
CREATE INDEX habit_obs_task ON habit_observations(task_id);
