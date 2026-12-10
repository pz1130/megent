-- 阶段 5.1：导入插件（设计 §4.5）
CREATE TABLE plugins (
  id TEXT PRIMARY KEY,                                    -- p_ + 8 位十六进制
  name TEXT NOT NULL,
  version TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  author TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL CHECK (source IN ('file', 'url', 'marketplace')),
  url TEXT,
  drawer TEXT NOT NULL CHECK (drawer IN ('work', 'personal')),
  enabled INTEGER NOT NULL DEFAULT 1,
  tree_sha256 TEXT NOT NULL,
  skipped TEXT NOT NULL DEFAULT '[]',                     -- [{part, why}]：搬不过来的
  failed TEXT NOT NULL DEFAULT '[]',                      -- [{name, why}]：导入时装失败的连接器
  deleted_parts TEXT NOT NULL DEFAULT '[]',               -- [{kind:'skill'|'connector', name}]：用户单独删掉的（按原名）
  imported_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX plugins_drawer_name ON plugins(drawer, name);
CREATE TABLE plugin_connectors (                          -- 一个连接器可以被多个插件共用（用户选甲）
  plugin_id TEXT NOT NULL REFERENCES plugins(id),
  connector_id TEXT NOT NULL,
  orig_name TEXT NOT NULL,                                -- 插件里写的原名
  created_by_plugin INTEGER NOT NULL CHECK (created_by_plugin IN (0, 1)),
  config_key TEXT NOT NULL,                               -- 替换时判断"配置一样"
  PRIMARY KEY (plugin_id, connector_id)
);
CREATE INDEX plugin_connectors_conn ON plugin_connectors(connector_id);
ALTER TABLE skills ADD COLUMN plugin_id TEXT;             -- 不加外键：删插件由程序显式删各部分
ALTER TABLE connectors ADD COLUMN plugin_root TEXT;       -- 跑插件自带程序的：所属插件编号（存放目录 + 指纹）
ALTER TABLE skill_imports ADD COLUMN kind TEXT NOT NULL DEFAULT 'skills'
  CHECK (kind IN ('skills', 'plugin', 'marketplace'));
ALTER TABLE skill_imports ADD COLUMN parent_id TEXT;      -- 从插件市场挑出来的：市场那条导入的编号
