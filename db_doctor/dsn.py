"""DSN parsing, engine detection and password redaction.

Accepted forms::

    postgresql://app:secret@db.internal:5432/orders?sslmode=require
    postgres://app@db.internal/orders
    host=db.internal port=5432 user=app password=secret dbname=orders
    mysql://app:secret@db.internal:3306/orders

The raw string is never echoed back to a terminal or a report without the
password replaced, so a pasted report is safe to share in an incident channel.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, unquote, urlsplit

from db_doctor.errors import ConfigError

ENGINE_ALIASES = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "pg": "postgres",
    "psql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
}

DEFAULT_PORTS = {"postgres": 5432, "mysql": 3306}

_URL_SCHEMES = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "pg": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
}


def normalize_engine(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    engine = ENGINE_ALIASES.get(value.strip().lower())
    if engine is None:
        raise ConfigError(
            f"unsupported engine {value!r}; expected one of: postgres, postgresql, mysql"
        )
    return engine


@dataclass
class Dsn:
    engine: str
    host: str = ""
    port: int = 0
    user: str = ""
    password: Optional[str] = None
    database: str = ""
    options: Dict[str, str] = field(default_factory=dict)
    style: str = "url"  # url | keyword
    raw: str = ""

    def resolve_port(self) -> int:
        return self.port or DEFAULT_PORTS.get(self.engine, 0)

    def redacted(self) -> str:
        """A copy of the DSN that is safe to print or log."""
        password = self.password
        port = self.resolve_port()
        if self.style == "url":
            auth = self.user
            if password:
                auth += ":********"
            host = self.host or "localhost"
            path = f"/{self.database}" if self.database else ""
            query = ""
            if self.options:
                query = "?" + "&".join(f"{k}={_redact_option(k, v)}" for k, v in self.options.items())
            scheme = "postgresql" if self.engine == "postgres" else "mysql"
            return f"{scheme}://{auth + '@' if auth else ''}{host}:{port}{path}{query}"
        parts: List[str] = []
        if self.host:
            parts.append(f"host={self.host}")
        if port:
            parts.append(f"port={port}")
        if self.user:
            parts.append(f"user={self.user}")
        if password:
            parts.append("password=********")
        if self.database:
            parts.append(f"dbname={self.database}")
        for key, value in self.options.items():
            parts.append(f"{key}={_redact_option(key, value)}")
        return " ".join(parts) or "<empty dsn>"

    def label(self) -> str:
        host = self.host or "localhost"
        return f"{self.engine}://{host}:{self.resolve_port()}/{self.database or ''}".rstrip("/")

    def keywords(self) -> Dict[str, str]:
        """Connection parameters in libpq keyword form."""
        params: Dict[str, str] = {}
        if self.host:
            params["host"] = self.host
        if self.resolve_port():
            params["port"] = str(self.resolve_port())
        if self.user:
            params["user"] = self.user
        if self.password is not None:
            params["password"] = self.password
        if self.database:
            params["dbname"] = self.database
        params.update(self.options)
        return params

    def mysql_kwargs(self) -> Dict[str, object]:
        kwargs: Dict[str, object] = {}
        if self.host:
            kwargs["host"] = self.host
        kwargs["port"] = self.resolve_port()
        if self.user:
            kwargs["user"] = self.user
        if self.password is not None:
            kwargs["password"] = self.password
        if self.database:
            kwargs["database"] = self.database
        for key, value in self.options.items():
            if key in ("charset", "unix_socket", "ssl_ca", "ssl_cert", "ssl_key", "connect_timeout"):
                kwargs[key] = value
        kwargs.setdefault("charset", "utf8mb4")
        return kwargs


def _redact_option(key: str, value: str) -> str:
    lowered = key.lower()
    if any(word in lowered for word in ("password", "passwd", "secret", "token", "key")):
        return "********"
    return value


def _parse_url(text: str) -> Dsn:
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    engine = _URL_SCHEMES.get(scheme)
    if engine is None:
        raise ConfigError(f"unsupported DSN scheme {parts.scheme!r}; expected postgresql:// or mysql://")
    options = dict(parse_qsl(parts.query, keep_blank_values=True))
    password = unquote(parts.password) if parts.password is not None else None
    database = unquote(parts.path.lstrip("/")) if parts.path else ""
    try:
        port = parts.port or 0  # type: ignore[assignment]
    except ValueError as exc:
        raise ConfigError(f"invalid port in DSN: {exc}") from exc
    return Dsn(
        engine=engine,
        host=parts.hostname or "",
        port=int(port or 0),
        user=unquote(parts.username) if parts.username else "",
        password=password,
        database=database,
        options=options,
        style="url",
        raw=text,
    )


def _parse_keywords(text: str, engine: Optional[str]) -> Dsn:
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise ConfigError(f"could not parse DSN: {exc}") from exc
    params: Dict[str, str] = {}
    for token in tokens:
        if "=" not in token:
            raise ConfigError(
                "DSN must be a URL (postgresql://...) or key=value pairs "
                f"(host=... dbname=...); got {token!r}"
            )
        key, _, value = token.partition("=")
        params[key.strip().lower()] = value
    if engine is None:
        raise ConfigError(
            "could not tell the engine from key=value DSN; pass --engine postgres|mysql"
        )
    database = params.pop("dbname", params.pop("database", ""))
    port_text = params.pop("port", "") or "0"
    try:
        port = int(port_text)
    except ValueError as exc:
        raise ConfigError(f"invalid port {port_text!r}") from exc
    dsn = Dsn(
        engine=engine,
        host=params.pop("host", params.pop("hostaddr", "")),
        port=port,
        user=params.pop("user", ""),
        password=params.pop("password", None),
        database=database,
        style="keyword",
        raw=text,
    )
    dsn.options = params
    return dsn


def parse_dsn(text: Optional[str], engine: Optional[str] = None) -> Dsn:
    """Parse a DSN string; `engine` may be given explicitly or inferred."""
    engine = normalize_engine(engine)
    if not text:
        raise ConfigError(
            "no database DSN given: pass --dsn (or set DB_DOCTOR_DSN). "
            "Use --export-sql to print the SQL without connecting."
        )
    text = text.strip()
    if "://" in text:
        dsn = _parse_url(text)
        if engine and engine != dsn.engine:
            raise ConfigError(
                f"--engine {engine} conflicts with the DSN scheme ({dsn.engine}); pick one"
            )
        return dsn
    return _parse_keywords(text, engine)


def build_dsn(engine: str, host: str = "", port: int = 0, user: str = "",
              password: Optional[str] = None, database: str = "") -> Dsn:
    """Assemble a DSN from individual --host/--port/... flags."""
    engine = normalize_engine(engine) or "postgres"
    return Dsn(
        engine=engine,
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        style="url",
        raw="",
    )
