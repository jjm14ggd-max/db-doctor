"""Explain a statement without running it, then say what the plan means.

Two rules shape this module:

* **No ANALYZE.** ``EXPLAIN ANALYZE`` executes the statement. For a report
  query that is fine; for the statement that is currently melting the primary it
  is the last thing you want an agent to trigger. The plan here is the planner's
  estimate, and every note says so.
* **No SQL interpolation from the model.** Table and column names that reach a
  catalog query come out of the plan and are filtered to ``[A-Za-z0-9_$.]``
  before they are used in a literal.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from db_doctor.errors import QueryFailed
from db_doctor.guard import ensure_read_only_sql
from db_doctor.models import Thresholds

SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*)?$")
COLUMN_IN_FILTER = re.compile(
    r"(?:\(|\b)([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|<>|!=|>=|<=|>|<|~~\*?|!~~\*?|\bLIKE\b|\bILIKE\b|\bIN\b|\bBETWEEN\b|\bIS\b)",
    re.IGNORECASE,
)


def explain(connection: Any, sql: Any, *, include_plan: bool = True,
            max_rows: int = 25, thresholds: Optional[Thresholds] = None) -> Dict[str, Any]:
    """Return the plan, diagnosis points and the catalog context for one SELECT."""
    thresholds = thresholds or Thresholds()
    statement = ensure_read_only_sql(sql)
    engine = str(getattr(connection, "engine", "") or "")

    if engine == "postgres":
        rows, plan, used = _pg_explain(connection, statement)
        nodes = list(_pg_nodes(plan))
        relations = _pg_relations(connection, [n["relation"] for n in nodes if n.get("relation")],
                                  statement)
        indexes = _pg_indexes(connection, relations)
        findings = _pg_findings(nodes, relations, indexes, thresholds)
        summary = _summary(nodes, (plan.get("Plan") or {}).get("Total Cost")
                           if isinstance(plan, dict) else None)
        notes = [
            "EXPLAIN without ANALYZE: 'Plan Rows' and costs are planner estimates, not measurements.",
            "ANALYZE is refused on purpose: it executes the statement on the server.",
            "BUFFERS is requested, but PostgreSQL fills the buffer counters only when ANALYZE "
            "runs; this plan carries no I/O numbers.",
        ]
    elif engine == "mysql":
        rows, plan, used = _my_explain(connection, statement)
        nodes = list(_my_nodes(plan))
        relations = _my_relations(connection, [n["relation"] for n in nodes if n.get("relation")])
        indexes = _my_indexes(connection, [n["relation"] for n in nodes if n.get("relation")])
        findings = _my_findings(nodes, relations, indexes, thresholds)
        summary = _summary(nodes, None)
        notes = [
            "EXPLAIN FORMAT=JSON: estimates come from the optimizer's statistics.",
            "ANALYZE is refused: EXPLAIN ANALYZE would execute the statement.",
        ]
    else:
        raise QueryFailed(f"explain_slow_query does not support engine {engine!r}")

    result: Dict[str, Any] = {
        "engine": engine,
        "sql": statement,
        "explain_statement": used,
        "summary": summary,
        "findings": findings,
        "relations": relations[:max_rows],
        "existing_indexes": indexes[:max_rows],
        "notes": notes,
        "next_checks": _next_checks(findings),
        "analyzed": False,
    }
    if include_plan:
        result["plan"] = plan
    result["markdown"] = render_markdown(result)
    return result


# ------------------------------------------------------------------ PostgreSQL
def _pg_explain(connection: Any, statement: str) -> Tuple[List[dict], Dict[str, Any], str]:
    """Explain with buffers, falling back when the server refuses that option."""
    attempts = [
        "EXPLAIN (ANALYZE false, BUFFERS true, FORMAT JSON) " + statement,
        "EXPLAIN (ANALYZE false, FORMAT JSON) " + statement,
    ]
    last_error: Optional[Exception] = None
    for attempt in attempts:
        try:
            rows = connection.execute(attempt)
            return rows, _load_plan(rows), attempt
        except QueryFailed as exc:
            last_error = exc
            if "EXPLAIN" not in str(exc).upper():
                raise
    raise QueryFailed(f"could not explain the statement: {last_error}")


def _load_plan(rows: Sequence[dict]) -> Dict[str, Any]:
    if not rows:
        return {}
    row = dict(rows[0])
    value: Any = None
    for key in ("QUERY PLAN", "query plan", "QUERY_PLAN"):
        if key in row:
            value = row[key]
            break
    if value is None and row:
        value = next(iter(row.values()))
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise QueryFailed(f"the server returned a plan that is not JSON: {exc}") from exc
    if isinstance(value, list):
        return dict(value[0]) if value and isinstance(value[0], dict) else {}
    if isinstance(value, dict):
        return value
    return {}


def _pg_nodes(plan: Dict[str, Any], depth: int = 0,
              parent: Optional[Dict[str, Any]] = None) -> Iterable[Dict[str, Any]]:
    for node in _iter_pg_plan(plan, depth, parent):
        yield node


def _iter_pg_plan(node: Any, depth: int, parent: Any) -> Iterable[Dict[str, Any]]:
    if not isinstance(node, dict) or not node:
        return
    plan = node.get("Plan", node)
    if not isinstance(plan, dict):
        return
    normalized = {
        "type": str(plan.get("Node Type") or ""),
        "relation": str(plan.get("Relation Name") or ""),
        "alias": str(plan.get("Alias") or ""),
        "join_type": str(plan.get("Join Type") or ""),
        "plan_rows": _number(plan.get("Plan Rows")),
        "startup_cost": _number(plan.get("Startup Cost")),
        "total_cost": _number(plan.get("Total Cost")),
        "plan_width": _number(plan.get("Plan Width")),
        "filter": str(plan.get("Filter") or ""),
        "index_cond": str(plan.get("Index Cond") or ""),
        "recheck_cond": str(plan.get("Recheck Cond") or ""),
        "hash_cond": str(plan.get("Hash Cond") or ""),
        "merge_cond": str(plan.get("Merge Cond") or ""),
        "sort_keys": list(plan.get("Sort Key") or []),
        "parallel_aware": bool(plan.get("Parallel Aware")),
        "workers": _number(plan.get("Workers Planned")),
        "depth": depth,
        "parent_type": str((parent or {}).get("Node Type") or ""),
    }
    yield normalized
    for child in plan.get("Plans") or []:
        for item in _iter_pg_plan(child, depth + 1, plan):
            yield item


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _pg_relations(connection: Any, names: Sequence[str],
                  statement: str = "") -> List[Dict[str, Any]]:
    wanted = _safe_names(names)
    if not wanted:
        return []
    hints = {name.lower() for name in
             re.findall(r"\b([A-Za-z_][A-Za-z0-9_$]*\.[A-Za-z_][A-Za-z0-9_$]*)\b", statement or "")}
    qualified = [name for name in wanted if "." in name]
    unqualified = [name.split(".")[-1] for name in wanted]
    literals = ", ".join("'" + name.replace("'", "''") + "'" for name in unqualified)
    qualifiers = ", ".join("'" + name.replace("'", "''") + "'" for name in qualified) or "NULL"
    sql = (
        "SELECT c.relname AS relation, n.nspname AS schema,\n"
        "       pg_table_is_visible(c.oid) AS visible,\n"
        "       GREATEST(c.reltuples, 0)::bigint AS estimated_rows,\n"
        "       pg_total_relation_size(c.oid) AS total_bytes,\n"
        "       COALESCE(s.seq_scan, 0) AS seq_scan,\n"
        "       COALESCE(s.idx_scan, 0) AS idx_scan,\n"
        "       COALESCE(s.n_live_tup, 0) AS live_rows\n"
        "FROM pg_class c\n"
        "JOIN pg_namespace n ON n.oid = c.relnamespace\n"
        "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid\n"
        f"WHERE (c.relname IN ({literals})\n"
        f"       OR (n.nspname || '.' || c.relname) IN ({qualifiers}))\n"
        "  AND c.relkind IN ('r', 'm', 'p')\n"
        "  AND n.nspname NOT IN ('pg_catalog', 'information_schema')\n"
    )
    try:
        rows = [dict(row) for row in connection.execute(sql)]
    except QueryFailed:
        return []
    # A plan says "orders", not "public.orders". Prefer a schema the statement named,
    # then a table on the search_path, then the largest one.
    rows.sort(key=lambda row: ((str(row.get("schema", "")).lower() + "."
                                + str(row.get("relation", "")).lower()) in hints,
                               bool(row.get("visible")),
                               row.get("total_bytes") or 0), reverse=True)
    seen: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        seen.setdefault(str(row.get("relation")), row)
    return list(seen.values())


def _pg_indexes(connection: Any, relations: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    conditions: List[str] = []
    for row in relations:
        table = str(row.get("relation") or "")
        schema = str(row.get("schema") or "")
        if not table:
            continue
        table_sql = "'" + table.replace("'", "''") + "'"
        if schema:
            schema_sql = "'" + schema.replace("'", "''") + "'"
            conditions.append(f"(tablename = {table_sql} AND schemaname = {schema_sql})")
        else:
            conditions.append(f"tablename = {table_sql}")
    if not conditions:
        tables = _safe_names([str(row.get("relation") or "") for row in relations])
        if not tables:
            return []
        literals = ", ".join("'" + name.replace("'", "''") + "'" for name in tables)
        conditions = [f"tablename IN ({literals})"]
    sql = (
        "SELECT schemaname, tablename, indexname, indexdef\n"
        "FROM pg_indexes\n"
        "WHERE (" + " OR ".join(conditions) + ")\n"
        "  AND schemaname NOT IN ('pg_catalog', 'information_schema')\n"
        "ORDER BY tablename, indexname\n"
        "LIMIT 100"
    )
    try:
        return [dict(row) for row in connection.execute(sql)]
    except QueryFailed:
        return []


def _pg_findings(nodes: List[Dict[str, Any]], relations: List[Dict[str, Any]],
                 indexes: List[Dict[str, Any]], thresholds: Thresholds) -> List[Dict[str, Any]]:
    relation_map = {str(row.get("relation")): row for row in relations}
    index_columns = _index_columns(indexes)
    findings: List[Dict[str, Any]] = []
    index_advice_given: set = set()

    for node in nodes:
        kind = node["type"]
        relation = node["relation"]
        rows = node["plan_rows"]
        stats = relation_map.get(relation, {})
        table_rows = _number(stats.get("estimated_rows"))
        # A sequential scan reads the whole table even when the filter lets few rows through.
        scanned = max(rows, table_rows)
        detail = _node_label(node)

        if kind == "Seq Scan" and relation:
            columns = _filter_columns(node)
            covered = _covered_by(columns, index_columns.get(relation, []))
            if scanned >= thresholds.seqscan_min_rows:
                if node["filter"] and rows < scanned:
                    message = (f"full scan of {relation}: about {int(scanned):,} rows read, "
                               f"~{int(rows):,} of them survive the filter")
                else:
                    message = f"full scan of {relation}, about {int(scanned):,} rows read"
                index_advice_given.add((relation, tuple(columns)))
                findings.append(_finding(
                    "warning", "sequential_scan", detail, message,
                    _index_suggestion(relation, columns, covered),
                    evidence={"plan_rows": rows, "table_rows": table_rows,
                              "filter": node["filter"], "table_bytes": stats.get("total_bytes")},
                ))
            elif node["filter"]:
                findings.append(_finding(
                    "info", "sequential_scan_small", detail,
                    f"full scan of {relation}, but only about {int(scanned):,} rows",
                    "A small table is often cheaper to scan than to index; leave it unless it grows.",
                ))
        if kind == "Nested Loop" and node["depth"] == 0:
            outer = _child_rows(nodes, node)
            if outer >= 1000:
                findings.append(_finding(
                    "warning", "nested_loop_wide", detail,
                    f"nested loop driven by about {int(outer):,} outer rows",
                    "A nested loop repeats the inner scan once per outer row. If the inner side is "
                    "not an index lookup, a hash join usually wins; check the join columns' indexes "
                    "and the row estimate.",
                    evidence={"outer_rows": outer, "join_type": node["join_type"]},
                ))
        if kind == "Sort" and rows >= 10000:
            findings.append(_finding(
                "notice", "large_sort", detail,
                f"sort over about {int(rows):,} rows",
                "A sort that does not fit work_mem spills to temp files. Reduce the row count "
                "before the sort (index order, earlier filter) or raise work_mem for the session.",
                evidence={"sort_keys": node["sort_keys"], "plan_rows": rows},
            ))
        if kind == "Hash" and rows >= 100000:
            findings.append(_finding(
                "notice", "large_hash", detail,
                f"hash table built from about {int(rows):,} rows",
                "Check work_mem for this query; a hash that spills shows up as temp I/O in "
                "pg_stat_database.",
                evidence={"plan_rows": rows},
            ))
        if kind in ("Function Scan", "Subquery Scan", "CTE Scan", "Values Scan") and rows >= 1000:
            findings.append(_finding(
                "notice", "materialized_scan", detail,
                f"{kind} producing about {int(rows):,} rows",
                "Look at what feeds it: a CTE is materialized on PostgreSQL 11 and earlier, and a "
                "function scan calls the function for every row unless it is marked STABLE/IMMUTABLE.",
            ))
        if node["filter"] and scanned >= thresholds.seqscan_min_rows and not node["index_cond"]:
            columns = _filter_columns(node)
            if (columns and not _covered_by(columns, index_columns.get(relation, [])) and relation
                    and (relation, tuple(columns)) not in index_advice_given):
                findings.append(_finding(
                    "warning", "unindexed_filter", detail,
                    f"filter on {relation} is applied after reading {int(scanned):,} rows, and no "
                    f"index covers {', '.join(columns[:4])}",
                    f"CREATE INDEX CONCURRENTLY ... ON {relation} ({', '.join(columns[:4])}); "
                    "or let an existing index lead with these columns.",
                    evidence={"filter": node["filter"], "plan_rows": node["plan_rows"],
                              "table_rows": table_rows},
                ))
    return findings


def _child_rows(nodes: List[Dict[str, Any]], node: Dict[str, Any]) -> float:
    children = [n for n in nodes if n["depth"] == node["depth"] + 1
                and n["parent_type"] == node["type"]]
    return max((child["plan_rows"] for child in children), default=0.0)


def _filter_columns(node: Dict[str, Any]) -> List[str]:
    text = " ".join(filter(None, (node.get("filter"), node.get("index_cond"), node.get("hash_cond"))))
    seen: List[str] = []
    for match in COLUMN_IN_FILTER.finditer(text):
        name = match.group(1)
        if name.lower() in ("and", "or", "not", "null", "true", "false"):
            continue
        if name not in seen:
            seen.append(name)
    return seen


def _index_columns(indexes: Sequence[Dict[str, Any]]) -> Dict[str, List[List[str]]]:
    result: Dict[str, List[List[str]]] = {}
    for index in indexes:
        table = str(index.get("tablename") or index.get("table_name") or "")
        definition = str(index.get("indexdef") or "")
        columns = _columns_from_indexdef(definition)
        if not columns:
            columns = [part.strip() for part in str(index.get("columns") or "").split(",") if part.strip()]
        result.setdefault(table, []).append(columns)
    return result


def _columns_from_indexdef(definition: str) -> List[str]:
    match = re.search(r"\((.*)\)\s*(?:WHERE|$)", definition, re.IGNORECASE | re.DOTALL)
    if not match:
        return []
    inner = match.group(1)
    columns: List[str] = []
    depth = 0
    current = ""
    for char in inner:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            columns.append(current.strip())
            current = ""
        else:
            current += char
    if current.strip():
        columns.append(current.strip())
    cleaned = []
    for column in columns:
        name = column.split()[0].strip('"') if column.split() else ""
        if name:
            cleaned.append(name)
    return cleaned


def _covered_by(columns: Sequence[str], index_sets: Sequence[Sequence[str]]) -> List[str]:
    """Columns that lead an existing index (so a filter on them is indexable)."""
    covered: List[str] = []
    for column in columns:
        for index in index_sets:
            if index and index[0].strip('"').lower() == column.lower():
                covered.append(column)
                break
    return covered


def _index_suggestion(relation: str, columns: Sequence[str], covered: Sequence[str]) -> str:
    candidates = [column for column in columns if column not in covered]
    if covered:
        return (f"An index already leads with {', '.join(covered)}; check why the planner did not "
                "choose it (stale statistics, a cast or function on the column, a low-selectivity "
                "filter). Run ANALYZE on the table before adding another index.")
    if candidates:
        return (f"Consider an index leading with {', '.join(candidates[:4])} on {relation}, or a "
                "composite index matching the filter and ORDER BY. Verify with EXPLAIN after "
                "ANALYZE, and create it CONCURRENTLY.")
    return ("No filter column could be extracted from the plan. Check the ORDER BY, the join "
            "columns and whether the query really needs every row.")


def _node_label(node: Dict[str, Any]) -> str:
    label = node["type"] or "node"
    if node["relation"]:
        label += f" on {node['relation']}"
    if node["join_type"]:
        label += f" ({node['join_type']} join)"
    if node["parallel_aware"]:
        label += " [parallel]"
    return label


def _finding(severity: str, code: str, node: str, message: str, suggestion: str,
             evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "severity": severity,
        "code": code,
        "node": node,
        "message": message,
        "suggestion": suggestion,
        "evidence": evidence or {},
    }


def _summary(nodes: List[Dict[str, Any]], total_cost: Any) -> Dict[str, Any]:
    if not nodes:
        return {"nodes": 0, "plan_rows": 0, "total_cost": 0, "seq_scans": 0, "costliest": None}
    costliest = max(nodes, key=lambda node: node["total_cost"])
    return {
        "nodes": len(nodes),
        "plan_rows": max(node["plan_rows"] for node in nodes),
        "total_cost": _number(total_cost) or costliest["total_cost"],
        "seq_scans": sum(1 for node in nodes if node["type"] == "Seq Scan"),
        "costliest": _node_label(costliest),
    }


def _next_checks(findings: List[Dict[str, Any]]) -> List[str]:
    checks: List[str] = []
    if any(item["code"] in ("sequential_scan", "unindexed_filter") for item in findings):
        checks.append("Run diagnose_health with checks=['seqscan','indexes'] on the same target.")
    checks.append("Run ANALYZE on the table, then explain again: estimates change after statistics.")
    checks.append("If the plan looks fine but the query is slow, call analyze_lock_tree: it may be "
                  "waiting, not scanning.")
    checks.append("For the same statement's real mean time, read pg_stat_statements (mean_exec_time, "
                  "shared_blks_read, temp_blks_written) if the extension is installed.")
    return checks


# ------------------------------------------------------------------------ MySQL
def _my_explain(connection: Any, statement: str) -> Tuple[List[dict], Dict[str, Any], str]:
    attempt = "EXPLAIN FORMAT=JSON " + statement
    rows = connection.execute(attempt)
    plan = _load_mysql_plan(rows)
    return rows, plan, attempt


def _load_mysql_plan(rows: Sequence[dict]) -> Dict[str, Any]:
    if not rows:
        return {}
    row = dict(rows[0])
    value = row.get("EXPLAIN") or row.get("explain") or next(iter(row.values()), None)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {"raw": value}
    return value if isinstance(value, dict) else {}


def _my_nodes(plan: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    query_block = plan.get("query_block") or {}

    def walk(table: Any, depth: int, parent: str) -> Iterable[Dict[str, Any]]:
        if not isinstance(table, dict):
            return
        if "nested_loop" in table:
            for item in table.get("nested_loop") or []:
                for node in walk(item.get("table") if isinstance(item, dict) else item, depth + 1, "nested_loop"):
                    yield node
            return
        if "table" in table and isinstance(table["table"], dict):
            for node in walk(table["table"], depth + 1, parent):
                yield node
            return
        access = str(table.get("access_type") or "")
        rows = _number(table.get("rows_examined_per_scan") or table.get("rows_produced_per_join"))
        if not access and not table.get("table_name"):
            return
        kind = {"ALL": "Full Table Scan", "index": "Full Index Scan", "range": "Index Range Scan",
                "ref": "Index Lookup", "eq_ref": "Unique Index Lookup", "const": "Constant Lookup",
                "system": "System Row", "index_merge": "Index Merge", "fulltext": "Fulltext Scan"}.get(
            access, access or "Table Access")
        yield {
            "type": kind,
            "relation": str(table.get("table_name") or ""),
            "join_type": str(table.get("using_join_buffer") or ""),
            "plan_rows": rows,
            "total_cost": _number((table.get("cost_info") or {}).get("read_cost")),
            "filter": str(table.get("attached_condition") or ""),
            "index_cond": str(table.get("key") or ""),
            "possible_keys": list(table.get("possible_keys") or []),
            "used_key": str(table.get("key") or ""),
            "filtered": _number(table.get("filtered")),
            "depth": depth,
            "parent_type": parent,
            "parallel_aware": False,
            "sort_keys": [],
        }
        for key in ("ordering_operation", "grouping_operation", "duplicates_removal"):
            if isinstance(table.get(key), dict):
                for node in walk(table[key], depth + 1, key):
                    yield node

    yield from walk(query_block, 0, "")


def _my_relations(connection: Any, names: Sequence[str]) -> List[Dict[str, Any]]:
    wanted = _safe_names(names)
    if not wanted:
        return []
    literals = ", ".join("'" + name.split(".")[-1].replace("'", "''") + "'" for name in wanted)
    sql = (
        "SELECT table_name AS relation, table_rows AS estimated_rows,\n"
        "       data_length + index_length AS total_bytes\n"
        "FROM information_schema.tables\n"
        f"WHERE table_schema = DATABASE() AND table_name IN ({literals})"
    )
    try:
        return [dict(row) for row in connection.execute(sql)]
    except QueryFailed:
        return []


def _my_indexes(connection: Any, names: Sequence[str]) -> List[Dict[str, Any]]:
    wanted = _safe_names(names)
    if not wanted:
        return []
    literals = ", ".join("'" + name.split(".")[-1].replace("'", "''") + "'" for name in wanted)
    sql = (
        "SELECT table_name AS tablename, index_name AS indexname,\n"
        "       GROUP_CONCAT(column_name ORDER BY seq_in_index) AS columns,\n"
        "       non_unique\n"
        "FROM information_schema.statistics\n"
        f"WHERE table_schema = DATABASE() AND table_name IN ({literals})\n"
        "GROUP BY table_name, index_name, non_unique\n"
        "ORDER BY table_name, index_name\n"
        "LIMIT 100"
    )
    try:
        return [dict(row) for row in connection.execute(sql)]
    except QueryFailed:
        return []


def _my_findings(nodes: List[Dict[str, Any]], relations: List[Dict[str, Any]],
                 indexes: List[Dict[str, Any]], thresholds: Thresholds) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    for node in nodes:
        detail = _node_label(node)
        if node["type"] == "Full Table Scan" and node["relation"]:
            severity = "warning" if node["plan_rows"] >= thresholds.seqscan_min_rows // 10 else "info"
            suggestion = (
                f"No index is used on {node['relation']}. Check possible_keys "
                f"({', '.join(node['possible_keys']) or 'none'}) and the attached condition; add a "
                "composite index that leads with the filter columns."
                if node["possible_keys"] else
                f"No index exists for the filter on {node['relation']}; consider a composite index "
                "leading with the filter columns."
            )
            findings.append(_finding(
                severity, "full_table_scan", detail,
                f"full table scan of {node['relation']}, about {int(node['plan_rows']):,} rows examined",
                suggestion,
                evidence={"filtered_pct": node["filtered"], "condition": node["filter"]},
            ))
        if node["plan_rows"] >= 1000 and node["filter"] and node["filtered"] and node["filtered"] <= 20:
            findings.append(_finding(
                "warning", "low_filtered_pct", detail,
                f"only about {node['filtered']:.0f}% of examined rows pass the condition",
                "Most of the work is thrown away. Lead the index with the filter column, or make "
                "the condition sargable (no function or cast on the column).",
            ))
        if node["possible_keys"] and not node["used_key"]:
            findings.append(_finding(
                "notice", "index_not_chosen", detail,
                f"the optimizer saw {', '.join(node['possible_keys'])} but chose no index",
                "Statistics may be stale (ANALYZE TABLE) or the condition may not be sargable.",
            ))
    return findings


# --------------------------------------------------------------------- helpers
def _safe_names(names: Sequence[str]) -> List[str]:
    cleaned: List[str] = []
    for name in names:
        text = str(name or "").strip()
        if text and SAFE_NAME.match(text) and text not in cleaned:
            cleaned.append(text)
    return cleaned


def render_markdown(result: Dict[str, Any]) -> str:
    """The human-readable half of what ``explain_slow_query`` returns."""
    summary = result.get("summary") or {}
    lines: List[str] = [
        f"## Execution plan — {result.get('engine', '')} (estimated, not executed)",
        "",
        f"- target: `{result.get('target', '')}`",
        f"- statement: `{_one_line(result.get('sql', ''), 200)}`",
        f"- nodes: {summary.get('nodes', 0)}, largest estimate: {int(summary.get('plan_rows', 0)):,} rows, "
        f"total cost: {summary.get('total_cost', 0):.1f}",
        f"- costliest node: {summary.get('costliest') or '-'}",
        "",
    ]
    findings = result.get("findings") or []
    if findings:
        lines.append("### Diagnosis points")
        lines.append("")
        for index, finding in enumerate(findings, 1):
            lines.append(f"{index}. **{finding['severity'].upper()}** `{finding['node']}` — {finding['message']}")
            lines.append(f"   - {finding['suggestion']}")
        lines.append("")
    else:
        lines.append("No structural problem was visible in the plan. That does not prove the query is "
                     "fast: check row estimates against reality and look at lock waits.")
        lines.append("")

    relations = result.get("relations") or []
    if relations:
        lines.append("### Referenced tables")
        lines.append("")
        lines.append("| table | est. rows | size | seq scans | index scans |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for row in relations:
            lines.append("| {relation} | {rows} | {size} | {seq} | {idx} |".format(
                relation=row.get("relation", ""),
                rows=_human_int(row.get("estimated_rows")),
                size=_human_bytes(row.get("total_bytes")),
                seq=_human_int(row.get("seq_scan")),
                idx=_human_int(row.get("idx_scan")),
            ))
        lines.append("")

    indexes = result.get("existing_indexes") or []
    lines.append("### Existing indexes")
    lines.append("")
    if indexes:
        for index in indexes:
            name = index.get("indexname") or index.get("index_name")
            table = index.get("tablename") or index.get("table_name")
            definition = index.get("indexdef") or index.get("columns")
            lines.append(f"- `{table}` `{name}` — {_one_line(str(definition), 160)}")
    else:
        lines.append("- none found on the referenced tables")
    lines.append("")

    lines.append("### Notes")
    lines.append("")
    for note in result.get("notes") or []:
        lines.append(f"- {note}")
    if result.get("next_checks"):
        lines.append("")
        lines.append("### Next")
        lines.append("")
        for item in result["next_checks"]:
            lines.append(f"- {item}")
    return "\n".join(lines).strip() + "\n"


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _human_int(value: Any) -> str:
    try:
        return f"{int(float(value)):,}"
    except (TypeError, ValueError):
        return str(value or "-")


def _human_bytes(value: Any) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"
