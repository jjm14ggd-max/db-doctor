"""Long-running transactions and queries: the usual cause of bloat and locks."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from db_doctor.checks.base import Check, integer, number, text
from db_doctor.models import (
    SEVERITY_CRITICAL,
    SEVERITY_WARNING,
    Context,
    Finding,
    QuerySpec,
)
from db_doctor.sql import mysql as my_sql
from db_doctor.sql import postgres as pg_sql
from db_doctor.sql import render
from db_doctor.util import fmt_duration, plural

COLUMNS = (
    ("pid", "pid"),
    ("issue", "issue"),
    ("state", "state"),
    ("xact_seconds", "txn age"),
    ("state_seconds", "state age"),
    ("query_seconds", "query age"),
    ("user", "user"),
    ("app", "app"),
    ("query", "query"),
)

ISSUE_LABELS = {
    "long running query": "long-running query",
    "idle in transaction": "idle in transaction",
    "open transaction": "open transaction",
}


class TransactionsCheck(Check):
    key = "transactions"
    title = "Long-running transactions"
    purpose = "Transactions and statements that stay open too long, including idle-in-transaction."

    def queries(self, ctx: Context) -> List[QuerySpec]:
        if ctx.engine == "postgres":
            template = pg_sql.TRANSACTIONS
            purpose = "pg_stat_activity filtered by transaction / query age."
        else:
            template = my_sql.TRANSACTIONS
            purpose = "information_schema.INNODB_TRX joined with PROCESSLIST."
        return [QuerySpec("transactions", purpose, render(template, ctx))]

    def analyze(self, rows: Dict[str, List[dict]], ctx: Context) -> Tuple[List[Finding], Dict[str, Any]]:
        data = rows.get("transactions", [])
        if not data:
            return [], {"sessions": 0, "oldest_xact_seconds": 0.0}

        grouped: Dict[str, List[dict]] = {}
        for row in data:
            issue = text(row, "issue") or "open transaction"
            item = dict(row)
            for key in ("xact_seconds", "state_seconds", "query_seconds"):
                item[key] = round(number(row, key), 1)
            grouped.setdefault(issue, []).append(item)

        findings: List[Finding] = []
        for issue, items in sorted(grouped.items(), key=lambda pair: -len(pair[1])):
            items.sort(key=lambda r: -max(r["xact_seconds"], r["query_seconds"], r["state_seconds"]))
            severity = self._severity(issue, items, ctx)
            oldest = max(items, key=lambda r: max(r["xact_seconds"], r["query_seconds"]))
            age = max(oldest["xact_seconds"], oldest["query_seconds"], oldest["state_seconds"])
            finding = Finding(
                severity=severity,
                title=f"{plural(len(items), 'session')}: {ISSUE_LABELS.get(issue, issue)}",
                message=(
                    f"Oldest is pid {integer(oldest, 'pid')} "
                    f"({text(oldest, 'user') or 'unknown user'} / {text(oldest, 'app') or 'no app name'}), "
                    f"open for {fmt_duration(age)}. "
                    + self._detail(issue, ctx.engine)
                ),
                recommendation=self._recommendation(issue, ctx.engine),
                columns=COLUMNS,
                rows=items[: max(1, ctx.thresholds.top_n)],
            )
            findings.append(finding)

        metrics = {
            "sessions": len(data),
            "oldest_xact_seconds": round(
                max((number(r, "xact_seconds") for r in data), default=0.0), 1
            ),
            "by_issue": {issue: len(items) for issue, items in grouped.items()},
        }
        return findings, metrics

    @staticmethod
    def _severity(issue: str, items: List[dict], ctx: Context) -> str:
        longest = max(
            (max(r["xact_seconds"], r["query_seconds"], r["state_seconds"]) for r in items),
            default=0.0,
        )
        if issue == "idle in transaction":
            return SEVERITY_CRITICAL if longest >= 3600 else SEVERITY_WARNING
        if issue == "long running query":
            limit = max(300.0, ctx.thresholds.long_query_seconds * 5)
            return SEVERITY_CRITICAL if longest >= limit else SEVERITY_WARNING
        return SEVERITY_CRITICAL if longest >= 3600 else SEVERITY_WARNING

    @staticmethod
    def _detail(issue: str, engine: str = "postgres") -> str:
        if issue == "idle in transaction":
            if engine == "mysql":
                return ("An idle transaction keeps its row locks and undo alive: purge cannot "
                        "catch up, other sessions wait on its locks and every DML keeps its old "
                        "row versions. PostgreSQL calls this 'idle in transaction'; MySQL has "
                        "no separate state, so an idle InnoDB transaction is only visible here.")
            return ("An idle transaction keeps its snapshot and row versions alive: "
                    "VACUUM cannot clean up and every other session pays for it.")
        if issue == "long running query":
            return ("A long statement holds its snapshot, competes for I/O and may be "
                    "taken down by a statement_timeout or deploy restart anyway.")
        return ("The transaction has been open long enough to hold back cleanup and "
                "block DDL.")

    @staticmethod
    def _recommendation(issue: str, engine: str = "postgres") -> str:
        if issue == "idle in transaction":
            if engine == "mysql":
                return (
                    "Find the code path that opens a transaction and then waits (user input, "
                    "HTTP call, sleep). Commit or roll back before the wait, turn autocommit back "
                    "on for the connection, and cap the damage with wait_timeout / "
                    "interactive_timeout (MySQL has no idle_in_transaction_session_timeout)."
                )
            return (
                "Find the code path that opens a transaction and then waits (user input, "
                "HTTP call, sleep). Commit or roll back before the wait, and set "
                "idle_in_transaction_session_timeout as a safety net."
            )
        if issue == "long running query":
            if engine == "mysql":
                return (
                    "Check the plan (EXPLAIN / EXPLAIN ANALYZE), then look for a missing index, "
                    "a bad row estimate (ANALYZE TABLE) or a batch job that should run in chunks. "
                    "max_execution_time caps SELECTs; innodb_lock_wait_timeout caps lock waits."
                )
            return (
                "Check the plan (EXPLAIN (ANALYZE, BUFFERS)), then look for a missing index, "
                "a bad row estimate or a batch job that should run in chunks. Consider "
                "statement_timeout for the application role."
            )
        return (
            "Commit or roll back, and shorten the transaction so it contains only the "
            "statements that must be atomic."
        )
