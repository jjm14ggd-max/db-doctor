"""MySQL 8.0 adapter for PyMySQL (preferred), mysql-connector-python and MySQLdb."""

from __future__ import annotations

from typing import Any, Dict, List

from db_doctor.dsn import Dsn
from db_doctor.errors import ConnectionFailed, QueryFailed
from db_doctor.util import normalize_row

SETUP_STATEMENTS = (
    # Read-only session: information_schema / performance_schema reads only.
    "SET SESSION TRANSACTION READ ONLY",
    # No single diagnostic query may run away on a busy primary.
    "SET SESSION MAX_EXECUTION_TIME = {timeout_ms}",
    "SET SESSION lock_wait_timeout = 10",
    "SET SESSION long_query_time = 0",
)


class MySqlConnection:
    engine = "mysql"

    def __init__(self, conn: Any, driver: str, info: Dict[str, Any]):
        self._conn = conn
        self.driver = driver
        self.info = info

    @classmethod
    def connect(cls, dsn: Dsn, statement_timeout_s: float = 30.0,
                connect_timeout_s: float = 10.0) -> "MySqlConnection":
        kwargs = dsn.mysql_kwargs()
        timeout_ms = max(1, int(statement_timeout_s * 1000))
        conn: Any = None
        driver = ""

        try:
            import pymysql
            import pymysql.cursors

            conn = pymysql.connect(
                cursorclass=pymysql.cursors.DictCursor,
                autocommit=True,
                connect_timeout=int(connect_timeout_s),
                read_timeout=int(max(statement_timeout_s, connect_timeout_s)) + 5,
                **kwargs,
            )
            driver = "pymysql"
        except ImportError:
            try:
                import mysql.connector  # type: ignore

                conn = mysql.connector.connect(
                    connection_timeout=int(connect_timeout_s), autocommit=True, **kwargs
                )
                driver = "mysql-connector"
            except ImportError:
                try:
                    import MySQLdb  # type: ignore

                    conn = MySQLdb.connect(
                        cursorclass=MySQLdb.cursors.DictCursor,
                        autocommit=True,
                        connect_timeout=int(connect_timeout_s),
                        **kwargs,
                    )
                    driver = "MySQLdb"
                except ImportError as exc:  # pragma: no cover - guarded by ensure_driver
                    raise ConnectionFailed(str(exc)) from exc
                except Exception as exc:  # noqa: BLE001
                    raise ConnectionFailed(
                        f"could not connect to {dsn.redacted()}: {_clean(exc)}"
                    ) from exc
            except Exception as exc:  # noqa: BLE001
                raise ConnectionFailed(
                    f"could not connect to {dsn.redacted()}: {_clean(exc)}"
                ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ConnectionFailed(
                f"could not connect to {dsn.redacted()}: {_clean(exc)}"
            ) from exc

        wrapper = cls(conn, driver, {})
        try:
            for statement in SETUP_STATEMENTS:
                wrapper.execute(statement.format(timeout_ms=timeout_ms), expect_rows=False)
            info = wrapper.execute(
                "SELECT DATABASE() AS `database`, CURRENT_USER() AS `user`,"
                "       @@hostname AS host, @@port AS port,"
                "       VERSION() AS server_version"
            )[0]
        except Exception as exc:  # noqa: BLE001
            wrapper.close()
            raise ConnectionFailed(
                f"connected to {dsn.redacted()} but the read-only setup failed: {_clean(exc)}"
            ) from exc

        wrapper.info = info
        return wrapper

    def execute(self, sql: str, expect_rows: bool = True) -> List[Dict[str, Any]]:
        try:
            cursor = self._conn.cursor()
            try:
                cursor.execute(sql)
                if not expect_rows or cursor.description is None:
                    return []
                return [normalize_row(row) for row in cursor.fetchall()]
            finally:
                cursor.close()
        except Exception as exc:  # noqa: BLE001
            raise QueryFailed(f"{_clean(exc)}\n--- statement ---\n{sql.strip()[:4000]}") from exc

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "MySqlConnection":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


def _clean(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text or exc.__class__.__name__


__all__ = ["MySqlConnection"]
