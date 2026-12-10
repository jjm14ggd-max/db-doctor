"""JSON renderer: the machine-readable form, for CI jobs and dashboards."""

from __future__ import annotations

import json

from db_doctor.models import Report


def render(report: Report) -> str:
    return json.dumps(report.as_dict(), indent=2, ensure_ascii=False, default=str) + "\n"
