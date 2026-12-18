"""RTL review step implementation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fecompiler.data.workspace import WorkspaceStep
from fecompiler.tools.fe.base import BaseStep
from fecompiler.tools.fe.subflow import update_substep_ok
from fecompiler.tools.review.analyzer import build_rtl_review, finalize_review_report, merge_structural_probe
from fecompiler.tools.review.crossings import run_review_probes
from fecompiler.tools.review.mapping import run_mapping
from fecompiler.tools.review.subflow import ReviewSubFlowEnum, init_review_subflow
from fecompiler.utility.atomic_write import atomic_write_json
from fecompiler.utility.json import json_read


class RtlReviewStep(BaseStep):
    """Generate a structured static RTL quality review report."""

    def run(self, step: WorkspaceStep, workspace: dict[str, Any]) -> None:
        init_review_subflow(step)
        previous_report = _load_previous_report(step)
        report = build_rtl_review(workspace)
        update_substep_ok(
            step,
            ReviewSubFlowEnum.collect_sources.value,
            bool(report.get("source_files")),
            info={"source_files": len(report.get("source_files", []))},
        )
        probe, crossing, buddy, findings = run_review_probes(workspace, step)
        report = merge_structural_probe(report, probe)
        mapping, proof, timing, power = run_mapping(workspace, step, probe)
        if mapping:
            report["mapping"] = mapping
        if proof:
            report["equivalence"] = proof
        if timing:
            report["timing"] = timing
        if power:
            report["power"] = power
        report["clockcross"] = crossing
        report["rtl_buddy_cdc"] = buddy
        report["issues"].extend(findings)
        update_substep_ok(
            step,
            ReviewSubFlowEnum.scan_rtl.value,
            not _review_is_blocked_by_yosys_precheck(report),
            info={
                "total_lines": report.get("metrics", {}).get("total_lines", 0),
                "yosys_precheck": probe.get("status", ""),
                "clockcross": crossing["status"],
                "rtl_buddy_cdc": buddy["status"],
            },
        )
        report = finalize_review_report(
            report,
            previous_report,
            workspace.get("review_waivers", []),
            workspace,
        )
        update_substep_ok(
            step,
            ReviewSubFlowEnum.analyze_quality.value,
            _review_passed(report),
            info=report.get("summary", {}),
        )
        self._write_outputs(step, report)
        update_substep_ok(step, ReviewSubFlowEnum.report.value, True)

    def check_result(self, step: WorkspaceStep) -> bool:
        review_path = Path(step.report["dir"]) / "rtl_review.json"
        if not review_path.is_file():
            return False
        try:
            import json

            data = json.loads(review_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        return _review_passed(data)

    def _write_outputs(self, step: WorkspaceStep, report: dict[str, Any]) -> None:
        review_path = Path(step.report["dir"]) / "rtl_review.json"
        summary_md_path = Path(step.report["dir"]) / "rtl_review_summary.md"
        summary_path = Path(step.report["step"])
        metrics_path = Path(step.analysis["metrics"])
        output_path = Path(step.output["json"])
        log_path = Path(step.log["file"])

        atomic_write_json(review_path, report)
        atomic_write_json(output_path, report)
        summary_md_path.write_text(_format_summary_markdown(report), encoding="utf-8")
        status = "Success" if _review_passed(report) else "Incomplete"
        atomic_write_json(metrics_path, {
            "step": step.name,
            "status": status,
            "summary": report.get("summary", {}),
            "metrics": report.get("metrics", {}),
        })
        atomic_write_json(summary_path, {
            "review": "pass" if status == "Success" else "fail",
            "report": str(review_path),
            "summary": report.get("summary", {}),
        })
        log_path.write_text(_format_log(report), encoding="utf-8")


def _format_log(report: dict[str, Any]) -> str:
    summary = report.get("summary", {})
    lines = [
        "[rtl-review] static RTL review completed",
        f"[rtl-review] source_files={summary.get('source_files', 0)} modules={summary.get('modules', 0)} lines={summary.get('total_lines', 0)}",
        f"[rtl-review] errors={summary.get('errors', 0)} warnings={summary.get('warnings', 0)} infos={summary.get('infos', 0)}",
        (
            f"[rtl-review] delta new={summary.get('new_issues', 0)} "
            f"existing={summary.get('existing_issues', 0)} "
            f"resolved={summary.get('resolved_issues', 0)} waived={summary.get('waived_issues', 0)}"
        ),
    ]
    probe = report.get("yosys_precheck") or report.get("structural_probe") or {}
    if isinstance(probe, dict) and probe:
        metrics = probe.get("metrics", {}) if isinstance(probe.get("metrics"), dict) else {}
        lines.extend([
            f"[rtl-review] yosys_status={probe.get('status', '')} reason={probe.get('reason', '')}",
            (
                "[rtl-review] structural "
                f"max_fanout={metrics.get('max_fanout', 0)} "
                f"max_fanin={metrics.get('max_fanin', 0)} "
                f"max_comb_depth={metrics.get('max_comb_depth', 0)}"
            ),
        ])
    crossing = report.get("clockcross", {})
    lines.extend(f"[rtl-review] {line}" for line in _mapping_lines(report))
    lines.extend(f"[rtl-review] {line}" for line in _equivalence_lines(report))
    lines.extend(f"[rtl-review] {line}" for line in _timing_lines(report))
    lines.extend(f"[rtl-review] {line}" for line in _power_lines(report))
    lines.append(
        f"[rtl-review] clockcross_status={crossing.get('status', 'not run')} reason={crossing.get('reason', '')}"
    )
    lines.extend(f"[rtl-review] {line}" for line in _constraint_lines(crossing))
    lines.extend(f"[rtl-review] {line}" for line in _analysis_limit_lines(crossing))
    lines.extend(f"[rtl-review] {line}" for line in _advisory_lines(report))
    for issue in report.get("issues", [])[:40]:
        source = str(issue.get("source", ""))
        line = int(issue.get("line", 0) or 0)
        location = f"{source}:{line}" if source and line else source
        prefix = str(issue.get("severity", "info")).upper()
        evidence = _issue_evidence_label(issue)
        parts = [f"[rtl-review][{prefix}]", str(issue.get("category", "other"))]
        if location:
            parts.append(location)
        parts.append(str(issue.get("title", "")))
        if evidence:
            parts.append(f"({evidence})")
        lines.append(" ".join(parts))
    return "\n".join(lines) + "\n"


def _power_lines(report: dict) -> list[str]:
    power = report.get("power")
    if not power:
        return []
    lines = [f"OpenSTA power: {power['status']} {power['reason']}".rstrip(), f"Power report: {power['report']}"]
    if power["status"] == "estimated":
        activity = power["activity"]
        lines.append(
            f"Pre-layout power ({activity['source']}): {power['total_w'] * 1e6:.6g} uW "
            f"(dynamic {power['dynamic_w'] * 1e6:.6g}, leakage {power['leakage_w'] * 1e6:.6g} uW)"
        )
        if activity["source"] == "vcd":
            lines.append(f"VCD port bits matched: {activity['matched_port_bits']}/{activity['port_bits']}")
    return lines


def _timing_lines(report: dict) -> list[str]:
    timing = report.get("timing")
    if not timing:
        return []
    lines = [f"OpenSTA timing: {timing['status']} {timing['reason']}".rstrip(),
             f"Timing report: {timing['report']}"]
    for corner in timing["corners"]:
        lines.append(f"{corner['liberty']}: {corner.get('status', 'tool_error')}")
        for kind in ("setup", "hold"):
            if data := corner.get(kind):
                lines.append(
                    f"{kind}: worst slack {data['worst_slack_ns']:.6g} ns, WNS {data['wns_ns']:.6g} ns, "
                    f"TNS {data['tns_ns']:.6g} ns ({data['startpoint']} -> {data['endpoint']})"
                )
        lines.extend(corner.get("coverage", [])[:12])
    return lines


def _equivalence_lines(report: dict) -> list[str]:
    proof = report.get("equivalence")
    if not proof:
        return []
    lines = [
        f"EQY equivalence: {proof['status']} {proof['reason']}".rstrip(),
        f"Proof report: {proof['report']}",
    ]
    if proof.get("trace"):
        lines.append(f"Counterexample: {proof['trace']}")
    return lines


def _mapping_lines(report: dict) -> list[str]:
    mapping = report.get("mapping")
    if not mapping:
        return []
    lines = [f"Technology mapping: {mapping['status']} {mapping['reason']}".rstrip(),
             f"Liberty: {mapping['liberty']}", f"Report: {mapping['report']}"]
    if mapping["status"] == "complete":
        lines.append(
            f"Cells: {mapping['cells']}, area: {mapping['area']} Liberty units "
            f"(combinational {mapping['combinational_area']}, sequential {mapping['sequential_area']})"
        )
        for row in mapping["modules"][:10]:
            lines.append(f"{row['module']} x{row['instances']}: {row['cells']} cells, local area {row['known_area']}")
    elif mapping["status"] == "partial":
        lines.append(f"Known area only: {mapping['known_area']} Liberty units")
        for gap in mapping["gaps"][:10]:
            lines.append(f"{gap['module']}: {gap['count']} x {gap['type']} ({gap['reason']})")
    return lines


def _constraint_lines(crossing: dict[str, Any]) -> list[str]:
    coverage = crossing.get("constraints")
    if not coverage:
        return []
    clocks = ", ".join(coverage["active_domains"]) or "none"
    lines = [f"Clock constraints: {coverage['status']} (active domains: {clocks})"]
    if coverage["input_clocks"]:
        lines.append("Input clocks: " + ", ".join(coverage["input_clocks"]))
    if coverage["undeclared_domains"]:
        lines.append("Missing clock declarations: " + ", ".join(coverage["undeclared_domains"]))
    if coverage["unsupported_syntax"]:
        lines.append("Some SDC commands could not be verified. Check input clocks and related groups manually.")
    for item in coverage["verified_dividers"]:
        lines.append(f"Verified divide-by-two: {item['clock']} from {item['master']} ({item['target']})")
    pairs = coverage["conservative_only_pairs"]
    if pairs:
        lines.append("Only in conservative check: " + ", ".join(f"{a} -> {b}" for a, b in pairs))
        lines.append("Declare asynchronous groups in review.sdc or confirm related clocks in review.sync_groups.")
    if coverage["clock_warnings"]:
        lines.append("Check the clock targets in review.sdc against the design ports and nets.")
    return lines


def _analysis_limit_lines(crossing: dict[str, Any]) -> list[str]:
    boxes = crossing.get("analysis_limits", {}).get("blackbox_instances", [])
    if not boxes:
        return []
    lines = [f"Opaque instances with unchecked internal paths: {len(boxes)}"]
    for item in boxes[:20]:
        location = _issue_location_label(item)
        suffix = f" ({location})" if location else ""
        lines.append(f"{item['instance']} ({item['module']}){suffix}")
    if len(boxes) > 20:
        lines.append("See clockcross.analysis_limits in rtl_review.json for the full list.")
    return lines


def _advisory_lines(report: dict[str, Any]) -> list[str]:
    check = report.get("rtl_buddy_cdc", {})
    if check.get("status", "disabled") == "disabled":
        return []
    findings = check.get("violations", [])
    lines = [f"rtl-buddy-cdc (advisory): {check['status']} {check.get('reason', '')}".rstrip()]
    summary = check.get("summary", {})
    if summary:
        lines.append(f"Crossings: {summary['crossings']}, asynchronous per SDC: {summary['async_crossings']}")
    if summary.get("domain_unknown") or summary.get("crossing_depth_cut"):
        lines.append(
            f"Unresolved clock endpoints: {summary['domain_unknown']}; "
            f"truncated paths: {summary['crossing_depth_cut']} "
            "(see domain_unknown_flops and crossing_depth_cuts in rtl_buddy_cdc.json)"
        )
    if findings:
        lines.append(f"{len(findings)} advisories (see rtl_buddy_cdc.json for all locations)")
        for item in findings[:20]:
            lines.append(f"[{item['severity']}] {item['rule_id']} {item['message']}")
    return lines


def _format_summary_markdown(report: dict[str, Any]) -> str:
    summary = report.get("summary", {}) if isinstance(report.get("summary"), dict) else {}
    issues = [issue for issue in report.get("issues", []) if isinstance(issue, dict)]
    probe = report.get("yosys_precheck") or report.get("structural_probe") or {}
    probe = probe if isinstance(probe, dict) else {}
    metrics = probe.get("metrics", {}) if isinstance(probe.get("metrics"), dict) else {}
    crossing = report.get("clockcross", {})

    lines = [
        "# RTL Review Summary",
        "",
        "## Result",
        "",
        f"- Scope: {report.get('scope', 'cpu')}",
        f"- Sources: {summary.get('source_files', 0)}",
        f"- Modules: {summary.get('modules', 0)}",
        f"- Errors: {summary.get('errors', 0)}",
        f"- Warnings: {summary.get('warnings', 0)}",
        f"- Infos: {summary.get('infos', 0)}",
        f"- New: {summary.get('new_issues', 0)}",
        f"- Resolved: {summary.get('resolved_issues', 0)}",
        f"- Waived: {summary.get('waived_issues', 0)}",
        "",
        "## Yosys Precheck",
        "",
        f"- Status: {probe.get('status', 'not run')}",
        f"- Reason: {probe.get('reason', '') or 'OK'}",
        f"- Cells: {metrics.get('cells', 0)}",
        f"- Wires: {metrics.get('wires', 0)}",
        f"- Max fanout: {metrics.get('max_fanout', 0)}",
        f"- Max fanin: {metrics.get('max_fanin', 0)}",
        f"- Max combinational depth: {metrics.get('max_comb_depth', 0)}",
        *(f"- {line}" for line in _mapping_lines(report)),
        *(f"- {line}" for line in _equivalence_lines(report)),
        *(f"- {line}" for line in _timing_lines(report)),
        *(f"- {line}" for line in _power_lines(report)),
        "",
        "## CDC / RDC",
        "",
        f"- Clockcross: {crossing.get('status', 'not run')} {crossing.get('reason', '')}".rstrip(),
        f"- Unwaived errors: {summary.get('clockcross', {}).get('unwaived_errors', 0)}",
        f"- Reset logic warnings: {crossing.get('reset_logic_warnings', 0)}",
        f"- Pulse width warnings: {crossing.get('pulse_warnings', 0)}",
        f"- Reset bypass warnings: {crossing.get('reset_bypass_warnings', 0)}",
        *(f"- {line}" for line in _constraint_lines(crossing)),
        *(f"- {line}" for line in _analysis_limit_lines(crossing)),
        *(f"- {note}" for note in crossing.get("notes", [])),
        *(f"- {line}" for line in _advisory_lines(report)),
        "",
        "## Top Problems",
        "",
    ]

    if not issues:
        lines.append("- No issues reported.")
    for issue in issues[:20]:
        location = _issue_location_label(issue)
        evidence = _issue_evidence_label(issue)
        title = str(issue.get("title", "RTL issue"))
        severity = str(issue.get("severity", "info")).upper()
        recommendation = str(issue.get("recommendation", "")).strip()
        detail = str(issue.get("detail", "")).strip()
        line = f"- [{severity}] {title}"
        if location:
            line += f" @ {location}"
        if evidence:
            line += f" ({evidence})"
        lines.append(line)
        if detail:
            lines.append(f"  - Detail: {detail}")
        if recommendation:
            lines.append(f"  - Fix: {recommendation}")

    return "\n".join(lines) + "\n"


def _issue_location_label(issue: dict[str, Any]) -> str:
    source = str(issue.get("source", "")).strip()
    line = int(issue.get("line", 0) or 0)
    if source and line:
        return f"{source}:{line}"
    return source


def _issue_evidence_label(issue: dict[str, Any]) -> str:
    evidence = issue.get("evidence", {})
    if not isinstance(evidence, dict):
        return ""
    parts = [
        f"module={evidence['module']}" if evidence.get("module") else "",
        f"net={evidence['net']}" if evidence.get("net") else "",
        f"cell={evidence['cell']}" if evidence.get("cell") else "",
        f"endpoint={evidence['endpoint']}" if evidence.get("endpoint") else "",
        f"fanout={evidence['fanout']}" if evidence.get("fanout") else "",
        f"fanin={evidence['fanin']}" if evidence.get("fanin") else "",
        f"depth={evidence['depth']}" if evidence.get("depth") else "",
    ]
    return ", ".join(part for part in parts if part)


def _review_passed(report: dict[str, Any]) -> bool:
    crossing = report.get("summary", {}).get("clockcross", {})
    return (
        bool(report.get("source_files"))
        and ("mapping" not in report or report["mapping"].get("status") == "complete")
        and ("power" not in report or report["power"].get("status") == "estimated")
        and ("timing" not in report or report["timing"].get("status") == "met")
        and ("equivalence" not in report or report["equivalence"].get("status") == "proven")
        and not _review_is_blocked_by_yosys_precheck(report)
        and crossing.get("status") not in {"failed", "timeout"}
        and report.get("rtl_buddy_cdc", {}).get("status") not in {"failed", "timeout"}
        and not crossing.get("unwaived_errors")
    )


def _review_is_blocked_by_yosys_precheck(report: dict[str, Any]) -> bool:
    probe = report.get("yosys_precheck") or report.get("structural_probe") or {}
    if not isinstance(probe, dict):
        return False

    status = str(probe.get("status", "")).strip().lower()
    if status in {"unavailable", "skipped", ""}:
        return False

    quality = probe.get("quality", {})
    gate = str(quality.get("gate", "") if isinstance(quality, dict) else "").strip().lower()
    if gate == "failed":
        return True

    if status in {"failed", "timeout"}:
        diagnostics = probe.get("diagnostics", [])
        return any(
            isinstance(item, dict)
            and str(item.get("severity", "")).lower() == "error"
            and str(item.get("category", "")).lower() != "tool-limit"
            for item in diagnostics if isinstance(diagnostics, list)
        ) or gate == "failed"

    return False


def _load_previous_report(step: WorkspaceStep) -> dict[str, Any] | None:
    path = Path(step.report["dir"]) / "rtl_review.json"
    if not path.is_file():
        return None
    data = json_read(str(path))
    return data if isinstance(data, dict) else None
