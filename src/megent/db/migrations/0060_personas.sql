CREATE TABLE personas (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  about TEXT NOT NULL DEFAULT '',
  position INTEGER NOT NULL,
  share_work INTEGER NOT NULL DEFAULT 0 CHECK (share_work IN (0, 1)),
  created_at TEXT NOT NULL,
  deleted_at TEXT
);

INSERT INTO personas (id, name, about, position, share_work, created_at, deleted_at)
VALUES ('pe_me', '你', '', 0, 0, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), NULL);

ALTER TABLE memory_records ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX memory_records_persona ON memory_records(persona_id);

ALTER TABLE ask_items ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX ask_items_persona ON ask_items(persona_id);

ALTER TABLE sketch_lines ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX sketch_lines_persona ON sketch_lines(persona_id);

ALTER TABLE work_notes ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX work_notes_persona ON work_notes(persona_id);

ALTER TABLE task_summaries ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX task_summaries_persona ON task_summaries(persona_id);

ALTER TABLE habits ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX habits_persona ON habits(persona_id);

ALTER TABLE habit_observations ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX habit_observations_persona ON habit_observations(persona_id);

ALTER TABLE habit_blocks ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX habit_blocks_persona ON habit_blocks(persona_id);

ALTER TABLE materials ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX materials_persona ON materials(persona_id);

ALTER TABLE import_runs ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX import_runs_persona ON import_runs(persona_id);

ALTER TABLE tasks ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX tasks_persona ON tasks(persona_id);

ALTER TABLE copyme_state ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX copyme_state_persona ON copyme_state(persona_id);

ALTER TABLE copyme_turns ADD COLUMN persona_id TEXT NOT NULL DEFAULT 'pe_me';
CREATE INDEX copyme_turns_persona ON copyme_turns(persona_id);

CREATE TABLE copyme_sessions (
  owner TEXT PRIMARY KEY,
  persona_id TEXT NOT NULL,
  started_at TEXT NOT NULL
);

INSERT OR IGNORE INTO copyme_sessions (owner, persona_id, started_at)
SELECT task_id, 'pe_me', MIN(created_at)
FROM sessions
WHERE kind = 'copy_me'
GROUP BY task_id;
