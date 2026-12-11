"""SQL guardrails for the parts of db-doctor that accept SQL from someone else.

The CLI only runs statements it wrote itself. The MCP server is different: a
model writes the SQL. Everything in this module exists so that the worst a
model (or a prompt injection hidden in a ticket) can do with ``explain_slow_query``
is run one read-only statement with a timeout.

What is enforced here, before a connection is even opened:

* exactly one statement - ``;`` inside a literal does not count;
* the statement must start with ``SELECT``, ``WITH``, ``VALUES`` or ``TABLE``
  (``EXPLAIN`` only where db-doctor itself wraps the statement);
* no write, DDL, transaction-control or ``COPY`` keyword anywhere;
* no ``SELECT ... INTO`` and no row-locking clause (``FOR UPDATE``/``FOR SHARE``);
* no known side-effecting function: ``pg_sleep*``, ``pg_terminate_backend``,
  ``nextval``, ``lo_import``, ``dblink``, ``pg_read_file``, advisory locks,
  ``set_config`` ...

Defence in depth continues on the server: the session is opened with
``default_transaction_read_only = on`` and ``statement_timeout``, so even a
function that slipped through cannot commit a write.
"""

from __future__ import annotations

import re
from typing import List, Sequence

from db_doctor.errors import GuardrailError

MAX_SQL_LENGTH = 20000

READ_STARTS = ("select", "with", "values", "table")
EXPLAIN_STARTS = READ_STARTS + ("explain",)

# Any of these as a bare token means the statement is not a plain read.
FORBIDDEN_KEYWORDS = (
    # writes
    "insert", "update", "delete", "merge", "truncate", "upsert",
    # DDL / privileges
    "create", "alter", "drop", "grant", "revoke", "comment", "security",
    "ownership", "rename", "detach", "attach", "partition",
    # maintenance / bulk
    "copy", "vacuum", "analyze", "analyse", "reindex", "cluster", "refresh",
    "discard", "checkpoint", "load",
    # transaction and session control
    "begin", "commit", "rollback", "savepoint", "release", "start", "abort",
    "set", "reset", "show", "lock", "unlock", "listen", "unlisten", "notify",
    "prepare", "execute", "deallocate", "declare", "fetch", "move", "close",
    # procedural
    "do", "call", "import", "export",
)

# Functions with side effects or unbounded cost. Checked against the statement
# with string literals blanked out, so a literal 'pg_sleep' is harmless.
FORBIDDEN_FUNCTIONS = (
    "pg_sleep", "pg_sleep_for", "pg_sleep_until",
    "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf",
    "pg_rotate_logfile", "pg_switch_wal", "pg_create_restore_point",
    "pg_promote", "pg_drop_replication_slot", "pg_create_physical_replication_slot",
    "pg_create_logical_replication_slot", "pg_replication_origin_advance",
    "pg_log_backend_memory_contexts", "pg_backup_start", "pg_backup_stop",
    "lo_import", "lo_export", "lo_unlink", "lo_create", "lo_from_bytea",
    "lo_put", "lowrite",
    "dblink", "dblink_exec", "dblink_connect", "dblink_disconnect",
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_ls_waldir",
    "pg_ls_logdir", "pg_ls_tmpdir", "pg_stat_file",
    "pg_advisory_lock", "pg_advisory_lock_shared", "pg_advisory_xact_lock",
    "pg_advisory_xact_lock_shared", "pg_try_advisory_lock",
    "pg_try_advisory_xact_lock", "pg_try_advisory_lock_shared",
    "pg_try_advisory_xact_lock_shared",
    "nextval", "setval", "set_config", "txid_current", "pg_current_xact_id",
    "pg_xact_status", "pg_notify", "pg_import_system_collations",
    "pg_export_snapshot", "pg_switch_wal", "pg_wal_replay_pause",
    "pg_wal_replay_resume", "pg_terminate_backend",
    "load_file", "benchmark", "get_lock", "release_lock", "sleep",
)

FORBIDDEN_FUNCTION_RE = re.compile(
    r"\b(" + "|".join(sorted({re.escape(name) for name in FORBIDDEN_FUNCTIONS},
                             key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
DOLLAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def _scan_quoted(sql: str, start: int, quote: str) -> int:
    """Return the index just past a quoted literal that starts at ``start``."""
    index = start + 1
    length = len(sql)
    while index < length:
        if sql[index] == quote:
            if index + 1 < length and sql[index + 1] == quote:  # '' or "" escape
                index += 2
                continue
            return index + 1
        index += 1
    return length  # unterminated: consume the rest, the server will complain


def strip_comments(sql: str) -> str:
    """Remove ``--`` and nested ``/* */`` comments, keeping literals intact."""
    out: List[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char in ("'", '"'):
            end = _scan_quoted(sql, index, char)
            out.append(sql[index:end])
            index = end
        elif sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = length if newline < 0 else newline
            out.append(" ")
        elif sql.startswith("/*", index):
            depth = 1
            index += 2
            while index < length and depth:
                if sql.startswith("/*", index):
                    depth += 1
                    index += 2
                elif sql.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            out.append(" ")
        elif char == "$":
            match = DOLLAR_RE.match(sql, index)
            if match:
                tag = match.group(0)
                end = sql.find(tag, match.end())
                index = length if end < 0 else end + len(tag)
                out.append(sql[match.start():index])
            else:
                out.append(char)
                index += 1
        else:
            out.append(char)
            index += 1
    return "".join(out)


def split_statements(sql: str) -> List[str]:
    """Split on top-level ``;`` while respecting literals, identifiers and comments."""
    statements: List[str] = []
    current: List[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char in ("'", '"'):
            end = _scan_quoted(sql, index, char)
            current.append(sql[index:end])
            index = end
        elif sql.startswith("--", index):
            newline = sql.find("\n", index)
            end = length if newline < 0 else newline
            current.append(sql[index:end])
            index = end
        elif sql.startswith("/*", index):
            depth = 1
            end = index + 2
            while end < length and depth:
                if sql.startswith("/*", end):
                    depth += 1
                    end += 2
                elif sql.startswith("*/", end):
                    depth -= 1
                    end += 2
                else:
                    end += 1
            current.append(sql[index:end])
            index = end
        elif char == "$":
            match = DOLLAR_RE.match(sql, index)
            if match:
                tag = match.group(0)
                end = sql.find(tag, match.end())
                end = length if end < 0 else end + len(tag)
                current.append(sql[index:end])
                index = end
            else:
                current.append(char)
                index += 1
        elif char == ";":
            statements.append("".join(current))
            current = []
            index += 1
        else:
            current.append(char)
            index += 1
    statements.append("".join(current))
    return [statement for statement in statements if statement.strip()]


def unquoted_words(sql: str) -> List[str]:
    """Lower-cased keywords/identifiers outside literals and quoted identifiers."""
    words: List[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char in ("'", '"'):
            index = _scan_quoted(sql, index, char)
            continue
        if char == "$":
            match = DOLLAR_RE.match(sql, index)
            if match:
                end = sql.find(match.group(0), match.end())
                index = length if end < 0 else end + len(match.group(0))
                continue
        match = WORD_RE.match(sql, index)
        if match:
            words.append(match.group(0).lower())
            index = match.end()
            continue
        index += 1
    return words


def blank_literals(sql: str) -> str:
    """Replace the inside of string literals with spaces, keeping offsets."""
    out: List[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char == "'":
            end = _scan_quoted(sql, index, char)
            out.append("'" + " " * max(0, end - index - 2) + "'")
            index = end
        else:
            out.append(char)
            index += 1
    return "".join(out)


def _fail(rule: str, message: str, hint: str) -> GuardrailError:
    return GuardrailError(message, rule=rule, hint=hint)


def ensure_read_only_sql(sql: str, *, allow_explain: bool = False,
                         max_length: int = MAX_SQL_LENGTH) -> str:
    """Validate one read-only statement and return it without comments or ``;``.

    Raises :class:`GuardrailError` with a human-readable reason and a ``rule``
    attribute naming the check that refused it.
    """
    if not isinstance(sql, str):
        raise _fail("type", "sql must be a string", "Pass the SELECT statement as text.")
    text = sql.strip()
    if not text:
        raise _fail("empty", "sql is empty", "Pass the SELECT statement to explain.")
    if "\x00" in text:
        raise _fail("binary", "sql contains a NUL byte", "Send plain text SQL.")
    if len(text) > max_length:
        raise _fail(
            "length",
            f"sql is {len(text)} characters; the limit is {max_length}",
            "Explain one statement at a time.",
        )

    cleaned = strip_comments(text)
    pieces = split_statements(cleaned)
    if len(pieces) > 1:
        raise _fail(
            "multi_statement",
            f"sql contains {len(pieces)} statements; exactly one is allowed",
            "Send a single SELECT. Remove stacked statements and semicolons that separate them.",
        )
    if not pieces:
        raise _fail("empty", "sql is only a comment or a semicolon",
                    "Pass a real SELECT statement.")
    statement = pieces[0].strip().rstrip(";").strip()
    if not statement:
        raise _fail("empty", "sql is only a comment or a semicolon",
                    "Pass a real SELECT statement.")

    words = unquoted_words(statement)
    if not words:
        raise _fail("empty", "sql has no readable keywords", "Pass a real SELECT statement.")
    starts = EXPLAIN_STARTS if allow_explain else READ_STARTS
    if words[0] not in starts:
        raise _fail(
            "not_read",
            f"only {'/'.join(word.upper() for word in starts)} statements are allowed, not {words[0].upper()}",
            "db-doctor explains queries, it never runs anything that changes data.",
        )

    # Row-locking clauses: SELECT ... FOR UPDATE / FOR SHARE / FOR KEY SHARE.
    for index, word in enumerate(words):
        if word == "for" and index + 1 < len(words):
            following = words[index + 1]
            if following in ("update", "share", "key", "no"):
                raise _fail(
                    "locking_read",
                    "FOR UPDATE / FOR SHARE turns a read into a lock holder",
                    "Remove the locking clause; db-doctor only inspects plans.",
                )

    if re.search(r"\binto\b", blank_literals(statement), re.IGNORECASE):
        raise _fail(
            "select_into",
            "SELECT ... INTO writes a new table",
            "Remove the INTO clause.",
        )

    allowed = set(starts)
    for word in words:
        if word in FORBIDDEN_KEYWORDS and word not in allowed:
            raise _fail(
                "forbidden_keyword",
                f"the keyword {word.upper()} is not allowed in a read-only statement",
                "Writes, DDL, transaction control and session changes are refused before connecting.",
            )

    skeleton = blank_literals(statement)
    match = FORBIDDEN_FUNCTION_RE.search(skeleton)
    if match:
        name = match.group(1)
        raise _fail(
            "forbidden_function",
            f"the function {name}() is not allowed",
            "It can sleep, lock, terminate sessions or touch the filesystem outside a read.",
        )

    return statement


def allowed_statement(sql: str, *, allow_explain: bool = False) -> bool:
    """Boolean form used by tests and by the MCP tool router."""
    try:
        ensure_read_only_sql(sql, allow_explain=allow_explain)
    except GuardrailError:
        return False
    return True


def describe_rules() -> Sequence[str]:
    """Rules as shown by ``db-doctor-mcp --rules``."""
    return (
        "one statement per call, ; inside a literal does not split",
        "SELECT / WITH / VALUES / TABLE only",
        "no INSERT, UPDATE, DELETE, MERGE, TRUNCATE, DDL, GRANT or COPY",
        "no BEGIN/COMMIT/SET/RESET/SHOW/LOCK or other control statements",
        "no SELECT ... INTO and no FOR UPDATE / FOR SHARE",
        "no pg_sleep, pg_terminate_backend, nextval, lo_import, dblink, pg_read_file, advisory locks",
        "session is opened read-only with statement_timeout and lock_timeout",
        "connection strings and result rows are masked before they leave the server",
    )
