"""Read the Yosys log of the structural precheck into diagnostics.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fecompiler.tools.review.probe_common import (
    _int_or_zero,
)


_LOCATION = re.compile(r"(?P<source>[^\s:]+\.[\w-]+):(?P<line>\d+)(?::(?P<column>\d+))?")
_SEVERITY = re.compile(r"(?:^|:\s*)(?:fatal )?(error|warning)(?=[:\s]|$)", re.I)
_ELAB_SUMMARY = "ERROR: Design elaboration failed; see full log for details"
_TOOL_LIMIT = re.compile(
    r"^(?:(?:fatal )?(?:error|warning):\s*)?(?:feature unimplemented|unsupported|failed condition)\b"
    r"|\bnot (?:yet )?supported\b"
    r"|\bslang_frontend\.cc:\d+\b|\byosys-slang-plugin/\S+:\d+\b"
)
_UNMATCHED_EVENT = "error: condition cannot be matched to any signal from the event list"
_EDGE = r"(posedge|negedge)\s+([a-zA-Z_][\w$]*)"


def _reset_advice(lines: list[str], index: int, location: re.Match[str]) -> str:
    """Use the paired Slang excerpts, never rewrite or re-read the user's RTL."""
    if index + 5 >= len(lines):
        return ""
    guard, marker, note, events, underline = lines[index + 1:index + 6]
    event_location = _LOCATION.match(note.strip())
    if (not event_location or event_location["source"] != location["source"]
            or "note: asynchronous load pattern implied by edge sensitivity" not in note
            or "^" not in marker or "^" not in underline):
        return ""
    comparison = re.match(
        r"if\s*\(\s*((?:1'[bB]|')?[01])\s*(==|!=)\s*([a-zA-Z_][\w$]*)\s*\)",
        guard[marker.index("^"):],
    )
    pair = re.match(rf"\(\s*{_EDGE}\s*(?:\bor\b|,)\s*{_EDGE}\s*\)", events[underline.index("^"):])
    if not comparison or not pair or pair[2] == pair[4]:
        return ""
    literal, operator, signal = comparison.groups()
    active_high = literal[-1] == ("1" if operator == "==" else "0")
    edges = {pair[2]: pair[1], pair[4]: pair[3]}
    if edges.get(signal) != ("posedge" if active_high else "negedge"):
        return ""
    return (
        f"Yosys read_slang can miss a constant-first comparison. If {signal} is the asynchronous reset, "
        f"place the reset signal on the left ({signal} {operator} {literal}) and rerun Review."
    )


def _priority(item: dict[str, Any]) -> int:
    """Preserve blocking errors ahead of frontend limitations and warnings."""
    if item["severity"] != "error":
        return 0
    return 1 if item["category"] == "tool-limit" else 2


def _diagnostics_from_log(log: str, *, cwd: Path) -> list[dict[str, Any]]:
    diagnostics: dict[tuple[str, str, str, int, int], dict[str, Any]] = {}
    lines = log.splitlines()
    for index, raw in enumerate(lines):
        line = raw.strip()
        # Slang echoes a source line and underlines it after a located
        # diagnostic or note. Its strings and comments are not diagnostics.
        if (0 < index < len(lines) - 1 and lines[index + 1].lstrip().startswith("^")
                and _LOCATION.match(lines[index - 1].strip())):
            continue
        marker = _SEVERITY.search(line)
        if marker:
            severity = marker[1].lower()
        elif "syntax error" in line.lower():
            severity = "error"
        else:
            continue
        if line == _ELAB_SUMMARY and any(item["severity"] == "error" for item in diagnostics.values()):
            continue
        source = ""
        number = column = 0
        match = _LOCATION.search(line)
        if match and not match["source"].endswith(".cc"):
            source = str((cwd / match["source"]).resolve())
            number = int(match["line"])
            column = int(match["column"] or 1)
            prefix = re.sub(r"Parser error in line\s*$", "", line[:match.start()], flags=re.I)
            line = (prefix + line[match.end():].lstrip(": ")).strip() or line
        item = {
            "severity": severity,
            "message": line,
            "category": _diagnostic_category(line),
            "source": source,
            "line": number,
            "column": column,
        }
        if line == _UNMATCHED_EVENT and match:
            advice = _reset_advice(lines, index, match)
            if advice:
                item["recommendation"] = advice
        # Repeated diagnostics can carry different amounts of source context.
        key = (severity, line, source, number, column)
        if key in diagnostics:
            diagnostics[key].update(item)
            continue
        if len(diagnostics) >= 80:
            if severity == "warning":
                continue
            weakest = min(diagnostics, key=lambda k: _priority(diagnostics[k]))
            if _priority(diagnostics[weakest]) >= _priority(item):
                continue
            del diagnostics[weakest]
        diagnostics[key] = item
    return list(diagnostics.values())


def _diagnostic_category(message: str) -> str:
    # An elaboration task reports the designer's own message. It can say
    # "not supported" even when the compiler understands the entire design.
    if re.search(r"\$(?:fatal|error) encountered\b", message, re.I):
        return "structural"
    text = re.sub(r"'[^']*'|\"[^\"]*\"", "", message.lower())
    if "unknown module" in text or "not part of the design" in text:
        return "hierarchy"
    if _TOOL_LIMIT.search(text):
        return "tool-limit"
    if "syntax" in text or "parse" in text or "expected expression" in text:
        return "syntax"
    if "module" in text and ("not found" in text or "missing" in text):
        return "hierarchy"
    if "latch" in text:
        return "combinational"
    if "driver" in text or "driven" in text:
        return "structural"
    if "loop" in text:
        return "combinational"
    return "tooling"


def _yosys_failure_reason(diagnostics: list[dict[str, Any]], log: str, returncode: int) -> str:
    diagnostic = max(diagnostics, key=_priority, default=None)
    if diagnostic:
        source = str(diagnostic.get("source") or "")
        line = _int_or_zero(diagnostic.get("line"))
        column = _int_or_zero(diagnostic.get("column")) or 1
        prefix = f"{source}:{line}:{column}: " if source and line else ""
        return prefix + str(diagnostic.get("message") or "Yosys reported a diagnostic").strip()

    for raw in log.splitlines():
        line = raw.strip()
        if line:
            return f"Yosys exited with code {returncode}: {line[:180]}"
    return f"Yosys exited with code {returncode}"
