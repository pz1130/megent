-- 0006_inbound.sql（Task 21）
CREATE TABLE inbound_seen (
  channel TEXT NOT NULL,
  external_id TEXT NOT NULL,
  task_id TEXT,
  received_at TEXT NOT NULL,
  PRIMARY KEY (channel, external_id)
);
CREATE TABLE stop_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  via TEXT NOT NULL,                        -- 从哪儿发的"停"：feishu / client
  task_ids TEXT NOT NULL,                   -- JSON 数组：这次"停"要停的任务（记下时它们已经在同一事务里转成 CANCELLED）
  feishu_sent_ms INTEGER,                   -- 飞书上的"停"在飞书服务器上的时间（毫秒）；客户端的"停"为空。只和飞书消息的 create_time 比，从不和本机时钟比
  requested_at TEXT NOT NULL,
  finished_at TEXT                          -- 确认清理干净、说了"已全部停下"才写；为空说明清理没做完，重启后补做
);
