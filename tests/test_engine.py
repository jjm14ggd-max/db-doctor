"""Report assembly: context, scoring, exit codes and check selection."""

from db_doctor import checks as registry
from db_doctor.checks.base import Check
from db_doctor.engine import (
    build_context,
    overall_exit_code,
    parse_version_num,
    run,
    score_report,
)
from db_doctor.models import (
    SEVERITY_CRITICAL,
    SEVERITY_NOTICE,
    SEVERITY_WARNING,
    CheckResult,
    Finding,
    Thresholds,
)


def test_parse_version_num():
    assert parse_version_num("16.2") == 160002
    assert parse_version_num("13.11") == 130011
    assert parse_version_num("16.2 (Debian 16.2-1)") == 160002
    assert parse_version_num("8.0.36") == 80036
    assert parse_version_num("garbage") == 0


def test_build_context_reads_driver_info(fake_factory):
    conn = fake_factory()
    ctx = build_context(conn, Thresholds())
    assert ctx.engine == "postgres"
    assert ctx.server_version_num == 160002
    assert ctx.database == "demo"


def _result(*findings):
    return CheckResult(key="k", title="t", findings=list(findings))


def test_clean_report_scores_100():
    score, grade = score_report([_result()])
    assert (score, grade) == (100, "A")


def test_score_drops_by_severity():
    score, grade = score_report([
        _result(Finding(SEVERITY_CRITICAL, "c", "m")),
        _result(Finding(SEVERITY_WARNING, "w", "m"), Finding(SEVERITY_NOTICE, "n", "m")),
    ])
    assert score == 100 - 20 - 8 - 2
    assert grade == "C"


def test_score_never_goes_negative():
    findings = [Finding(SEVERITY_CRITICAL, f"c{i}", "m") for i in range(9)]
    score, grade = score_report([_result(*findings)])
    assert score == 0
    assert grade == "F"


def test_run_builds_a_report(fake_factory):
    conn = fake_factory(responses=[("pg_stat_user_indexes", [
        {"table_name": "orders", "index_name": "idx", "index_scans": 0,
         "index_bytes": 1024, "definition": "CREATE INDEX idx ...", "stats_age_seconds": 3600}
    ])])
    report = run(conn, [registry.BY_KEY["indexes"]])
    assert report.engine == "postgres"
    assert report.server_version == "16.2"
    assert report.host == "10.0.0.5:5432"
    assert report.tool_version
    assert report.score < 100
    assert report.counts[SEVERITY_NOTICE] == 1
    assert len(report.as_dict()["checks"]) == 1


def test_run_marks_unsupported_checks_as_skipped(fake_factory):
    class PostgresOnly(Check):
        key = "locks"
        title = "Locks"
        engines = ("postgres",)

        def queries(self, ctx):
            return []

        def analyze(self, rows, ctx):
            return [], {}

    conn = fake_factory(engine="mysql", info={"server_version": "8.0.36", "server_version_num": 80036})
    report = run(conn, [PostgresOnly()])
    assert report.results[0].status == "skipped"
    assert "not supported" in report.results[0].error


def test_exit_codes_follow_severity(fake_factory):
    conn = fake_factory()
    clean = run(conn, [registry.BY_KEY["locks"]])
    assert overall_exit_code(clean) == 0

    conn = fake_factory(
        responses=[("pg_locks", [{"blocked_pid": 2, "blocker_pid": 1, "wait_seconds": 60.0}])]
    )
    blocked = run(conn, [registry.BY_KEY["locks"]])
    assert blocked.counts[SEVERITY_CRITICAL] == 1
    assert overall_exit_code(blocked) == 2


def test_every_check_appears_in_registry_order():
    assert registry.keys() == ("locks", "transactions", "indexes", "bloat", "cache", "seqscan")


def test_resolve_accepts_aliases_and_lists():
    selected = registry.resolve(["lock,index", "bloat"])
    assert [check.key for check in selected] == ["locks", "indexes", "bloat"]


def test_resolve_all_returns_every_check():
    assert len(registry.resolve(["all"])) == len(registry.CHECKS)
    assert len(registry.resolve(None)) == len(registry.CHECKS)


def test_resolve_unknown_check_suggests():
    import pytest

    from db_doctor.errors import ConfigError

    with pytest.raises(ConfigError, match="Did you mean 'locks'"):
        registry.resolve(["lockk"])
