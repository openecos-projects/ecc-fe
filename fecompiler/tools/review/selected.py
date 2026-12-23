"""Run a diagnostic Review target without publishing a flow-step verdict."""

from pathlib import Path
from tempfile import mkdtemp
from typing import Any

from fecompiler.analysis.review_checks import OPTIONAL_CHECKS, REVIEW_TARGETS, review_outcome
from fecompiler.tools.common.tool_config import config_list, config_text
from fecompiler.tools.fe.builder import build_step, build_step_space
from fecompiler.tools.review.analyzer import build_rtl_review, finalize_review_report, merge_structural_probe
from fecompiler.tools.review.crossings import run_review_probes
from fecompiler.tools.review.mapping import run_mapping
from fecompiler.tools.review.structural_probe import run_structural_probe
from fecompiler.utility.atomic_write import atomic_write_json


def run_selected_check(workspace: dict[str, Any], selector: str) -> dict[str, Any]:
    """Rebuild the dependency chain in a fresh directory under the workspace lock."""
    target = REVIEW_TARGETS[selector]
    root = mkdtemp(prefix=f"{selector}-", dir=workspace["directory"])
    step = build_step(workspace=dict(workspace, directory=root), step_name="review", tool="fe")
    build_step_space(step)
    report = build_rtl_review(workspace)
    chain = []
    if target == "source":
        chain.append("source")
    else:
        chain.append("yosys_precheck")
        if target in ("clockcross", "rtl_buddy_cdc"):
            probe, crossing, buddy, findings = run_review_probes(workspace, step, target=target)
            report[target] = crossing or buddy
            report["issues"].extend(findings)
            chain.append(target)
        else:
            parameters = tuple(config_list(workspace, "design_parameters"))
            probe = run_structural_probe(workspace, step, parameters=parameters)
        report = merge_structural_probe(report, probe)
        if target in OPTIONAL_CHECKS:
            chain.append("mapping")
            if target != "mapping":
                chain.append(target)
            if not config_text(workspace, "review_liberty"):
                report["mapping"] = {"status": "failed", "reason": "Set review_liberty to a Liberty file"}
            else:
                results = run_mapping(workspace, step, probe, target=target)
                report.update({key: value for key, value in zip(OPTIONAL_CHECKS, results) if value})

    report = finalize_review_report(report, {}, workspace.get("review_waivers", []), workspace)
    summary = report["summary"]
    if target == "source":
        errors = summary["actionable_errors"]
        summary[target] = {
            "status": "failed" if not report["source_files"] else "violations" if errors else "completed",
            "errors": errors, "warnings": summary["actionable_warnings"],
        }
    checks = {}
    outcomes = {}
    for name in chain:
        check = summary[name] if name == "source" or report.get(name) else {"status": "skipped"}
        checks[name] = check
        outcomes[name] = review_outcome(name, check)
    failed = next((name for name in chain if outcomes[name] != "passed"), None)
    path = Path(step.report["dir"]) / "selected_review.json"
    result = {
        "selector": selector, "target": target, "checks": checks, "outcomes": outcomes,
        "outcome": outcomes[failed or target], "blocked_by": failed if failed != target else None,
        "report": str(path),
    }
    atomic_write_json(path, {"selection": result, "review": report})
    return result
