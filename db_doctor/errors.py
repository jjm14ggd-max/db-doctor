"""Exceptions raised by db-doctor, each mapped to a CLI exit code."""


class DbDoctorError(Exception):
    """Base class for every error the CLI reports without a traceback."""

    exit_code = 3


class ConfigError(DbDoctorError):
    """Bad command line or DSN: nothing was sent to the database."""

    exit_code = 4


class DriverUnavailableError(DbDoctorError):
    """No optional database driver is installed."""

    exit_code = 4


class ConnectionFailed(DbDoctorError):
    """The database could not be reached or rejected the session."""

    exit_code = 5


class QueryFailed(DbDoctorError):
    """A diagnostic statement failed (permissions, version, timeout)."""

    exit_code = 6


class GuardrailError(DbDoctorError):
    """SQL supplied by a caller (the MCP server) is not one read-only statement.

    ``rule`` names the check that refused it and ``hint`` says what to change, so
    an agent can correct itself without guessing.
    """

    exit_code = 4

    def __init__(self, message: str, rule: str = "", hint: str = ""):
        super().__init__(message)
        self.rule = rule
        self.hint = hint

    def as_dict(self) -> dict:
        return {"error": str(self), "rule": self.rule, "hint": self.hint}
