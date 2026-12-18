"""Lightweight static RTL review analyzer.

The first implementation intentionally avoids external synthesis tools. It
builds a structured report from source text so ECOS Studio can provide useful
frontend RTL quality feedback even before Verilator/Yosys/OpenSTA are wired in.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fecompiler.tools.common.filelist import RTL_SOURCE_SUFFIXES, library_files, read_complete_filelist
from fecompiler.tools.common.rtl_inputs import rtl_source_key
from fecompiler.tools.common.sv_module import strip_sv_comments
from fecompiler.tools.common.tool_config import config_text, tool_config
from fecompiler.tools.review.inputs import prepared_review_inputs
from fecompiler.tools.common.rtl_ownership import (
    is_actionable_rtl_ownership,
    rtl_ownership_map,
    rtl_source_ownership,
    user_rtl_ownership,
)

_SOURCE_EXTENSIONS = {".v", ".sv", ".vh", ".svh"}
_KEYWORDS = {
    "always",
    "always_comb",
    "always_ff",
    "assign",
    "begin",
    "case",
    "casex",
    "casez",
    "default",
    "else",
    "end",
    "endcase",
    "endmodule",
    "if",
    "input",
    "logic",
    "module",
    "negedge",
    "or",
    "output",
    "posedge",
    "reg",
    "wire",
}


@dataclass(slots=True)
class SourceFile:
    path: Path
    text: str


def build_rtl_review(workspace: dict[str, Any]) -> dict[str, Any]:
    """Return a structured RTL review report for the workspace."""
    sources = _load_sources(workspace)
    metrics = _metrics(sources, workspace)
    issues = _issues(sources, workspace)
    summary = _summary(issues, metrics)
    ownership_by_path = rtl_ownership_map(workspace)

    return {
        "schema_version": 2,
        "title": "RTL Review Center",
        "scope": user_rtl_ownership(workspace),
        "summary": summary,
        "metrics": metrics,
        "issues": issues,
        "source_files": [
            {
                "path": str(source.path),
                "label": _source_label(source.path, workspace),
                "lines": _line_count(source.text),
                "ownership": rtl_source_ownership(workspace, source.path, ownership_by_path),
            }
            for source in sources
        ],
        "structural_probe": {},
        "yosys_precheck": {},
        "next_analyzers": [
            "Verilator SARIF diagnostics",
            "Yosys logic depth/fanout probe",
            "OpenSTA constraint/timing checks",
        ],
    }


def _library_issues(inputs: dict[str, Any]) -> list[dict[str, Any]]:
    """Additional suffixes do not override a tool's default search order."""
    issues = []
    extensions = inputs.get("libexts", [])
    listed = set(inputs.get("rtl_files", []))
    for directory in inputs.get("libdirs", []):
        if not Path(directory).is_dir():
            continue
        candidates: dict[str, list[str]] = {}
        for path in library_files(Path(directory), extensions):
            if path.suffix in (*RTL_SOURCE_SUFFIXES, *extensions):
                candidates.setdefault(path.stem, []).append(str(path))
        for name, files in candidates.items():
            if len(files) > 1 and not listed.intersection(files):
                issues.append(_issue(
                    "warning", "hierarchy", f"Multiple library candidates for {name}",
                    "Tools can search suffixes in different orders: " + ", ".join(files),
                    path=Path(files[0]), evidence={"candidates": files},
                    recommendation="List the intended source explicitly in the filelist instead of relying on -y.",
                ))
    return issues


def merge_structural_probe(report: dict[str, Any], probe: dict[str, Any]) -> dict[str, Any]:
    """Return *report* with structural probe data folded into summary/issues."""
    if not probe:
        return report

    merged = dict(report)
    merged["structural_probe"] = probe
    merged["yosys_precheck"] = probe

    issues = list(merged.get("issues", []))
    issues.extend(_library_issues(probe.get("inputs", {})))
    issues.extend(_normalize_probe_issue(issue) for issue in probe.get("issues", []) if isinstance(issue, dict))
    merged["issues"] = sorted(issues, key=_issue_sort_key)

    metrics = dict(merged.get("metrics", {}))
    probe_metrics = probe.get("metrics", {})
    if isinstance(probe_metrics, dict):
        metrics["structural"] = probe_metrics
    merged["metrics"] = metrics

    summary = _summary(merged["issues"], metrics)
    precheck_summary = {
        "status": probe.get("status", ""),
        "tool": probe.get("tool", ""),
        "reason": probe.get("reason", ""),
        "gate": probe.get("quality", {}).get("gate"),
        "cells": probe_metrics.get("cells", 0) if isinstance(probe_metrics, dict) else 0,
        "wires": probe_metrics.get("wires", 0) if isinstance(probe_metrics, dict) else 0,
        "modules": probe_metrics.get("modules", 0) if isinstance(probe_metrics, dict) else 0,
        "diagnostics": len(probe.get("diagnostics", [])) if isinstance(probe.get("diagnostics", []), list) else 0,
        "module_risks": len(probe.get("module_risks", [])) if isinstance(probe.get("module_risks", []), list) else 0,
    }
    summary["structural_probe"] = precheck_summary
    summary["yosys_precheck"] = precheck_summary
    merged["summary"] = summary
    return merged


def finalize_review_report(
    report: dict[str, Any],
    previous_report: dict[str, Any] | None,
    waivers: Any,
    workspace: dict[str, Any],
) -> dict[str, Any]:
    """Annotate issues with stable identities, run delta, confidence, and waivers."""
    ownership_by_path = rtl_ownership_map(workspace)
    previous_issues = [
        _decorate_issue(issue, workspace, ownership_by_path)
        for issue in (previous_report or {}).get("issues", [])
        if isinstance(issue, dict)
    ]
    # Anchors are recorded with each report; the current issues get theirs
    # from the sources as they are now.
    _assign_anchors([issue for issue in report.get("issues", []) if isinstance(issue, dict)])
    previous_by_id = {str(issue["fingerprint"]): issue for issue in previous_issues}
    current_issues = [
        _decorate_issue(issue, workspace, ownership_by_path)
        for issue in report.get("issues", [])
        if isinstance(issue, dict)
    ]
    current_ids = {str(issue["fingerprint"]) for issue in current_issues}
    waiver_by_id, invalid_waivers = review_waivers(waivers)
    matches = Counter(
        key for issue in current_issues
        for key in (issue["fingerprint"], issue["legacy_fingerprint"])
    )
    for key in list(waiver_by_id):
        if matches[key] > 1:
            invalid_waivers.append({"fingerprint": key, "reason": "waiver matches multiple issues"})
            del waiver_by_id[key]

    new_count = 0
    existing_count = 0
    waived_count = 0
    for issue in current_issues:
        fingerprint = str(issue["fingerprint"])
        issue["status"] = "existing" if fingerprint in previous_by_id else "new"
        if issue["status"] == "new":
            new_count += 1
        else:
            existing_count += 1
        waiver = waiver_by_id.get(fingerprint)
        # A line-only waiver cannot identify the domains of a crossing.
        if waiver is None and issue["origin"] != "clockcross":
            waiver = waiver_by_id.get(issue["legacy_fingerprint"])
        issue["waived"] = waiver is not None
        issue.pop("waiver", None)
        if waiver is not None:
            issue["waiver"] = waiver
            waived_count += 1

    crossing = report.get("clockcross", {})
    constraints = crossing.get("constraints", {})
    limits = crossing.get("analysis_limits", {})
    has_blackboxes = bool(limits.get("blackbox_instances"))
    checked_crossings = (
        crossing.get("status") in {"completed", "violations"}
        and not has_blackboxes
        and constraints.get("status") not in {"needs_review", "incomplete"}
    )
    resolved = []
    for fingerprint, issue in previous_by_id.items():
        if fingerprint in current_ids:
            continue
        if issue.get("origin") in {"clockcross", "ecc_fe_cdc", "ecc_fe_rdc"} and not checked_crossings:
            # Missing analysis is not evidence of a fix.
            continue
        item = dict(issue)
        item["status"] = "resolved"
        item["waived"] = False
        item.pop("waiver", None)
        resolved.append(item)
    resolved.sort(key=_issue_sort_key)

    actionable = [
        issue
        for issue in current_issues
        if not issue.get("waived")
        and is_actionable_rtl_ownership(workspace, issue.get("ownership"))
    ]
    actionable_counts = Counter(str(issue.get("severity", "info")) for issue in actionable)
    summary = dict(report.get("summary", {}))
    if crossing:
        summary.update(_summary(current_issues, report["metrics"]))
        summary["clockcross"] = {
            "status": crossing["status"],
            "constraint_status": constraints.get("status", "unavailable"),
            "blackbox_instances": len(limits.get("blackbox_instances", [])),
            "ignored_constraint_notes": limits.get("ignored_constraint_notes", []),
            "reason": crossing.get("reason", ""),
            "unwaived_errors": sum(
                issue["origin"] == "clockcross" and issue["severity"] == "error"
                for issue in actionable
            ),
        }
    summary.update({
        "new_issues": new_count,
        "existing_issues": existing_count,
        "resolved_issues": len(resolved),
        "waived_issues": waived_count,
        "actionable_issues": len(actionable),
        "actionable_errors": actionable_counts["error"],
        "actionable_warnings": actionable_counts["warning"],
    })
    tool_limit = any(
        issue.get("ownership") == "tool" and issue.get("severity") in {"error", "warning"}
        for issue in current_issues
    )
    buddy = report.get("rtl_buddy_cdc", {})
    buddy_status = buddy.get("status", "disabled")
    if buddy:
        summary["rtl_buddy_cdc"] = {
            "status": buddy_status, "reason": buddy.get("reason", ""),
            "advisories": len(buddy.get("violations", [])),
        }
    # Record opt-outs while the run settings are available. A later report
    # cannot infer them from missing files or from the current project defaults.
    for name, fields in (
        ("mapping", ("cells", "area")), ("equivalence", ("partition",)),
        ("timing", ()), ("power", ("total_w",)),
    ):
        result = report.get(name)
        if result:
            summary[name] = {key: result.get(key) for key in ("status", "reason", *fields)}
            if result.get("missing_tool"):
                summary[name]["missing_tool"] = result["missing_tool"]
            continue
        requested = (
            bool(config_text(workspace, "review_liberty")) if name == "mapping"
            else config_text(workspace, f"review_{name}").lower() == "true"
        )
        summary[name] = {"status": "unknown" if requested else "not_requested"}
    mapping = report.get("mapping")
    power = report.get("power")
    timing = report.get("timing")
    proof = report.get("equivalence")
    if (
        actionable_counts["error"] or actionable_counts["warning"] or buddy.get("violations")
        or (mapping and mapping["status"] != "complete")
        or (power and power["status"] != "estimated")
        or (timing and timing["status"] != "met")
        or (proof and proof["status"] != "proven")
        or constraints.get("status") == "needs_review" or has_blackboxes
    ):
        summary["status"] = "needs_attention"
    elif tool_limit or (crossing and not checked_crossings) or buddy_status not in {"disabled", "completed"}:
        summary["status"] = "tool_limited"
    else:
        summary["status"] = "clean"

    finalized = dict(report)
    finalized["issues"] = sorted(current_issues, key=_issue_sort_key)
    finalized["resolved_issues"] = resolved
    finalized["delta"] = {
        "baseline": "previous_run" if previous_report else "none",
        "new": new_count,
        "existing": existing_count,
        "resolved": len(resolved),
    }
    finalized["waivers"] = {
        "configured": len(waiver_by_id),
        "applied": waived_count,
        "invalid": invalid_waivers,
    }
    finalized["summary"] = summary
    return finalized


def _load_sources(workspace: dict[str, Any]) -> list[SourceFile]:
    out: list[SourceFile] = []
    seen: set[str] = set()
    for raw in _candidate_rtl_files(workspace):
        path = Path(str(raw)).expanduser().resolve()
        if path.suffix.lower() not in _SOURCE_EXTENSIONS or not path.is_file():
            continue
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        out.append(SourceFile(path=path, text=text))
    return out


def _candidate_rtl_files(workspace: dict[str, Any]) -> list[str]:
    """Return RTL sources that belong to the user's CPU, not the SoC harness.

    A frontend workspace often has a prepared merged filelist that contains both
    CPU RTL and SoC wrapper/harness RTL.  Review must ignore the harness side so
    users are not blamed for integration collateral.
    """
    prepared = prepared_review_inputs(workspace)
    if prepared is not None:
        return list(prepared["rtl_files"])

    cpu_filelist = str(workspace.get("cpu_filelist", "")).strip()
    if cpu_filelist:
        return _filelist_rtl_files(cpu_filelist)

    # Legacy/non-catalog workspaces may only provide one filelist or one RTL
    # source.  Use these only when there is no explicit SoC filelist that would
    # make the input ambiguous.
    if not str(workspace.get("soc_filelist", "")).strip():
        input_filelist = str(workspace.get("input_filelist", "")).strip()
        if input_filelist:
            return _filelist_rtl_files(input_filelist)

        origin_verilog = str(workspace.get("origin_verilog", "")).strip()
        if origin_verilog:
            return [origin_verilog]

    return []


def _filelist_rtl_files(filelist: str) -> list[str]:
    collected: list[str] = []
    seen: set[str] = set()
    try:
        parsed = read_complete_filelist(filelist)
    except Exception:
        return collected

    for raw in parsed.sources:
        text = str(raw)
        if text in seen:
            continue
        seen.add(text)
        collected.append(text)
    return collected


def _metrics(sources: list[SourceFile], workspace: dict[str, Any]) -> dict[str, Any]:
    module_names: list[str] = []
    always_blocks = 0
    sequential_blocks = 0
    combinational_blocks = 0
    assign_count = 0
    case_count = 0
    reset_refs = 0
    clock_refs = 0
    signal_refs: Counter[str] = Counter()

    for source in sources:
        text = _strip_comments(source.text)
        module_names.extend(match.group(1) for match in re.finditer(r"\bmodule\s+([A-Za-z_]\w*)", text))
        always_blocks += len(re.findall(r"\balways(?:_[a-z]+)?\b", text))
        sequential_blocks += len(re.findall(r"\balways(?:_ff)?\s*@?\s*\([^)]*(?:posedge|negedge)[^)]*\)", text))
        combinational_blocks += len(re.findall(r"\balways_(?:comb|latch)\b|\balways\s*@\s*\*", text))
        assign_count += len(re.findall(r"\bassign\b", text))
        case_count += len(re.findall(r"\bcase[zx]?\b", text))
        reset_refs += len(re.findall(r"\b(?:rst|reset|areset|resetn|rst_n|reset_n)\w*\b", text, flags=re.I))
        clock_refs += len(re.findall(r"\b(?:clk|clock|aclk)\w*\b", text, flags=re.I))
        signal_refs.update(_identifiers(text))

    hot_signals = [
        {"name": name, "references": count}
        for name, count in signal_refs.most_common(12)
        if name not in _KEYWORDS and count >= 12
    ]

    return {
        "design": str(workspace.get("design", "")),
        "top_module": str(workspace.get("top_module", "")),
        "source_files": len(sources),
        "total_lines": sum(_line_count(source.text) for source in sources),
        "modules": len(set(module_names)),
        "module_names": sorted(set(module_names))[:80],
        "always_blocks": always_blocks,
        "sequential_blocks": sequential_blocks,
        "combinational_blocks": combinational_blocks,
        "continuous_assigns": assign_count,
        "case_statements": case_count,
        "clock_references": clock_refs,
        "reset_references": reset_refs,
        "hot_signal_references": hot_signals,
    }


def _issues(
    sources: list[SourceFile],
    workspace: dict[str, Any],
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if not sources:
        issues.append(_issue(
            "error",
            "input",
            "No RTL source files found",
            (
                "Provide RTL sources so RTL Review can inspect the design."
                if user_rtl_ownership(workspace) == "design"
                else "Provide a valid CPU filelist so RTL Review can inspect the user CPU code."
            ),
            recommendation=(
                "Check the filelist or RTL files the design was created with."
                if user_rtl_ownership(workspace) == "design"
                else "Check cpu_filelist. SoC filelist and prepared merged filelist are intentionally ignored by RTL Review."
            ),
        ))
        return issues

    for source in sources:
        _scan_source(source, issues)

    # A count over the whole design has no place in the source to belong to,
    # so it would count as the user's. It is taken over the user's own sources
    # only: the resets of a bundled core are not the user's to fix.
    ownership_by_path = rtl_ownership_map(workspace)
    own = [
        source
        for source in sources
        if is_actionable_rtl_ownership(
            workspace, rtl_source_ownership(workspace, source.path, ownership_by_path)
        )
    ]
    if own:
        _design_level_issues(issues, _metrics(own, workspace), workspace)
    return sorted(issues, key=_issue_sort_key)


_CLOCK_NAME = re.compile(r"(?:^|_)(?:clk|clock)(?:_|$)|^(?:clk|clock)\w*$|\w*(?:clk|clock)$", re.I)
# Names that mention a clock but are data about it, not a clock.
_NOT_A_CLOCK = re.compile(
    r"(?:_|^)(?:en|ena|enable|sel|select|req|ack|valid|vld|ready|rdy|cnt|count|"
    r"counter|ratio|freq|period|stable|locked|lock|ok|gate_en)"
    # ...optionally followed by a pipeline/next-state/port suffix.
    r"(?:_(?:next|nxt|d|q|r|reg|ff|n|i|o))?$",
    re.I,
)
_CLOCK_ASSIGN = re.compile(r"\bassign\s+(\w+)\s*(?:\[[^\]]*\]\s*)?=\s*([^;]*)")
_PLAIN_REFERENCE = re.compile(r"\s*[\w.$]+\s*(?:\[[^\]]*\]\s*)?")
_COMB_BLOCK_START = re.compile(r"\balways_comb\b|\balways\s*@\s*(?:\*|\(\s*\*\s*\))")
_CASE_START = re.compile(r"\b(?:(unique0?|priority)\s+)?case[zx]?\s*\(")
_BLOCK_BOUNDARY = re.compile(
    r"^\s*(?:always(?:_comb|_ff|_latch)?\b|assign\b|endmodule\b|module\b|"
    r"function\b|task\b|initial\b|generate\b|endgenerate\b)"
)
_ASYNC_RESET_EDGES = re.compile(r"\b(posedge|negedge)\s+.*\b(posedge|negedge)\b")


def _is_clock_name(name: str) -> bool:
    return bool(_CLOCK_NAME.search(name)) and not _NOT_A_CLOCK.search(name)


def _block_after(lines: list[str], start: int, limit: int) -> list[str]:
    """Return the lines of the block starting at *start* (0-based).

    The block ends before the next line that opens another always block,
    assign, function, or module, so a rule never reads into its neighbour.
    """
    block = [lines[start]]
    for line in lines[start + 1 : start + limit]:
        if _BLOCK_BOUNDARY.match(line):
            break
        block.append(line)
    return block


def _case_body(lines: list[str], start: int, limit: int) -> str:
    """Return the text of the case statement opening at *start* up to its endcase."""
    depth = 0
    collected: list[str] = []
    for line in lines[start : start + limit]:
        collected.append(line)
        depth += len(re.findall(r"\bcase[zx]?\b", line)) - len(re.findall(r"\bendcase\b", line))
        if depth <= 0:
            break
    return "\n".join(collected)


def _scan_source(source: SourceFile, issues: list[dict[str, Any]]) -> None:
    # Comments are removed first, keeping line numbers, so commented-out code
    # is never reported.
    stripped_text = strip_sv_comments(source.text)
    lines = stripped_text.splitlines()
    async_reset_lines: list[int] = []

    for idx, line in enumerate(lines, start=1):
        clean = line.strip()
        if not clean:
            continue
        lower = clean.lower()
        clock_assign = _CLOCK_ASSIGN.search(clean)
        if (
            clock_assign
            and _is_clock_name(clock_assign.group(1))
            # `assign clk_o = clk_i;` renames a clock; it does not generate one.
            and not _PLAIN_REFERENCE.fullmatch(clock_assign.group(2))
        ):
            issues.append(_issue(
                "warning",
                "clock",
                "Clock generated by RTL logic",
                "Generated or gated clocks make STA, CDC, and clock routing fragile.",
                source.path,
                idx,
                recommendation="Use clock-enable logic, or route generated clocks through explicit clocking resources and constraints.",
            ))
        sequential_clock = re.search(r"\b(\w*(?:clk|clock)\w*)\s*<=", clean, flags=re.I)
        if sequential_clock and "assign" not in lower and _is_clock_name(sequential_clock.group(1)):
            issues.append(_issue(
                "warning",
                "clock",
                "Clock-like signal assigned in sequential logic",
                "Clock-like nets should not be treated as ordinary data without a clear generated-clock plan.",
                source.path,
                idx,
                recommendation="Review whether this is really a clock; prefer clock enables for datapath control.",
            ))
        condition = re.search(r"\bif\s*\(([^)]*)\)", clean)
        if condition and any(
            _is_clock_name(name) for name in re.findall(r"\b[A-Za-z_]\w*\b", condition.group(1))
        ):
            issues.append(_issue(
                "warning",
                "clock",
                "Clock used in data condition",
                "Clock signals used as boolean data can hide CDC or generated-clock intent.",
                source.path,
                idx,
                recommendation="Keep clocks in event controls and constraints; avoid using clocks as datapath conditions.",
            ))
        if _ASYNC_RESET_EDGES.search(clean):
            async_reset_lines.append(idx)
        if re.search(r"\b(?:rst|reset)\w*\s*(?:&|\||\^)", clean, flags=re.I):
            issues.append(_issue(
                "warning",
                "reset",
                "Reset participates in combinational logic",
                "Reset gating can create recovery/removal and RDC risks.",
                source.path,
                idx,
                recommendation="Prefer a clean reset tree and local synchronized reset release.",
            ))
        if _COMB_BLOCK_START.search(clean):
            block_lines = _block_after(lines, idx - 1, 60)
            block = "\n".join(block_lines)
            first_if = next(
                (n for n, text in enumerate(block_lines) if re.search(r"\bif\s*\(", text)),
                None,
            )
            # Values assigned before the first `if` are defaults: every path
            # then drives the signal, so a missing else infers no latch.
            has_defaults = first_if is not None and any(
                re.search(r"[^=!<>]=[^=]", text) and not re.search(r"\b(?:if|case[zx]?|for)\b", text)
                for text in block_lines[1:first_if]
            )
            if first_if is not None and not has_defaults and not re.search(r"\belse\b", block):
                issues.append(_issue(
                    "warning",
                    "combinational",
                    "Combinational if without visible else",
                    "Incomplete combinational assignments may infer latches or create stale values.",
                    source.path,
                    idx,
                    recommendation="Assign defaults at block entry or cover all branches with else.",
                ))
        case_start = _CASE_START.search(clean)
        # `unique`/`priority` state that the listed cases are complete.
        if case_start and not case_start.group(1):
            if not re.search(r"\bdefault\b", _case_body(lines, idx - 1, 200)):
                issues.append(_issue(
                    "warning",
                    "state-machine",
                    "Case statement lacks a visible default branch",
                    "Uncovered cases can infer latches, trap FSMs, or hide illegal states.",
                    source.path,
                    idx,
                    recommendation="Add an explicit default branch or prove full coverage with unique/priority semantics.",
                ))
        if _operator_count(clean) >= 10:
            issues.append(_issue(
                "info",
                "timing",
                "Dense expression may create a long combinational path",
                "Many operators on one line often mean a deep logic cone.",
                source.path,
                idx,
                evidence={"operators": _operator_count(clean)},
                recommendation="Consider staging this expression or splitting the control/data cones.",
            ))
        if len(clean) > 180:
            issues.append(_issue(
                "info",
                "style",
                "Very long RTL line",
                "Long lines are harder to review and often hide wide mux or arithmetic logic.",
                source.path,
                idx,
                evidence={"characters": len(clean)},
                recommendation="Break the expression into named intermediate signals.",
            ))

    if async_reset_lines:
        # Asynchronous reset is ordinary practice: one note per file, not one
        # warning per always block.
        issues.append(_issue(
            "info",
            "reset",
            "Asynchronous reset in sequential blocks",
            "Async reset is legal, but reset release must be synchronized and constrained.",
            source.path,
            async_reset_lines[0],
            evidence={"blocks": len(async_reset_lines)},
            recommendation="Document async reset intent, synchronize reset release per clock domain, and add RDC checks.",
        ))

    for assign_match in re.finditer(r"\bassign\s+[^=]+=\s*([^;]+);", stripped_text, flags=re.S):
        rhs = assign_match.group(1)
        line = stripped_text.count("\n", 0, assign_match.start()) + 1
        condition_count = rhs.count("?")
        if condition_count >= 3:
            issues.append(_issue(
                "warning",
                "timing",
                "Nested ternary mux chain",
                "Deep mux chains can dominate timing and implementation mapping levels.",
                source.path,
                line,
                evidence={"ternary_levels": condition_count},
                recommendation="Review mux structure; consider one-hot selects, staged muxing, or registered boundaries.",
            ))
        if _operator_count(rhs) >= 18:
            issues.append(_issue(
                "warning",
                "timing",
                "Large continuous assignment cone",
                "A wide assign expression may become a long critical path.",
                source.path,
                line,
                evidence={"operators": _operator_count(rhs)},
                recommendation="Pipeline or factor the expression if it sits on a clock-to-clock path.",
            ))


def _design_level_issues(
    issues: list[dict[str, Any]],
    metrics: dict[str, Any],
    workspace: dict[str, Any],
) -> None:
    settings = tool_config(workspace)
    frequency = _float_or_zero(settings.get("Frequency max [MHz]") or settings.get("frequency_max"))
    if frequency >= 200 and int(metrics.get("combinational_blocks", 0)) > int(metrics.get("sequential_blocks", 0)) * 2:
        issues.append(_issue(
            "warning",
            "timing",
            "High target frequency with many combinational blocks",
            "The RTL shape suggests limited pipeline boundaries relative to combinational logic.",
            evidence={
                "target_mhz": frequency,
                "combinational_blocks": metrics.get("combinational_blocks", 0),
                "sequential_blocks": metrics.get("sequential_blocks", 0),
            },
            recommendation="Inspect top timing cones and consider adding pipeline stages before synthesis.",
        ))
    if int(metrics.get("reset_references", 0)) > max(80, int(metrics.get("sequential_blocks", 0)) * 4):
        issues.append(_issue(
            "warning",
            "reset",
            "Reset appears heavily distributed",
            "High reset fanout hurts routing, recovery/removal timing, and retiming.",
            evidence={"reset_references": metrics.get("reset_references", 0)},
            recommendation="Reset only architecturally required state; prefer local reset synchronization.",
        ))
    if int(metrics.get("clock_references", 0)) > max(80, int(metrics.get("sequential_blocks", 0)) * 5):
        issues.append(_issue(
            "info",
            "clock",
            "Clock references are widespread",
            "Large clock/control reach should be checked against clock domain and generated-clock intent.",
            evidence={"clock_references": metrics.get("clock_references", 0)},
            recommendation="Group clock domains and verify every generated or derived clock has a constraint.",
        ))
    for hot in metrics.get("hot_signal_references", [])[:6]:
        references = int(hot.get("references", 0))
        if references < 24:
            continue
        name = str(hot.get("name", ""))
        category = "reset" if re.search(r"rst|reset", name, flags=re.I) else "fanout"
        issues.append(_issue(
            "info",
            category,
            f"High-reference signal candidate: {name}",
            "A heavily referenced control signal may become a high-fanout net after elaboration.",
            evidence=hot,
            recommendation="After elaboration/synthesis, confirm real fanout and insert buffering/replication if needed.",
        ))


def _summary(issues: list[dict[str, Any]], metrics: dict[str, Any]) -> dict[str, Any]:
    severity_counts = Counter(str(issue.get("severity", "info")) for issue in issues)
    category_counts: Counter[str] = Counter()
    for issue in issues:
        category_counts[str(issue.get("category", "other"))] += 1

    return {
        "status": "needs_attention" if severity_counts["error"] or severity_counts["warning"] else "clean",
        "errors": severity_counts["error"],
        "warnings": severity_counts["warning"],
        "infos": severity_counts["info"],
        "total_issues": len(issues),
        "category_counts": dict(sorted(category_counts.items())),
        "source_files": metrics.get("source_files", 0),
        "modules": metrics.get("modules", 0),
        "total_lines": metrics.get("total_lines", 0),
    }


def _issue(
    severity: str,
    category: str,
    title: str,
    detail: str,
    path: Path | None = None,
    line: int | None = None,
    *,
    evidence: dict[str, Any] | None = None,
    recommendation: str = "",
) -> dict[str, Any]:
    return {
        "severity": severity,
        "category": category,
        "title": title,
        "detail": detail,
        "source": str(path) if path else "",
        "line": line or 0,
        "column": 1 if line else 0,
        "evidence": evidence or {},
        "recommendation": recommendation,
        "origin": "source_heuristic",
        "confidence": "low" if severity == "info" else "medium",
        "ownership": "cpu",
    }


def _normalize_probe_issue(issue: dict[str, Any]) -> dict[str, Any]:
    severity = str(issue.get("severity", "info"))
    if severity not in {"error", "warning", "info"}:
        severity = "info"
    category = str(issue.get("category", "structural"))
    return {
        "severity": severity,
        "category": category,
        "title": str(issue.get("title", "Yosys precheck issue")),
        "detail": str(issue.get("detail", "")),
        "source": str(issue.get("source", "")),
        "line": int(issue.get("line", 0) or 0),
        "column": int(issue.get("column", 0) or 0),
        "evidence": issue.get("evidence", {}) if isinstance(issue.get("evidence", {}), dict) else {},
        "recommendation": str(issue.get("recommendation", "")),
        "origin": "yosys_structural",
        "confidence": "high",
        "ownership": "tool" if category in {"tool", "tooling", "tool-limit"} else "cpu",
    }


def _decorate_issue(
    issue: dict[str, Any],
    workspace: dict[str, Any],
    ownership_by_path: dict[str, str],
) -> dict[str, Any]:
    decorated = dict(issue)
    decorated.setdefault("origin", "source_heuristic")
    decorated.setdefault("confidence", "low" if decorated.get("severity") == "info" else "medium")
    if decorated.get("ownership") in {None, "", "cpu"}:
        decorated["ownership"] = user_rtl_ownership(workspace)
    if decorated.get("source") and decorated.get("ownership") != "tool":
        located = rtl_source_ownership(workspace, str(decorated["source"]), ownership_by_path)
        # Yosys names the place of most of what it finds. A file no one is
        # known to own, such as a module found in a library directory, leaves
        # the finding with the user, as it was before it had a place.
        if located != "unknown" or decorated.get("origin") not in {"yosys_structural", "clockcross", "ecc_fe_cdc", "ecc_fe_rdc"}:
            decorated["ownership"] = located
    decorated["fingerprint"] = _issue_fingerprint(decorated, workspace)
    decorated["legacy_fingerprint"] = _legacy_issue_fingerprint(decorated, workspace)
    return decorated


def _issue_fingerprint(issue: dict[str, Any], workspace: dict[str, Any]) -> str:
    """Identify an issue by what it is about, not by where the line sits.

    The source line's own text (``anchor``) and its occurrence among equal
    lines stand in for the line number, so editing code above an issue
    leaves its fingerprint, and a waiver for it, intact.
    """
    identity = {
        "origin": str(issue.get("origin", "")),
        "category": str(issue.get("category", "")),
        "title": str(issue.get("title", "")),
        "source": rtl_source_key(str(issue.get("source", "")).strip(), workspace),
        "anchor": str(issue.get("anchor", "")),
        "occurrence": int(issue.get("occurrence", 0) or 0),
    }
    if issue.get("origin") == "clockcross":
        evidence = issue.get("evidence") or {}
        identity.update(
            severity=issue.get("severity"), from_domain=evidence.get("from_domain"),
            to_domain=evidence.get("to_domain"),
        )
    payload = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _legacy_issue_fingerprint(issue: dict[str, Any], workspace: dict[str, Any]) -> str:
    """The fingerprint used before anchors; kept so existing waivers still match."""
    source = str(issue.get("source", "")).strip()
    source_key = source
    cpu_filelist = str(workspace.get("cpu_filelist", "")).strip()
    if source and cpu_filelist:
        try:
            source_key = Path(source).resolve().relative_to(Path(cpu_filelist).resolve().parent).as_posix()
        except ValueError:
            source_key = Path(source).name
    identity = {
        "origin": str(issue.get("origin", "")),
        "severity": str(issue.get("severity", "")),
        "category": str(issue.get("category", "")),
        "title": str(issue.get("title", "")),
        "source": source_key,
        "line": int(issue.get("line", 0) or 0),
    }
    payload = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _assign_anchors(issues: list[dict[str, Any]]) -> None:
    """Give each issue the text of its source line and its occurrence number."""
    texts: dict[str, list[str]] = {}
    seen: Counter[tuple[str, str, str, str]] = Counter()
    for issue in sorted(issues, key=lambda item: (str(item.get("source", "")), int(item.get("line", 0) or 0))):
        source = str(issue.get("source", "")).strip()
        line = int(issue.get("line", 0) or 0)
        anchor = ""
        if source and line:
            if source not in texts:
                try:
                    texts[source] = strip_sv_comments(
                        Path(source).read_text(encoding="utf-8", errors="ignore")
                    ).splitlines()
                except OSError:
                    texts[source] = []
            if line <= len(texts[source]):
                anchor = " ".join(texts[source][line - 1].split())
        issue["anchor"] = anchor
        key = (str(issue.get("origin", "")), str(issue.get("title", "")), source, anchor)
        issue["occurrence"] = seen[key]
        seen[key] += 1


def review_waivers(waivers: Any) -> tuple[dict[str, dict[str, str]], list[dict[str, Any]]]:
    """Validate local exceptions. Expiring approvals belong to the handoff ledger."""
    if not isinstance(waivers, list):
        return {}, [{"reason": "review.waivers must be an array"}]
    valid: dict[str, dict[str, str]] = {}
    invalid: list[dict[str, Any]] = []
    seen = set()
    for index, raw_waiver in enumerate(waivers):
        if not isinstance(raw_waiver, dict):
            invalid.append({"index": index, "reason": "waiver must be an object"})
            continue
        key = raw_waiver.get("fingerprint")
        fingerprint = key.strip().lower() if isinstance(key, str) else ""
        reason = raw_waiver.get("reason")
        if fingerprint in seen:
            valid.pop(fingerprint, None)
            invalid.append({"index": index, "reason": "duplicate waiver fingerprint"})
            continue
        seen.add(fingerprint)
        if (set(raw_waiver) != {"fingerprint", "reason"}
                or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or not isinstance(reason, str) or not reason.strip()):
            invalid.append({
                "index": index,
                "reason": "waiver expects only a 64-digit hex fingerprint and non-empty reason string",
            })
            continue
        valid[fingerprint] = {"fingerprint": fingerprint, "reason": reason.strip()}
    return valid, invalid


def _issue_sort_key(issue: dict[str, Any]) -> tuple[int, str, str, str, int]:
    severity_rank = {"error": 0, "warning": 1, "info": 2}
    return (
        severity_rank.get(str(issue.get("severity", "info")), 3),
        str(issue.get("category", "")),
        str(issue.get("source", "")),
        int(issue.get("line", 0) or 0),
        len(str(issue.get("title", ""))),
    )


def _strip_comments(text: str) -> str:
    return strip_sv_comments(text)


def _identifiers(text: str) -> list[str]:
    return [item for item in re.findall(r"\b[A-Za-z_]\w*\b", text) if item not in _KEYWORDS]


def _operator_count(text: str) -> int:
    return len(re.findall(r"&&|\|\||==|!=|<=|>=|<<|>>|[+\-*/%&|^~?:<>]", text))


def _line_count(text: str) -> int:
    return len(text.splitlines())


def _float_or_zero(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _source_label(path: Path, workspace: dict[str, Any]) -> str:
    if user_rtl_ownership(workspace) == "design":
        return f"Design RTL · {path.name}"
    root = str(workspace.get("cpu_filelist", "")).strip()
    if root:
        try:
            rel = path.relative_to(Path(root).expanduser().resolve().parent)
            return f"CPU RTL · {rel.as_posix()}"
        except ValueError:
            pass
    return path.name
