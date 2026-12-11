"""db-doctor — a read-only health check for PostgreSQL and MySQL.

Six checks run as plain SELECT statements (optionally inside a read-only
session), so the tool can point at a production primary without changing
anything:

    locks        blocking session tree
    xact         long-running / idle-in-transaction sessions
    indexes      unused and duplicate indexes
    bloat        table bloat and dead-tuple estimates
    cache        buffer cache hit ratios and connection saturation
    seqscan      tables dominated by sequential scans

The collected SQL can also be printed without a database connection, which
makes it usable as a paste-ready diagnostic pack in an incident channel.

Version 0.2 adds ``db-doctor-mcp``: the same checks, exposed over the Model
Context Protocol so an AI agent can run them, with SQL guardrails, masking and
an RCA draft workflow. See ``db_doctor.mcp``.
"""

__version__ = "0.2.0"
__all__ = ["__version__"]
