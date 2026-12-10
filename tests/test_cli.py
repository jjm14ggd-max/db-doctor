"""CLI wiring: argument handling, export mode, exit codes, end-to-end with a fake driver."""


import pytest

from db_doctor import cli
from db_doctor.errors import ConfigError


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert "db-doctor" in capsys.readouterr().out


def test_list_checks(capsys):
    assert cli.main(["--list-checks"]) == 0
    out = capsys.readouterr().out
    for key in ("locks", "transactions", "indexes", "bloat", "cache", "seqscan"):
        assert key in out


def test_export_sql_without_a_database(capsys):
    assert cli.main(["--export-sql", "--engine", "postgres"]) == 0
    out = capsys.readouterr().out
    assert "-- db-doctor" in out
    assert "pg_stat_activity" in out


def test_dry_run_is_an_alias(capsys):
    assert cli.main(["--dry-run", "--engine", "mysql"]) == 0
    assert "performance_schema" in capsys.readouterr().out


def test_export_only_selected_check(capsys):
    assert cli.main(["--export-sql", "--checks", "locks"]) == 0
    out = capsys.readouterr().out
    assert "LOCKS & BLOCKING" in out
    assert "TABLE BLOAT" not in out


def test_export_to_file(tmp_path, capsys):
    target = tmp_path / "diag.sql"
    assert cli.main(["--export-sql", "-o", str(target)]) == 0
    assert target.read_text(encoding="utf-8").startswith("-- ---")
    assert "SQL bundle written" in capsys.readouterr().err


def test_missing_dsn_is_a_config_error(capsys, monkeypatch):
    monkeypatch.delenv(cli.ENV_DSN, raising=False)
    monkeypatch.delenv(cli.ENV_ENGINE, raising=False)
    assert cli.main([]) == 4
    assert "no database given" in capsys.readouterr().err


def test_unknown_check_exits_4(capsys):
    assert cli.main(["--checks", "lockz", "--export-sql"]) == 4
    assert "unknown check" in capsys.readouterr().err


def test_bad_format_is_rejected_by_argparse():
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--export-sql", "--format", "yaml"])
    assert excinfo.value.code == 2


def test_thresholds_flow_into_report():
    args = cli.build_parser().parse_args(["--lock-wait-threshold", "2.5", "--top", "3"])
    thresholds = cli.thresholds_from(args)
    assert thresholds.lock_wait_seconds == 2.5
    assert thresholds.top_n == 3


def test_infer_format_from_output_extension():
    parser = cli.build_parser()
    assert cli.infer_format(parser.parse_args(["-o", "report.md"])) == "markdown"
    assert cli.infer_format(parser.parse_args(["-o", "report.json"])) == "json"
    assert cli.infer_format(parser.parse_args(["-o", "report.html"])) == "html"
    assert cli.infer_format(parser.parse_args(["-o", "report.txt"])) == "table"
    assert cli.infer_format(parser.parse_args(["--format", "json"])) == "json"


def test_engine_inferred_from_dsn_scheme(monkeypatch):
    args = cli.build_parser().parse_args(["--dsn", "mysql://root@127.0.0.1/shop"])
    dsn = cli.resolve_dsn(args)
    assert dsn.engine == "mysql"


def test_cli_flags_override_dsn_parts():
    args = cli.build_parser().parse_args(
        ["--dsn", "postgresql://app@db:5432/orders", "--user", "reporting", "--port", "6543"]
    )
    dsn = cli.resolve_dsn(args)
    assert dsn.user == "reporting"
    assert dsn.resolve_port() == 6543


def test_engine_conflict_is_reported():
    args = cli.build_parser().parse_args(["--dsn", "postgresql://app@db/x", "--engine", "mysql"])
    with pytest.raises(ConfigError, match="conflicts"):
        cli.resolve_dsn(args)


def _patch_connect(monkeypatch, connection):
    import db_doctor.drivers

    monkeypatch.setattr(db_doctor.drivers, "connect", lambda *a, **k: connection)


def test_end_to_end_with_fake_driver(monkeypatch, capsys, fake_factory):
    conn = fake_factory(responses=[("pg_locks", [])])
    _patch_connect(monkeypatch, conn)
    code = cli.main(["--dsn", "postgresql://app@db:5432/demo", "--color", "never",
                     "--checks", "locks"])
    out = capsys.readouterr().out
    assert code == 0
    assert "Score 100/100 (A)" in out
    assert conn.closed is True


def test_end_to_end_critical_returns_exit_2(monkeypatch, fake_factory):
    conn = fake_factory(responses=[("pg_locks", [{"blocked_pid": 9, "blocker_pid": 3,
                                                  "wait_seconds": 120.0, "blocker_user": "etl"}])])
    _patch_connect(monkeypatch, conn)
    assert cli.main(["--dsn", "postgresql://app@db/demo", "--checks", "locks",
                     "--color", "never"]) == 2


def test_end_to_end_writes_markdown_file(monkeypatch, tmp_path, fake_factory):
    conn = fake_factory()
    _patch_connect(monkeypatch, conn)
    target = tmp_path / "out" / "report.md"
    assert cli.main(["--dsn", "postgresql://app@db/demo", "-o", str(target),
                     "--checks", "indexes"]) == 0
    text = target.read_text(encoding="utf-8")
    assert text.startswith("# db-doctor report")


def test_mysql_57_is_refused(monkeypatch, capsys, fake_factory):
    conn = fake_factory(engine="mysql", info={"server_version": "5.7.44", "server_version_num": 50744})
    _patch_connect(monkeypatch, conn)
    assert cli.main(["--dsn", "mysql://root@db/shop", "--checks", "locks"]) == 4
    assert "MySQL 8.0+" in capsys.readouterr().err
