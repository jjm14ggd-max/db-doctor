"""The check registry: order, aliases and name resolution."""

from __future__ import annotations

import difflib
from typing import Dict, Iterable, List, Sequence

from db_doctor.checks.base import Check
from db_doctor.checks.bloat import BloatCheck
from db_doctor.checks.cache import CacheCheck
from db_doctor.checks.indexes import IndexesCheck
from db_doctor.checks.locks import LocksCheck
from db_doctor.checks.seqscan import SeqScanCheck
from db_doctor.checks.transactions import TransactionsCheck
from db_doctor.errors import ConfigError

CHECKS: List[Check] = [
    LocksCheck(),
    TransactionsCheck(),
    IndexesCheck(),
    BloatCheck(),
    CacheCheck(),
    SeqScanCheck(),
]

BY_KEY: Dict[str, Check] = {check.key: check for check in CHECKS}
ORDER: List[str] = [check.key for check in CHECKS]

ALIASES = {
    "lock": "locks",
    "blocking": "locks",
    "blocks": "locks",
    "xact": "transactions",
    "transaction": "transactions",
    "long-transactions": "transactions",
    "idle": "transactions",
    "index": "indexes",
    "unused-indexes": "indexes",
    "fragmentation": "bloat",
    "vacuum": "bloat",
    "buffer": "cache",
    "connections": "cache",
    "seq-scan": "seqscan",
    "seqscan": "seqscan",
    "fullscan": "seqscan",
}

ALWAYS_AVAILABLE = tuple(ORDER)


def resolve(names: Iterable[str] | None) -> List[Check]:
    """Turn user input (``None``, ``all``, ``locks,indexes``) into checks."""
    if names is None:
        return list(CHECKS)
    requested: List[str] = []
    for raw in names:
        for part in str(raw).replace(" ", "").split(","):
            if part:
                requested.append(part.lower())
    if not requested or "all" in requested:
        return list(CHECKS)

    resolved: List[Check] = []
    unknown: List[str] = []
    for name in requested:
        key = ALIASES.get(name, name)
        check = BY_KEY.get(key)
        if check is None:
            unknown.append(name)
        elif check not in resolved:
            resolved.append(check)
    if unknown:
        suggestion = difflib.get_close_matches(unknown[0], ORDER, n=1)
        hint = f" Did you mean {suggestion[0]!r}?" if suggestion else ""
        raise ConfigError(
            f"unknown check {unknown[0]!r};{hint} Available: {', '.join(ORDER)} (or 'all')."
        )
    return resolved


def keys() -> Sequence[str]:
    return tuple(ORDER)


def describe() -> str:
    """Rows for --list-checks."""
    widths = max(len(check.key) for check in CHECKS)
    lines = []
    for check in CHECKS:
        lines.append(f"{check.key.ljust(widths)}  {check.title}")
        lines.append(f"{' ' * widths}  {check.purpose}")
    return "\n".join(lines)
