"""PostgreSQL adapter for psycopg 3 (preferred) and psycopg2."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from db_doctor.drivers import _libpq_conninfo
from db_doctor.dsn import Dsn
from db_doctor.errors import ConnectionFailed, QueryFailed
from db_doctor.util import normalize_row

SETUP_STATEMENTS = (
    # Cap every statement: a diagnostic tool must never become the incident.
    "SET statement_timeout = {timeout_ms}",
    # Read-only at the session level, so a typo cannot write.
    "SET default_transaction_read_only = on",
    # A stuck diagnostic session should die rather than hold a transaction.
    "SET idle_in_transaction_session_timeout = '60s'",
    "SET lock_timeout = '10s'",
    "SET application_name = 'db-doctor'",
)


class PostgresConnection:
    engine = "postgres"

    def __init__(self, conn: Any, driver: str, info: Dict[str, Any]):
        self._conn = conn
        self.driver = driver
        self.info = info

    # ------------------------------------------------------------------ setup
    @classmethod
    def connect(cls, dsn: Dsn, statement_timeout_s: float = 30.0,
                connect_timeout_s: float = 10.0) -> "PostgresConnection":
        conninfo = dsn.raw if (dsn.style == "url" and dsn.raw) else _libpq_conninfo(dsn.keywords())
        timeout_ms = max(1, int(statement_timeout_s * 1000))

        try:
            import psycopg  # type: ignore

            conn = psycopg.connect(conninfo, connect_timeout=connect_timeout_s, autocommit=True)
            conn = cls(conn, "psycopg", {})
        except ImportError:  # pragma: no cover - depends on environment
            try:
                import psycopg2  # type: ignore

                conn = psycopg2.connect(conninfo, connect_timeout=connect_timeout_s)
                conn.autocommit = True
                conn = cls(conn, "psycopg2", {})
            except ImportError as exc:
                raise ConnectionFailed(str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - driver specific
                raise ConnectionFailed(
                    f"could not connect to {dsn.redacted()}: {_clean(exc)}"
                ) from exc
        except Exception as exc:  # noqa: BLE001 - psycopg raises many types
            raise ConnectionFailed(
                f"could not connect to {dsn.redacted()}: {_clean(exc)}"
            ) from exc

        try:
            for statement in SETUP_STATEMENTS:
                conn.execute(statement.format(timeout_ms=timeout_ms), expect_rows=False)
            info = conn.execute(
                "SELECT current_database() AS database, current_user AS \"user\","
                "       COALESCE(host(inet_server_addr())::text, 'local') AS host,"
                "       inet_server_port() AS port,"
                "       current_setting('server_version') AS server_version,"
                "       current_setting('server_version_num')::int AS server_version_num,"
                "       current_setting('transaction_read_only') AS read_only"
            )[0]
        except Exception as exc:  # noqa: BLE001
            conn.close()
            raise ConnectionFailed(
                f"connected to {dsn.redacted()} but the read-only setup failed: {_clean(exc)}"
            ) from exc

        conn.info = info
        return conn

    # ------------------------------------------------------------------ query
    def execute(self, sql: str, expect_rows: bool = True) -> List[Dict[str, Any]]:
        started = time.perf_counter()
        try:
            cursor = self._conn.cursor()
            try:
                cursor.execute(sql)
                if not expect_rows or cursor.description is None:
                    return []
                columns = [column.name if hasattr(column, "name") else column[0]
                           for column in cursor.description]
                return [normalize_row(dict(zip(columns, row))) for row in cursor.fetchall()]
            finally:
                cursor.close()
        except Exception as exc:  # noqa: BLE001
            raise QueryFailed(f"{_clean(exc)}\n--- statement ---\n{sql.strip()[:4000]}") from exc
        finally:
            self.info["last_query_ms"] = round((time.perf_counter() - started) * 1000, 1)

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001 - closing must never fail the run
            pass

    def __enter__(self) -> "PostgresConnection":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


def _clean(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text or exc.__class__.__name__


__all__ = ["PostgresConnection", "Optional"]
