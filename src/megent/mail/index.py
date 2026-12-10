"""Mailbox-scoped lookup in the local contentless email index."""
from __future__ import annotations

import hashlib
import json
import sqlite3

from megent.search.fts import FtsTable
from megent.search.tokenize import build_match
from megent.settings import Settings


def mailbox_identity(fields: dict) -> str:
    data = (fields["imap_host"].casefold(), fields["imap_port"], fields["username"])
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


class MailIndex:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.fts = FtsTable(conn, "mail_fts", ("subject", "people", "body"))

    def add(self, seq: int, subject: str, people: str, body: str) -> None:
        self.fts.upsert(seq, subject, people, body)

    def remove(self, seq: int) -> None:
        self.fts.delete(seq)

    def search(self, accounts: list[str], queries: list[str], roles: list[str] | None,
               since: str | None, until: str | None, from_addr: str | None,
               exclude_mids: set[str], limit: int = 10) -> list[int]:
        match = build_match(queries)
        if not accounts or not match or limit <= 0:
            return []
        requested = set(accounts)
        bindings = {fields["name"]: mailbox_identity(fields)
                    for fields in Settings(self.conn).get("mail.accounts") if fields["name"] in requested}
        if not bindings:
            return []
        clauses = ["mail_fts MATCH ?", "m.gone=0"]
        params = [json.dumps(bindings), match]
        if roles:
            clauses.append("f.role IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(roles))
        if since:
            clauses.append("m.sent_at >= ?")
            params.append(since)
        if until:
            # An ISO calendar date includes the whole day.
            clauses.append("substr(m.sent_at,1,10) <= ?" if len(until) == 10 else "m.sent_at <= ?")
            params.append(until)
        if from_addr:
            clauses.append("m.from_addr = ?")
            params.append(from_addr.strip().lower())
        if exclude_mids:
            clauses.append("NOT EXISTS (SELECT 1 FROM json_each(?) AS x WHERE x.value=m.message_id)")
            params.append(json.dumps(sorted(exclude_mids)))
        where = " AND ".join(clauses)
        return [row[0] for row in self.conn.execute(
            "SELECT m.seq FROM mail_fts JOIN mail_messages AS m ON m.seq=mail_fts.rowid "
            "JOIN mail_folders AS f ON f.account=m.account AND f.name=m.folder "
            "JOIN mail_cache_accounts AS c ON c.account=m.account "
            "JOIN json_each(?) AS active ON active.key=c.account AND active.value=c.identity "
            f"WHERE {where} ORDER BY bm25(mail_fts),m.seq DESC LIMIT ?",
            (*params, limit),
        )]
