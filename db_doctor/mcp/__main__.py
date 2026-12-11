"""``python -m db_doctor.mcp`` entry point."""

from __future__ import annotations

from db_doctor.mcp.server import main

if __name__ == "__main__":
    raise SystemExit(main())
