ALTER TABLE outbox ADD COLUMN hold_until REAL;
ALTER TABLE outgoing ADD COLUMN schedule_id TEXT;
ALTER TABLE outgoing ADD COLUMN push_after REAL;
ALTER TABLE outgoing ADD COLUMN push_resolved INTEGER NOT NULL DEFAULT 0;
CREATE INDEX outgoing_deferred_push ON outgoing (id) WHERE push_after IS NOT NULL;
