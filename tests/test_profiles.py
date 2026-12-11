"""dsn_or_profile resolution: a model should not need a password to read a schema."""

from __future__ import annotations

import json
import os

import pytest

from db_doctor.errors import ConfigError
from db_doctor.mcp.tools import Runtime
from db_doctor.profiles import load_profiles, looks_like_dsn, resolve


def test_a_connection_string_is_used_as_is() -> None:
    resolution = resolve("postgresql://app@db.internal:5432/orders", profiles_file="/nonexistent")
    assert resolution.dsn.engine == "postgres"
    assert resolution.dsn.database == "orders"
    assert resolution.source == "argument"


def test_keyword_dsn_is_recognised(monkeypatch) -> None:
    assert looks_like_dsn("host=db port=5432 user=app dbname=orders")
    assert not looks_like_dsn("prod")
    resolution = resolve("host=db port=5432 user=app dbname=orders", profiles_file="/nonexistent")
    assert resolution.dsn.host == "db"
    assert resolution.dsn.database == "orders"


def test_password_is_redacted_in_the_label() -> None:
    resolution = resolve("postgresql://app:sup3rsecret@db:5432/orders", profiles_file="/nonexistent")
    assert "sup3rsecret" not in resolution.label()
    assert "********" in resolution.label()


def test_empty_target_falls_back_to_the_server_default() -> None:
    resolution = resolve("", default="postgresql://app@db:5432/orders", profiles_file="/nonexistent")
    assert resolution.source == "default"
    with pytest.raises(ConfigError):
        resolve("", default="", profiles_file="/nonexistent")


def test_profile_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("DB_DOCTOR_PROFILE_PROD", "mysql://root@db:3306/shop")
    resolution = resolve("prod", profiles_file="/nonexistent")
    assert resolution.dsn.engine == "mysql"
    assert resolution.source == "profile:prod"


def test_profile_from_file(tmp_path) -> None:
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps({
        "prod": "postgresql://app@db:5432/orders",
        "shop": {"dsn": "mysql://root@db:3306/shop", "statement_timeout": 5, "connect_timeout": 2},
    }), encoding="utf-8")
    os.chmod(path, 0o600)
    assert set(load_profiles(str(path))) == {"prod", "shop"}
    prod = resolve("prod", profiles_file=str(path))
    assert prod.source == "profile:prod"
    shop = resolve("shop", profiles_file=str(path))
    assert shop.dsn.engine == "mysql"
    assert shop.statement_timeout == 5
    assert shop.connect_timeout == 2


def test_unknown_profile_lists_what_exists(tmp_path) -> None:
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps({"prod": "postgresql://app@db:5432/orders"}), encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        resolve("stage", profiles_file=str(path))
    assert "unknown profile" in str(error.value)
    assert "prod" in str(error.value)


def test_a_bad_profile_name_is_not_treated_as_a_dsn() -> None:
    with pytest.raises(ConfigError):
        resolve("prod; drop table x", profiles_file="/nonexistent")


def test_broken_profile_file_says_so(tmp_path) -> None:
    path = tmp_path / "profiles.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        resolve("prod", profiles_file=str(path))
    assert "could not read profile file" in str(error.value)


def test_pinned_runtime_refuses_another_target() -> None:
    runtime = Runtime(default_target="postgresql://app@db:5432/orders", pin_target=True)
    with pytest.raises(ConfigError) as error:
        runtime.resolve("postgresql://evil@other:5432/x")
    assert "pin-target" in str(error.value)
    # The pinned target itself is still fine when no argument is passed.
    assert runtime.resolve(None).dsn.database == "orders"


def test_world_readable_profile_file_is_flagged(tmp_path) -> None:
    from db_doctor.profiles import _warn_about_permissions

    path = tmp_path / "profiles.json"
    path.write_text("{}", encoding="utf-8")
    os.chmod(path, 0o644)
    assert "readable by other users" in (_warn_about_permissions(str(path)) or "")
    os.chmod(path, 0o600)
    assert _warn_about_permissions(str(path)) is None
