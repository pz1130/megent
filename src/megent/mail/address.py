"""Derive a mailbox's From / Message-ID email address from account settings."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_IMAP_PREFIXES = ("imap.", "imap4.", "mail.")


def sender_address(fields: Mapping[str, Any]) -> str:
    """Return lowercased sender address from account fields.

    Uses ``address`` if set, else ``username`` if it contains ``@``,
    else ``username@<domain>`` derived from ``imap_host`` without common prefixes.
    """
    addr = (fields.get("address") or "").strip()
    if addr:
        return addr.lower()
    username = (fields.get("username") or "").strip()
    if "@" in username:
        return username.lower()
    host = (fields.get("imap_host") or "").strip().lower()
    for prefix in _IMAP_PREFIXES:
        if host.startswith(prefix):
            host = host[len(prefix):]
            break
    return f"{username}@{host}".lower()
