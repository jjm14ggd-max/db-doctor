"""Self-contained HTML renderer: one file you can attach to a ticket or a mail.

No JavaScript, no external stylesheet, no fonts fetched from a CDN — the report
opens the same way on an air-gapped incident laptop as it does in a browser with
internet access, and it prints to A4 without the table columns running off the
page (every table is wrapped in a horizontal scroller).
"""

from __future__ import annotations

import html as _html
from typing import Any, Dict, List, Sequence

from db_doctor.models import Report
from db_doctor.render.format import (
    count_phrase,
    engine_label,
    format_timestamp,
    format_value,
    key_metric,
    status_label,
)
from db_doctor.util import fmt_duration, fmt_number

_STYLE = """
:root {
  --bg: #ffffff;
  --fg: #1b1f24;
  --muted: #57606a;
  --line: #d0d7de;
  --panel: #f6f8fa;
  --critical: #b42318;
  --critical-bg: #fdecea;
  --warning: #9a6700;
  --warning-bg: #fff8e1;
  --notice: #0550ae;
  --notice-bg: #eaf2fd;
  --ok: #1a7f37;
  --ok-bg: #e9f7ec;
  --error: #8250df;
  --error-bg: #f3eefc;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0d1117;
    --fg: #e6edf3;
    --muted: #9198a1;
    --line: #30363d;
    --panel: #161b22;
    --critical: #ff7b72;
    --critical-bg: #3d1518;
    --warning: #d29922;
    --warning-bg: #33260a;
    --notice: #6cb6ff;
    --notice-bg: #0d2440;
    --ok: #56d364;
    --ok-bg: #10281a;
    --error: #d2a8ff;
    --error-bg: #251a3a;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 2rem 1.25rem 4rem;
  background: var(--bg);
  color: var(--fg);
  font: 15px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans KR",
        Helvetica, Arial, sans-serif;
}
main { max-width: 1120px; margin: 0 auto; }
h1 { font-size: 1.6rem; margin: .15rem 0 .35rem; letter-spacing: -.01em; }
h2 { font-size: 1.15rem; margin: 0 0 .35rem; }
h3 { font-size: 1rem; margin: 1.4rem 0 .45rem; }
p { margin: .35rem 0; }
a { color: var(--notice); }
.eyebrow {
  margin: 0; color: var(--muted); font-size: .78rem;
  text-transform: uppercase; letter-spacing: .08em;
}
.target { color: var(--muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.head {
  display: flex; flex-wrap: wrap; gap: 1.25rem;
  align-items: flex-start; justify-content: space-between;
  padding-bottom: 1.1rem; border-bottom: 1px solid var(--line); margin-bottom: 1.25rem;
}
.facts { margin: 0; padding: 0; list-style: none; color: var(--muted); font-size: .9rem; }
.facts li { margin: .1rem 0; }
.facts strong { color: var(--fg); font-weight: 600; }
.score {
  min-width: 8.5rem; padding: .7rem 1rem; border: 1px solid var(--line);
  border-radius: .6rem; background: var(--panel); text-align: center;
}
.score .value { font-size: 2.1rem; font-weight: 700; line-height: 1; }
.score .max { color: var(--muted); font-size: .85rem; }
.score .grade { display: block; margin-top: .3rem; font-size: .78rem; letter-spacing: .06em; }
.score.critical { background: var(--critical-bg); border-color: var(--critical); color: var(--critical); }
.score.warning { background: var(--warning-bg); border-color: var(--warning); color: var(--warning); }
.score.notice { background: var(--notice-bg); border-color: var(--notice); color: var(--notice); }
.score.ok { background: var(--ok-bg); border-color: var(--ok); color: var(--ok); }
.pill {
  display: inline-block; padding: .1rem .5rem; border-radius: 999px;
  border: 1px solid currentColor; font-size: .72rem; font-weight: 700;
  letter-spacing: .05em; vertical-align: middle;
}
.pill.critical { color: var(--critical); background: var(--critical-bg); }
.pill.warning { color: var(--warning); background: var(--warning-bg); }
.pill.notice { color: var(--notice); background: var(--notice-bg); }
.pill.ok { color: var(--ok); background: var(--ok-bg); }
.pill.error { color: var(--error); background: var(--error-bg); }
.pill.skipped { color: var(--muted); background: var(--panel); }
table { width: 100%; border-collapse: collapse; font-size: .88rem; }
th, td { border: 1px solid var(--line); padding: .4rem .55rem; text-align: left; vertical-align: top; }
th { background: var(--panel); font-weight: 600; white-space: nowrap; }
td.num, th.num { text-align: right; white-space: nowrap; }
tbody tr:nth-child(even) td { background: color-mix(in srgb, var(--panel) 45%, transparent); }
.scroll { overflow-x: auto; margin: .5rem 0 .3rem; }
.check {
  margin: 2rem 0 0; padding-top: 1.25rem; border-top: 1px solid var(--line);
}
.check-head { display: flex; flex-wrap: wrap; gap: .6rem; align-items: baseline; }
.check-head .index { color: var(--muted); font-variant-numeric: tabular-nums; }
.purpose { color: var(--muted); font-style: italic; }
.finding {
  margin: .9rem 0; padding: .75rem .95rem; border-left: 4px solid var(--line);
  background: var(--panel); border-radius: 0 .4rem .4rem 0;
}
.finding.critical { border-left-color: var(--critical); }
.finding.warning { border-left-color: var(--warning); }
.finding.notice { border-left-color: var(--notice); }
.finding.info { border-left-color: var(--muted); }
.finding h4 { margin: 0 0 .35rem; font-size: .95rem; }
.finding h4 .pill { margin-right: .45rem; }
.reco {
  margin-top: .6rem; padding: .55rem .7rem; border-radius: .35rem;
  border: 1px dashed var(--line); background: var(--bg); font-size: .9rem;
}
.reco b { letter-spacing: .03em; }
.muted { color: var(--muted); }
.rows-note { color: var(--muted); font-size: .8rem; margin: .15rem 0 0; }
blockquote {
  margin: .5rem 0; padding: .45rem .75rem; border-left: 3px solid var(--error);
  background: var(--error-bg); color: var(--error); border-radius: 0 .3rem .3rem 0;
}
details { margin-top: .55rem; }
summary { cursor: pointer; color: var(--muted); font-size: .85rem; }
dl.metrics { display: grid; grid-template-columns: max-content 1fr; gap: .15rem .9rem;
  margin: .5rem 0 0; font-size: .85rem; }
dl.metrics dt { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--muted); }
dl.metrics dd { margin: 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
footer {
  margin-top: 2.5rem; padding-top: 1rem; border-top: 1px solid var(--line);
  color: var(--muted); font-size: .82rem;
}
@media print {
  body { padding: 0; font-size: 11pt; }
  .finding, .check { break-inside: avoid; }
  .scroll { overflow: visible; }
  details { display: block; }
  details > summary { display: none; }
}
"""


def render(report: Report) -> str:
    engine = f"{engine_label(report.engine)} {report.server_version}".strip()
    target = f"{report.host}/{report.database}" if report.host else report.database
    counts = report.counts
    worst = _worst_status(counts)
    title = f"db-doctor report — {engine} — {target}"

    out: List[str] = []
    out.append("<!DOCTYPE html>")
    out.append('<html lang="en">')
    out.append("<head>")
    out.append('<meta charset="utf-8">')
    out.append('<meta name="viewport" content="width=device-width, initial-scale=1">')
    out.append(f"<title>{_e(title)}</title>")
    out.append(f"<style>{_STYLE.strip()}</style>")
    out.append("</head>")
    out.append("<body>")
    out.append("<main>")

    # Header -----------------------------------------------------------------
    out.append('<header class="head">')
    out.append("<div>")
    out.append(f'<p class="eyebrow">db-doctor {_e(report.tool_version)} · read-only diagnostics</p>')
    out.append(f"<h1>{_e(engine)}</h1>")
    out.append(f'<p class="target">{_e(target)}</p>')
    out.append('<ul class="facts">')
    if report.user:
        out.append(f"<li>Session user <strong>{_e(report.user)}</strong></li>")
    out.append(f"<li>Generated <strong>{_e(format_timestamp(report.started_at))}</strong></li>")
    out.append(f"<li>Duration <strong>{_e(fmt_duration(report.duration_ms / 1000))}</strong></li>")
    out.append(
        "<li>Session <strong>{}</strong></li>".format(
            "read-only" if report.read_only else "not read-only"
        )
    )
    out.append(f"<li>Findings <strong>{_e(count_phrase(counts))}</strong></li>")
    out.append("</ul>")
    out.append("</div>")
    out.append(
        '<div class="score {}"><span class="value">{}</span>'
        '<span class="max">/100</span><span class="grade">GRADE {} · {}</span></div>'.format(
            worst, report.score, _e(report.grade), _e(status_label(worst))
        )
    )
    out.append("</header>")

    # Summary table ----------------------------------------------------------
    out.append("<section>")
    out.append("<h2>Summary</h2>")
    out.append('<div class="scroll"><table>')
    out.append(
        "<thead><tr><th class=\"num\">#</th><th>Check</th><th>Status</th>"
        "<th class=\"num\">Findings</th><th>Key metric</th></tr></thead><tbody>"
    )
    for index, result in enumerate(report.results, start=1):
        status = "error" if result.error else result.status
        out.append(
            "<tr><td class=\"num\">{}</td><td>{}</td>"
            "<td><span class=\"pill {}\">{}</span></td>"
            "<td class=\"num\">{}</td><td>{}</td></tr>".format(
                index,
                _e(result.title),
                _e(status),
                _e(status_label(status)),
                len(result.findings),
                _e(key_metric(result)),
            )
        )
    out.append("</tbody></table></div>")
    out.append("</section>")

    # One section per check --------------------------------------------------
    for index, result in enumerate(report.results, start=1):
        status = "error" if result.error else result.status
        out.append(f'<section class="check" id="check-{_e(result.key)}">')
        out.append('<div class="check-head">')
        out.append(f'<h2><span class="index">{index}.</span> {_e(result.title)}</h2>')
        out.append(
            '<span class="pill {}">{}</span>'.format(_e(status), _e(status_label(status)))
        )
        out.append("</div>")
        if result.purpose:
            out.append(f'<p class="purpose">{_e(result.purpose)}</p>')
        if result.error:
            out.append(f"<blockquote>Query failed: {_e(result.error)}</blockquote>")
        if not result.findings and not result.error:
            metric = key_metric(result)
            suffix = f" ({_e(metric)})" if metric else ""
            out.append(f'<p class="muted">No findings{suffix}.</p>')
        for finding in result.findings:
            severity = finding.severity
            out.append(f'<article class="finding {_e(severity)}">')
            out.append(
                '<h4><span class="pill {}">{}</span>{}</h4>'.format(
                    _e(severity), _e(status_label(severity)), _e(finding.title)
                )
            )
            out.append(f"<p>{_e(finding.message)}</p>")
            if finding.columns and finding.rows:
                out.extend(_table(finding.columns, finding.rows))
            if finding.recommendation:
                out.append(
                    '<p class="reco"><b>Recommendation:</b> {}</p>'.format(
                        _e(finding.recommendation)
                    )
                )
            out.append("</article>")
        if result.metrics:
            out.append("<details><summary>Metrics</summary><dl class=\"metrics\">")
            for key, value in result.metrics.items():
                if isinstance(value, (dict, list)):
                    shown = str(value)
                else:
                    shown = format_value(key, value)
                out.append(f"<dt>{_e(key)}</dt><dd>{_e(shown)}</dd>")
            out.append("</dl></details>")
        out.append("</section>")

    out.append("<footer>")
    out.append(
        'Generated by <a href="https://github.com/jjm14ggd-max/db-doctor">db-doctor</a> '
        "— read-only diagnostics. Bloat figures are estimates; verify before acting."
    )
    out.append("</footer>")
    out.append("</main>")
    out.append("</body>")
    out.append("</html>")
    return "\n".join(out) + "\n"


def _table(columns: Sequence[tuple], rows: Sequence[Dict[str, Any]]) -> List[str]:
    out: List[str] = ['<div class="scroll"><table>']
    out.append("<thead><tr>")
    for key, label in columns:
        numeric = _is_numeric(key, rows)
        out.append(f'<th class="num">{_e(label)}</th>' if numeric else f"<th>{_e(label)}</th>")
    out.append("</tr></thead><tbody>")
    for row in rows:
        out.append("<tr>")
        for key, _label in columns:
            value = format_value(key, row.get(key))
            numeric = _is_numeric(key, rows)
            out.append(f'<td class="num">{_e(value)}</td>' if numeric else f"<td>{_e(value)}</td>")
        out.append("</tr>")
    out.append("</tbody></table></div>")
    out.append(f'<p class="rows-note">{fmt_number(len(rows))} row(s) shown.</p>')
    return out


def _is_numeric(key: str, rows: Sequence[Dict[str, Any]]) -> bool:
    seen = False
    for row in rows:
        value = row.get(key)
        if value is None or value == "":
            continue
        seen = True
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
    return seen


def _worst_status(counts: Dict[str, int]) -> str:
    if counts.get("critical"):
        return "critical"
    if counts.get("warning"):
        return "warning"
    if counts.get("notice"):
        return "notice"
    return "ok"


def _e(text: Any) -> str:
    if text is None:
        return "-"
    return _html.escape(str(text), quote=True)
