"""Optional driver adapters.

db-doctor itself has no hard dependency: it imports a driver only when a
connection is requested, and reports exactly what to install when none of the
supported drivers is present. Both adapters expose the same tiny interface::

    conn = PostgresConnection.connect(dsn, statement_timeout_s=30)
    rows = conn.execute("SELECT 1 AS one")   # -> [{"one": 1}]
    conn.close()
"""

from __future__ import annotations

from typing import List, Optional

from db_doctor.dsn import Dsn
from db_doctor.errors import ConfigError, DriverUnavailableError

POSTGRES_DRIVERS = ("psycopg", "psycopg2")
MYSQL_DRIVERS = ("pymysql", "mysql.connector", "MySQLdb")


def available_drivers(engine: str) -> List[str]:
    from importlib.util import find_spec

    names = POSTGRES_DRIVERS if engine == "postgres" else MYSQL_DRIVERS
    found = []
    for name in names:
        try:
            if find_spec(name) is not None:
                found.append(name)
        except (ImportError, ValueError):  # pragma: no cover - broken installs
            continue
    return found


def ensure_driver(engine: str) -> None:
    if available_drivers(engine):
        return
    if engine == "postgres":
        raise DriverUnavailableError(
            "no PostgreSQL driver found. Install one of:\n"
            "    pip install 'db-doctor[postgres]'      # psycopg 3\n"
            "    pip install 'db-doctor[postgres-legacy]'  # psycopg2"
        )
    raise DriverUnavailableError(
        "no MySQL driver found. Install one:\n"
        "    pip install 'db-doctor[mysql]'      # PyMySQL\n"
        "    pip install mysql-connector-python"
    )


def connect(dsn: Dsn, statement_timeout_s: float = 30.0, connect_timeout_s: float = 10.0):
    """Open a read-only session against the engine named in the DSN."""
    ensure_driver(dsn.engine)
    if dsn.engine == "postgres":
        from db_doctor.drivers.postgres import PostgresConnection

        return PostgresConnection.connect(dsn, statement_timeout_s, connect_timeout_s)
    if dsn.engine == "mysql":
        from db_doctor.drivers.mysql import MySqlConnection

        return MySqlConnection.connect(dsn, statement_timeout_s, connect_timeout_s)
    raise ConfigError(f"unsupported engine {dsn.engine!r}")


def _libpq_conninfo(params: dict) -> str:
    """Render a dict as a libpq conninfo string with proper quoting."""
    parts = []
    for key, value in params.items():
        if value is None:
            continue
        text = str(value)
        if not text or any(ch.isspace() for ch in text) or any(ch in text for ch in "'\\"):
            text = "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"
        parts.append(f"{key}={text}")
    return " ".join(parts)


__all__ = ["connect", "available_drivers", "ensure_driver", "Optional"]
