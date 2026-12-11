# db-doctor

**A read-only health check for PostgreSQL and MySQL that a DBA — or an AI agent — can run during an incident.**

![license](https://img.shields.io/badge/license-MIT-green)
![python](https://img.shields.io/badge/python-3.9%2B-blue)
![tests](https://img.shields.io/badge/tests-266%20collected-brightgreen)
![engines](https://img.shields.io/badge/PostgreSQL%2013%2B%20%7C%20MySQL%208.0-supported-blueviolet)
![dependencies](https://img.shields.io/badge/runtime%20dependencies-0-informational)
![mcp](https://img.shields.io/badge/MCP-stdio%20%C2%B7%204%20read--only%20tools-purple)

[English](#db-doctor) · [한국어 요약](#한국어-요약)

---

`db-doctor` answers the first five questions of any database incident with one
command: *who is blocking whom, what has been running too long, which indexes
are dead weight, which tables are bloated, and is the cache actually working?*

It is deliberately boring technology: six checks, plain `SELECT` statements, a
read-only session, a per-statement timeout, and zero required dependencies. The
same SQL it runs can be printed without connecting to a database, so it doubles
as a paste-ready diagnostic pack.

The same checks are also exposed as an **MCP server** (`db-doctor-mcp`), so an
agent can diagnose a database and draft an RCA without ever being handed the
ability to write: see [AI agents: the MCP server](#ai-agents-the-mcp-server).

```
$ db-doctor --dsn postgresql://dba@db.internal:5432/orders
```

## Why another tool?

| | |
| --- | --- |
| **Nothing to install on the server** | No extension, no agent, no `pg_stat_statements`. It uses catalogs and statistics views that exist everywhere. |
| **Safe on a primary** | Every statement is a `SELECT`, the session is `default_transaction_read_only`, and `statement_timeout` caps each query. |
| **Works with what you already have** | psycopg 3 or psycopg2 for PostgreSQL, PyMySQL / mysql-connector / MySQLdb for MySQL. Nothing else. |
| **Readable output** | Terminal tables, Markdown for the incident channel, JSON for CI. |

## What it checks

| Check | Finds | Why it matters |
| --- | --- | --- |
| `locks` | The blocking session tree: every blocked session, its wait time, the lock mode, and the chain of sessions blocking it. | The root blocker is the only session you need to act on. |
| `transactions` | Long-running queries, long transactions, and `idle in transaction` sessions. | They hold snapshots, block DDL and stop `VACUUM` from cleaning up. |
| `indexes` | Unused, duplicate, prefix-redundant and invalid indexes. | Every index is a write cost and disk. An invalid one is pure cost: maintained but ignored by the planner. |
| `bloat` | Dead tuples (PostgreSQL) and reclaimable pages / `DATA_FREE` (MySQL), with last vacuum times. | Bloat turns index lookups into extra page reads and hides the real table size. |
| `cache` | Buffer cache hit ratio (database and per table), temp-file spills, deadlocks, connection saturation. | Distinguishes "the query is slow" from "the working set does not fit in memory". |
| `seqscan` | Large tables read mostly by sequential scans. | Either a missing index or a query that reads the whole table — both worth knowing. |

Supported versions: **PostgreSQL 13+** (verified on 16.2), **MySQL 8.0+**
(`performance_schema.data_lock_waits` is required; verified on 8.0.43).

Each check's SQL, severity rule and remediation advice is documented in
[docs/checks.md](docs/checks.md).

## Install

Not on PyPI yet — install from source:

```bash
git clone https://github.com/jjm14ggd-max/db-doctor.git
cd db-doctor
python -m venv .venv && . .venv/bin/activate

pip install ".[postgres]"          # psycopg 3
pip install ".[mysql]"             # PyMySQL
pip install ".[postgres,mysql]"    # both
```

`psycopg2` is supported too (`.[postgres-legacy]`), and the tool reports the
exact `pip install` line when no driver is present.

## Quick start

```bash
# everything, terminal output
db-doctor --dsn postgresql://app@db.internal:5432/orders

# just locks and transactions, as a Markdown report for the incident channel
db-doctor --dsn "$DATABASE_URL" --checks locks,transactions --format markdown -o incident.md

# a JSON report for CI (exit code 2 when a critical finding exists)
db-doctor --dsn mysql://dba@10.0.0.12:3306/shop --format json -o report.json

# one self-contained HTML file to attach to the postmortem or a ticket
db-doctor --dsn "$DATABASE_URL" --format html -o incident.html

# no database access at all: print the SQL bundle
db-doctor --engine postgres --export-sql > diag.sql
```

The DSN can also come from `DB_DOCTOR_DSN`, and the engine from `--engine` or
the URL scheme. Passwords are never echoed: every message prints the DSN with
the password replaced by `********`.

### Privileges

A monitoring role is enough. On PostgreSQL, `pg_monitor` (or `pg_read_all_stats`
if you want other sessions' query text) is recommended; on MySQL, `PROCESS` plus
`SELECT` on `performance_schema`. Without it the tool still runs — other
sessions' queries simply show up with empty text — and the session itself only
needs `CONNECT` plus read access to catalogs and statistics views.

## Sample output

```
db-doctor 0.1.1  PostgreSQL 16.2  10.0.4.21:5432/orders  (as dba)
2026-12-11 01:36:30 +09:00  |  6 checks in 0.4s  |  read-only session  |  exit 2
Score 40/100 (F)  |  2 critical, 2 warning, 2 notice
--------------------------------------------------------------------------------

[1/6] Locks & blocking ....................................... OK  0 finding(s)
    longest wait 0.0s

[3/6] Index hygiene ..................................... WARNING  3 finding(s)

  WARNING  1 duplicate index pair
    These indexes have the same columns, operator classes and predicate. Every
    write pays for both, and only one can ever be chosen by the planner.
    ┌────────┬─────────────────────┬─────────────────────────┬────────┬─────────────
    │ table  │ index               │ duplicates              │ size   │ definition
    ├────────┼─────────────────────┼─────────────────────────┼────────┼─────────────
    │ orders │ idx_orders_customer │ idx_orders_customer_dup │ 152 KB │ CREATE INDEX…
    └────────┴─────────────────────┴─────────────────────────┴────────┴─────────────
    -> Keep the one that backs a constraint or has the better name, then DROP
       INDEX CONCURRENTLY the other. Verify first with pg_stat_user_indexes.idx_scan.

[4/6] Table bloat ...................................... CRITICAL  2 finding(s)

  CRITICAL  1 bloated table
    Worst is orders: 667 heap pages against 157 expected from average row width
    (76.4% above), about 4.0 MB reclaimable inside the table. This is an estimate…
    ┌────────┬────────┬─────────────┬─────────────┬────────────┬────────────────┬─────────
    │ table  │ size   │ reclaimable │ rows (est.) │ heap pages │ expected pages │ bloat %
    ├────────┼────────┼─────────────┼─────────────┼────────────┼────────────────┼─────────
    │ orders │ 6.4 MB │ 4.0 MB      │       5,000 │ 667        │ 157            │    76.4
    └────────┴────────┴─────────────┴─────────────┴────────────┴────────────────┴─────────
    -> VACUUM reuses this space for new rows; VACUUM FULL or pg_repack returns it
       to the filesystem (pg_repack does not take an exclusive lock).

[6/6] Sequential scan hotspots ......................... WARNING  1 finding(s)
    Worst is orders (85.7% of reads, 10,000 live rows, 6.4 MB).
    -> A small 'rows/scan' means many short scans: check for OR conditions or a
       cast that disables the index.
```

(Columns abridged for the README; the real tables fit a 110-column terminal. A
full Markdown report generated from a demo database — including a three-level
lock chain — is in [docs/sample-report.md](docs/sample-report.md).)

## Example reports

The four files below are unedited output from a real server, not hand-written
mock-ups. The database in each run is a deliberately sick demo schema: a
three-level lock chain, a long query, an idle-in-transaction session, unused /
duplicate / prefix-redundant indexes, a table with 75–80% dead space and a
50 000-row table read only by full scans.

| File | Server | Format | What it shows |
| --- | --- | --- | --- |
| [examples/sample-report-pg.md](examples/sample-report-pg.md) | PostgreSQL 16.2 | Markdown | The report pasted into an issue: two critical findings, a three-level lock chain `23 -> 26 -> 29`, 76.4% table bloat |
| [examples/sample-report-mysql.html](examples/sample-report-mysql.html) | MySQL 8.0.43 | HTML | The same six checks on MySQL: `DATA_FREE` bloat at 80.7%, `COUNT_FETCH`-based unused indexes, a 6s lock wait, one recorded deadlock |
| [examples/sample-report-pg.html](examples/sample-report-pg.html) | PostgreSQL 16.2 | HTML | The same PostgreSQL run as a single file for a postmortem doc |
| [examples/sample-report-mysql.md](examples/sample-report-mysql.md) | MySQL 8.0.43 | Markdown | The same MySQL run as Markdown |

The HTML files are one file each — inline CSS, no JavaScript, no external
assets, dark-mode and print aware — so they open on an air-gapped laptop and
survive being mailed around.

## Output formats

| `--format` | Use it for | Notes |
| --- | --- | --- |
| `table` (default) | Reading in a terminal | Box-drawing tables, CJK-aware width, colour when stdout is a TTY |
| `markdown` | GitHub issues, Slack, runbooks | Summary table + one section per check with recommendations |
| `json` | CI, dashboards, jq | `{"score", "grade", "counts", "checks": [{...,"findings":[{...,"rows"}]}]}` |
| `html` | Postmortem docs, tickets, mail | One self-contained page: inline CSS, no JavaScript, no external assets, dark-mode and print aware |

`-o report.md` infers `markdown` from the extension; `.json` and `.html` infer
JSON and HTML the same way.

## SQL only: `--export-sql` / `--dry-run`

```bash
db-doctor --engine postgres --checks bloat --export-sql
```

prints the exact statements the tool would run, with the thresholds already
baked into the `WHERE` clauses and a comment above each one. That is useful
when you cannot install anything on the host, when a firewall blocks you, or
when you want to review the SQL before pointing the tool at production.

## AI agents: the MCP server

`db-doctor-mcp` speaks the Model Context Protocol over stdio, so Claude Desktop,
Claude Code, Cursor or any MCP client can call four read-only tools. It needs no
MCP SDK at runtime — the transport is implemented in the package — and it keeps
the CLI's engine, checks and scoring, so a report from a chat window and a report
from a terminal cannot drift apart.

```bash
db-doctor-mcp --dsn postgresql://app@db.internal:5432/orders
db-doctor-mcp --profiles ~/.config/db-doctor/profiles.json   # credentials out of client config
db-doctor-mcp --dsn "$DSN" --pin-target                      # tool calls may not choose a target
```

```json
{
  "mcpServers": {
    "db-doctor": {
      "command": "db-doctor-mcp",
      "args": ["--dsn", "postgresql://app@db.internal:5432/orders", "--statement-timeout", "15"]
    }
  }
}
```

| Tool | What the agent gets | Writes? |
| --- | --- | --- |
| `diagnose_health` | The six checks, scored, as JSON + Markdown | never |
| `explain_slow_query` | `EXPLAIN` (never `ANALYZE`) of one SELECT, diagnosis points, existing indexes | never |
| `analyze_lock_tree` | Root blocker, full chains, wait times, idle-in-transaction sessions | never |
| `generate_rca_draft` | Measured evidence + ranked hypotheses + confirmation SQL + mitigation checklist + gaps | never |

The interesting part is the guardrail, not the tool list. SQL from the caller is
validated **before a connection is opened**: one statement, `SELECT`/`WITH` only,
no write or DDL keyword, no `SELECT INTO`, no `FOR UPDATE`, no `pg_sleep`,
`pg_terminate_backend`, `nextval`, `lo_import`, `dblink`, `pg_read_file` or
advisory locks. Literals are read as literals, so `WHERE note = 'delete from
orders'` still works. The session is then opened read-only with
`statement_timeout`, `lock_timeout` and `idle_in_transaction_session_timeout`, so
even a function the parser cannot see through fails at the server. Passwords,
e-mails, phone numbers, resident numbers and secret-named columns are masked
before a result leaves the process.

Full reference, threat model and client setup: **[docs/mcp.md](docs/mcp.md)**.
Real output from PostgreSQL 16.2: [examples/mcp/](examples/mcp/) — a three-level
lock chain, a 20 000 row sequential scan, an RCA draft, and the raw JSON-RPC
frames of a session.

## Safety model

* **Read-only.** Every statement is a `SELECT`/`WITH`. The session runs with
  `default_transaction_read_only = on` (PostgreSQL) or
  `SET SESSION TRANSACTION READ ONLY` (MySQL), so a mistake cannot write.
* **Bounded.** `--statement-timeout` (default 30s) caps every query,
  `lock_timeout = 10s` stops it queueing behind a DDL lock, and
  `idle_in_transaction_session_timeout` means a hung run cannot hold anything.
* **Small.** `LIMIT` on every list, aggregates in the server, no `pg_stat_statements`.
* **Discreet.** The password is redacted from every message, error and report.
* A test asserts that no exported statement contains a write keyword.

What that looks like on the wire — one connection, opened read-only, and every
check reusing it:

```mermaid
sequenceDiagram
    autonumber
    participant CLI as cli.py
    participant DRV as drivers/<br/>psycopg · PyMySQL
    participant DB as PostgreSQL / MySQL
    participant CHK as checks/
    participant REN as render/
    CLI->>DRV: connect(dsn, statement_timeout)
    DRV->>DB: SET default_transaction_read_only = on<br/>SET statement_timeout = 30s<br/>SET lock_timeout = 10s
    Note over DRV,DB: every later statement inherits this session
    loop each selected check
        CHK->>DRV: execute(one SELECT)
        DRV->>DB: query (capped at statement_timeout)
        DB-->>CHK: rows on a stable column contract
        CHK->>CHK: severity, metrics, recommendation
    end
    CHK-->>CLI: Report (score, grade, counts)
    CLI->>REN: render_report(report, format)
    REN-->>CLI: table | markdown | json | html
    CLI-->>CLI: exit 0 / 1 / 2 from the worst finding
```

## Exit codes

| Code | Meaning |
| ---: | --- |
| 0 | Clean (notices only) |
| 1 | At least one warning |
| 2 | At least one critical finding |
| 3 | Unexpected error |
| 4 | Bad arguments / configuration |
| 5 | Could not connect |
| 6 | A check could not query the server (permissions, version) |

```bash
# nightly drift check: fail the job only on critical findings
db-doctor --dsn "$DSN" --format json -o report.json || [ $? -ne 2 ]
```

## Thresholds

Every rule is a flag, so a report can be tuned to the instance instead of the
other way round:

| Flag | Default | Rule it drives |
| --- | ---: | --- |
| `--lock-wait-threshold` | 5s | warning at 5s, critical at 30s |
| `--long-query-threshold` | 60s | long-running query warning; critical at 5× |
| `--long-xact-threshold` | 300s | open transaction warning; critical at 1h |
| `--idle-in-xact-threshold` | 300s | idle in transaction warning; critical at 1h |
| `--cache-hit-threshold` | 99% | warning below 99%, critical below 90% |
| `--bloat-threshold` | 20% | notice at 20%, warning at 2×, critical at 75% |
| `--dead-tuple-threshold` | 10% | dead tuple warning; critical at 40% |
| `--seqscan-threshold` | 80% | share of scans that are sequential |
| `--seqscan-min-rows` | 10000 | tables smaller than this are ignored |
| `--min-table-size` | 1 MiB | tables smaller than this are ignored |
| `--top` | 10 | rows per finding table |

The score is 100 minus 20 per critical, 8 per warning and 2 per notice
(A ≥ 90, B ≥ 80, C ≥ 65, D ≥ 50). It is a summary, not a target: a single
critical finding matters more than the number.

## Architecture

```mermaid
flowchart LR
    CLI["cli.py<br/>argparse, exit codes"] --> ENG["engine.py<br/>score, grade, report"]
    ENG --> REG["checks/<br/>registry + 6 checks"]
    REG --> SQL["sql/postgres.py<br/>sql/mysql.py<br/>read-only SELECTs"]
    SQL --> DRV["drivers/<br/>psycopg · psycopg2<br/>PyMySQL · mysql-connector"]
    DRV --> DB[("Database")]
    ENG --> REN["render/<br/>table · markdown · json · html"]
    SQL -. "--export-sql" .-> OUT["SQL bundle"]
```

```
db_doctor/
├── cli.py              argument parsing, exit codes, output file handling
├── engine.py           runs the checks, scores the report
├── models.py           QuerySpec, Finding, CheckResult, Report, Thresholds
├── dsn.py              DSN parsing and password redaction
├── sqlset.py           the paste-ready SQL bundle
├── drivers/            optional adapters, imported only when connecting
├── sql/
│   ├── postgres.py     all PostgreSQL statements
│   └── mysql.py        all MySQL statements
├── checks/             one module per check: queries + judgement
├── render/             table, markdown, json, html
├── guard.py            SQL guardrails for caller-supplied SQL (MCP)
├── pii.py              masking of e-mails, phones, RRNs, cards, secret columns
├── profiles.py         dsn_or_profile resolution
└── mcp/                db-doctor-mcp: protocol, schemas, tools, plan, locks, rca
```

Each check is a pair: SQL that returns a **stable row contract** (the same column
names on both engines) and Python that turns those rows into findings, metrics
and a recommendation. That separation is why `--export-sql` can print exactly
what runs, and why adding a check touches three files.

## Verification

```
$ python -m pytest -q
233 passed, 21 skipped            # unit tests: 122 CLI + 111 MCP/guard/masking

$ DB_DOCTOR_TEST_DSN=postgresql://postgres@127.0.0.1:5432/postgres \
  python -m pytest tests/integration -m integration -v
33 passed                         # PostgreSQL 16.2: 12 CLI + 20 MCP stdio + 1 official-SDK interop

$ DB_DOCTOR_TEST_DSN_MYSQL=mysql://root@127.0.0.1:3306/db_doctor_it_my \
  python -m pytest tests/integration/test_mysql.py -m integration -v
10 passed                         # against a real MySQL 8.0.43

$ python -m pytest --collect-only
266 tests collected               # 233 unit + 33 integration (PostgreSQL); MySQL adds 10
```

The integration suites build a schema with real problems — a 20 000 row table
with dead tuples, a holder transaction that stops `VACUUM`, a three-level lock
chain, 50 000 rows behind full scans, a bloated table, an unused/duplicate/
prefix-redundant index — and assert the tool finds each one. Both suites also
execute **every exported statement** on the live server, so the SQL in the bundle
is verified, not just printed.

The MCP suite launches `python -m db_doctor.mcp` as a subprocess and drives it
with raw JSON-RPC lines, then repeats the handshake, `tools/list` and two tool
calls through the **official `mcp` Python SDK client** — so "it speaks MCP" is
not a claim resting on our own client. It also asserts that `DELETE`, stacked
statements, `pg_sleep` and `FOR UPDATE` are refused before a connection is
opened, and that a password in the DSN never appears in any frame.

The one honest gap: the MCP tools' MySQL path reuses the CLI's queries (verified
on 8.0.43) and adds `EXPLAIN FORMAT=JSON` parsing, but has only been exercised
against plan fixtures, not a live MySQL server, in this release.

```bash
docker run --rm -d --name dbtest -p 5432:5432 -e POSTGRES_PASSWORD=postgres postgres:16
DB_DOCTOR_TEST_DSN=postgresql://postgres:postgres@127.0.0.1:5432/postgres \
  python -m pytest tests/integration/test_postgres.py -m integration -v

docker run --rm -d --name dbtest-my -p 3306:3306 -e MYSQL_ROOT_PASSWORD=root mysql:8.0
mysql -h127.0.0.1 -uroot -proot -e 'CREATE DATABASE db_doctor_it_my'
DB_DOCTOR_TEST_DSN_MYSQL=mysql://root:root@127.0.0.1:3306/db_doctor_it_my \
  python -m pytest tests/integration/test_mysql.py -m integration -v
```

### What the MySQL 8.0.43 run changed

The MySQL path was written from the 8.0 catalog documentation and then executed
against a real 8.0.43 server. Four things behaved differently from the docs and
are now handled in code:

- `Innodb_deadlocks` is **not a status variable on 8.0.43**. The cache check now
  falls back to `performance_schema.events_errors_summary_global_by_error`
  (error 1213), which records the same deadlocks.
- The unused-index check counted `COUNT_STAR`, which also counts write I/O: the
  primary key of a table that only receives `UPDATE`s looked "used". It now
  counts `COUNT_FETCH` (reads only).
- The transaction check started from `information_schema.INNODB_TRX`, so a long
  `SELECT` — a report query, a `mysqldump`, a `SELECT SLEEP()` — was invisible,
  because a read-only statement never creates an InnoDB transaction. The query
  now starts from `PROCESSLIST` and joins `INNODB_TRX`, and still reports
  idle-in-transaction sessions (which show up as `COMMAND='Sleep'`).
- MySQL exposes full-scan **row reads**, not scan executions, so "rows/scan"
  cannot be computed. The report shows `full scans (est.)` instead of a
  hard-coded 1.

Recommendations are also engine-aware now: MySQL reports say
`ALTER TABLE ... DROP INDEX` / `EXPLAIN` / `wait_timeout` instead of
`DROP INDEX CONCURRENTLY` / `EXPLAIN (ANALYZE, BUFFERS)` /
`idle_in_transaction_session_timeout`, and the lock check fills in the blocker's
transaction age from `INNODB_TRX`.

## Design notes and limitations

* **Bloat is an estimate.** Expected heap pages come from `pg_stats` average
  column widths, the 24-byte tuple header and the real `relpages`. Toast tables,
  wide nullable columns, `fillfactor` and compressed columns skew it. The report
  says so and points at `pgstattuple` when a decision depends on the number.
* **`n_dead_tup` is not a DML counter.** PostgreSQL only refreshes it when a
  vacuum/analyze pass reports, so the dead-tuple finding means "rows that a
  vacuum pass left behind or has just counted", not "rows deleted since".
* **MySQL counts differently.** `performance_schema` counts full-scan *row
  reads*, not scan executions, so the report shows `full scans (est.)` (row
  reads divided by the table's row count) and `DATA_FREE` is space InnoDB will
  reuse, not actual fragmentation. The messages state the difference instead of
  pretending the numbers are comparable.
* **MySQL's deadlock counter moved.** `Innodb_deadlocks` is not a status
  variable on every 8.0 release (it is absent on 8.0.43); when it is missing the
  value comes from the error-1213 counter in `performance_schema`.
* **Unused indexes need time.** A 30-minute-old statistic says nothing. The
  finding includes how long the counters have been collecting.
* **No writes, ever.** There is no `--fix`. Recommendations are text; the DBA
  decides.

## Roadmap

- [x] `db-doctor-mcp`: read-only MCP server with SQL guardrails and an RCA draft workflow
- [ ] `pg_stat_statements` / `performance_schema` statement aggregation (opt-in)
- [ ] Replication lag and WAL/checkpointer checks
- [ ] `--watch N` for repeated sampling during an incident
- [ ] Per-check `--threshold` file (YAML) for fleet-wide defaults
- [ ] MCP: resources for saved reports, and cancellation of an in-flight call

## License

MIT © minidata — see [LICENSE](LICENSE).

---

## 한국어 요약

**db-doctor**는 PostgreSQL 13+와 MySQL 8.0+를 대상으로 하는 **읽기 전용** 장애·성능 진단 CLI입니다.
장애 대응 때 가장 먼저 확인하는 여섯 가지를 한 명령으로 정리합니다.

| 검사 | 내용 |
| --- | --- |
| `locks` | 누가 누구를 막고 있는지, 대기 시간과 락 체인(최상위 블로커까지) |
| `transactions` | 장기 실행 쿼리, 장기 트랜잭션, `idle in transaction` 세션 |
| `indexes` | 미사용·중복·선두 컬럼 중복(prefix)·무효(invalid) 인덱스 |
| `bloat` | 데드 튜플, 회수 가능한 페이지, 마지막 VACUUM 시각 |
| `cache` | 버퍼 캐시 적중률(DB·테이블), temp 파일, 데드락, 커넥션 포화도 |
| `seqscan` | 풀스캔 위주로 읽히는 대형 테이블 |

```bash
pip install ".[postgres]"                 # psycopg 3 (또는 .[mysql] → PyMySQL)
db-doctor --dsn postgresql://app@db:5432/orders
db-doctor --dsn "$DATABASE_URL" --checks locks,transactions --format markdown -o 장애보고.md
db-doctor --engine postgres --export-sql > diag.sql   # DB 연결 없이 진단 SQL만 출력
```

**안전장치**: 모든 SQL은 `SELECT`이고 세션은 읽기 전용(`default_transaction_read_only`),
문장별 `statement_timeout`(기본 30초), 비밀번호는 항상 `********`로 가립니다.
`--export-sql`은 실제 실행되는 SQL을 임계값까지 반영해 그대로 출력하므로,
운영 서버에 도구를 설치할 수 없을 때 붙여넣어 쓰거나 먼저 검토할 수 있습니다.

**출력**: 터미널 표(기본), Markdown(장애 채널·이슈), JSON(CI), HTML(포스트모템 문서·티켓 첨부용 단일 파일).
`examples/`에 PostgreSQL 16.2·MySQL 8.0.43 실서버에서 그대로 출력한 샘플 리포트 4개가 있습니다.
**종료 코드**: 0 정상 / 1 경고 / 2 치명적 / 4 설정 오류 / 5 연결 실패 / 6 조회 실패 — CI 게이트로 쓰기 좋습니다.

**검증**: 단위 테스트 119개, 실제 PostgreSQL 16.2 인티그레이션 테스트 12개, MySQL 8.0.43 인티그레이션 테스트 10개가 통과합니다.
인티그레이션 테스트는 데드 튜플·3단 락 체인·풀스캔 테이블·단편화 테이블·미사용/중복 인덱스를 실제로 만들어 검사하고,
`--export-sql`로 출력한 **모든 SQL(MySQL 10문장)을 실제 서버에서 실행**해 검증합니다.

### AI 에이전트용 MCP 서버 (0.2.0)

`db-doctor-mcp`는 같은 진단을 **MCP(Model Context Protocol) stdio 서버**로 노출합니다.
Claude Desktop·Claude Code·Cursor에서 바로 붙일 수 있고, MCP SDK 없이 프로토콜을 직접 구현해
런타임 의존성은 여전히 0입니다.

| MCP 툴 | 에이전트가 얻는 것 | 쓰기 |
| --- | --- | --- |
| `diagnose_health` | 6개 검사 결과·점수·구조화 JSON + Markdown | 없음 |
| `explain_slow_query` | `EXPLAIN`(ANALYZE 금지) 계획 + 진단 포인트 + 기존 인덱스 | 없음 |
| `analyze_lock_tree` | 최상위 블로커·락 체인·대기 시간·idle in transaction | 없음 |
| `generate_rca_draft` | 실측 근거 + 가설·확인 SQL·완화 체크리스트·공백 목록 | 없음 |

에이전트가 준 SQL은 **연결 전에** 검사합니다: 단일 문장, `SELECT`/`WITH`만, 쓰기·DDL 키워드 금지,
`SELECT INTO`·`FOR UPDATE` 금지, `pg_sleep`·`pg_terminate_backend`·`nextval`·`lo_import`·`dblink` 금지.
리터럴은 리터럴로 읽으므로 `WHERE note = 'delete from orders'`는 통과합니다.
세션은 읽기 전용 + `statement_timeout`으로 열고, 비밀번호·이메일·전화번호·주민번호·카드번호와
비밀 컬럼 값은 결과가 프로세스를 떠나기 전에 `***`로 가립니다.
자세한 내용은 [docs/mcp.md](docs/mcp.md), PostgreSQL 16.2 실측 출력은
[examples/mcp/](examples/mcp/)에 있습니다.

라이선스는 MIT이며, 코드·문서 어디에도 개인정보나 회사명은 포함하지 않았습니다.
