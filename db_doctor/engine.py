"""Run checks against a live connection and fold the results into a report."""

from __future__ import annotations

import datetime as _dt
import re
import time
from typing import Any, List, Optional

from db_doctor import __version__
from db_doctor.models import (
    SEVERITY_CRITICAL,
    SEVERITY_PENALTY,
    SEVERITY_WARNING,
    CheckResult,
    Context,
    Report,
    Thresholds,
)


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def build_context(conn: Any, thresholds: Thresholds) -> Context:
    info = getattr(conn, "info", {}) or {}
    version_num = 0
    try:
        version_num = int(info.get("server_version_num") or 0)
    except (TypeError, ValueError):
        version_num = 0
    if not version_num and info.get("server_version"):
        version_num = parse_version_num(str(info["server_version"]))
    return Context(
        engine=getattr(conn, "engine", info.get("engine", "")),
        thresholds=thresholds,
        database=str(info.get("database") or ""),
        server_version=str(info.get("server_version") or ""),
        server_version_num=version_num,
    )


def parse_version_num(text: str) -> int:
    """'16.2' -> 160002, '8.0.36' -> 80036 (approximate, for feature gates)."""
    match = re.match(r"\s*(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    if not match:
        return 0
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3) or 0)
    if major >= 10:  # PostgreSQL numbering: 160002
        return major * 10000 + minor
    return major * 10000 + minor * 100 + patch


def score_report(results: List[CheckResult]) -> tuple:
    """100 points minus a fixed penalty per finding; A-F grade."""
    score = 100
    for result in results:
        for finding in result.findings:
            score -= SEVERITY_PENALTY.get(finding.severity, 0)
    score = max(0, min(100, score))
    if score >= 90:
        grade = "A"
    elif score >= 80:
        grade = "B"
    elif score >= 65:
        grade = "C"
    elif score >= 50:
        grade = "D"
    else:
        grade = "F"
    return score, grade


def run(conn: Any, checks: List[Any], thresholds: Optional[Thresholds] = None,
        started_at: Optional[str] = None) -> Report:
    thresholds = thresholds or Thresholds()
    ctx = build_context(conn, thresholds)
    started = started_at or now_iso()
    clock = time.perf_counter()
    results: List[CheckResult] = []

    for check in checks:
        if not check.supports(ctx.engine):
            results.append(CheckResult(
                key=check.key,
                title=check.title,
                purpose=check.purpose,
                status="skipped",
                error=f"not supported on {ctx.engine}",
            ))
            continue
        results.append(check.run(conn, ctx))

    duration_ms = (time.perf_counter() - clock) * 1000
    score, grade = score_report(results)
    info = getattr(conn, "info", {}) or {}
    host = str(info.get("host") or "")
    port = info.get("port")
    if port:
        host = f"{host}:{port}"
    report = Report(
        engine=ctx.engine,
        server_version=ctx.server_version,
        host=host,
        database=ctx.database,
        user=str(info.get("user") or ""),
        started_at=started,
        duration_ms=duration_ms,
        results=results,
        score=score,
        grade=grade,
        tool_version=__version__,
        read_only=str(info.get("read_only", "on")).lower() in ("on", "1", "true", "yes"),
    )
    return report


def overall_exit_code(report: Report) -> int:
    """0 = clean or notices only, 1 = warnings, 2 = at least one critical finding."""
    counts = report.counts
    if counts.get(SEVERITY_CRITICAL, 0):
        return 2
    if counts.get(SEVERITY_WARNING, 0) or report.failed_checks:
        return 1
    return 0
