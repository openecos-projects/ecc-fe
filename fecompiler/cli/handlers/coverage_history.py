"""Point-level analysis of saved Verilator design coverage across project runs."""

from __future__ import annotations

import hashlib
import heapq
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

from fecompiler.allflow.steps import step_directory
from fecompiler.cli.core.inputs import ReportCoverageInput
from fecompiler.cli.core.records import error_record, failure_record, normalize_state
from fecompiler.cli.core.types import CommandContext, CommandResult
from fecompiler.cli.handlers.coverage_html import write_annotation
from fecompiler.cli.project.layout import is_valid_run_id, resolve_run_dir
from fecompiler.cli.workspace_access import load_existing_workspace, read_json_object
from fecompiler.data.step import StateEnum
from fecompiler.engine.flow import stale_steps, step_output_fingerprint
from fecompiler.tools.fe.builder import build_step
from fecompiler.tools.verilator import coverage


def _verified_simulation(workspace: dict, steps: list[dict]) -> dict:
    if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
        raise ValueError("invalid flow steps")
    sim = next((step for step in steps if step.get("name") == "sim"), {})
    provenance = sim.get("provenance")
    if sim.get("state") != StateEnum.Success.value or not isinstance(provenance, dict):
        raise ValueError("missing successful simulation evidence, rerun simulation")
    stale = stale_steps(workspace, steps)
    if stale:
        raise ValueError(f"stale simulation: {stale[0][1]}")
    step = build_step(workspace=workspace, step_name="sim", tool="verilator")
    if step_output_fingerprint(step) != provenance.get("output_fingerprint"):
        raise ValueError("simulation reports changed or lack hashes, rerun simulation")
    return provenance


def _read_run(
    directory: str, owners: tuple[str, ...], *, verify: bool, policy: dict | None,
) -> tuple[tuple, dict, dict, dict]:
    workspace = load_existing_workspace(directory)
    if workspace is None:
        raise ValueError("run not found")
    flow = read_json_object(Path(workspace["flow_path"]))
    if not any(
        isinstance(step, dict) and step.get("name") == "sim" and normalize_state(step.get("state")) == "success"
        for step in flow["steps"]
    ):
        raise ValueError("a successful simulation is required")
    sim = step_directory(directory, "sim")
    report = sim / "report"
    cases = _passing_cases(report)
    digests = {}
    if verify:
        digests = _verified_simulation(workspace, flow["steps"]).get("coverage_sources")
        if not isinstance(digests, dict) or not digests or not all(digests.values()):
            raise ValueError("missing coverage source hashes, rerun simulation")
    if policy is not None:
        _check_cases(cases, policy, workspace)
    identity = _design_identity(sim, Path(workspace["parameters_path"]))
    saved = read_json_object(report / coverage.REPORT_NAME)
    simulations = sum(case.get("kind") not in {"formal", "four_state"} for case in cases["cases"])
    if (
        not simulations or saved["status"] != "ok"
        or saved["cases_with_data"] != simulations or saved["cases"] != simulations
    ):
        raise ValueError("incomplete coverage data")
    brief = cases["coverage"]
    if verify and not saved.get("data_sha256"):
        raise ValueError("missing coverage data hash, rerun simulation")
    if (
        not isinstance(brief, dict) or brief["kinds"] != saved["kinds"]
        or brief.get("data_sha256") != saved.get("data_sha256")
    ):
        raise ValueError("coverage differs from the simulation results")
    sources, points = _read_points(sim, saved, owners)
    if verify and any(source not in digests for source in sources):
        raise ValueError("coverage source outside the recorded RTL inputs")
    return identity, sources, points, digests


def _check_cases(cases: dict, policy: dict, workspace: dict) -> None:
    if cases.get("kind") != "testbench" and not (
        workspace.get("sim_build_all_programs") or workspace.get("sim_all_tests")
    ):
        raise ValueError("project requires the full CPU test suite")
    names = {case["name"] for case in cases["cases"]}
    missing = sorted(set(policy.get("required_cases", [])) - names)
    if missing:
        raise ValueError("required cases missing: " + ", ".join(missing))
    if policy.get("require_strict") and cases.get("verification", {}).get("strict") is not True:
        raise ValueError("project requires testbench.strict")
    functional = cases.get("functional")
    if policy.get("require_plan") and functional is None:
        raise ValueError("project requires testbench.coverage_plan")
    if functional is not None:
        if functional["status"] != "passed":
            raise ValueError("functional coverage plan incomplete")
        if not policy.get("allow_waivers", True) and functional["waived"]:
            raise ValueError("project disallows functional coverage waivers")


def check_verification(workspace: dict, steps: list[dict], policy: dict) -> None:
    """Check project verification requirements even without code coverage."""
    _verified_simulation(workspace, steps)
    cases = _passing_cases(step_directory(workspace["directory"], "sim") / "report")
    _check_cases(cases, policy, workspace)


def _passing_cases(report: Path) -> dict:
    data = (report / "cases.json").read_bytes()
    cases = json.loads(data)
    if not isinstance(cases, dict) or not isinstance(cases.get("cases"), list):
        raise ValueError("invalid simulation report")
    if not cases["cases"] or not all(
        isinstance(case, dict) and case.get("ok") is True for case in cases["cases"]
    ):
        raise ValueError("simulation cases failed or incomplete")
    if cases.get("kind") == "testbench":
        verdict = read_json_object(report / "sim.rpt")
        if verdict.get("cases_sha256") != hashlib.sha256(data).hexdigest():
            raise ValueError("verification results changed or incomplete")
        verification = cases.get("verification", {})
        if not isinstance(verification, dict) or verification.get("partial") or verdict.get("sim") != "pass":
            raise ValueError("a full passing simulation is required")

    return cases


def _design_identity(sim: Path, parameters: Path) -> tuple:
    # Use the snapshot from simulation time, even if the working RTL has changed.
    summary = read_json_object(sim / "analysis" / "qor_summary.json")
    fingerprint = summary["context"]["comparison"]["inputs"]["input_fingerprint"]
    if not isinstance(fingerprint, str) or not fingerprint:
        raise ValueError("missing RTL input fingerprint")
    params = read_json_object(parameters)
    return (
        fingerprint, params["Top module"], params.get("design_parameters", []),
        params.get("testbench_extra_args", []),
    )


def _read_points(sim: Path, saved: dict, owners: tuple[str, ...]) -> tuple[dict, dict]:
    # Raw data also includes the testbench. Only files in the report were counted.
    source_owners = {item["file"]: item["ownership"] for item in saved["files"]}
    raw = coverage.read_points(
        sim / "output" / coverage.MERGED_NAME, expected_sha256=saved.get("data_sha256"),
    )
    selected = {path: owner for path, owner in source_owners.items() if owner in owners}
    reported = {}
    points = {}
    for key, count in raw.items():
        fields = coverage.point_fields(key)
        source = fields.get("f")
        if source in source_owners:
            reported[key] = count
        if source in selected and fields.get("t") in ("line", "branch", "toggle"):
            points[key] = count
    totals = coverage.summarise(reported, ownership_of=source_owners.__getitem__)
    if any(totals[field] != saved[field] for field in ("files", "kinds", "by_ownership")):
        raise ValueError("coverage.dat is missing or inconsistent with coverage.json")
    return selected, points


def _metrics(points: dict, sources: dict, owners: tuple[str, ...]) -> dict:
    totals = coverage.summarise(points, ownership_of=sources.__getitem__)
    result = coverage.design_coverage({"status": "ok", **totals}, ownerships=owners)
    if result is None:
        raise ValueError("no coverage points for the selected ownership")
    return result


def _gap(key: str) -> dict:
    fields = coverage.point_fields(key)
    return {
        "kind": "coverage_gap", "file": fields["f"], "line": int(fields["l"]),
        "column": int(fields.get("n", 0)), "type": fields["t"],
        "instance": fields.get("h", ""), "point": fields.get("o", ""),
    }


def _gate(options: ReportCoverageInput, combined: dict, trend: list[dict]) -> list[str]:
    failures = []
    for kind, threshold in (("line", options.min_line), ("toggle", options.min_toggle)):
        numbers = combined[kind]
        if threshold is not None:
            if not numbers["total"]:
                failures.append(f"{kind} has no measurable points")
            elif 100 * numbers["covered"] < Decimal(str(threshold)) * numbers["total"]:
                failures.append(f"combined {kind} below {threshold}%")
        # Point sets match exactly. Compare counts to avoid rounding away small losses.
        if options.fail_on_regression and trend[-1][kind]["covered"] < trend[0][kind]["covered"]:
            failures.append(f"{kind} regressed from {trend[0]['run']} to {trend[-1]['run']}")
    return failures


def coverage_history(
    options: ReportCoverageInput, context: CommandContext, *, policy: dict[str, Any] | None = None,
) -> CommandResult:
    current = Path(context.workspace_dir).name
    names = (*options.merge_runs, current)
    if options.merge_runs and context.workspace_mode:
        return CommandResult.err([error_record("project_not_found", reason="merge requires a project")], exit_code=2)
    if options.fail_on_regression and not options.merge_runs:
        return CommandResult.err([error_record("missing_coverage_baseline", reason="use --merge-run")], exit_code=2)
    if len(set(names)) != len(names):
        return CommandResult.err([error_record("duplicate_coverage_run", runs=names)], exit_code=2)
    for name in options.merge_runs:
        if not is_valid_run_id(name):
            return CommandResult.err([error_record("invalid_run_id", run=name)], exit_code=2)
    for threshold in (options.min_line, options.min_toggle):
        if threshold is not None and not 0 <= threshold <= 100:
            return CommandResult.err([error_record("invalid_coverage_threshold", reason="expected 0..100")], exit_code=2)

    annotate = options.annotate is not None
    if annotate and options.ownership is not None and options.ownership not in coverage.DESIGN_OWNERSHIPS:
        return CommandResult.err([error_record("invalid_annotation_owner", ownership=options.ownership)], exit_code=2)
    owners = (options.ownership,) if options.ownership is not None else coverage.DESIGN_OWNERSHIPS
    merged: Counter[str] = Counter()
    trend: list[dict] = []
    try:
        for name in names:
            directory = context.workspace_dir
            if name != current:
                directory, _ = resolve_run_dir(context.project_dir, name)
            identity, sources, points, digests = _read_run(
                directory, owners, verify=annotate or policy is not None, policy=policy,
            )
            if not trend:
                baseline = identity, sources, digests
            elif (identity, sources, digests) != baseline or points.keys() != merged.keys():
                raise ValueError("incompatible RTL inputs, parameters, ownership or coverage points")
            metrics = _metrics(points, sources, owners)
            delta = {}
            for kind, numbers in metrics.items():
                delta[kind] = None
                if trend and numbers["total"]:
                    change = numbers["covered"] - trend[-1][kind]["covered"]
                    delta[kind] = round(100 * change / numbers["total"], 2)
            trend.append({"kind": "coverage_run", "run": name, "delta_pp": delta, **metrics})
            merged.update(points)

        combined = _metrics(merged, sources, owners)
        failures = _gate(options, combined, trend)
        gaps = []
        if options.gaps:
            gaps = heapq.nsmallest(
                options.limit, (_gap(key) for key, count in merged.items() if not count),
                key=lambda row: (row["type"] == "toggle", row["file"], row["line"], row["column"]),
            )
    except (KeyError, TypeError, ValueError, OSError) as error:
        return CommandResult.err([failure_record("invalid_coverage_run", error, run=name)])

    summary = {
        "kind": "coverage_history", "runs": list(names), "ownership": list(owners),
        "combined": combined, "uncovered": sum(count == 0 for count in merged.values()),
        "shown": len(gaps), "failures": failures,
    }
    if options.annotate is not None:
        try:
            summary["annotation"] = write_annotation(
                Path(options.annotate).expanduser(), merged, digests, names, combined,
            )
        except (KeyError, TypeError, ValueError, OSError) as error:
            return CommandResult.err([failure_record("coverage_annotation_failed", error)])
    records = [summary, *trend, *gaps]
    return CommandResult.err(records) if failures else CommandResult.ok(records)
