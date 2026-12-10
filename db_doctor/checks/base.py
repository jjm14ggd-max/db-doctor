"""Check base class and the small helpers every check shares."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Sequence, Tuple

from db_doctor.errors import QueryFailed
from db_doctor.models import (
    SEVERITY_CRITICAL,
    SEVERITY_INFO,
    SEVERITY_NOTICE,
    SEVERITY_RANK,
    SEVERITY_WARNING,
    CheckResult,
    Context,
    Finding,
    QuerySpec,
)

Rows = Dict[str, List[Dict[str, Any]]]


class Check:
    """One diagnostic area: a set of SELECTs plus the logic that judges them."""

    key: str = ""
    title: str = ""
    purpose: str = ""
    engines: Sequence[str] = ("postgres", "mysql")

    # ------------------------------------------------------------------ queries
    def queries(self, ctx: Context) -> List[QuerySpec]:
        raise NotImplementedError

    def supports(self, engine: str) -> bool:
        return engine in self.engines

    # ------------------------------------------------------------------ analysis
    def analyze(self, rows: Rows, ctx: Context) -> Tuple[List[Finding], Dict[str, Any]]:
        raise NotImplementedError

    # --------------------------------------------------------------------- run
    def run(self, conn: Any, ctx: Context) -> CheckResult:
        started = time.perf_counter()
        queries = self.queries(ctx)
        rows: Rows = {}
        errors: List[str] = []
        row_counts: Dict[str, int] = {}

        for query in queries:
            try:
                data = conn.execute(query.sql)
                rows[query.key] = data
                row_counts[query.key] = len(data)
            except QueryFailed as exc:
                rows[query.key] = []
                row_counts[query.key] = 0
                errors.append(f"{query.key}: {exc}")

        try:
            findings, metrics = self.analyze(rows, ctx)
        except Exception as exc:  # noqa: BLE001 - never lose the rest of the report
            rows = rows or {}
            findings, metrics = [], {}
            errors.append(f"analysis: {exc.__class__.__name__}: {exc}")

        status = "ok"
        if errors:
            status = "error"
        elif findings:
            worst = min(
                (f.severity for f in findings),
                key=lambda severity: SEVERITY_RANK.get(severity, 9),
            )
            status = worst if worst in (SEVERITY_CRITICAL, SEVERITY_WARNING, SEVERITY_NOTICE) else "ok"

        return CheckResult(
            key=self.key,
            title=self.title,
            purpose=self.purpose,
            status=status,
            findings=findings,
            metrics=metrics,
            row_counts=row_counts,
            duration_ms=(time.perf_counter() - started) * 1000,
            error="; ".join(errors) if errors else None,
            queries=queries,
        )


# --------------------------------------------------------------------------- helpers
def severity_rank(severity: str) -> int:
    return SEVERITY_RANK.get(severity, 9)


def escalate(base: str, level: int) -> str:
    """Raise a severity by `level` steps towards critical."""
    ladder = [SEVERITY_CRITICAL, SEVERITY_WARNING, SEVERITY_NOTICE, SEVERITY_INFO]
    try:
        index = ladder.index(base)
    except ValueError:
        return base
    return ladder[max(0, index - max(0, level))]


def value(row: Dict[str, Any], key: str, default: Any = None) -> Any:
    """Fetch a column that may be absent for one engine."""
    if key in row and row[key] is not None:
        return row[key]
    return default


def number(row: Dict[str, Any], key: str, default: float = 0.0) -> float:
    raw = value(row, key, default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def integer(row: Dict[str, Any], key: str, default: int = 0) -> int:
    raw = value(row, key, default)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def text(row: Dict[str, Any], key: str, default: str = "") -> str:
    raw = value(row, key, default)
    return "" if raw is None else str(raw)
