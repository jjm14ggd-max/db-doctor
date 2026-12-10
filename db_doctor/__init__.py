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
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
