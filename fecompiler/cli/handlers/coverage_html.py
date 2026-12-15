"""Render design sources against the exact counters selected by report coverage."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections import Counter, defaultdict
from html import escape
from pathlib import Path

from fecompiler.tools.verilator.coverage import point_fields

_HEADER = """<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RTL coverage</title>
<style>
body { margin: 2rem auto; padding: 0 1rem; max-width: 88rem; color: #182939;
       background: #f6f8fa; font: 15px/1.5 system-ui, sans-serif }
h1 { margin-bottom: 0 } h2 { margin: 2rem 0 .5rem; font-size: 1rem; overflow-wrap: anywhere }
section { overflow: auto; background: white; border: 1px solid #cfdae3; border-radius: .5rem }
table { border-collapse: collapse; width: 100%; font: 14px/1.55 monospace; white-space: pre }
th, td { padding: 0 .7rem; text-align: right } th { color: #526375; font-weight: normal }
td:last-child, thead th:last-child { text-align: left; width: 100%; border-left: 1px solid #cfdae3; tab-size: 4 }
thead { background: #213650; color: white } thead th { color: white; padding: .4rem .7rem }
.hit { background: #e1f6ed } .partial { background: #fff1c5 } .miss { background: #ffe1df }
span { display: inline-block; padding: .15rem .55rem; border-radius: .25rem }
</style>
<body><h1>RTL coverage</h1>"""


def _ratio(covered: int, total: int) -> str:
    return f"{covered}/{total}" if total else "–"


def _line_state(row: Counter) -> str:
    total = row["line"] + row["toggle"]
    if not total:
        return ""
    hits = row["line_hit"] + row["toggle_hit"]
    if hits == total:
        return "hit"
    return "partial" if hits else "miss"


def write_annotation(
    path: Path, points: dict[str, int], digests: dict[str, str], runs: tuple[str, ...], combined: dict,
) -> str:
    if path.suffix.lower() != ".html":
        raise ValueError("--annotate expects a new .html file")
    # A single line can hold several branches, toggle directions and instances.
    files: dict[str, dict[int, Counter]] = defaultdict(lambda: defaultdict(Counter))
    for key, count in points.items():
        fields = point_fields(key)
        row = files[fields["f"]][int(fields["l"])]
        metric = "toggle" if fields["t"] == "toggle" else "line"
        row[metric] += 1
        row[metric + "_hit"] += int(count > 0)

    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8") as out:
        out.write(_HEADER)
        out.write(f"<p>Runs · {escape(' → '.join(runs))}</p>")
        for label, key in (("Lines + branches", "line"), ("Toggles", "toggle")):
            metric = combined[key]
            ratio = _ratio(metric["covered"], metric["total"])
            percent = f" ({metric['percent']}%)" if metric["total"] else ""
            out.write(f"<strong>{label} {ratio}{percent}</strong> &nbsp; ")
        out.write('<p><span class="hit">All hit</span> <span class="partial">Partial</span> '
                  '<span class="miss">Uncovered</span> <span>– No points</span></p>')
        for source, rows in sorted(files.items()):
            data = Path(source).read_bytes()
            if hashlib.sha256(data).hexdigest() != digests[source]:
                raise ValueError(f"source version mismatch: {source}")
            lines = data.decode("utf-8").split("\n")
            if lines[-1] == "":
                lines.pop()
            if min(rows) < 1 or max(rows) > len(lines):
                raise ValueError(f"coverage location outside source: {source}")
            out.write(f"<h2>{escape(source)}</h2><section><table><thead><tr>"
                      "<th>Line</th><th>Line + branch</th><th>Toggle</th><th>RTL</th></tr></thead><tbody>")
            for number, line in enumerate(lines, 1):
                row = rows.get(number, Counter())
                out.write(f'<tr class="{_line_state(row)}"><th>{number}</th>'
                          f'<td>{_ratio(row["line_hit"], row["line"])}</td>'
                          f'<td>{_ratio(row["toggle_hit"], row["toggle"])}</td>'
                          f'<td>{escape(line.rstrip())}</td></tr>\n')
            out.write("</tbody></table></section>")
        out.write("</body></html>\n")
        out.flush()
        # Publish the complete report without replacing an existing source or report.
        os.link(out.name, path)
    return str(path.absolute())
