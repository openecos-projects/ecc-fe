"""Optional clockcross checks on the RTL read by Review's Yosys probe."""

from __future__ import annotations

import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.tool_config import config_list, config_text, resolve_config_path
from fecompiler.tools.review.netlist_graph import (
    _bit_names,
    _read_json,
    _source_location_from_attrs,
    _with_absolute_sources,
)
from fecompiler.tools.review.structural_probe import run_structural_probe

# Values go into a Yosys script. Accept only literal integer overrides here.
_PARAMETER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*=(?:-?\d[\d_]*|\d*'[sS]?[bBoOdDhH][a-fA-F0-9_xXzZ]+)")


def run_review_probes(workspace: dict[str, Any], step: Any) -> tuple[dict, dict, list[dict]]:
    """Keep the original hierarchy for Review, flatten only for the optional checks."""
    directory = Path(step.report["dir"])
    scripts = Path(step.script["dir"]).resolve()
    flat = scripts / "clockcross_netlist.json"
    output = directory / "clockcross.json"
    log = directory / "clockcross.log"
    # A retry that skips analysis or produces no JSON must not reuse earlier evidence.
    for artifact in (flat, output, log):
        artifact.unlink(missing_ok=True)

    executable = tool_executable("clockcross")
    overrides = tuple(config_list(workspace, "design_parameters"))
    supported = all(_PARAMETER.fullmatch(value) for value in overrides)
    enabled = bool(executable and supported)
    probe = run_structural_probe(
        workspace, step, flat_netlist=flat if enabled else None,
        parameters=overrides if enabled else (),
    )
    if not executable:
        return probe, {"status": "unavailable", "reason": "Clockcross not found"}, []
    if not supported:
        return probe, {"status": "skipped", "reason": "Only integer parameter overrides are supported"}, []
    if probe["status"] != "success":
        return probe, {"status": "skipped", "reason": f"Yosys precheck: {probe['status']}"}, []

    # Avoid picking up waivers from a stray clockcross.toml in the working directory.
    command = [
        str(Path(executable).resolve()), flat.name,
        "--format", "json", "--fail-on", "error",
        "--output", str(output.resolve()), "--config", os.devnull,
    ]
    if probe.get("top_module"):
        command.extend(["--top", probe["top_module"]])
    sdc = config_text(workspace, "review_sdc")
    if sdc:
        command.extend(["--sdc", str(resolve_config_path(workspace, sdc))])
    check = {
        "tool": "clockcross", "command": command, "cwd": str(scripts),
        "log": str(log), "status": "failed",
    }
    if not flat.is_file():
        return probe, dict(check, reason="Missing flattened Yosys netlist"), []
    try:
        result = run_tool(
            command, cwd=scripts, log_path=log, timeout=tool_timeout("review"),
            session_dir=scripts,
        )
    except OSError as exc:
        return probe, dict(check, reason=str(exc)), []
    check["returncode"] = result.returncode
    if result.timed_out:
        return probe, dict(check, status="timeout", reason="Clockcross timed out"), []
    if result.returncode not in (0, 1):
        return probe, dict(check, reason=result.output.strip()[:500] or "Clockcross failed"), []

    try:
        report = _read_json(output)
    except UnicodeDecodeError:
        return probe, dict(check, reason="Clockcross report is not UTF-8"), []
    if not _valid_report(report, result.returncode, probe.get("top_module")):
        return probe, dict(check, reason="Missing, invalid or inconsistent clockcross report"), []
    issues = [_finding_issue(item, scripts) for item in report["findings"]]
    netlist = _with_absolute_sources(_read_json(flat), scripts)
    module = netlist.get("modules", {}).get(report["top"])
    if not isinstance(module, dict):
        return probe, dict(check, reason="Clockcross top missing from flattened netlist"), []
    issues.extend(_reset_logic_issues(module))
    check.update(
        status="violations" if result.returncode else "completed",
        report=str(output), version=report["version"], top=report["top"],
        summary=report["summary"], stats=report["stats"], notes=report["notes"],
        reset_logic_warnings=sum(issue["origin"] == "ecc_fe_rdc" for issue in issues),
    )
    return probe, check, issues


def _valid_report(data: dict, code: int, top: str | None) -> bool:
    findings = data.get("findings")
    if not (
        data.get("tool") == "clockcross" and data.get("version")
        and isinstance(data.get("top"), str) and (not top or data["top"] == top)
        and isinstance(data.get("stats"), dict) and isinstance(data.get("notes"), list)
        and isinstance(data.get("summary"), dict) and isinstance(findings, list)
        and data.get("passed") is (code == 0)
    ):
        return False
    levels = ("error", "warning", "info")
    counts: Counter[str] = Counter()
    for item in findings:
        if not isinstance(item, dict) or item.get("severity") not in levels:
            return False
        if not all(isinstance(item.get(key), str) for key in (
            "rule", "message", "from", "to", "from_location", "to_location",
        )):
            return False
        counts[item["severity"]] += 1
    return bool(counts["error"]) == bool(code) and all(
        data["summary"].get(level) == counts[level] for level in levels
    )


def _finding_issue(item: dict, scripts: Path) -> dict:
    location = item["to_location"] or item["from_location"]
    source, _, line = location.rpartition(":")
    return {
        "origin": "clockcross",
        "category": "cdc" if item["rule"].startswith("CDC-") else "rdc",
        "severity": item["severity"],
        "title": f"{item['rule']} {item['from']} -> {item['to']}",
        "detail": item["message"],
        "source": str((scripts / source).resolve()) if source else "",
        "line": int(line) if line.isdecimal() else 0,
        "column": 0,
        "evidence": item,
        "confidence": "high",
    }


def _reset_logic_issues(module: dict) -> list[dict]:
    """Flag gates driving actual async reset pins, once per reset net."""
    cells = module.get("cells", {}).values()
    reset_bits = set()
    for cell in cells:
        ports = cell["connections"]
        if cell["type"] in {"$adff", "$adffe", "$adlatch"}:
            reset_bits.update(ports["ARST"])
        elif cell["type"] in {"$aldff", "$aldffe"}:
            # read_slang represents a reset as an async load of a constant.
            if ports["AD"] and all(bit in ("0", "1") for bit in ports["AD"]):
                reset_bits.update(ports["ALOAD"])
        elif cell["type"] in {"$dffsr", "$dffsre", "$dlatchsr"}:
            reset_bits.update(ports["SET"])
            reset_bits.update(ports["CLR"])
    if not reset_bits:
        return []
    names = _bit_names(module)
    issues = []
    for cell in cells:
        if cell["type"] not in {
            "$and", "$or", "$xor", "$xnor", "$logic_and", "$logic_or",
            "$reduce_and", "$reduce_or", "$reduce_xor", "$mux", "$pmux",
        }:
            continue
        for bit in cell["connections"]["Y"]:
            if not isinstance(bit, int) or bit not in reset_bits:
                continue
            net = names.get(bit, str(bit))
            issues.append({
                "origin": "ecc_fe_rdc",
                "category": "rdc",
                "severity": "warning",
                "title": f"Combinational logic drives asynchronous reset {net}",
                "detail": "Review possible glitches and the reset release sequence in this clock domain.",
                "evidence": {"net": net, "cell": cell["type"], "rule": "RDC-RESET-LOGIC"},
                **_source_location_from_attrs(cell.get("attributes")),
            })
    return issues
