-- 64：极速模式。任务创建时按 tasks.fast_mode 定下来，之后不变。
ALTER TABLE tasks ADD COLUMN mode TEXT NOT NULL DEFAULT 'normal' CHECK (mode IN ('normal', 'fast'));
