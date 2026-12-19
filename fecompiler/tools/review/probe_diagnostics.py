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


def _priority(item: dict[str, Any]) -> int:
    """Preserve blocking errors ahead of frontend limitations and warnings."""
    if item["severity"] != "error":
        return 0
    return 1 if item["category"] == "tool-limit" else 2


def _diagnostics_from_log(log: str, *, cwd: Path) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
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
        if line == _ELAB_SUMMARY and any(item["severity"] == "error" for item in diagnostics):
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
        if item in diagnostics:
            continue
        if len(diagnostics) >= 80:
            if severity == "warning":
                continue
            weakest = min(diagnostics, key=_priority)
            if _priority(weakest) >= _priority(item):
                continue
            diagnostics.remove(weakest)
        diagnostics.append(item)
    return diagnostics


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
