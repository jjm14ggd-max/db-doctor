"""Value objects passed between the engine, the checks and the renderers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

SEVERITY_CRITICAL = "critical"
SEVERITY_WARNING = "warning"
SEVERITY_NOTICE = "notice"
SEVERITY_INFO = "info"

SEVERITY_RANK = {
    SEVERITY_CRITICAL: 0,
    SEVERITY_WARNING: 1,
    SEVERITY_NOTICE: 2,
    SEVERITY_INFO: 3,
}

SEVERITY_LABEL = {
    SEVERITY_CRITICAL: "CRITICAL",
    SEVERITY_WARNING: "WARNING",
    SEVERITY_NOTICE: "NOTICE",
    SEVERITY_INFO: "INFO",
}

# Points removed from the 100-point score for each finding.
SEVERITY_PENALTY = {
    SEVERITY_CRITICAL: 20,
    SEVERITY_WARNING: 8,
    SEVERITY_NOTICE: 2,
    SEVERITY_INFO: 0,
}


@dataclass(frozen=True)
class QuerySpec:
    """One diagnostic statement plus the reason it exists."""

    key: str
    purpose: str
    sql: str


@dataclass
class Finding:
    severity: str
    title: str
    message: str
    recommendation: str = ""
    # (row key, display label) pairs used by the table and Markdown renderers.
    columns: Sequence[Tuple[str, str]] = field(default_factory=tuple)
    rows: List[Dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "severity": self.severity,
            "title": self.title,
            "message": self.message,
            "recommendation": self.recommendation,
            "columns": [{"key": key, "label": label} for key, label in self.columns],
            "rows": self.rows,
            "row_count": len(self.rows),
        }


@dataclass
class CheckResult:
    key: str
    title: str
    purpose: str = ""
    status: str = "ok"  # ok | notice | warning | critical | error | skipped
    findings: List[Finding] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)
    row_counts: Dict[str, int] = field(default_factory=dict)
    duration_ms: float = 0.0
    error: Optional[str] = None
    queries: List[QuerySpec] = field(default_factory=list)

    @property
    def severity(self) -> str:
        if self.error:
            return SEVERITY_WARNING
        worst = SEVERITY_INFO
        for finding in self.findings:
            if SEVERITY_RANK.get(finding.severity, 9) < SEVERITY_RANK.get(worst, 9):
                worst = finding.severity
        return worst

    def worst_findings(self) -> List[Finding]:
        return sorted(self.findings, key=lambda f: SEVERITY_RANK.get(f.severity, 9))

    def as_dict(self) -> dict:
        return {
            "key": self.key,
            "title": self.title,
            "purpose": self.purpose,
            "status": "error" if self.error else self.status,
            "severity": self.severity,
            "duration_ms": round(self.duration_ms, 1),
            "metrics": self.metrics,
            "row_counts": self.row_counts,
            "error": self.error,
            "findings": [f.as_dict() for f in self.findings],
        }


@dataclass
class Report:
    engine: str
    server_version: str
    host: str
    database: str
    user: str
    started_at: str
    duration_ms: float
    results: List[CheckResult]
    score: int = 100
    grade: str = "A"
    tool_version: str = ""
    read_only: bool = True

    @property
    def counts(self) -> Dict[str, int]:
        counts = {SEVERITY_CRITICAL: 0, SEVERITY_WARNING: 0, SEVERITY_NOTICE: 0, SEVERITY_INFO: 0}
        for result in self.results:
            for finding in result.findings:
                counts[finding.severity] = counts.get(finding.severity, 0) + 1
        return counts

    @property
    def failed_checks(self) -> List[CheckResult]:
        return [r for r in self.results if r.error]

    def as_dict(self) -> dict:
        return {
            "tool": "db-doctor",
            "tool_version": self.tool_version,
            "engine": self.engine,
            "server_version": self.server_version,
            "host": self.host,
            "database": self.database,
            "user": self.user,
            "started_at": self.started_at,
            "duration_ms": round(self.duration_ms, 1),
            "read_only": self.read_only,
            "score": self.score,
            "grade": self.grade,
            "counts": self.counts,
            "checks": [r.as_dict() for r in self.results],
        }


@dataclass
class Thresholds:
    """Tunable limits. Defaults are the values documented in the README."""

    lock_wait_seconds: float = 5.0
    long_query_seconds: float = 60.0
    long_xact_seconds: float = 300.0
    idle_in_xact_seconds: float = 300.0
    min_table_bytes: int = 1024 * 1024  # 1 MiB: ignore toy tables
    bloat_pct: float = 20.0
    dead_tuple_pct: float = 10.0
    dead_tuple_min: int = 1000
    cache_hit_pct: float = 99.0
    table_cache_hit_pct: float = 95.0
    connection_pct: float = 80.0
    seqscan_min_rows: int = 10000
    seqscan_pct: float = 80.0
    min_index_bytes: int = 0
    top_n: int = 10

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class Context:
    """Everything a check needs besides the query results."""

    engine: str
    thresholds: Thresholds
    database: str = ""
    server_version: str = ""
    server_version_num: int = 0

    def param(self, name: str) -> Any:
        """Expose thresholds and top-N to SQL templates as %(name)s."""
        if name == "top_n":
            return max(1, int(self.thresholds.top_n))
        if not hasattr(self.thresholds, name):
            raise KeyError(f"unknown SQL parameter {name!r}")
        value = getattr(self.thresholds, name)
        return int(value) if isinstance(value, (int, float)) and float(value).is_integer() else value
