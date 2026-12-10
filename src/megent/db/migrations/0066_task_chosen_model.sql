-- 66：发送框选的模型。任务创建时按当时的选择记下，之后不变；都为空 = 跟随设置里的干活模型。
ALTER TABLE tasks ADD COLUMN chosen_provider TEXT;
ALTER TABLE tasks ADD COLUMN chosen_model TEXT;
