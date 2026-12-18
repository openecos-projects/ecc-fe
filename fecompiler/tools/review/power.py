"""Opt-in pre-layout power on the mapping library, with optional VCD activity."""

from __future__ import annotations

import hashlib
import math
import re
import shutil
from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.tool_config import config_text, resolve_config_path
from fecompiler.tools.review.timing import _NAME, _constraints, _digest
from fecompiler.utility.atomic_write import atomic_write_json


def valid_power_scope(scope: str) -> bool:
    return bool(re.fullmatch(rf"{_NAME}(?:/{_NAME})*", scope))


def _model_gaps(library: Path, kinds: dict) -> dict:
    """Check each used cell. OpenSTA can silently treat absent models as zero."""
    gaps = {name: ["internal", "leakage"] for name in kinds}
    # Skip comments and quoted strings, including braces in table values.
    token = re.compile(rb'/\*.*?\*/|//[^\n]*|"(?:[^"\\]|\\.)*"|\bcell\s*\(\s*"?([^"\s)]+)"?\s*\)\s*\{|[{}]', re.S)
    depth = 0
    name = None
    data = library.read_bytes()
    for match in token.finditer(data):
        if match[1]:
            name = match[1].decode()
            start, depth = match.end(), 1
        elif name and match[0] == b"{":
            depth += 1
        elif name and match[0] == b"}":
            depth -= 1
            if depth:
                continue
            if name in gaps:
                body = re.sub(rb'/\*.*?\*/|//[^\n]*|"(?:[^"\\]|\\.)*"', b'""', data[start:match.start()], flags=re.S)
                if re.search(rb"\binternal_power\s*\(", body) and re.search(
                    rb"\b(?:rise_power|fall_power|power)\s*\([^)]*\)\s*\{[^{}]*\bvalues\s*\(", body
                ):
                    gaps[name].remove("internal")
                if re.search(rb"\bcell_leakage_power\s*:|\bleakage_power\s*\([^)]*\)\s*\{[^{}]*\bvalue\s*:", body):
                    gaps[name].remove("leakage")
            name = None
    return {key: missing for key, missing in gaps.items() if missing}


def _vcd_ports(path: Path, scope: str, ports: set[str]) -> set[str]:
    """Match declarations in exactly the requested scope, expanding bus bits."""
    stack = []
    matched = set()
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            fields = line.split()
            if not fields:
                continue
            if fields[0] == "$scope" and len(fields) >= 4:
                stack.append(fields[2])
            elif fields[0] == "$upscope" and stack:
                stack.pop()
            elif fields[0] == "$enddefinitions":
                return matched
            elif fields[0] == "$var" and len(fields) >= 6 and "/".join(stack) == scope:
                width = int(fields[2])
                ref = "".join(fields[4:-1]).removeprefix("\\")
                if width == 1 and ref in ports:
                    matched.add(ref)
                elif bus := re.fullmatch(r"(.+)\[(\d+):(\d+)\]", ref):
                    low, high = sorted((int(bus[2]), int(bus[3])))
                    if high - low + 1 == width and width <= len(ports):
                        matched.update(f"{bus[1]}[{i}]" for i in range(low, high + 1))
    raise ValueError("missing VCD enddefinitions")


_ACTIVITY = """if {[llength [info commands read_vcd]]} {
    read_vcd -scope {SCOPE} activity.vcd
} else {
    read_power_activities -scope {SCOPE} -vcd activity.vcd
}"""

_SCRIPT = """read_liberty cells.lib
set_cmd_units -time ns
read_verilog power.v
link_design TOP
read_sdc power.sdc
set clocks [all_clocks]
if {[llength $clocks] != 1} {error "expected one clock for power estimation"}
set clock_covered [check_setup -verbose -no_clock > power-clock.rpt]
set f [open power.txt w]
puts $f [sta::version]
puts $f [get_property [lindex $clocks 0] period]
foreach port [get_ports *] {puts $f [get_full_name $port]}
close $f
if {$clock_covered} {
ACTIVITY
    report_power -digits 8
}
puts "ECC-FE power completed"
"""


def _watts(output: str) -> dict:
    rows = re.findall(r"^Total\s+(.+)$", output, re.MULTILINE)
    if len(rows) != 1 or "(Watts)" not in output:
        raise ValueError("missing OpenSTA power totals in Watts")
    internal, switching, leakage, total = map(float, rows[0].split()[:4])
    if not all(math.isfinite(x) and x >= 0 for x in (internal, switching, leakage, total)):
        raise ValueError("invalid OpenSTA power values")
    dynamic = internal + switching
    if not math.isclose(dynamic + leakage, total, rel_tol=1e-6):
        raise ValueError("inconsistent OpenSTA power totals")
    return {
        "internal_w": internal, "switching_w": switching, "dynamic_w": dynamic,
        "leakage_w": leakage, "total_w": total,
    }


def _analyze(workspace: dict, step: Any, mapping: dict, work: Path, result: dict, log: Path) -> None:
    setting = config_text(workspace, "review_sdc")
    if mapping.get("status") != "complete" or not setting:
        result.update(status="not_run", reason="review.power requires complete review.liberty mapping and review.sdc")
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
    if not constraints.startswith("create_clock "):
        result.update(status="incomplete", reason="review.power requires one clock in review.sdc")
        return
    (work / "power.sdc").write_text(constraints, encoding="utf-8")
    netlist = work / "power.v"
    shutil.copyfile(mapping["netlist"], netlist)
    result["netlist_sha256"] = _digest(netlist)
    vcd = config_text(workspace, "review_power_vcd")
    scope = config_text(workspace, "review_power_scope")
    activity = result["activity"]
    script = ""
    if vcd or scope:
        activity.update(source="vcd", scope=scope, vcd=vcd)
        if not vcd or not valid_power_scope(scope):
            result.update(status="incomplete", reason="set review.power_vcd and review.power_scope (e.g. tb/dut) together")
            return
        source = resolve_config_path(workspace, vcd)
        if not source.is_file():
            raise ValueError(f"review.power_vcd file not found: {source}")
        waveform = work / "activity.vcd"
        shutil.copyfile(source, waveform)
        activity.update(vcd=str(source), vcd_sha256=_digest(waveform))
        script = _ACTIVITY.replace("SCOPE", scope)
    if not mapping["cells_by_type"]:
        result.update(status="incomplete", reason="no mapped cells for power estimation")
        return
    gaps = _model_gaps(work / "cells.lib", mapping["cells_by_type"])
    if gaps:
        result.update(status="incomplete", reason=f"missing Liberty power models for {', '.join(gaps)}", gaps=gaps)
        return
    executable = tool_executable("sta")
    if not executable:
        result["missing_tool"] = "sta"
        raise ValueError("OpenSTA executable sta not found on PATH")
    tcl = _SCRIPT.replace("ACTIVITY", script).replace("TOP", top, 1)
    (work / "power.tcl").write_text(tcl, encoding="utf-8")
    run = run_tool(
        [executable, "-no_init", "-no_splash", "-exit", "power.tcl"],
        cwd=work, log_path=log, session_dir=Path(step.script["dir"]), timeout=tool_timeout("power"),
    )
    diagnostic = re.search(r"^(?:Error|Critical|Warning):.*", run.output, re.MULTILINE)
    if run.timed_out:
        result.update(status="timeout", reason="OpenSTA power timed out")
        return
    if diagnostic and diagnostic.group().startswith("Warning:") and not run.returncode:
        result.update(status="incomplete", reason=diagnostic.group())
        return
    if run.returncode or diagnostic or "ECC-FE power completed" not in run.output.splitlines():
        result["reason"] = diagnostic.group() if diagnostic else f"OpenSTA did not complete (exit {run.returncode})"
        return
    version, period, *ports = (work / "power.txt").read_text(encoding="utf-8").splitlines()
    if not version or not 0 < float(period) < math.inf or not ports:
        raise ValueError("missing OpenSTA version, period or ports")
    result.update(opensta=version, period_ns=float(period))
    clock_coverage = (work / "power-clock.rpt").read_text(encoding="utf-8").strip().splitlines()
    result["clock_coverage"] = clock_coverage
    if clock_coverage:
        result.update(status="incomplete", reason=clock_coverage[0])
        return
    if vcd:
        annotations = re.findall(r"^Annotated (\d+) pin activities\.", run.output, re.MULTILINE)
        annotated = int(annotations[0]) if len(annotations) == 1 else None
        missing = set(ports) - _vcd_ports(waveform, scope, set(ports))
        count = len(ports) - len(missing)
        activity.update(
            annotated_pins=annotated, port_bits=len(ports), matched_port_bits=count,
            port_match_ratio=count / len(ports), missing_ports=sorted(missing),
        )
        if missing or annotated is None or annotated < len(ports):
            result.update(status="incomplete", reason=(
                f"check review.power_scope and VCD: {count}/{len(ports)} top port bits matched, "
                f"{annotated} annotated pins"
            ))
            return
    result.update(_watts(run.output), status="estimated", reason="")


def run_power(workspace: dict, step: Any, mapping: dict, work: Path) -> dict:
    report = Path(step.report["dir"])
    path, log = report / "power.json", report / "power.log"
    path.unlink(missing_ok=True)
    log.unlink(missing_ok=True)
    if config_text(workspace, "review_power").lower() != "true":
        return {}
    result = {
        "status": "tool_error", "top": mapping.get("top"), "report": str(path),
        "liberty": mapping.get("liberty"), "liberty_sha256": mapping.get("liberty_sha256"),
        "activity": {"source": "opensta_default"},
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
