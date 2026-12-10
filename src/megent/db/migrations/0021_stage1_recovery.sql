ALTER TABLE routed_ops ADD COLUMN sent_at REAL;
ALTER TABLE routed_ops ADD COLUMN feishu_ms INTEGER;
ALTER TABLE drafts ADD COLUMN op_ref TEXT;
CREATE UNIQUE INDEX drafts_op_ref ON drafts(op_ref) WHERE op_ref IS NOT NULL;
-- The feedback text is already in the redacted history entry.
UPDATE routed_ops SET groups=json_remove(groups, '$.rest') WHERE kind='wrong';
UPDATE routed_ops SET groups='{}' WHERE entry_id IN (SELECT id FROM entries WHERE deleted=1);

ALTER TABLE questions ADD COLUMN record_ids TEXT NOT NULL DEFAULT '[]';
ALTER TABLE questions ADD COLUMN material_ids TEXT NOT NULL DEFAULT '[]';
ALTER TABLE questions ADD COLUMN outgoing_id INTEGER;
ALTER TABLE questions ADD COLUMN question_ids TEXT NOT NULL DEFAULT '[]';

ALTER TABLE exam_runs ADD COLUMN item_ids TEXT;
ALTER TABLE exam_runs ADD COLUMN purpose TEXT;
ALTER TABLE exam_answers ADD COLUMN draft_epoch INTEGER;
ALTER TABLE exam_items ADD COLUMN source_date TEXT;
UPDATE extraction_jobs SET kind='copyme' WHERE kind='task' AND ref GLOB 'exam_tell:*';
UPDATE exam_items SET source_date=(
  SELECT COALESCE(json_extract(m.meta, '$.modified'), json_extract(m.meta, '$.email.date'))
  FROM materials m WHERE m.id=exam_items.material_id
) WHERE status='active';

CREATE TABLE forgotten_exports (
  path TEXT PRIMARY KEY
);

-- Recover local cleanup after a crash between scrubbing the message and unlinking the file.
INSERT OR IGNORE INTO forgotten_exports(path)
SELECT d.file_path FROM drafts d WHERE NOT EXISTS (
  SELECT 1 FROM outgoing o WHERE o.kind='file' AND json_extract(o.body,'$.path')=d.file_path
);
