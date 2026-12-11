"""Mask what must not leave the database.

db-doctor is read-only, but it reads *rows*: query text, user names, client
addresses, literal values inside a slow statement. An MCP tool result is copied
into a model's context and often into a chat log, so the server masks before it
answers:

* e-mail addresses, Korean mobile numbers, resident registration numbers and
  card numbers (Luhn-checked, so an order id is not mangled);
* values of columns whose name says secret (password, token, api_key, ...);
* whole strings are capped, so a 10 MB plan cannot flood the context.

The mask is ``***``. It is deliberately visible: a reader can tell that a value
was removed instead of wondering whether the database is empty.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List

MASK = "***"
MAX_STRING = 4000
MAX_DEPTH = 12

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
RRN_RE = re.compile(r"(?<!\d)\d{6}[-\s]?[1-4]\d{6}(?!\d)")
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?82[-\s]?)?0?1[016789][-\s]?\d{3,4}[-\s]?\d{4}(?!\d)"
)
CARD_SEPARATED_RE = re.compile(r"(?<!\d)\d{4}([ -])\d{4}\1\d{4}\1\d{4}(?!\d)")
CARD_PLAIN_RE = re.compile(r"(?<!\d)\d{16}(?!\d)")

SECRET_COLUMN_HINTS = (
    "password", "passwd", "pwd", "secret", "token", "api_key", "apikey",
    "access_key", "private_key", "authorization", "cookie", "credential",
    "card_number", "cardnumber", "card_no", "cvv", "cvc", "iban",
    "ssn", "rrn", "resident", "jumin", "passport", "license_no",
    "account_number", "account_no", "비밀번호", "주민", "계좌", "카드번호",
)


def luhn_ok(digits: str) -> bool:
    """Card numbers pass Luhn; order ids and timestamps usually do not."""
    if not digits.isdigit() or not 13 <= len(digits) <= 19:
        return False
    total = 0
    reverse = digits[::-1]
    for index, char in enumerate(reverse):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _replace_plain_cards(text: str) -> str:
    def repl(match: re.Match) -> str:
        return MASK if luhn_ok(match.group(0)) else match.group(0)

    return CARD_PLAIN_RE.sub(repl, text)


def mask_text(text: str) -> str:
    """Mask personal identifiers inside one string."""
    if not text:
        return text
    masked = EMAIL_RE.sub(MASK, text)
    masked = RRN_RE.sub(MASK, masked)
    masked = PHONE_RE.sub(MASK, masked)
    masked = CARD_SEPARATED_RE.sub(MASK, masked)
    masked = _replace_plain_cards(masked)
    return masked


def is_secret_column(name: str) -> bool:
    lowered = str(name or "").lower()
    return any(hint in lowered for hint in SECRET_COLUMN_HINTS)


def mask_value(value: Any, key: str = "", depth: int = 0) -> Any:
    """Recursively mask one value; ``key`` is the column or field name."""
    if depth > MAX_DEPTH:
        return MASK
    if key and is_secret_column(key):
        return MASK if value not in (None, "", 0) else value
    if isinstance(value, str):
        text = mask_text(value)
        if len(text) > MAX_STRING:
            text = text[:MAX_STRING] + f"... [{len(text) - MAX_STRING} chars masked]"
        return text
    if isinstance(value, dict):
        return {str(k): mask_value(v, str(k), depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_value(item, key, depth + 1) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return mask_text(str(value))


def mask_rows(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Mask a list of row dicts, keeping column names."""
    return [mask_value(dict(row)) for row in rows]


def mask_obj(value: Any) -> Any:
    """Mask an arbitrary structure (a report dict, a parsed plan)."""
    return mask_value(value)
