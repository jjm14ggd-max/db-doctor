"""Lock contention: who waits, on what, and behind whom."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from db_doctor.checks.base import Check, integer, number, text
from db_doctor.models import (
    SEVERITY_CRITICAL,
    SEVERITY_NOTICE,
    SEVERITY_WARNING,
    Context,
    Finding,
    QuerySpec,
)
from db_doctor.sql import mysql as my_sql
from db_doctor.sql import postgres as pg_sql
from db_doctor.sql import render
from db_doctor.util import fmt_duration, plural, single_line

COLUMNS = (
    ("blocked_pid", "blocked pid"),
    ("wait_seconds", "waiting"),
    ("blocker_pid", "blocker pid"),
    ("lock_mode", "lock mode"),
    ("relation", "object"),
    ("blocker_xact_seconds", "blocker txn"),
    ("blocker_state", "blocker state"),
    ("chain", "chain"),
    ("blocked_query", "blocked query"),
)


class LocksCheck(Check):
    key = "locks"
    title = "Locks & blocking"
    purpose = "Sessions waiting on a lock, and the session that blocks them."

    def queries(self, ctx: Context) -> List[QuerySpec]:
        if ctx.engine == "postgres":
            template = pg_sql.LOCKS
            if 0 < ctx.server_version_num < 140000:
                # pg_locks.waitstart arrived in PostgreSQL 14
                template = pg_sql.LOCKS_PG13
            purpose = "Lock wait graph from pg_locks + pg_blocking_pids()."
        else:
            template = my_sql.LOCKS
            purpose = "Lock wait graph from performance_schema.data_lock_waits."
        return [QuerySpec("locks", purpose, render(template, ctx))]

    def analyze(self, rows: Dict[str, List[dict]], ctx: Context) -> Tuple[List[Finding], Dict[str, Any]]:
        data = rows.get("locks", [])
        if not data:
            return [], {"blocked_sessions": 0, "max_wait_seconds": 0.0}

        paths = lock_paths(data)
        enriched: List[dict] = []
        for row in data:
            blocked_pid = integer(row, "blocked_pid")
            path = paths.get(blocked_pid, [blocked_pid])
            item = dict(row)
            item["chain"] = " -> ".join(str(pid) for pid in path)
            item["depth"] = len(path) - 1
            item["wait_seconds"] = round(number(row, "wait_seconds"), 1)
            enriched.append(item)
        enriched.sort(key=lambda r: (r["depth"], -r["wait_seconds"]))

        max_wait = max((r["wait_seconds"] for r in enriched), default=0.0)
        threshold = ctx.thresholds.lock_wait_seconds
        if max_wait >= threshold * 6:
            severity = SEVERITY_CRITICAL
        elif max_wait >= threshold:
            severity = SEVERITY_WARNING
        else:
            severity = SEVERITY_NOTICE

        blocked_sessions = {r["blocked_pid"] for r in enriched}
        root_blockers = {
            paths.get(r["blocked_pid"], [r["blocked_pid"]])[0] for r in enriched
        }
        longest = max(enriched, key=lambda r: r["wait_seconds"])
        root_pid = paths.get(longest["blocked_pid"], [longest["blocked_pid"]])[0]
        root_row = next((r for r in enriched if r["blocker_pid"] == root_pid), longest)

        message = (
            f"{plural(len(blocked_sessions), 'session')} waiting on a lock; "
            f"longest wait {fmt_duration(max_wait)}"
        )
        if root_row is not None:
            message += (
                f", root blocker pid {root_pid}"
                f" ({text(root_row, 'blocker_user') or 'unknown user'}"
                f", transaction open {fmt_duration(number(root_row, 'blocker_xact_seconds'))}"
                f", state {text(root_row, 'blocker_state') or 'unknown'})"
            )
        message += (f". {plural(len(root_blockers), 'independent lock chain', 'independent lock chains')}.")

        recommendation = (
            "Work from the root blocker down: it is the only session that must change. "
            if ctx.engine == "postgres"
            else "Work from the root blocker down: it is the only session that must change. "
        )
        if ctx.engine == "postgres":
            recommendation += (
                "Inspect it with SELECT * FROM pg_stat_activity WHERE pid = <pid>, then "
                "pg_cancel_backend(<pid>) to abort just its statement or "
                "pg_terminate_backend(<pid>) to end the session. "
            )
        else:
            recommendation += (
                "Inspect it in performance_schema.threads / SHOW PROCESSLIST, then KILL <id> "
                "once you are sure it is not a long write you need. "
            )
        recommendation += (
            "Then remove the cause: keep transactions short, never wait for user input or an "
            "external API inside a transaction, and always take locks in the same order."
        )

        finding = Finding(
            severity=severity,
            title=plural(len(blocked_sessions), "blocked session"),
            message=message,
            recommendation=recommendation,
            columns=COLUMNS,
            rows=enriched[: max(1, ctx.thresholds.top_n * 2)],
        )
        metrics = {
            "blocked_sessions": len(blocked_sessions),
            "lock_chains": len(root_blockers),
            "max_wait_seconds": round(max_wait, 1),
            "root_blockers": sorted(root_blockers),
        }
        return [finding], metrics


def lock_paths(rows: List[dict]) -> Dict[int, List[int]]:
    """Return the blocking chain for each blocked pid, root first.

    ``[{blocked_pid: 2, blocker_pid: 1}]`` -> ``{2: [1, 2]}``. Cycles (which
    PostgreSQL can report while a wait is being re-checked) are cut instead of
    recursing forever.
    """
    blockers: Dict[int, List[int]] = {}
    roots = set()
    for row in rows:
        blocked = integer(row, "blocked_pid")
        blocker = integer(row, "blocker_pid")
        if not blocked or not blocker:
            continue
        chain = blockers.setdefault(blocked, [])
        if blocker not in chain:
            chain.append(blocker)
        if blocker not in blockers:
            roots.add(blocker)

    memo: Dict[int, List[int]] = {}

    def path(pid: int, seen: Tuple[int, ...] = ()) -> List[int]:
        if pid in memo:
            return memo[pid]
        if pid in seen:
            return [pid]
        parents = blockers.get(pid) or []
        if not parents:
            memo[pid] = [pid]
            return memo[pid]
        # Follow the first parent; the graph is a forest in practice.
        result = path(parents[0], seen + (pid,)) + [pid]
        memo[pid] = result
        return result

    return {pid: path(pid) for pid in blockers}


def summary_line(finding: Finding) -> str:
    """One-line text used by the table renderer's header block."""
    return single_line(finding.message, 160)
