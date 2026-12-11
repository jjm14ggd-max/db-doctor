"""Lock waits as a tree, not a table.

``locks`` in the CLI already finds blocked sessions. An agent needs the shape of
the graph instead: which session is the *root* blocker (the only one worth
acting on), which sessions wait behind it and in what order, how long the root's
transaction has been open, and which idle-in-transaction session is holding a
snapshot while doing nothing.

Nothing is cancelled or terminated here. The tool names the session and the
statement a human can run; the decision stays with the DBA.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from db_doctor import checks as registry
from db_doctor.errors import QueryFailed
from db_doctor.models import Context, Thresholds
from db_doctor.pii import mask_text

IDLE_SQL_POSTGRES = """
-- Sessions holding a transaction open while doing nothing.
SELECT pid,
       usename                                              AS "user",
       application_name                                     AS app,
       COALESCE(client_addr::text, 'local')                 AS client,
       state,
       ROUND(EXTRACT(EPOCH FROM (now() - state_change))::numeric, 1) AS idle_seconds,
       ROUND(EXTRACT(EPOCH FROM (now() - xact_start))::numeric, 1)   AS xact_seconds,
       LEFT(regexp_replace(COALESCE(query, ''), '\\s+', ' ', 'g'), 200) AS query
FROM pg_stat_activity
WHERE state IN ('idle in transaction', 'idle in transaction (aborted)')
  AND pid <> pg_backend_pid()
ORDER BY xact_seconds DESC NULLS LAST
LIMIT %(limit)s
"""

IDLE_SQL_MYSQL = """
-- MySQL shows an open transaction as a sleeping session with an old timestamp.
SELECT id                                                 AS pid,
       user                                               AS "user",
       db                                                 AS "database",
       command                                            AS state,
       time                                               AS idle_seconds,
       LEFT(COALESCE(info, ''), 200)                      AS query
FROM information_schema.PROCESSLIST
WHERE command = 'Sleep'
  AND time >= %(idle_seconds)s
  AND id <> CONNECTION_ID()
ORDER BY time DESC
LIMIT %(limit)s
"""

STATE_SQL_POSTGRES = """
SELECT COALESCE(state, '(none)') AS state, count(*) AS sessions
FROM pg_stat_activity
WHERE pid <> pg_backend_pid()
  AND backend_type = 'client backend'
GROUP BY 1
ORDER BY sessions DESC
"""

STATE_SQL_MYSQL = """
SELECT COALESCE(command, '(none)') AS state, count(*) AS sessions
FROM information_schema.PROCESSLIST
WHERE id <> CONNECTION_ID()
GROUP BY 1
ORDER BY sessions DESC
"""


def analyze(connection: Any, *, include_idle: bool = True, max_rows: int = 25,
            thresholds: Optional[Thresholds] = None) -> Dict[str, Any]:
    thresholds = thresholds or Thresholds()
    engine = str(getattr(connection, "engine", "") or "postgres")
    info = getattr(connection, "info", {}) or {}
    ctx = Context(
        engine=engine,
        thresholds=thresholds,
        database=str(info.get("database") or ""),
        server_version=str(info.get("server_version") or ""),
        server_version_num=int(info.get("server_version_num") or 0),
    )

    rows = _run(connection, registry.BY_KEY["locks"].queries(ctx)[0].sql)
    tree = build(rows, thresholds)
    states = _run(connection, STATE_SQL_POSTGRES if engine == "postgres" else STATE_SQL_MYSQL)

    idle: Dict[str, Any] = {"sessions": [], "count": 0}
    if include_idle:
        idle = _idle(connection, engine, thresholds, max_rows)

    result: Dict[str, Any] = {
        "engine": engine,
        "database": ctx.database,
        "server_version": ctx.server_version,
        "summary": {
            "blocked_sessions": tree["blocked_sessions"],
            "lock_chains": tree["lock_chains"],
            "root_blockers": tree["root_blockers"],
            "max_wait_seconds": tree["max_wait_seconds"],
            "worst_severity": tree["worst_severity"],
            "idle_in_transaction": idle["count"],
            "sessions_by_state": {str(row.get("state")): int(row.get("sessions") or 0) for row in states},
        },
        "chains": tree["chains"][:max_rows],
        "idle_in_transaction": idle["sessions"][:max_rows],
        "actions": _actions(tree, engine),
        "notes": [
            "Waits can disappear between this query and the next: re-run before acting.",
            "db-doctor never cancels or terminates a session; the SQL below is for a human.",
        ],
    }
    result["markdown"] = render_markdown(result)
    return result


def build(rows: Sequence[dict], thresholds: Optional[Thresholds] = None) -> Dict[str, Any]:
    """Turn the flat (blocked x blocker) rows into nodes, edges and root-first chains."""
    thresholds = thresholds or Thresholds()
    nodes: Dict[int, Dict[str, Any]] = {}
    edges: List[Dict[str, Any]] = []
    parents: Dict[int, List[int]] = {}

    for row in rows:
        blocked_pid = _as_int(row.get("blocked_pid"))
        blocker_pid = _as_int(row.get("blocker_pid"))
        if not blocked_pid:
            continue
        blocked = _node(row, "blocked", blocked_pid)
        blocked["wait_seconds"] = _as_float(row.get("wait_seconds"))
        blocked["wait_event"] = str(row.get("blocked_wait") or "")
        blocked["lock_mode"] = str(row.get("lock_mode") or "")
        blocked["object"] = str(row.get("relation") or "")
        nodes.setdefault(blocked_pid, blocked).update(
            {key: value for key, value in blocked.items() if value not in (None, "", 0)}
        )
        if blocker_pid:
            blocker = _node(row, "blocker", blocker_pid)
            nodes.setdefault(blocker_pid, blocker).update(
                {key: value for key, value in blocker.items() if value not in (None, "", 0)}
            )
            if blocker_pid not in parents.setdefault(blocked_pid, []):
                parents[blocked_pid].append(blocker_pid)
            edges.append({
                "blocked_pid": blocked_pid,
                "blocker_pid": blocker_pid,
                "wait_seconds": blocked["wait_seconds"],
                "lock_mode": blocked["lock_mode"],
                "object": blocked["object"],
            })

    chains: List[Dict[str, Any]] = []
    seen_roots: set = set()
    for blocked_pid in parents:
        path = _path(blocked_pid, parents)
        root = path[0]
        seen_roots.add(root)
        chain_nodes = []
        for depth, pid in enumerate(path):
            node = dict(nodes.get(pid, {"pid": pid}))
            node["role"] = "root" if depth == 0 else ("blocked" if depth == len(path) - 1 else "relay")
            node["depth"] = depth
            chain_nodes.append(node)
        blocked_node = chain_nodes[-1]
        chains.append({
            "root_pid": root,
            "blocked_pid": blocked_pid,
            "depth": len(path) - 1,
            "wait_seconds": blocked_node.get("wait_seconds", 0.0),
            "lock_mode": blocked_node.get("lock_mode", ""),
            "object": blocked_node.get("object", ""),
            "nodes": chain_nodes,
        })

    chains.sort(key=lambda chain: (-chain["depth"], -chain["wait_seconds"]))
    max_wait = max((chain["wait_seconds"] for chain in chains), default=0.0)
    # One chain per root: the longest path already contains the other sessions
    # queued behind it. Anything else behind the same root is listed by pid.
    deepest: Dict[int, Dict[str, Any]] = {}
    others: Dict[int, List[int]] = {}
    for chain in chains:
        root = chain["root_pid"]
        if root not in deepest:
            deepest[root] = chain
        else:
            others.setdefault(root, []).append(chain["blocked_pid"])
    for root, chain in deepest.items():
        chain["also_blocked"] = sorted(set(others.get(root, [])))
    chains = sorted(deepest.values(), key=lambda chain: (-chain["depth"], -chain["wait_seconds"]))
    threshold = thresholds.lock_wait_seconds
    severity = "critical" if max_wait >= threshold * 6 else ("warning" if max_wait >= threshold else "notice")
    return {
        "blocked_sessions": len(parents),
        "lock_chains": len(seen_roots),
        "root_blockers": sorted(seen_roots),
        "max_wait_seconds": round(max_wait, 1),
        "worst_severity": severity if chains else "ok",
        "chains": chains,
        "edges": edges,
        "nodes": nodes,
    }


def _node(row: dict, prefix: str, pid: int) -> Dict[str, Any]:
    return {
        "pid": pid,
        "user": str(row.get(prefix + "_user") or ""),
        "app": str(row.get(prefix + "_app") or ""),
        "client": str(row.get(prefix + "_client") or ""),
        "state": str(row.get(prefix + "_state") or ""),
        "transaction_seconds": _as_float(row.get("blocker_xact_seconds")) if prefix == "blocker" else 0.0,
        "query": str(row.get(prefix + "_query") or ""),
    }


def _path(pid: int, parents: Dict[int, List[int]], seen: tuple = ()) -> List[int]:
    if pid in seen:
        return [pid]
    ancestors = parents.get(pid) or []
    if not ancestors:
        return [pid]
    return _path(ancestors[0], parents, seen + (pid,)) + [pid]


def _idle(connection: Any, engine: str, thresholds: Thresholds, max_rows: int) -> Dict[str, Any]:
    if engine == "postgres":
        sql = IDLE_SQL_POSTGRES % {"limit": max(1, max_rows)}
    else:
        sql = IDLE_SQL_MYSQL % {"limit": max(1, max_rows),
                                "idle_seconds": int(thresholds.idle_in_xact_seconds)}
    rows = _run(connection, sql)
    sessions = []
    for row in rows:
        item = dict(row)
        item["query"] = mask_text(str(item.get("query") or ""))
        sessions.append(item)
    return {"sessions": sessions, "count": len(sessions)}


def _run(connection: Any, sql: str) -> List[dict]:
    try:
        return [dict(row) for row in connection.execute(sql)]
    except QueryFailed:
        return []


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return 0.0


def _actions(tree: Dict[str, Any], engine: str) -> List[str]:
    if not tree["chains"]:
        return ["No session is waiting on a lock right now. If queries still hang, check the "
                "application's own timeouts and the query plans (explain_slow_query)."]
    actions = []
    for root in tree["root_blockers"]:
        node = tree["nodes"].get(root, {})
        who = f"pid {root}"
        if node.get("app"):
            who += f" ({node['app']}"
            who += f", {node['user']})" if node.get("user") else ")"
        transaction = node.get("transaction_seconds") or 0
        actions.append(
            f"Root blocker {who}: transaction open {transaction:.0f}s, state "
            f"'{node.get('state') or 'unknown'}'. Inspect it with "
            f"SELECT * FROM pg_stat_activity WHERE pid = {root};"
            if engine == "postgres" else
            f"Root blocker {who}: inspect it in performance_schema.threads / SHOW PROCESSLIST."
        )
        if engine == "postgres":
            actions.append(
                f"If it must go: pg_cancel_backend({root}) aborts only its current statement; "
                f"pg_terminate_backend({root}) ends the session and rolls its transaction back. "
                "Start with cancel, and never terminate an autovacuum worker or a walsender."
            )
        else:
            actions.append(f"If it must go: KILL {root}; it rolls the transaction back.")
    actions.append("Then remove the cause: keep transactions short, never wait for a human or an "
                   "external API inside a transaction, and touch tables in a consistent order.")
    return actions


def render_markdown(result: Dict[str, Any]) -> str:
    summary = result["summary"]
    lines: List[str] = [
        f"## Lock wait tree — {result.get('engine', '')} {result.get('server_version', '')}".rstrip(),
        "",
        f"- target: `{result.get('target', '')}`",
        f"- blocked sessions: **{summary['blocked_sessions']}**, chains: {summary['lock_chains']}, "
        f"longest wait: {summary['max_wait_seconds']}s",
        f"- idle in transaction: {summary['idle_in_transaction']}",
        "- sessions by state: " + ", ".join(f"{key}={value}" for key, value in
                                             (summary.get("sessions_by_state") or {}).items()),
        "",
    ]
    chains = result.get("chains") or []
    if chains:
        lines.append("### Chains")
        lines.append("")
        for chain in chains:
            lines.append(f"**root pid {chain['root_pid']} → pid {chain['blocked_pid']}** "
                         f"(depth {chain['depth']}, waited {chain['wait_seconds']}s on "
                         f"{chain['object']} {chain['lock_mode']})")
            if chain.get("also_blocked"):
                lines.append("")
                lines.append("also waiting behind the same root: "
                             + ", ".join(f"pid {pid}" for pid in chain["also_blocked"]))
            lines.append("")
            for node in chain["nodes"]:
                indent = "  " * node.get("depth", 0)
                marker = "●" if node.get("role") == "root" else "└─"
                extra = []
                if node.get("state"):
                    extra.append(str(node["state"]))
                if node.get("transaction_seconds"):
                    extra.append(f"txn {node['transaction_seconds']:.0f}s")
                if node.get("wait_seconds"):
                    extra.append(f"wait {node['wait_seconds']}s")
                lines.append(
                    f"{indent}{marker} pid {node.get('pid')} [{node.get('role')}] "
                    f"{node.get('app') or '-'} ({node.get('user') or '-'}"
                    + (f", {', '.join(extra)}" if extra else "") + ")"
                )
                if node.get("query"):
                    lines.append(f"{indent}   `{mask_text(str(node['query']))[:180]}`")
            lines.append("")
    else:
        lines.append("No session is waiting on a lock right now.")
        lines.append("")

    idle = result.get("idle_in_transaction") or []
    if idle:
        lines.append("### Idle in transaction")
        lines.append("")
        lines.append("| pid | app | user | idle s | txn s | query |")
        lines.append("| ---: | --- | --- | ---: | ---: | --- |")
        for row in idle:
            lines.append("| {pid} | {app} | {user} | {idle} | {xact} | `{query}` |".format(
                pid=row.get("pid", ""), app=row.get("app") or "-", user=row.get("user") or "-",
                idle=row.get("idle_seconds", "-"), xact=row.get("xact_seconds", "-"),
                query=mask_text(str(row.get("query") or ""))[:120].replace("|", "\\|"),
            ))
        lines.append("")

    lines.append("### What to do")
    lines.append("")
    for action in result.get("actions") or []:
        lines.append(f"- {action}")
    lines.append("")
    lines.append("### Notes")
    lines.append("")
    for note in result.get("notes") or []:
        lines.append(f"- {note}")
    return "\n".join(lines).strip() + "\n"
