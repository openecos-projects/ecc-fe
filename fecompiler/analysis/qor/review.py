"""QoR of the review step: structural precheck and review issues."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fecompiler.analysis import scoring
from fecompiler.analysis.qor.common import (
    _append_optional_metric,
    _gate,
    _hotspot,
    _hotspot_severity,
    _is_count,
    _metric,
    _number,
    _QorResult,
    _read_record,
    _record,
    _records,
    _relative_report_source,
    _source,
    _valid_count_fields,
)
from fecompiler.analysis.qor.fingerprint import (
    _prepared_input_fingerprint,
)
from fecompiler.analysis.scoring import scoring_policy
from fecompiler.tools.common.rtl_ownership import user_rtl_ownership


def _review_qor(step: Any, workspace: dict[str, Any]) -> _QorResult:
    path = Path(step.report["dir"]) / "rtl_review.json"
    report = _read_record(path)
    result = _QorResult(source_available=report is not None)
    if report is None:
        return result
    summary = _record(report.get("summary"))
    structural = _record(_record(report.get("metrics")).get("structural"))
    precheck_key = next(
        (
            key
            for key in ("yosys_precheck", "structural_probe")
            if isinstance(report.get(key), dict)
        ),
        "",
    )
    summary_precheck_key = next(
        (
            key
            for key in ("yosys_precheck", "structural_probe")
            if isinstance(summary.get(key), dict)
        ),
        "",
    )
    precheck = _record(
        report.get(precheck_key)
        if precheck_key
        else summary.get(summary_precheck_key)
    )
    result.source_available = _valid_count_fields(
        summary, ("actionable_errors", "actionable_warnings")
    ) and bool(precheck)
    report_path = "report/rtl_review.json"
    source = _source(report_path, "/summary")
    precheck_source = _source(
        report_path,
        f"/{precheck_key}"
        if precheck_key
        else f"/summary/{summary_precheck_key or 'yosys_precheck'}",
    )
    actionable_errors = _number(summary.get("actionable_errors"))
    warnings = _number(summary.get("actionable_warnings"))
    precheck_state = _review_precheck_gate_state(precheck)
    precheck_ok = 1 if precheck_state == "pass" else 0
    ownership = user_rtl_ownership(workspace)
    result.metrics.extend(
        [
            _metric(
                "actionable_error_count",
                "Actionable Errors",
                actionable_errors,
                "count",
                "rtl_quality",
                "lower_is_better",
                f"{ownership}_review",
                source,
                gate=True,
            ),
            _metric(
                "actionable_warning_count",
                "Actionable Warnings",
                warnings,
                "count",
                "rtl_quality",
                "lower_is_better",
                f"{ownership}_review",
                source,
            ),
            _metric(
                "yosys_precheck_passed",
                "Yosys Precheck",
                precheck_ok,
                "boolean",
                "rtl_quality",
                "higher_is_better",
                "structural_precheck",
                precheck_source,
                gate=True,
            ),
        ]
    )
    _append_optional_metric(
        result,
        "max_fanout",
        "Maximum Fanout",
        structural.get("max_fanout"),
        "count",
        "rtl_quality",
        "lower_is_better",
        "structural_risk",
        _source(report_path, "/metrics/structural/max_fanout"),
    )
    _append_optional_metric(
        result,
        "max_fanin",
        "Maximum Fanin",
        structural.get("max_fanin"),
        "count",
        "rtl_quality",
        "lower_is_better",
        "structural_risk",
        _source(report_path, "/metrics/structural/max_fanin"),
    )
    _append_optional_metric(
        result,
        "max_combinational_depth",
        "Maximum Combinational Depth",
        structural.get("max_comb_depth"),
        "levels",
        "rtl_quality",
        "lower_is_better",
        "structural_risk",
        _source(report_path, "/metrics/structural/max_comb_depth"),
    )
    result.gates.extend(
        [
            _gate(
                "no_actionable_errors",
                "No actionable RTL errors",
                actionable_errors,
                "==",
                0,
                source,
            ),
            _gate(
                "yosys_precheck",
                "Yosys structural precheck",
                precheck_ok,
                "==",
                1,
                precheck_source,
                state=precheck_state,
            ),
        ]
    )
    issues = [
        (index, item)
        for index, item in enumerate(_records(report.get("issues")))
        if item.get("waived") is not True
        and str(item.get("ownership", ownership)) == ownership
    ][:50]
    result.hotspots.extend(
        _hotspot(
            "rtl_review_issue",
            str(item.get("title") or item.get("category") or "RTL review issue"),
            _hotspot_severity(item.get("severity")),
            _number(
                _record(item.get("evidence")).get("fanout")
                or _record(item.get("evidence")).get("fanin")
                or _record(item.get("evidence")).get("depth")
            ),
            _source(
                _relative_report_source(item.get("source"), "report/rtl_review.json"),
                f"/issues/{index}",
            ),
            str(
                item.get("detail")
                or item.get("recommendation")
                or f"Review this {ownership}-owned RTL issue."
            ),
        )
        for index, item in issues
    )
    result.score = _rtl_review_score(summary, precheck, precheck_state)
    result.comparison = {
        "input_fingerprint": _prepared_input_fingerprint(step),
        "top_module": str(precheck.get("top_module") or ""),
        "review_waivers": workspace.get("review_waivers", []),
    }
    power = _record(report.get("power"))
    if power:
        estimated = power.get("status") == "estimated"
        result.gates.append(_gate(
            "power", "Pre-layout power estimate", int(estimated), "==", 1, _source(report_path, "/power/status"),
        ))
        activity = _record(power.get("activity"))
        result.comparison["power"] = {
            "sdc_sha256": power.get("sdc_sha256"), "opensta": power.get("opensta"),
            "activity": activity.get("source"), "vcd_sha256": activity.get("vcd_sha256"), "scope": activity.get("scope"),
        }
        if estimated:
            for kind in ("internal", "switching", "dynamic", "leakage", "total"):
                _append_optional_metric(
                    result, f"power_{kind}_w", f"{kind.title()} power", power.get(f"{kind}_w"),
                    "W", "power", "lower_is_better", "power", _source(report_path, f"/power/{kind}_w"),
                )
    timing = _record(report.get("timing"))
    if timing:
        result.gates.append(_gate(
            "timing", "Constrained setup and hold timing", int(timing.get("status") == "met"),
            "==", 1, _source(report_path, "/timing/status"),
        ))
        corners = _records(timing.get("corners"))
        result.comparison["timing"] = {
            "sdc_sha256": timing.get("sdc_sha256"),
            "corners": [[row.get("liberty_sha256"), row.get("opensta")] for row in corners],
        }
        for index, corner in enumerate(corners):
            for kind in ("setup", "hold"):
                for field in ("worst_slack_ns", "wns_ns", "tns_ns"):
                    _append_optional_metric(
                        result, f"timing_{index}_{kind}_{field}", f"Corner {index} {kind} {field}",
                        _record(corner.get(kind)).get(field), "ns", "timing", "higher_is_better",
                        "timing", _source(report_path, f"/timing/corners/{index}/{kind}/{field}"),
                    )
    proof = _record(report.get("equivalence"))
    if proof:
        result.gates.append(_gate(
            "equivalence", "Proven RTL to netlist equivalence", int(proof.get("status") == "proven"),
            "==", 1, _source(report_path, "/equivalence/status"),
        ))
        result.comparison["equivalence"] = {
            key: proof.get(key) for key in ("strategy", "depth", "group")
        }
    mapping = _record(report.get("mapping"))
    if mapping:
        complete = mapping.get("status") == "complete"
        result.gates.append(_gate(
            "technology_mapping", "Complete technology mapping", int(complete),
            "==", 1, _source(report_path, "/mapping/status"),
        ))
        result.comparison["mapping"] = {
            key: mapping.get(key) for key in ("liberty_sha256", "parameters", "yosys", "frontend")
        }
        if complete:
            for key, title in (
                ("cells", "Mapped cells"), ("area", "Mapped area"),
                ("sequential_area", "Sequential area"), ("combinational_area", "Combinational area"),
            ):
                _append_optional_metric(
                    result, f"mapped_{key}", title, mapping.get(key),
                    "count" if key == "cells" else "liberty", "area", "lower_is_better",
                    "technology_mapping", _source(report_path, f"/mapping/{key}"),
                )
    return result


def _rtl_review_score(
    summary: dict[str, Any],
    precheck: dict[str, Any],
    precheck_state: str,
) -> dict[str, Any] | None:
    # Fanout, fanin and depth are recorded as metrics but not scored: they are
    # word-level counts, and no one limit suits both a small and a large core.
    if not _valid_count_fields(summary, ("actionable_errors", "actionable_warnings")):
        return None
    policy = scoring_policy()["review"]
    # The precheck is evaluated when Yosys ran: it then passed or failed.
    precheck_evaluated = precheck_state in {"pass", "failed"}
    errors = int(summary["actionable_errors"])
    warnings = int(summary["actionable_warnings"])
    lines = int(summary["total_lines"]) if _is_count(summary.get("total_lines")) else 0
    components = [
        scoring.component(
            "structural_precheck",
            "Structural precheck",
            policy["structural_precheck"] if precheck_state == "pass" else 0,
            policy["structural_precheck"],
            (
                (
                    "Yosys completed the design structural precheck."
                    if precheck.get("scope") == "design"
                    else "Yosys completed the CPU-only structural precheck."
                )
                if precheck_state == "pass"
                else (
                    "Yosys reported a structural problem."
                    if precheck_state == "failed"
                    else "Not evaluated: the Yosys structural precheck did not run."
                )
            ),
            evaluated=precheck_evaluated,
        ),
        scoring.component(
            "actionable_errors",
            "Actionable errors",
            max(0, policy["actionable_errors"] - errors * policy["points_per_error"]),
            policy["actionable_errors"],
            f"{errors} actionable RTL error{'s' if errors != 1 else ''} reported.",
        ),
        scoring.component(
            "warning_hygiene",
            "Warning hygiene",
            scoring.density_credit(
                warnings, lines, policy["warning_hygiene"], policy["warnings_per_kloc_for_zero"]
            ),
            policy["warning_hygiene"],
            scoring.density_summary(warnings, lines, "actionable RTL warning"),
        ),
    ]
    return scoring.score("RTL review quality", components)


def _review_precheck_gate_state(precheck: dict[str, Any]) -> str:
    status = str(precheck.get("status", "")).strip().lower()
    quality_gate = str(_record(precheck.get("quality")).get("gate", "")).strip().lower()
    diagnostics = _records(precheck.get("diagnostics"))
    has_blocking_diagnostic = any(
        str(item.get("severity", "")).lower() == "error"
        and str(item.get("category", "")).lower() != "tool-limit"
        for item in diagnostics
    )
    if status in {"unavailable", "skipped", ""}:
        return "incomplete"
    if quality_gate == "failed":
        return "failed"
    if status in {"failed", "timeout"} and has_blocking_diagnostic:
        return "failed"
    if status == "success":
        return "pass"
    return "incomplete"
