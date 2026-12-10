"""SQL text for every check, plus the tiny template renderer.

Templates use ``%(name)s`` placeholders that are filled from
:class:`db_doctor.models.Context`, which only exposes threshold numbers and
``top_n``. Nothing else is ever interpolated, so the exported SQL is exactly
what the tool would execute.
"""

from __future__ import annotations

import re
from typing import List

from db_doctor.errors import ConfigError
from db_doctor.models import Context

PLACEHOLDER = re.compile(r"%\((\w+)\)s")
# Any other percent sign would break %-formatting; SQL templates must use %% to
# mean a literal percent (the renderer turns it into a single %).
STRAY_PERCENT = re.compile(r"%(?!\(\w+\)s|%)")


def placeholders(template: str) -> List[str]:
    return sorted(set(PLACEHOLDER.findall(template)))


def render(template: str, ctx: Context) -> str:
    """Fill a SQL template from the run context."""
    names = placeholders(template)
    values = {name: ctx.param(name) for name in names}
    # '%%' is the escape for a literal percent; mask it before looking for typos.
    masked = template.replace("%%", "\x00")
    stray = STRAY_PERCENT.search(masked)
    if stray is not None:
        snippet = masked[max(0, stray.start() - 40): stray.start() + 40].replace("\x00", "%%")
        raise ConfigError(
            "SQL template contains a bare '%' (escape it as '%%'): "
            + snippet.replace("\n", " ")
        )
    return (template % values).strip()


def scalar(name: str, ctx: Context):
    return ctx.param(name)
