"""Opt-in pre-layout timing on the current technology mapping."""

from __future__ import annotations

import hashlib
import math
import re
import shutil
from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.tool_config import config_paths, config_text, resolve_config_path
from fecompiler.utility.atomic_write import atomic_write_json

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_NUMBER = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
_PORT = rf"{_NAME}\*?"
_TARGET = rf"\[get_ports (?:{_PORT}|\{{{_PORT}(?: {_PORT})*\}})\]"
_CLOCK = re.compile(rf"create_clock(?: -name ({_NAME}))? -period ({_NUMBER})(?: \[get_ports ({_NAME})\])?")
_DELAY = re.compile(
    rf"set_(input|output)_delay (?:-clock ({_NAME}) (-?{_NUMBER})|(-?{_NUMBER}) -clock ({_NAME})) "
    rf"({_TARGET}|\[all_outputs\])"
)


def _constraints(text: str) -> str:
    """Allow only literal SDC. OpenSTA evaluates read_sdc as Tcl."""
    commands = []
    clock = None
    for number, line in enumerate(text.replace("\\\n", " ").splitlines(), 1):
        command = " ".join(line.split())
        if not command or command.startswith("#"):
            continue
        if match := _CLOCK.fullmatch(command):
            name, period, port = match.groups()
            if clock or not (name or port) or not 0 < float(period) < math.inf:
                raise ValueError("review.timing requires one named clock with a positive period")
            clock = name or port
        elif match := _DELAY.fullmatch(command):
            direction, first, a, b, last, target = match.groups()
            if not clock or (first or last) != clock or not math.isfinite(float(a or b)):
                raise ValueError(f"review.sdc line {number} requires a finite delay and the declared clock")
            if direction == "input" and target == "[all_outputs]":
                raise ValueError(f"review.sdc line {number} requires input ports")
        else:
            raise ValueError(f"unsupported review.sdc command at line {number} for single-clock timing")
        commands.append(command)
    # Leave missing clock and I/O checks to check_setup for per-pin diagnostics.
    return "\n".join(commands) + "\n"


# OpenSTA's native slack accessors return seconds regardless of library units.
# Capture the critical path separately because report_checks JSON in OpenSTA
# 2.5 cannot represent all input/output path types.
_SCRIPT = """read_liberty corner.lib
set_cmd_units -time ns
read_verilog timing.v
link_design TOP
read_sdc timing.sdc
check_setup -verbose > coverage.rpt
set f [open results.txt w]
puts $f [sta::version]
puts $f [llength [all_clocks]]
if {[llength [all_clocks]] == 1} {
    puts $f [get_property [lindex [all_clocks] 0] period]
    foreach type {max min} {
        set path [lindex [find_timing_paths -path_delay $type] 0]
        if {$path ne ""} {
            puts $f $type
            puts $f [sta::worst_slack_cmd $type]
            puts $f [sta::total_negative_slack_cmd $type]
            puts $f [get_full_name [get_property $path startpoint]]
            puts $f [get_full_name [get_property $path endpoint]]
            report_checks -path_delay $type -digits 7 > $type.rpt
        }
    }
}
close $f
puts "ECC-FE timing completed"
"""


def _ns(raw: str) -> float:
    value = float(raw) * 1e9
    if not math.isfinite(value):
        raise ValueError("non-finite OpenSTA result")
    return value


def _read_corner(directory: Path) -> dict:
    coverage = (directory / "coverage.rpt").read_text(encoding="utf-8").strip()
    lines = (directory / "results.txt").read_text(encoding="utf-8").splitlines()
    if len(lines) < 2 or not lines[0]:
        raise ValueError("missing OpenSTA version or clock count")
    result = {"opensta": lines[0], "clocks": int(lines[1]), "coverage": coverage.splitlines()}
    if result["clocks"] != 1 or coverage:
        reason = "expected one clock" if result["clocks"] != 1 else coverage.splitlines()[0]
        return dict(result, status="incomplete", reason=reason)
    if len(lines) < 3 or not 0 < float(lines[2]) < math.inf:
        raise ValueError("missing or invalid clock period")
    result["period_ns"] = float(lines[2])
    if len(lines) != 13 or lines[3] != "max" or lines[8] != "min":
        return dict(result, status="incomplete", reason="missing setup or hold path")
    violations = []
    for index, kind in ((3, "setup"), (8, "hold")):
        mode, worst, total, start, end = lines[index:index + 5]
        slack, tns = _ns(worst), _ns(total)
        path = (directory / f"{mode}.rpt").read_text(encoding="utf-8").strip()
        if not start or not end or "slack (" not in path or tns > min(0.0, slack) or (slack >= 0 and tns < 0):
            raise ValueError(f"inconsistent OpenSTA {kind} evidence")
        result[kind] = {
            "worst_slack_ns": slack, "wns_ns": min(0.0, slack), "tns_ns": tns,
            "startpoint": start, "endpoint": end, "path": path,
        }
        if slack < 0:
            violations.append(f"{kind} {slack:.6g} ns")
    return dict(result, status="violated" if violations else "met", reason=", ".join(violations))


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _analyze(workspace: dict, step: Any, mapping: dict, work: Path, result: dict, log: Path) -> None:
    setting = config_text(workspace, "review_sdc")
    if mapping.get("status") != "complete" or not setting:
        result.update(status="not_run", reason="review.timing requires complete review.liberty mapping and review.sdc")
        return
    top = mapping["top"]
    if not re.fullmatch(_NAME, top):
        raise ValueError("OpenSTA requires a simple top module identifier")
    sdc = resolve_config_path(workspace, setting)
    if not sdc.is_file():
        raise ValueError(f"review.sdc file not found: {sdc}")
    raw = sdc.read_bytes()
    result.update(sdc=str(sdc), sdc_sha256=hashlib.sha256(raw).hexdigest())
    try:
        constraints = _constraints(raw.decode("utf-8"))
    except ValueError as error:
        result.update(status="incomplete", reason=str(error))
        return
    executable = tool_executable("sta")
    if not executable:
        result["missing_tool"] = "sta"
        raise ValueError("OpenSTA executable sta not found on PATH")
    netlist = work / "timing.v"
    shutil.copyfile(mapping["netlist"], netlist)
    result["netlist_sha256"] = _digest(netlist)
    libraries = [Path(mapping["liberty"]), *config_paths(workspace, "review_timing_corners")]
    for index, library in enumerate(libraries):
        directory = work / f"corner{index}"
        directory.mkdir()
        cells = directory / "corner.lib"
        corner = {"liberty": str(library), "status": "tool_error"}
        result["corners"].append(corner)
        if index:
            if not library.is_file():
                corner["reason"] = "review.timing_corners file not found"
                continue
            shutil.copyfile(library, cells)
        else:
            cells.hardlink_to(work / "cells.lib")
        corner["liberty_sha256"] = _digest(cells)
        (directory / "timing.v").hardlink_to(netlist)
        (directory / "timing.sdc").write_text(constraints, encoding="utf-8")
        (directory / "timing.tcl").write_text(_SCRIPT.replace("TOP", top), encoding="utf-8")
        run = run_tool(
            [executable, "-no_init", "-no_splash", "-exit", "timing.tcl"],
            cwd=directory, log_path=directory / "sta.log", session_dir=Path(step.script["dir"]),
            timeout=tool_timeout("timing"),
        )
        with log.open("a", encoding="utf-8") as stream:
            stream.write(f"--- {library} ---\n{run.output}\n")
        diagnostic = re.search(r"^(?:Error|Critical|Warning):.*", run.output, re.MULTILINE)
        if run.timed_out:
            corner.update(status="timeout", reason="OpenSTA timed out")
        elif run.returncode or diagnostic or "ECC-FE timing completed" not in run.output.splitlines():
            reason = diagnostic.group() if diagnostic else f"OpenSTA did not complete (exit {run.returncode})"
            corner.update(status="tool_error", reason=reason)
        else:
            try:
                corner.update(_read_corner(directory))
            except (OSError, ValueError) as error:
                corner["reason"] = f"invalid OpenSTA evidence: {error}"
    for status in ("tool_error", "timeout", "incomplete", "violated"):
        for corner in result["corners"]:
            if corner["status"] == status:
                result.update(status=status, reason=f"{corner['liberty']}: {corner['reason']}")
                return
    result.update(status="met", reason="")


def run_timing(workspace: dict, step: Any, mapping: dict, work: Path) -> dict:
    report = Path(step.report["dir"])
    path, log = report / "timing.json", report / "timing.log"
    path.unlink(missing_ok=True)
    log.unlink(missing_ok=True)
    if config_text(workspace, "review_timing").lower() != "true":
        return {}
    result = {
        "status": "tool_error", "top": mapping.get("top"), "report": str(path), "corners": [],
        "assumptions": "Pre-layout, ideal clock, no extracted interconnect parasitics or external loads",
    }
    try:
        _analyze(workspace, step, mapping, work, result, log)
    except (OSError, ValueError, RuntimeError) as error:
        result["reason"] = str(error)
    if log.is_file():
        result["log"] = str(log)
    atomic_write_json(path, result)
    return result
