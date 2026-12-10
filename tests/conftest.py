"""Shared fixtures for the db-doctor test suite."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # allow running pytest from a checkout without install
    sys.path.insert(0, str(ROOT))

from db_doctor.errors import QueryFailed  # noqa: E402
from db_doctor.models import Context, Thresholds  # noqa: E402


class FakeConnection:
    """A driver stand-in: answers each SQL statement from a marker -> rows table."""

    def __init__(self, responses=(), engine="postgres", info=None, fail_on=()):
        self.engine = engine
        self.responses = list(responses)
        self.fail_on = tuple(marker.lower() for marker in fail_on)
        self.executed = []
        self.closed = False
        self.info = {
            "database": "demo",
            "user": "app",
            "host": "10.0.0.5",
            "port": 5432,
            "server_version": "16.2",
            "server_version_num": 160002,
            "read_only": "on",
        }
        if info:
            self.info.update(info)

    def execute(self, sql, expect_rows=True):
        self.executed.append(sql)
        lowered = sql.lower()
        for marker in self.fail_on:
            if marker in lowered:
                raise QueryFailed(f"permission denied for {marker}")
        for marker, rows in self.responses:
            if marker.lower() in lowered:
                return [dict(row) for row in rows]
        return []

    def close(self):
        self.closed = True


@pytest.fixture
def ctx():
    return Context(
        engine="postgres",
        thresholds=Thresholds(),
        database="demo",
        server_version="16.2",
        server_version_num=160002,
    )


@pytest.fixture
def mysql_ctx():
    return Context(
        engine="mysql",
        thresholds=Thresholds(),
        database="shop",
        server_version="8.0.36",
        server_version_num=80036,
    )


@pytest.fixture
def fake_factory():
    def build(responses=(), engine="postgres", info=None, fail_on=()):
        return FakeConnection(responses, engine=engine, info=info, fail_on=fail_on)

    return build


def row(**kwargs):
    return dict(kwargs)
