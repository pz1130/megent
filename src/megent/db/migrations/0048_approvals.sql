-- Content-bound outbound approvals plus stop-tracking columns on approvals/stop_requests.
CREATE TABLE approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  action_id INTEGER NOT NULL REFERENCES actions(id),
  card_id TEXT NOT NULL,
  binding_sha256 TEXT NOT NULL,
  epoch INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'declined', 'edit', 'void', 'used')),
  void_reason TEXT,
  approved_at TEXT,
  expires_at TEXT,
  decided_via TEXT,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX approvals_open ON approvals(action_id) WHERE status IN ('pending', 'approved');
ALTER TABLE approvals ADD COLUMN stop_requested_at TEXT;
ALTER TABLE stop_requests ADD COLUMN voided_cards TEXT NOT NULL DEFAULT '[]';
ALTER TABLE stop_requests ADD COLUMN voided_actions INTEGER NOT NULL DEFAULT 0;
CREATE INDEX approvals_card ON approvals(card_id);
