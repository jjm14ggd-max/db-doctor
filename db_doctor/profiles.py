"""Turn ``dsn_or_profile`` into a connection target.

The MCP tools take an argument called ``dsn_or_profile`` because a model should
not have to be handed a password to read the schema. Three forms are accepted,
in this order:

1. a connection string - ``postgresql://app@db:5432/orders`` or
   ``host=db port=5432 user=app dbname=orders``;
2. a profile name - ``prod`` - looked up in the environment
   (``DB_DOCTOR_PROFILE_PROD``) and then in ``profiles.json``;
3. nothing - the server default (``--dsn``) or ``DB_DOCTOR_DSN``.

A profile file is a JSON object of name -> connection string or
``{"dsn": ..., "statement_timeout": 5, "connect_timeout": 3}``. It is read from
``--profiles``, ``$DB_DOCTOR_PROFILES``, ``~/.config/db-doctor/profiles.json`` or
``/etc/db-doctor/profiles.json``, in that order. When the file is readable by
others the server logs a warning: the file holds passwords.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from dataclasses import dataclass
from typing import Dict, List, Optional

from db_doctor.dsn import Dsn, normalize_engine, parse_dsn
from db_doctor.errors import ConfigError

LOG = logging.getLogger("db_doctor.profiles")
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
ENV_PROFILE_PREFIX = "DB_DOCTOR_PROFILE_"
DEFAULT_CONFIG_PATHS = (
    "~/.config/db-doctor/profiles.json",
    "/etc/db-doctor/profiles.json",
)


@dataclass
class Profile:
    name: str
    dsn: str
    statement_timeout: Optional[float] = None
    connect_timeout: Optional[float] = None


@dataclass
class Resolution:
    """What a tool call should connect to, plus the knobs the profile set."""

    dsn: Dsn
    source: str  # argument | default | env | profile:<name>
    statement_timeout: Optional[float] = None
    connect_timeout: Optional[float] = None

    def label(self) -> str:
        return self.dsn.redacted()


def looks_like_dsn(text: str) -> bool:
    candidate = text.strip()
    if "://" in candidate:
        return True
    return bool(re.search(r"(^|\s)(host|dbname|user|port|password|sslmode)=", candidate))


def config_paths(explicit: Optional[str] = None) -> List[str]:
    paths: List[str] = []
    if explicit:
        paths.append(explicit)
    env_path = os.environ.get("DB_DOCTOR_PROFILES")
    if env_path:
        paths.append(env_path)
    paths.extend(DEFAULT_CONFIG_PATHS)
    return [os.path.expanduser(path) for path in paths]


def _warn_about_permissions(path: str) -> Optional[str]:
    try:
        mode = os.stat(path).st_mode
    except OSError:  # pragma: no cover - raced deletion
        return None
    if mode & (stat.S_IRGRP | stat.S_IROTH):
        return f"profile file {path} is readable by other users; it holds passwords (chmod 600)"
    return None


def load_profiles(explicit: Optional[str] = None) -> Dict[str, Profile]:
    """Read the first profile file that exists; empty dict when there is none."""
    for path in config_paths(explicit):
        if not os.path.isfile(path):
            continue
        warning = _warn_about_permissions(path)
        if warning:
            LOG.warning(warning)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"could not read profile file {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"profile file {path} must contain a JSON object of name -> dsn")
        profiles: Dict[str, Profile] = {}
        for name, value in data.items():
            if isinstance(value, str):
                profiles[name] = Profile(name=name, dsn=value)
            elif isinstance(value, dict) and isinstance(value.get("dsn"), str):
                profiles[name] = Profile(
                    name=name,
                    dsn=value["dsn"],
                    statement_timeout=value.get("statement_timeout"),
                    connect_timeout=value.get("connect_timeout"),
                )
            else:
                raise ConfigError(
                    f"profile {name!r} in {path} must be a dsn string or an object with 'dsn'"
                )
        return profiles
    return {}


def profile_from_env(name: str) -> Optional[Profile]:
    key = ENV_PROFILE_PREFIX + re.sub(r"[^A-Za-z0-9]", "_", name).upper()
    value = os.environ.get(key)
    if not value:
        return None
    return Profile(name=name, dsn=value)


def _int_or_none(text: Optional[str]) -> Optional[float]:
    try:
        return float(text) if text not in (None, "") else None
    except (TypeError, ValueError):
        return None


def resolve(text: Optional[str], engine: Optional[str] = None,
            default: Optional[str] = None, profiles_file: Optional[str] = None) -> Resolution:
    """Resolve a tool argument to a DSN, or explain why it cannot."""
    normalized_engine = normalize_engine(engine)
    candidate = (text or "").strip()

    if not candidate:
        fallback = (default or os.environ.get("DB_DOCTOR_DSN") or "").strip()
        if not fallback:
            raise ConfigError(
                "no database given: pass dsn_or_profile, or start the server with --dsn "
                "(or set DB_DOCTOR_DSN / a profile in profiles.json)"
            )
        engine_hint = normalized_engine
        if engine_hint is None and "://" not in fallback:
            engine_hint = "postgres"
        resolution = Resolution(
            dsn=parse_dsn(fallback, engine_hint),
            source="env" if not default else "default",
        )
        _apply_env_timeouts(resolution)
        return resolution

    if looks_like_dsn(candidate):
        # libpq key=value is the PostgreSQL spelling; a URL carries its own scheme.
        engine_hint = normalized_engine
        if engine_hint is None and "://" not in candidate:
            engine_hint = "postgres"
        resolution = Resolution(dsn=parse_dsn(candidate, engine_hint), source="argument")
        _apply_env_timeouts(resolution)
        return resolution

    if not PROFILE_NAME_RE.match(candidate):
        raise ConfigError(
            f"{candidate!r} is neither a connection string nor a profile name "
            "(letters, digits, dot, dash and underscore only)"
        )
    name = candidate.lower()
    profile = profile_from_env(name)
    if profile is None:
        profile = load_profiles(profiles_file).get(name)
    if profile is None:
        available = sorted(load_profiles(profiles_file))
        hint = f" Known profiles: {', '.join(available)}." if available else ""
        raise ConfigError(
            f"unknown profile {candidate!r}; set {ENV_PROFILE_PREFIX}{name.upper()} "
            f"or add it to profiles.json.{hint}"
        )
    env = os.environ
    return Resolution(
        dsn=parse_dsn(profile.dsn, normalized_engine),
        source=f"profile:{profile.name}",
        statement_timeout=profile.statement_timeout or _int_or_none(env.get("DB_DOCTOR_STATEMENT_TIMEOUT")),
        connect_timeout=profile.connect_timeout or _int_or_none(env.get("DB_DOCTOR_CONNECT_TIMEOUT")),
    )


def _apply_env_timeouts(resolution: Resolution) -> None:
    env = os.environ
    resolution.statement_timeout = _int_or_none(env.get("DB_DOCTOR_STATEMENT_TIMEOUT"))
    resolution.connect_timeout = _int_or_none(env.get("DB_DOCTOR_CONNECT_TIMEOUT"))
