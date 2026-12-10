"""DSN parsing and, most importantly, password redaction."""

import pytest

from db_doctor.dsn import build_dsn, normalize_engine, parse_dsn
from db_doctor.errors import ConfigError


def test_parse_postgres_url():
    dsn = parse_dsn("postgresql://app:s3cr3t@db.internal:6432/orders?sslmode=require")
    assert dsn.engine == "postgres"
    assert dsn.host == "db.internal"
    assert dsn.port == 6432
    assert dsn.user == "app"
    assert dsn.password == "s3cr3t"
    assert dsn.database == "orders"
    assert dsn.options["sslmode"] == "require"
    assert dsn.style == "url"


def test_parse_mysql_url_defaults_port():
    dsn = parse_dsn("mysql://root@127.0.0.1/shop")
    assert dsn.engine == "mysql"
    assert dsn.resolve_port() == 3306
    assert dsn.database == "shop"


def test_postgres_default_port():
    assert parse_dsn("postgres://app@db/x").resolve_port() == 5432


def test_percent_encoded_password_is_decoded():
    dsn = parse_dsn("postgresql://app:p%40ss%2Fword@db/x")
    assert dsn.password == "p@ss/word"


def test_parse_keyword_dsn():
    dsn = parse_dsn("host=db port=5433 user=app password=secret dbname=orders sslmode=disable",
                    engine="postgres")
    assert dsn.engine == "postgres"
    assert dsn.host == "db"
    assert dsn.port == 5433
    assert dsn.database == "orders"
    assert dsn.options["sslmode"] == "disable"
    assert dsn.style == "keyword"


def test_keyword_dsn_needs_engine():
    with pytest.raises(ConfigError, match="--engine"):
        parse_dsn("host=db user=app")


def test_keyword_dsn_accepts_explicit_engine():
    dsn = parse_dsn("host=db user=app", engine="mysql")
    assert dsn.engine == "mysql"


def test_engine_conflict_is_rejected():
    with pytest.raises(ConfigError, match="conflicts"):
        parse_dsn("mysql://root@db/shop", engine="postgres")


def test_unsupported_scheme():
    with pytest.raises(ConfigError, match="unsupported DSN scheme"):
        parse_dsn("oracle://scott@db/x")


def test_missing_dsn_message_points_at_export():
    with pytest.raises(ConfigError, match="--export-sql"):
        parse_dsn(None)


def test_invalid_port():
    with pytest.raises(ConfigError, match="invalid port"):
        parse_dsn("host=db port=abc", engine="postgres")


def test_normalize_engine_aliases():
    assert normalize_engine("PostgreSQL") == "postgres"
    assert normalize_engine("pg") == "postgres"
    assert normalize_engine("mariadb") == "mysql"
    with pytest.raises(ConfigError):
        normalize_engine("sqlite")


# ------------------------------------------------------------------- redaction
def test_url_password_is_masked():
    dsn = parse_dsn("postgresql://app:s3cr3t@db.internal:5432/orders")
    text = dsn.redacted()
    assert "s3cr3t" not in text
    assert "********" in text
    assert "app" in text and "db.internal" in text and "orders" in text


def test_keyword_password_is_masked():
    dsn = parse_dsn("host=db user=app password=secret dbname=orders", engine="postgres")
    assert "secret" not in dsn.redacted()


def test_url_query_secret_is_masked():
    dsn = parse_dsn("postgresql://app@db/orders?sslpassword=abc&application_name=etl")
    text = dsn.redacted()
    assert "abc" not in text
    assert "application_name=etl" in text


def test_label_is_safe_to_print():
    dsn = parse_dsn("postgresql://app:s3cr3t@db.internal:5432/orders")
    assert dsn.label() == "postgres://db.internal:5432/orders"


def test_keywords_roundtrip_keeps_password_for_libpq():
    dsn = parse_dsn("postgresql://app:s3cr3t@db.internal:5432/orders?sslmode=require")
    params = dsn.keywords()
    assert params["password"] == "s3cr3t"
    assert params["dbname"] == "orders"
    assert params["sslmode"] == "require"


def test_build_dsn_from_flags():
    dsn = build_dsn("mysql", host="127.0.0.1", port=3307, user="app", database="shop")
    assert dsn.engine == "mysql"
    assert dsn.mysql_kwargs()["port"] == 3307
    assert dsn.mysql_kwargs()["charset"] == "utf8mb4"
