-- 65：思考、思考强度、记忆搜索。任务创建时按当时设置定下来，之后不变。
ALTER TABLE tasks ADD COLUMN thinking TEXT NOT NULL DEFAULT 'on' CHECK (thinking IN ('on', 'off'));
ALTER TABLE tasks ADD COLUMN effort TEXT NOT NULL DEFAULT 'medium' CHECK (effort IN ('low', 'medium', 'high'));
ALTER TABLE tasks ADD COLUMN memory_search TEXT NOT NULL DEFAULT 'auto' CHECK (memory_search IN ('auto', 'on', 'off'));
