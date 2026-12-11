"""Assemble an RCA draft from what the server can actually measure now.

An AI agent can write a convincing incident story with no data. This module is
the opposite: it collects a fixed set of measurements, prints them with the time
they were taken, and only then offers hypotheses - each one tied to a number and
to a confirmation query. Whatever the data cannot show is listed as a gap
instead of being filled in.

The result is a *draft*: a human (or a model, under a human) writes the narrative,
and the checklist items that change a production system are left for a person to
execute.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Optional, Sequence

from db_doctor import __version__
from db_doctor.errors import QueryFailed
from db_doctor.mcp import locks as lock_tools
from db_doctor.models import Thresholds
from db_doctor.pii import mask_text

SYMPTOM_KEYWORDS = {
    "lock": ("lock", "block", "wait", "락", "블록", "대기", "hang", "stall", "멈", "데드락", "deadlock"),
    "slow": ("slow", "latency", "느리", "지연", "timeout", "타임아웃", "p99", "응답", "late"),
    "connections": ("connection", "커넥션", "연결", "too many", "pool", "풀", "saturat"),
    "deploy": ("deploy", "배포", "migration", "마이그", "ddl", "alter", "릴리스", "release", "schema change"),
    "storage": ("disk", "디스크", "i/o", "io ", "temp", "스필", "spill", "full", "용량"),
    "memory": ("memory", "메모리", "oom", "cache", "캐시", "buffer"),
    "error": ("500", "error", "에러", "오류", "fail", "실패", "5xx"),
}

SERVER_SQL_POSTGRES = """
SELECT current_setting('server_version')                        AS server_version,
       current_database()                                       AS database,
       current_setting('max_connections')::int                  AS max_connections,
       EXTRACT(EPOCH FROM (now() - pg_postmaster_start_time()))::bigint AS uptime_seconds,
       (SELECT count(*) FROM pg_stat_activity)                   AS sessions,
       (SELECT count(*) FROM pg_stat_activity WHERE state = 'active') AS active_sessions,
       now()                                                    AS measured_at
"""

ACTIVITY_SQL_POSTGRES = """
SELECT COALESCE(state, '(none)')                                AS state,
       count(*)                                                 AS sessions,
       ROUND(max(EXTRACT(EPOCH FROM (now() - query_start)))::numeric, 1) AS longest_query_seconds
FROM pg_stat_activity
WHERE backend_type = 'client backend'
GROUP BY 1
ORDER BY sessions DESC
"""

TRANSACTIONS_SQL_POSTGRES = """
SELECT pid,
       usename                                                  AS "user",
       application_name                                         AS app,
       state,
       ROUND(EXTRACT(EPOCH FROM (now() - xact_start))::numeric, 1)  AS xact_seconds,
       ROUND(EXTRACT(EPOCH FROM (now() - query_start))::numeric, 1) AS query_seconds,
       COALESCE(wait_event_type || ':' || wait_event, '')       AS wait_event,
       LEFT(regexp_replace(COALESCE(query, ''), '\\s+', ' ', 'g'), 200) AS query
FROM pg_stat_activity
WHERE xact_start IS NOT NULL
  AND pid <> pg_backend_pid()
ORDER BY xact_seconds DESC NULLS LAST
LIMIT 10
"""

DATABASE_SQL_POSTGRES = """
SELECT datname                                                  AS database,
       xact_commit, xact_rollback, deadlocks,
       temp_files, temp_bytes, blks_read, blks_hit,
       ROUND(100.0 * blks_hit / NULLIF(blks_hit + blks_read, 0), 2) AS cache_hit_pct,
       stats_reset
FROM pg_stat_database
WHERE datname = current_database()
"""

WAITS_SQL_POSTGRES = """
SELECT COALESCE(wait_event_type, '(none)')                      AS wait_event_type,
       COALESCE(wait_event, '(none)')                           AS wait_event,
       count(*)                                                 AS sessions
FROM pg_stat_activity
WHERE state = 'active'
GROUP BY 1, 2
ORDER BY sessions DESC
LIMIT 10
"""

CHECKPOINT_SQL_POSTGRES = """
SELECT checkpoints_timed, checkpoints_req, buffers_clean, maxwritten_clean, buffers_alloc
FROM pg_stat_bgwriter
"""

CHECKPOINT_SQL_POSTGRES_17 = """
SELECT num_timed AS checkpoints_timed, num_requested AS checkpoints_req,
       buffers_written AS buffers_clean, 0 AS maxwritten_clean, stats_reset
FROM pg_stat_checkpointer
"""

SEQSCAN_SQL_POSTGRES = """
SELECT relname                                                  AS relation,
       seq_scan, COALESCE(idx_scan, 0) AS idx_scan, n_live_tup,
       CASE WHEN seq_scan + COALESCE(idx_scan, 0) > 0
            THEN ROUND(100.0 * seq_scan / (seq_scan + COALESCE(idx_scan, 0)), 1) END AS seq_pct
FROM pg_stat_user_tables
WHERE n_live_tup >= 10000
ORDER BY seq_scan * GREATEST(n_live_tup, 1) DESC
LIMIT 5
"""

STATEMENTS_SQL_POSTGRES = """
SELECT LEFT(regexp_replace(query, '\\s+', ' ', 'g'), 300)      AS query,
       calls,
       ROUND(total_exec_time::numeric, 1)                       AS total_exec_ms,
       ROUND(mean_exec_time::numeric, 1)                        AS mean_exec_ms,
       rows, shared_blks_read, temp_blks_written
FROM pg_stat_statements
ORDER BY total_exec_time DESC
LIMIT 5
"""

EXTENSION_SQL_POSTGRES = "SELECT extname FROM pg_extension WHERE extname = 'pg_stat_statements'"

SERVER_SQL_MYSQL = """
SELECT VERSION() AS server_version, DATABASE() AS database,
       @@max_connections AS max_connections,
       (SELECT VARIABLE_VALUE FROM performance_schema.global_status WHERE VARIABLE_NAME = 'Uptime') AS uptime_seconds,
       (SELECT count(*) FROM information_schema.PROCESSLIST) AS sessions,
       (SELECT count(*) FROM information_schema.PROCESSLIST WHERE COMMAND <> 'Sleep') AS active_sessions
"""

ACTIVITY_SQL_MYSQL = """
SELECT COMMAND AS state, count(*) AS sessions, max(TIME) AS longest_query_seconds
FROM information_schema.PROCESSLIST
GROUP BY 1
ORDER BY sessions DESC
"""

TRANSACTIONS_SQL_MYSQL = """
SELECT trx_mysql_thread_id AS pid, trx_state AS state,
       trx_started,
       TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS xact_seconds,
       LEFT(COALESCE(trx_query, ''), 200) AS query
FROM information_schema.INNODB_TRX
ORDER BY trx_started
LIMIT 10
"""

DATABASE_SQL_MYSQL = """
SHOW GLOBAL STATUS
WHERE Variable_name IN ('Threads_connected', 'Threads_running', 'Innodb_deadlocks',
                        'Innodb_buffer_pool_read_requests', 'Innodb_buffer_pool_reads',
                        'Created_tmp_disk_tables', 'Uptime')
"""

SEQSCAN_SQL_MYSQL = """
SELECT table_name AS relation, 0 AS seq_scan, 0 AS idx_scan, table_rows AS n_live_tup, NULL AS seq_pct
FROM information_schema.tables
WHERE table_schema = DATABASE() AND table_rows >= 10000
ORDER BY table_rows DESC
LIMIT 5
"""


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def build(connection: Any, *, symptoms: Sequence[str], window: str, service: str = "",
          thresholds: Optional[Thresholds] = None, max_rows: int = 25) -> Dict[str, Any]:
    thresholds = thresholds or Thresholds()
    engine = str(getattr(connection, "engine", "") or "postgres")
    collected_at = now_iso()
    gaps: List[str] = []

    server = _first(connection, SERVER_SQL_POSTGRES if engine == "postgres" else SERVER_SQL_MYSQL, gaps,
                    "server identity")
    activity = _rows(connection, ACTIVITY_SQL_POSTGRES if engine == "postgres" else ACTIVITY_SQL_MYSQL,
                     gaps, "session states")
    transactions = _rows(connection, TRANSACTIONS_SQL_POSTGRES if engine == "postgres" else TRANSACTIONS_SQL_MYSQL,
                         gaps, "open transactions")
    database = _database(connection, engine, gaps)
    waits = _rows(connection, WAITS_SQL_POSTGRES if engine == "postgres" else None, gaps,
                  "wait events (PostgreSQL only)")
    # Idle sessions report no wait event; keep only sessions that are actually waiting.
    waits = [row for row in waits if row.get("wait_event_type") not in (None, "", "(none)")]
    checkpoints = _checkpoints(connection, engine, gaps)
    hotspots = _rows(connection, SEQSCAN_SQL_POSTGRES if engine == "postgres" else SEQSCAN_SQL_MYSQL,
                     gaps, "sequential scan hotspots")
    statements = _statements(connection, engine, gaps)

    lock_result = lock_tools.analyze(connection, include_idle=True, max_rows=max_rows,
                                     thresholds=thresholds)
    lock_summary = lock_result["summary"]

    evidence = {
        "collected_at": collected_at,
        "window": window,
        "symptoms": list(symptoms),
        "server": server,
        "sessions_by_state": activity,
        "transactions": transactions,
        "database": database,
        "wait_events": waits,
        "checkpoints": checkpoints,
        "seqscan_hotspots": hotspots,
        "statements": statements,
        "locks": {
            "blocked_sessions": lock_summary["blocked_sessions"],
            "lock_chains": lock_summary["lock_chains"],
            "root_blockers": lock_summary["root_blockers"],
            "max_wait_seconds": lock_summary["max_wait_seconds"],
            "idle_in_transaction": lock_summary["idle_in_transaction"],
            "chains": lock_result["chains"][:5],
        },
        "settings": _settings(connection, engine, thresholds),
    }

    hypotheses = _hypotheses(evidence, symptoms, thresholds)
    result = {
        "tool_version": __version__,
        "collected_at": collected_at,
        "window": window,
        "service": service,
        "symptoms": list(symptoms),
        "evidence": evidence,
        "hypotheses": hypotheses,
        "mitigations": _mitigations(hypotheses),
        "rollback": _rollback(hypotheses),
        "prevention": _prevention(hypotheses),
        "gaps": gaps + _default_gaps(evidence, engine),
        "measured": True,
        "disclaimer": "Measured now, not replayed for the window. Every number carries the time it "
                      "was taken; nothing about the incident timeline is inferred.",
    }
    result["markdown"] = render_markdown(result)
    return result


# ------------------------------------------------------------------ collectors
def _rows(connection: Any, sql: Optional[str], gaps: List[str], what: str) -> List[Dict[str, Any]]:
    if not sql:
        gaps.append(f"{what}: not collected on this engine")
        return []
    try:
        rows = [dict(row) for row in connection.execute(sql)]
    except QueryFailed as exc:
        gaps.append(f"{what}: query failed ({_short(exc)})")
        return []
    for row in rows:
        for key, value in list(row.items()):
            if isinstance(value, str):
                row[key] = mask_text(value)
    return rows


def _first(connection: Any, sql: str, gaps: List[str], what: str) -> Dict[str, Any]:
    rows = _rows(connection, sql, gaps, what)
    return rows[0] if rows else {}


def _database(connection: Any, engine: str, gaps: List[str]) -> Dict[str, Any]:
    if engine == "postgres":
        return _first(connection, DATABASE_SQL_POSTGRES, gaps, "database statistics")
    rows = _rows(connection, DATABASE_SQL_MYSQL, gaps, "database statistics")
    status = {str(row.get("Variable_name")): _num(row.get("Value")) for row in rows}
    reads = status.get("Innodb_buffer_pool_read_requests") or 0
    misses = status.get("Innodb_buffer_pool_reads") or 0
    hit = round(100.0 * (reads - misses) / reads, 2) if reads else None
    return {
        "database": status.get("database"),
        "deadlocks": status.get("Innodb_deadlocks"),
        "temp_files": status.get("Created_tmp_disk_tables"),
        "cache_hit_pct": hit,
        "threads_connected": status.get("Threads_connected"),
        "threads_running": status.get("Threads_running"),
    }


def _checkpoints(connection: Any, engine: str, gaps: List[str]) -> Dict[str, Any]:
    if engine != "postgres":
        return {}
    for sql in (CHECKPOINT_SQL_POSTGRES, CHECKPOINT_SQL_POSTGRES_17):
        try:
            rows = [dict(row) for row in connection.execute(sql)]
        except QueryFailed:
            continue
        return rows[0] if rows else {}
    gaps.append("checkpoint statistics: neither pg_stat_bgwriter nor pg_stat_checkpointer was readable")
    return {}


def _statements(connection: Any, engine: str, gaps: List[str]) -> List[Dict[str, Any]]:
    if engine != "postgres":
        gaps.append("statement statistics: pg_stat_statements is a PostgreSQL extension")
        return []
    have = _rows(connection, EXTENSION_SQL_POSTGRES, [], "pg_stat_statements availability")
    if not have:
        gaps.append("statement statistics: pg_stat_statements is not installed on this database")
        return []
    return _rows(connection, STATEMENTS_SQL_POSTGRES, gaps, "pg_stat_statements top statements")


def _settings(connection: Any, engine: str, thresholds: Thresholds) -> Dict[str, Any]:
    gates = {
        "lock_wait_warning_seconds": thresholds.lock_wait_seconds,
        "long_query_warning_seconds": thresholds.long_query_seconds,
        "idle_in_xact_warning_seconds": thresholds.idle_in_xact_seconds,
        "cache_hit_warning_pct": thresholds.cache_hit_pct,
        "connection_warning_pct": thresholds.connection_pct,
    }
    if engine == "postgres":
        rows = _rows(connection,
                     "SELECT current_setting('work_mem') AS work_mem,"
                     " current_setting('statement_timeout') AS statement_timeout,"
                     " current_setting('idle_in_transaction_session_timeout') AS idle_in_transaction_timeout",
                     [], "session settings")
        if rows:
            gates.update(rows[0])
    return gates


def _num(value: Any) -> float:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def _short(exc: BaseException) -> str:
    return " ".join(str(exc).split())[:160]


# ------------------------------------------------------------------ hypotheses
def _hypotheses(evidence: Dict[str, Any], symptoms: Sequence[str], thresholds: Thresholds
                ) -> List[Dict[str, Any]]:
    text = " ".join(symptoms).lower()
    wanted = {name for name, words in SYMPTOM_KEYWORDS.items() if any(word in text for word in words)}
    database = evidence.get("database") or {}
    locks = evidence.get("locks") or {}
    transactions = [t for t in (evidence.get("transactions") or []) if t.get("xact_seconds") is not None]
    idle = [t for t in transactions if "idle in transaction" in str(t.get("state") or "")]
    long_xact = [t for t in transactions if _num(t.get("xact_seconds")) >= thresholds.long_xact_seconds]
    cache_hit = _num(database.get("cache_hit_pct")) if database.get("cache_hit_pct") is not None else None
    connections = _num((evidence.get("server") or {}).get("sessions"))
    max_connections = _num((evidence.get("server") or {}).get("max_connections"))
    connection_pct = round(100.0 * connections / max_connections, 1) if max_connections else 0.0
    temp_bytes = _num(database.get("temp_bytes"))

    found: List[Dict[str, Any]] = []

    if locks.get("blocked_sessions"):
        found.append(_hypothesis(
            "lock_contention", "Lock contention on a hot object", "high",
            basis=[
                f"{locks['blocked_sessions']} session(s) waiting, longest {locks['max_wait_seconds']}s",
                f"root blocker(s): {', '.join(str(pid) for pid in locks.get('root_blockers') or [])}",
                _chain_sentence(locks),
            ],
            against=[],
            confirm=[
                "SELECT * FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                "WHERE NOT l.granted;",
                "SELECT pid, state, wait_event_type, wait_event, now() - xact_start AS xact_age "
                "FROM pg_stat_activity ORDER BY xact_age DESC NULLS LAST LIMIT 20;",
            ],
            mitigations=[
                "Identify the root blocker and confirm it is not a needed batch job.",
                "Cancel the statement (pg_cancel_backend) before terminating the session.",
                "If a DDL is waiting behind the lock, stop the deploy rather than killing readers.",
            ],
            rollback=["If the lock holder is a deploy: cancel the DDL, roll it back, and re-run the "
                      "migration at low traffic after checking pg_locks."],
        ))
    if idle:
        found.append(_hypothesis(
            "idle_in_transaction", "Idle-in-transaction session holding a snapshot", "high" if wanted & {"lock", "slow"} else "medium",
            basis=[f"{len(idle)} idle-in-transaction session(s), oldest "
                   f"{max(_num(row.get('xact_seconds')) for row in idle):.0f}s"],
            against=["An idle session alone does not load the server; it hurts by holding locks "
                     "and preventing vacuum from cleaning up."],
            confirm=[
                "SELECT pid, application_name, state, now() - state_change AS idle_for, "
                "now() - xact_start AS xact_age, query FROM pg_stat_activity "
                "WHERE state = 'idle in transaction' ORDER BY xact_age DESC;",
            ],
            mitigations=["Fix the application pattern: commit or roll back before calling an "
                         "external API or waiting on a human.", "Set idle_in_transaction_session_timeout "
                         "so it cannot last forever."],
            rollback=["Ending the session rolls back its uncommitted work; confirm nothing was "
                      "mid-write before terminating it."],
        ))
    if long_xact and not idle:
        found.append(_hypothesis(
            "long_transaction", "A transaction has been open far longer than the workload expects", "medium",
            basis=[f"{len(long_xact)} transaction(s) open over {thresholds.long_xact_seconds:.0f}s, "
                   f"longest {max(_num(row.get('xact_seconds')) for row in long_xact):.0f}s"],
            against=[],
            confirm=["SELECT pid, state, now() - xact_start AS xact_age, query "
                     "FROM pg_stat_activity WHERE xact_start IS NOT NULL "
                     "ORDER BY xact_age DESC LIMIT 10;"],
            mitigations=["Find the statement or application path that opened it; keep reporting "
                         "queries out of long transactions."],
            rollback=["Rolling it back discards its work; check whether it has already written."],
        ))
    if cache_hit is not None and cache_hit < thresholds.cache_hit_pct and _num(database.get("blks_read")) >= 1000:
        found.append(_hypothesis(
            "cache_pressure", "Working set does not fit the buffer cache", "medium" if cache_hit < 90 else "low",
            basis=[f"buffer cache hit {cache_hit}% (warning below {thresholds.cache_hit_pct}%), "
                   f"blocks read from disk {_num(database.get('blks_read')):,.0f}"],
            against=[],
            confirm=["SELECT datname, blks_read, blks_hit, "
                     "round(100.0*blks_hit/nullif(blks_hit+blks_read,0),2) AS hit_pct "
                     "FROM pg_stat_database ORDER BY blks_read DESC;",
                     "SELECT relname, heap_blks_read, heap_blks_hit FROM pg_statio_user_tables "
                     "ORDER BY heap_blks_read DESC LIMIT 10;"],
            mitigations=["Find the table or index doing the reads (pg_statio_user_tables) before "
                         "changing shared_buffers; that is a restart-sized change."],
            rollback=["shared_buffers changes need a restart: schedule them, do not do them mid-incident."],
        ))
    if temp_bytes or _num(database.get("temp_files")):
        found.append(_hypothesis(
            "temp_spill", "Sorts or hashes spilling to temp files", "medium",
            basis=[f"temp files {_num(database.get('temp_files')):,.0f}, "
                   f"temp bytes {temp_bytes:,.0f}"],
            against=["Temp usage is cumulative since stats_reset; compare against the previous "
                     "reading before treating it as this incident's cause."],
            confirm=["SELECT datname, temp_files, temp_bytes, stats_reset FROM pg_stat_database "
                     "WHERE datname = current_database();",
                     "EXPLAIN (ANALYZE, BUFFERS) <the suspect query>;  -- a human runs this, not the agent"],
            mitigations=["Raise work_mem for the session that sorts, or reduce rows before the sort."],
            rollback=[],
        ))
    if _num(database.get("deadlocks")):
        found.append(_hypothesis(
            "deadlock", "Deadlocks between concurrent transactions", "medium",
            basis=[f"deadlocks recorded since stats reset: {_num(database.get('deadlocks')):,.0f}"],
            against=["The counter is cumulative; a deadlock may predate the window."],
            confirm=["SELECT datname, deadlocks, stats_reset FROM pg_stat_database "
                     "WHERE datname = current_database();",
                     "Check the server log for 'deadlock detected' around the window."],
            mitigations=["Order the locks consistently; shorten the transactions that collide."],
            rollback=[],
        ))
    if connection_pct >= thresholds.connection_pct:
        found.append(_hypothesis(
            "connection_pressure", "Connection pool saturation", "high" if connection_pct >= 95 else "medium",
            basis=[f"{connections:,.0f} sessions of {max_connections:,.0f} max_connections "
                   f"({connection_pct}%)"],
            against=[],
            confirm=["SELECT usename, application_name, state, count(*) FROM pg_stat_activity "
                     "GROUP BY 1, 2, 3 ORDER BY 4 DESC;",
                     "SELECT count(*), state FROM pg_stat_activity GROUP BY 2;"],
            mitigations=["Find the application holding idle connections; fix the pool size rather "
                         "than raising max_connections mid-incident."],
            rollback=[],
        ))
    hotspots = evidence.get("seqscan_hotspots") or []
    if hotspots and (not found or wanted & {"slow"}):
        worst = hotspots[0]
        found.append(_hypothesis(
            "missing_index", "A large table is read by full scans", "low",
            basis=[f"{worst.get('relation')}: seq_scan {_num(worst.get('seq_scan')):,.0f}, "
                   f"index scans {_num(worst.get('idx_scan')):,.0f}, live rows "
                   f"{_num(worst.get('n_live_tup')):,.0f}"],
            against=["Sequential scans are cumulative counters since the last stats reset; they do "
                     "not prove this incident's query used one."],
            confirm=["EXPLAIN (ANALYZE, BUFFERS) <the suspect query>;  -- a human runs this",
                     "SELECT relname, seq_scan, idx_scan, n_live_tup FROM pg_stat_user_tables "
                     "ORDER BY seq_scan DESC LIMIT 10;"],
            mitigations=["Confirm with explain_slow_query before adding an index; create it "
                         "CONCURRENTLY, then re-explain."],
            rollback=["DROP INDEX CONCURRENTLY if the new index does not get used."],
        ))
    if wanted & {"deploy"}:
        found.append(_hypothesis(
            "deploy_related", "A deploy, migration or DDL coincides with the symptoms", "medium",
            basis=["the symptoms mention a deploy, migration or schema change"],
            against=["No deploy history is available to this tool; the timing comes from the "
                     "symptoms, not from measurement."],
            confirm=["SELECT pid, locktype, mode, relation::regclass, granted, query "
                     "FROM pg_locks JOIN pg_stat_activity USING (pid) "
                     "WHERE locktype = 'relation' AND NOT granted;",
                     "-- then check the deploy log against the first symptom time"],
            mitigations=["Pause the deploy; cancel a waiting DDL instead of the readers behind it.",
                         "Use lock_timeout for migrations so a DDL fails fast instead of queueing."],
            rollback=["Run the migration's documented down script only after confirming no partial "
                      "write committed."],
        ))
    if wanted & {"error"} and not found:
        found.append(_hypothesis(
            "application_side", "The errors originate above the database", "low",
            basis=["the symptoms mention errors, and no database-side cause was measured"],
            against=["This tool sees no database error, so the cause may be the application, the "
                     "network or a dependency."],
            confirm=["Compare the error rate with the connection count and wait events at the same "
                     "minute; check the application log for the first exception."],
            mitigations=["Do not change the database before the application log points here."],
            rollback=[],
        ))
    if not found:
        found.append(_hypothesis(
            "no_signal", "No database-side cause dominates the current measurements", "low",
            basis=["locks, transactions, cache, temp files, deadlocks and connections are all "
                   "within their warning thresholds at collection time"],
            against=["The incident window is in the past; these are current numbers, not a replay."],
            confirm=["Check the application metrics for the window, then call diagnose_health again "
                     "while the problem is reproducing."],
            mitigations=["Collect evidence while it reproduces; a live sample is worth more than "
                         "this snapshot."],
            rollback=[],
        ))
    for item in found:
        if wanted & {"lock"} and item["id"] == "lock_contention":
            item["confidence"] = "high"
    rank = {"high": 0, "medium": 1, "low": 2}
    found.sort(key=lambda item: rank.get(item["confidence"], 3))
    return found


def _chain_sentence(locks: Dict[str, Any]) -> str:
    chains = locks.get("chains") or []
    if not chains:
        return "no chain detail"
    chain = chains[0]
    path = " -> ".join(str(node.get("pid")) for node in chain.get("nodes") or [])
    return f"longest chain: {path} (waited {chain.get('wait_seconds')}s on {chain.get('object')})"


def _hypothesis(identifier: str, title: str, confidence: str, *, basis: List[str],
                against: List[str], confirm: List[str], mitigations: List[str],
                rollback: List[str]) -> Dict[str, Any]:
    return {
        "id": identifier,
        "title": title,
        "confidence": confidence,
        "basis": [mask_text(item) for item in basis],
        "against": [mask_text(item) for item in against],
        "confirm_sql": [mask_text(item) for item in confirm],
        "mitigations": [mask_text(item) for item in mitigations],
        "rollback": [mask_text(item) for item in rollback],
    }


def _mitigations(hypotheses: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    steps: List[Dict[str, str]] = []
    for hypothesis in hypotheses:
        for item in hypothesis["mitigations"]:
            steps.append({"hypothesis": hypothesis["id"], "step": item,
                          "reversible": "yes" if "cancel" in item.lower() or "pause" in item.lower() else "check"})
    steps.append({"hypothesis": "all", "step": "Record what was changed and when, so the timeline in "
                                               "the final RCA matches reality.", "reversible": "n/a"})
    return steps


def _rollback(hypotheses: Sequence[Dict[str, Any]]) -> List[str]:
    items: List[str] = []
    for hypothesis in hypotheses:
        items.extend(hypothesis["rollback"])
    items.append("Nothing in this draft was executed by db-doctor; every step above is for a human.")
    return items


def _prevention(hypotheses: Sequence[Dict[str, Any]]) -> List[str]:
    mapping = {
        "lock_contention": "Set lock_timeout for DDL and statement_timeout per service role.",
        "idle_in_transaction": "Set idle_in_transaction_session_timeout on application roles.",
        "cache_pressure": "Alert on cache hit ratio trend and on blks_read growth per table.",
        "temp_spill": "Track temp_bytes per database; investigate the query whose sorts spill.",
        "deadlock": "Add deadlock count to the alert set and keep transactions short.",
        "connection_pressure": "Alert at 80% of max_connections and size the pool explicitly.",
        "missing_index": "Review seq_scan vs idx_scan per large table monthly.",
        "long_transaction": "Cap transaction age per service and alert on it.",
        "deploy_related": "Run migrations with lock_timeout and a waiting-lock check.",
    }
    items: List[str] = []
    for hypothesis in hypotheses:
        advice = mapping.get(hypothesis["id"])
        if advice and advice not in items:
            items.append(advice)
    if not items:
        items.append("Add the measurements in this draft to the monitoring that pages someone; a "
                     "snapshot at incident time is the difference between an RCA and a guess.")
    return items


def _default_gaps(evidence: Dict[str, Any], engine: str) -> List[str]:
    gaps = [
        "The window is not replayed: these numbers were measured at "
        f"{evidence.get('collected_at')}, not during the incident.",
        "No application metrics, error logs or deploy history were read.",
    ]
    if not evidence.get("statements"):
        gaps.append("Per-statement timings are missing, so 'which query' is a hypothesis, not a fact.")
    if engine == "postgres":
        gaps.append("pg_stat_database counters are cumulative since stats_reset; compare two readings "
                    "to attribute them to the window.")
    return gaps


# -------------------------------------------------------------------- markdown
def render_markdown(result: Dict[str, Any]) -> str:
    evidence = result["evidence"]
    server = evidence.get("server") or {}
    database = evidence.get("database") or {}
    locks = evidence.get("locks") or {}
    lines: List[str] = []
    lines.append(f"# RCA draft — {result.get('service') or server.get('database') or 'database'} "
                 f"({result.get('window')})")
    lines.append("")
    lines.append(f"*Generated by db-doctor {result.get('tool_version')} at {result.get('collected_at')}. "
                 "Read-only measurements; nothing was changed.*")
    lines.append("")
    lines.append("## 1. Summary (write this)")
    lines.append("")
    lines.append("- What the user saw: " + "; ".join(result.get("symptoms") or []) or "-")
    lines.append("- What the database shows (measured): " + _headline(evidence))
    lines.append("- Most likely cause: " + (result["hypotheses"][0]["title"]
                                           if result.get("hypotheses") else "unclear"))
    lines.append("- Status: open / mitigated / resolved")
    lines.append("")
    lines.append("## 2. Impact and timeline")
    lines.append("")
    lines.append("| time | event | source |")
    lines.append("| --- | --- | --- |")
    lines.append(f"| {result.get('window')} | reported symptom: {_cell('; '.join(result.get('symptoms') or []))} | user |")
    lines.append(f"| {result.get('collected_at')} | evidence collected (see section 3) | db-doctor |")
    for hypothesis in result.get("hypotheses") or []:
        for basis in hypothesis["basis"][:1]:
            lines.append(f"| (measured) | {_cell(basis)} | db-doctor |")
    lines.append("")
    lines.append("## 3. Measured evidence")
    lines.append("")
    lines.append("| metric | value |")
    lines.append("| --- | --- |")
    metrics = [
        ("server", f"{server.get('server_version') or ''} / {server.get('database') or ''}"),
        ("uptime (s)", f"{_num(server.get('uptime_seconds')):,.0f}"),
        ("sessions / max_connections", f"{_num(server.get('sessions')):,.0f} / "
                                       f"{_num(server.get('max_connections')):,.0f}"),
        ("active sessions", f"{_num(server.get('active_sessions')):,.0f}"),
        ("blocked sessions", f"{locks.get('blocked_sessions', 0)}"),
        ("longest lock wait (s)", f"{locks.get('max_wait_seconds', 0)}"),
        ("idle in transaction", f"{locks.get('idle_in_transaction', 0)}"),
        ("cache hit (%)", _fmt(database.get("cache_hit_pct"))),
        ("temp bytes", f"{_num(database.get('temp_bytes')):,.0f}"),
        ("deadlocks", f"{_num(database.get('deadlocks')):,.0f}"),
    ]
    for label, value in metrics:
        lines.append(f"| {label} | {_cell(value)} |")
    lines.append("")

    states = evidence.get("sessions_by_state") or []
    if states:
        lines.append("Sessions by state: " + ", ".join(
            f"{row.get('state')}={row.get('sessions')}" for row in states))
        lines.append("")

    transactions = evidence.get("transactions") or []
    if transactions:
        lines.append("### Longest open transactions")
        lines.append("")
        lines.append("| pid | state | app | xact s | query s | wait | query |")
        lines.append("| ---: | --- | --- | ---: | ---: | --- | --- |")
        for row in transactions[:5]:
            lines.append("| {pid} | {state} | {app} | {xact} | {qs} | {wait} | `{query}` |".format(
                pid=row.get("pid", ""), state=row.get("state") or "-", app=row.get("app") or "-",
                xact=_fmt(row.get("xact_seconds")), qs=_fmt(row.get("query_seconds")),
                wait=row.get("wait_event") or "-",
                query=str(row.get("query") or "")[:100].replace("|", "\\|"),
            ))
        lines.append("")

    waits = evidence.get("wait_events") or []
    if waits:
        lines.append("Wait events among active sessions: " + ", ".join(
            f"{row.get('wait_event_type')}:{row.get('wait_event')}={row.get('sessions')}"
            for row in waits[:5]))
        lines.append("")

    statements = evidence.get("statements") or []
    if statements:
        lines.append("### Top statements by total time (pg_stat_statements)")
        lines.append("")
        lines.append("| mean ms | calls | rows | temp blocks | query |")
        lines.append("| ---: | ---: | ---: | ---: | --- |")
        for row in statements:
            lines.append("| {mean} | {calls} | {rows} | {temp} | `{query}` |".format(
                mean=_fmt(row.get("mean_exec_ms")), calls=_fmt(row.get("calls")),
                rows=_fmt(row.get("rows")), temp=_fmt(row.get("temp_blks_written")),
                query=str(row.get("query") or "")[:160].replace("|", "\\|"),
            ))
        lines.append("")

    lines.append("## 4. Hypotheses")
    lines.append("")
    for index, hypothesis in enumerate(result.get("hypotheses") or [], 1):
        lines.append(f"### {index}. {hypothesis['title']} — confidence: {hypothesis['confidence']}")
        lines.append("")
        lines.append("Evidence for:")
        for item in hypothesis["basis"]:
            lines.append(f"- {item}")
        if hypothesis.get("against"):
            lines.append("")
            lines.append("Evidence against / caveats:")
            for item in hypothesis["against"]:
                lines.append(f"- {item}")
        lines.append("")
    lines.append("## 5. Confirmation queries")
    lines.append("")
    for hypothesis in result.get("hypotheses") or []:
        lines.append(f"**{hypothesis['id']}**")
        lines.append("")
        lines.append("```sql")
        for sql in hypothesis["confirm_sql"]:
            lines.append(sql)
        lines.append("```")
        lines.append("")
    lines.append("## 6. Mitigation checklist")
    lines.append("")
    for step in result.get("mitigations") or []:
        lines.append(f"- [ ] {step['step']} _({step['hypothesis']})_")
    lines.append("")
    lines.append("## 7. Rollback / recovery")
    lines.append("")
    for item in result.get("rollback") or []:
        lines.append(f"- {item}")
    lines.append("")
    lines.append("## 8. Prevention")
    lines.append("")
    for item in result.get("prevention") or []:
        lines.append(f"- {item}")
    lines.append("")
    lines.append("## 9. What this evidence cannot answer")
    lines.append("")
    for item in result.get("gaps") or []:
        lines.append(f"- {item}")
    return "\n".join(lines).strip() + "\n"


def _headline(evidence: Dict[str, Any]) -> str:
    locks = evidence.get("locks") or {}
    database = evidence.get("database") or {}
    parts = [
        f"{locks.get('blocked_sessions', 0)} blocked session(s)",
        f"longest wait {locks.get('max_wait_seconds', 0)}s",
        f"cache hit {_fmt(database.get('cache_hit_pct'))}%",
        f"{locks.get('idle_in_transaction', 0)} idle in transaction",
    ]
    return ", ".join(parts)


def _cell(value: Any) -> str:
    return str(value if value is not None else "-").replace("|", "\\|")


def _fmt(value: Any) -> str:
    if value is None:
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:,.1f}" if number != int(number) else f"{int(number):,}"
