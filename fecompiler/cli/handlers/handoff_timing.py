"""Advisory checks for ECC timing imports. Never evaluate user Tcl."""

from __future__ import annotations

import math
import re
import tomllib
from pathlib import Path

_FIELDS = {"primary_clocks", "generated_clocks", "clock_groups", "io_constraints", "timing_exceptions"}
# Limit comparisons to literal port clocks in the ECC template syntax.
_CLOCK = re.compile(
    r"create_clock\s+-name\s+([\w.:-]+)\s+-period\s+"
    r"((?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)\s+"
    r"\[get_ports\s+([\w.:-]+)\]\s*(?:;\s*(?:#.*)?)?"
)


def _primary_clock(text: str) -> tuple[str, float] | None:
    # ECC uses the first declaration, but rejects the whole file if a later
    # clock is invalid. Do not predict an override from a partial parse.
    names = set()
    ports = {}
    for raw in re.sub(r"\\\r?\n[ \t]*", " ", text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _CLOCK.fullmatch(line)
        if not match:
            return None
        name, period, port = match.groups()
        ns = float(period)
        if (name in names or port in ports or ns <= 0
                or not math.isfinite(ns) or not math.isfinite(1000 / ns)):
            return None
        names.add(name)
        ports[port] = 1000 / ns
    return next(iter(ports.items()), None)


def timing_notes(path: Path, design: dict) -> list[dict]:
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
    clock = _primary_clock(fields["primary_clocks"])
    if clock is None:
        return warning(
            "ecc_clock_unverified",
            "Could not compare primary_clocks with the design. Check the clock port and "
            "frequency after ECC import.",
        )
    port, mhz = clock
    expected = design["frequency_mhz"]
    port_differs = design["clock_port_source"] == "none" or (
        design["clock_port"] is not None and design["clock_port"] != port
    )
    if port_differs or (expected is not None and not math.isclose(expected, mhz, rel_tol=1e-6)):
        declared = design["clock_port"] or "no declared clock"
        if expected is not None and design["clock_port"]:
            declared += f" at {expected:g} MHz"
        return warning(
            "ecc_clock_mismatch",
            f"ECC timing declares {port} at {mhz:.10g} MHz. On import this takes precedence "
            f"over the design settings ({declared}). "
            "Check the first create_clock in primary_clocks.",
            clock_port=design["clock_port"], frequency_mhz=expected,
            constrained_port=port, constrained_frequency_mhz=mhz,
        )
    return []
