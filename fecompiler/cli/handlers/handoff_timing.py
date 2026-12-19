"""Advisory checks for ECC timing imports. Never evaluate user Tcl."""

from __future__ import annotations

import math
import re
import tomllib
from pathlib import Path

_FIELDS = {"primary_clocks", "generated_clocks", "clock_groups", "io_constraints", "timing_exceptions"}
# Accept only literal words, including a quoted or braced pair of waveform edges.
_WORD = r'(?:[\w.:+-]+|"[\w.:+ \t-]+"|\{[\w.:+ \t-]+\})'
_OPTION = re.compile(rf"-(name|period|waveform)\s+({_WORD})\s+")
_PORT = re.compile(rf"\[get_ports\s+(?:-quiet\s+)?({_WORD})\]\s*(?:;\s*(?:#.*)?)?")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _literal(word: str) -> str:
    return word[1:-1] if word.startswith(('"', '{')) else word


def _primary_clocks(text: str) -> dict[str, float] | None:
    # ECC uses the first declaration, but rejects the whole file if a later
    # clock is invalid. Do not predict an override from a partial parse.
    names = set()
    ports = {}
    for raw in re.sub(r"\\\r?\n[ \t]*", " ", text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        start = re.match(r"create_clock\s+", line)
        if not start:
            return None
        pos = start.end()
        options = {}
        while option := _OPTION.match(line, pos):
            key, value = option.groups()
            if key in options:
                return None
            options[key] = _literal(value)
            pos = option.end()
        target = _PORT.fullmatch(line, pos)
        if not target or not {"name", "period"} <= options.keys():
            return None
        name, period, port = options["name"], options["period"], _literal(target[1])
        if re.search(r"\s", name + port) or not _NUMBER.fullmatch(period):
            return None
        if "waveform" in options:
            edges = options["waveform"].split()
            if len(edges) != 2 or not all(_NUMBER.fullmatch(edge) for edge in edges):
                return None
            rise, fall = map(float, edges)
            if not (math.isfinite(rise) and math.isfinite(fall) and rise < fall):
                return None
        ns = float(period)
        if (name in names or port in ports or ns <= 0
                or not math.isfinite(ns) or not math.isfinite(1000 / ns)):
            return None
        names.add(name)
        ports[port] = 1000 / ns
    return ports or None


def timing_notes(path: Path, design: dict, *, inputs: tuple[str, ...] = ()) -> list[dict]:
    def warning(code: str, message: str, **details) -> list[dict]:
        return [{"kind": "handoff_issue", "severity": "warning", "code": code,
                 "message": message, **details}]

    try:
        with path.open("rb") as stream:
            fields = tomllib.load(stream)
    except (ValueError, RecursionError):
        fields = {}
    if fields.keys() != _FIELDS or not all(isinstance(v, str) for v in fields.values()):
        return warning(
            "ecc_timing_format",
            "ECC imports timing from five top-level TOML strings. The supplied file is "
            "passed through unchanged. Use the ECC timing template to apply it on import.",
        )
    clocks = _primary_clocks(fields["primary_clocks"])
    if clocks is None:
        return warning(
            "ecc_clock_unverified",
            "Could not compare primary_clocks with the design. Check the clock port and "
            "frequency after ECC import.",
        )
    issues = []
    port, mhz = next(iter(clocks.items()))
    expected = design["frequency_mhz"]
    port_differs = design["clock_port_source"] == "none" or (
        design["clock_port"] is not None and design["clock_port"] != port
    )
    if port_differs or (expected is not None and not math.isclose(expected, mhz, rel_tol=1e-6)):
        declared = design["clock_port"] or "no declared clock"
        if expected is not None and design["clock_port"]:
            declared += f" at {expected:g} MHz"
        issues.extend(warning(
            "ecc_clock_mismatch",
            f"ECC timing declares {port} at {mhz:.10g} MHz. On import this takes precedence "
            f"over the design settings ({declared}). "
            "Check the first create_clock in primary_clocks.",
            clock_port=design["clock_port"], frequency_mhz=expected,
            constrained_port=port, constrained_frequency_mhz=mhz,
        ))
    if inputs:
        known = set(inputs)
        invalid = [target for target in clocks if target not in known]
        if invalid:
            issues.extend(warning(
                "ecc_clock_port_invalid",
                f"Clock targets not found among the top-level inputs: {', '.join(invalid)}. "
                "Check every get_ports target in primary_clocks.",
                ports=invalid,
            ))
    return issues
