-- 0044_prompts.sql：用户在 App 里改过的提示（设计 2026-11-20）。行只加不改。
CREATE TABLE prompt_texts (
  item_id TEXT NOT NULL,                 -- catalog 里的 id，例如 bg.route、task.note.nudge
  version TEXT NOT NULL,                 -- <默认版本>.u<n>
  base_default TEXT NOT NULL,            -- 在哪份默认上改的，例如 route-1、stage2-1
  parts TEXT NOT NULL,                   -- JSON：{"system": …, "user": …} 或 {"text": …}
  created_at TEXT NOT NULL,
  PRIMARY KEY (item_id, version)
);
CREATE TABLE prompt_active (               -- 只放 bg / other 类；没有行 = 用默认
  item_id TEXT PRIMARY KEY,
  version TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE TABLE prompt_sets (                 -- 主提示的整套版本；程序自带的（stage0-1/stage1-1/stage2-1）不在这里
  version TEXT PRIMARY KEY,              -- 例如 stage2-1.u3
  base_default TEXT NOT NULL,            -- 例如 stage2-1
  items TEXT NOT NULL,                   -- JSON：{item_id: 单条版本}；不在里面的用 base_default 的默认
  created_at TEXT NOT NULL
);
CREATE TABLE prompt_events (               -- 启动时发现用户的改动和新默认不兼容、已停用
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL,
  version TEXT NOT NULL,                 -- 被停用的单条版本
  kind TEXT NOT NULL CHECK (kind IN ('incompatible')),
  at TEXT NOT NULL,
  seen INTEGER NOT NULL DEFAULT 0        --用户存或切换这一条以后置 1
);
