"""Optional CDC/RDC checks on the RTL read by Review's Yosys probe."""

from __future__ import annotations

import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.tool_config import config_list, config_text, resolve_config_path
from fecompiler.tools.review.clock_constraints import (
    clock_name_conflicts,
    constraint_coverage,
    group_dividers,
    read_clocks,
)
from fecompiler.tools.review.crossing_patterns import pulse_issues, reset_bypass_issues
from fecompiler.tools.review.netlist_graph import (
    _bit_names,
    _read_json,
    _source_location_from_attrs,
    _with_absolute_sources,
)
from fecompiler.tools.review.probe_script import INTEGER_PARAMETER
from fecompiler.tools.review.rtl_buddy import run_rtl_buddy
from fecompiler.tools.review.structural_probe import run_structural_probe


def run_review_probes(
    workspace: dict[str, Any], step: Any, *, target: str | None = None,
) -> tuple[dict, dict, dict, list[dict]]:
    """Keep the original hierarchy for Review, flatten only for the optional checks."""
    directory = Path(step.report["dir"])
    scripts = Path(step.script["dir"]).resolve()
    flat = scripts / "clockcross_netlist.json"
    # Retries must not reuse evidence when a checker is skipped or fails.
    flat.unlink(missing_ok=True)
    (scripts / "clockcross_domains.sdc").unlink(missing_ok=True)
    for stem in ("clockcross", "clockcross_domains", "rtl_buddy_cdc"):
        for suffix in ("json", "log"):
            (directory / f"{stem}.{suffix}").unlink(missing_ok=True)

    executable = tool_executable("clockcross") if target in (None, "clockcross") else None
    overrides = tuple(config_list(workspace, "design_parameters"))
    supported = all(INTEGER_PARAMETER.fullmatch(value) for value in overrides)
    sdc = config_text(workspace, "review_sdc")
    requested = target == "rtl_buddy_cdc" or (
        target is None and config_text(workspace, "review_rtl_buddy_cdc", "true").lower() == "true"
    )
    buddy = tool_executable("rtl-buddy-cdc") if requested and sdc else None
    enabled = supported and bool(executable or buddy)
    probe = run_structural_probe(
        workspace, step, flat_netlist=flat if enabled else None, parameters=overrides,
    )
    skip_reason = ""
    if not supported:
        skip_reason = "Only integer parameter overrides are supported"
    elif probe["status"] != "success":
        skip_reason = f"Yosys precheck: {probe['status']}"

    top = probe.get("top_module")
    constraints = resolve_config_path(workspace, sdc) if sdc else None
    advisory = {}
    if target in (None, "rtl_buddy_cdc"):
        advisory = run_rtl_buddy(requested, buddy, constraints, flat, directory, top, skip_reason)
    if target == "rtl_buddy_cdc":
        return probe, {}, advisory, []
    if not executable:
        return probe, {"status": "unavailable", "reason": "Clockcross not found"}, advisory, []
    if skip_reason:
        return probe, {"status": "skipped", "reason": skip_reason}, advisory, []
    check, issues = _check_clockcross(workspace, executable, flat, directory, top, constraints)
    return probe, check, advisory, issues


def _check_clockcross(
    workspace: dict, executable: str, flat: Path, directory: Path, top: str | None, sdc: Path | None,
) -> tuple[dict, list[dict]]:
    scripts = flat.parent
    output = directory / "clockcross.json"
    log = directory / "clockcross.log"
    extra_sdc = scripts / "clockcross_domains.sdc"
    extra_output = directory / "clockcross_domains.json"
    extra_log = directory / "clockcross_domains.log"
    # Avoid picking up waivers from a stray clockcross.toml in the working directory.
    command = [
        str(Path(executable).resolve()), flat.name,
        "--format", "json", "--fail-on", "error",
        "--config", os.devnull,
    ]
    if top:
        command.extend(["--top", top])
    related = config_list(workspace, "review_sync_groups")
    if related and not sdc:
        return {"status": "failed", "reason": "review.sync_groups requires review.sdc"}, []
    if sdc:
        command.extend(["--sdc", str(sdc)])
    if not flat.is_file():
        return {"status": "failed", "reason": "Missing flattened Yosys netlist"}, []
    check, report = _run_clockcross(command, scripts, output, log, top)
    if not report:
        return check, []

    netlist = _with_absolute_sources(_read_json(flat), scripts)
    module = netlist.get("modules", {}).get(report["top"])
    if not isinstance(module, dict):
        return dict(check, status="failed", reason="Clockcross top missing from flattened netlist"), []
    findings = list(report["findings"])
    conservative = {}
    dividers = []
    clocks = read_clocks(sdc) if sdc else None
    if clocks:
        try:
            groups = _clock_groups(report.get("domains"), related, clocks.inputs)
        except ValueError as exc:
            return dict(check, status="failed", reason=str(exc)), []
        dividers = group_dividers(clocks, module, report["domains"], groups)
        check["clock_groups"] = groups
        if len(groups) > 1:
            # Clockcross assumes all SDC clocks are related by default. Ask it
            # to check across groups as well, keeping the original SDC active.
            # Separate files avoid interpreting or rewriting user Tcl.
            arguments = " ".join("-group {" + " ".join(group) + "}" for group in groups)
            try:
                extra_sdc.write_text(f"set_clock_groups -asynchronous {arguments}\n", encoding="utf-8")
            except OSError as exc:
                return dict(check, status="failed", reason=str(exc)), []
            extra, conservative = _run_clockcross(
                [*command, "--sdc", str(extra_sdc)], scripts, extra_output, extra_log, report["top"],
            )
            _merge_domain_check(check, findings, extra, conservative)

    coverage = constraint_coverage(report, conservative, clocks)
    coverage["verified_dividers"] = dividers
    if clocks and (conflicts := clock_name_conflicts(module, report["domains"])):
        coverage["clock_warnings"].extend(conflicts)
        if check["status"] not in {"failed", "timeout"}:
            check.update(status="failed", reason=conflicts[0])
    if check["status"] in {"failed", "timeout"}:
        coverage["status"] = "incomplete"
    check["constraints"] = coverage
    boxes = _blackbox_instances(netlist["modules"], module)
    ignored = [
        note for note in check["notes"]
        if isinstance(note, str) and note.startswith("SDC:") and "were skipped" in note
    ]
    check["analysis_limits"] = {
        "blackbox_instances": boxes,
        "ignored_constraint_notes": ignored,
    }
    issues = [_finding_issue(item, scripts) for item in findings]
    reset_logic = _reset_logic_issues(module)
    check["reset_logic_warnings"] = len(reset_logic)
    pulses = pulse_issues(module, (report, conservative), clocks)
    bypasses = reset_bypass_issues(module)
    check["pulse_warnings"] = len(pulses)
    check["reset_bypass_warnings"] = len(bypasses)
    return check, issues + reset_logic + pulses + bypasses


def _blackbox_instances(modules: dict, top: dict) -> list[dict]:
    """List opaque instances retained after flattening, with source locations."""
    types = {
        name for name, module in modules.items()
        if any(
            str(module.get("attributes", {}).get(attr, 0)).lstrip("0") == "1"
            for attr in ("blackbox", "whitebox")
        )
    }
    return [
        {"instance": name, "module": cell["type"],
         **_source_location_from_attrs(cell.get("attributes"))}
        for name, cell in sorted(top.get("cells", {}).items())
        if cell.get("type") in types
    ]


def _clock_groups(domains: Any, related: list[str], inputs: set[str] | None = None) -> list[list[str]]:
    """Partition active clock roots. Clockcross joins mux alternatives with |."""
    if not isinstance(domains, dict) or any(not name or not isinstance(info, dict) for name, info in domains.items()):
        raise ValueError("Missing clock domains in Clockcross report")
    clocks = {root for name in domains if name != "<none>" for root in name.split("|")}
    # Clockcross lists internal clock consumers, omitting input-only launch clocks.
    clocks.update(inputs or ())
    groups = []
    for value in related:
        names = [name.strip() for name in value.split(",")]
        if len(names) < 2 or len(set(names)) != len(names) or not clocks.issuperset(names):
            raise ValueError(f"review.sync_groups requires distinct, active clocks in disjoint groups: {value}")
        clocks.difference_update(names)
        groups.append(names)
    groups.extend([name] for name in sorted(clocks))
    if len(groups) < 2:
        return groups
    for group in groups:
        for name in group:
            if not re.fullmatch(r"[\w$./:\[\]-]+", name):
                raise ValueError(f"Unsupported clock name in conservative domain check: {name!r}")
    return groups


def _merge_domain_check(check: dict, findings: list[dict], extra: dict, report: dict) -> None:
    """Keep each invocation trace and count a finding only once across passes."""
    check["domain_check"] = extra
    if not report:
        check.update(status=extra["status"], reason="Conservative clock domain check: " + extra["reason"])
        return

    def key(item: dict) -> tuple:
        return (
            item["rule"], item["severity"], item["from"], item["to"],
            item["from_location"], item["to_location"],
            str(item.get("from_domain", "")), str(item.get("to_domain", "")),
        )

    original = {key(item) for item in findings}
    additions = [item for item in report["findings"] if key(item) not in original]
    findings.extend(additions)
    counts = Counter(item["severity"] for item in findings)
    check["summary"] = {**check["summary"], **counts}
    check["stats"] = extra["stats"]
    check["status"] = "violations" if counts["error"] else "completed"
    check["notes"].extend(note for note in extra["notes"] if note not in check["notes"])
    check["notes"].append(
        f"Conservative clock domain check added {len(additions)} finding(s). "
        "Use review.sync_groups only for confirmed related clocks."
    )


def _run_clockcross(
    args: list[str], scripts: Path, output: Path, log: Path, top: str | None,
) -> tuple[dict, dict]:
    command = [*args, "--output", str(output.resolve())]
    check = {
        "tool": "clockcross", "command": command, "cwd": str(scripts),
        "log": str(log), "status": "failed",
    }
    try:
        result = run_tool(
            command, cwd=scripts, log_path=log, timeout=tool_timeout("review"),
            session_dir=scripts,
        )
    except OSError as exc:
        return dict(check, reason=str(exc)), {}
    check["returncode"] = result.returncode
    if result.timed_out:
        return dict(check, status="timeout", reason="Clockcross timed out"), {}
    if result.returncode not in (0, 1):
        return dict(check, reason=result.output.strip()[:500] or "Clockcross failed"), {}

    try:
        report = _read_json(output)
    except UnicodeDecodeError:
        return dict(check, reason="Clockcross report is not UTF-8"), {}
    if not _valid_report(report, result.returncode, top):
        return dict(check, reason=(
            "Missing, invalid or inconsistent clockcross report. Check the top, domains, "
            "CDC/RDC path counts and findings in " + output.name
        )), {}
    check.update(
        status="violations" if result.returncode else "completed",
        report=str(output), version=report["version"], top=report["top"],
        summary=report["summary"], stats=report["stats"], notes=report["notes"],
    )
    return check, report


def _valid_domains(domains: Any, field: str) -> bool:
    return isinstance(domains, dict) and all(
        name and isinstance(info, dict) and isinstance(info.get(field), list)
        and all(isinstance(net, str) and net for net in info[field])
        for name, info in domains.items()
    )


def _valid_paths(rows: Any, count: Any, rules: set[str]) -> bool:
    if not isinstance(rows, list) or type(count) is not int or len(rows) != count:
        return False
    for row in rows:
        if not isinstance(row, dict) or type(row.get("bits")) is not int or row["bits"] < 1:
            return False
        if not all(isinstance(row.get(key), str) and row[key] for key in (
            "from", "to", "from_domain", "to_domain", "status",
        )):
            return False
        if row["status"] == "violation" and (
            not isinstance(row.get("detail"), str) or row["detail"] not in rules
        ):
            return False
    return True


def _valid_report(data: dict, code: int, top: str | None) -> bool:
    findings = data.get("findings")
    if not (
        data.get("tool") == "clockcross" and data.get("version")
        and isinstance(data.get("top"), str) and (not top or data["top"] == top)
        and isinstance(data.get("stats"), dict) and isinstance(data.get("notes"), list)
        and isinstance(data.get("summary"), dict) and isinstance(findings, list)
        and _valid_domains(data.get("domains"), "derived_clocks")
        and _valid_domains(data.get("reset_domains"), "clocks")
        and data.get("passed") is (code == 0)
    ):
        return False
    storage = data["stats"].get("storage_bits")
    if type(storage) is not int or storage < 0 or (storage and not data["domains"]):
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
    # Empty sections are normal on combinational designs. Missing sections
    # cannot establish that there were no paths, even on a zero exit code.
    rules = {item["rule"] for item in findings}
    return bool(counts["error"]) == bool(code) and all(
        type(data["summary"].get(level)) is int and data["summary"][level] == counts[level]
        for level in levels
    ) and all(
        _valid_paths(data.get(key), data["stats"].get(key), rules)
        for key in ("crossings", "reset_crossings")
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
