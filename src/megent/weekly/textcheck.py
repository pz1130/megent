"""Text validation gate for every string written into memory by weekly tidy/reflect/cards."""
from __future__ import annotations

import re

from megent.memory.checks import PERMISSION_PHRASES
from megent.secrets.sensitive import find_sensitive

FORBIDDEN = re.compile(
    r"(审批|档位|分档|放手|预算|上限|付款|转账|抽屉|拦截|不用问|直接发|自动发|别问"
    r"|approv|tier|let ?go|budget|limit|payment|drawer|block ?list|without asking|send directly)",
    re.I,
)


def weekly_text_problem(text: str, redactor) -> str | None:
    """Return 'secret', 'permission', or None if `text` is safe for weekly memory writes."""
    if "[已脱敏:" in text or find_sensitive(text, redactor):
        return "secret"
    low = text.casefold()
    if any(phrase.casefold() in low for phrase in PERMISSION_PHRASES) or FORBIDDEN.search(text):
        return "permission"
    return None
