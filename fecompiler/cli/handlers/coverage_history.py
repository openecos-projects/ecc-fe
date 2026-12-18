"""Point-level analysis of saved Verilator design coverage across project runs."""

from __future__ import annotations

import hashlib
import heapq
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

from fecompiler.allflow.profile import GENERIC_RTL
from fecompiler.allflow.steps import step_directory
from fecompiler.cli.core.inputs import ReportCoverageInput
from fecompiler.cli.core.records import error_record, failure_record, normalize_state
from fecompiler.cli.core.types import CommandContext, CommandResult
from fecompiler.cli.handlers.coverage_html import write_annotation
from fecompiler.cli.project.layout import is_valid_run_id, resolve_run_dir
from fecompiler.cli.workspace_access import flow_evidence_problem, load_existing_workspace, read_json_object
from fecompiler.data.step import StateEnum
from fecompiler.engine.flow import stale_steps, step_output_fingerprint
from fecompiler.engine.provenance import difftest_inputs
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
) -> tuple[tuple, dict, dict, dict, dict]:
    workspace = load_existing_workspace(directory)
    if workspace is None:
        raise ValueError("run not found")
    flow = read_json_object(Path(workspace["flow_path"]))
    if policy is not None:
        problem = flow_evidence_problem(workspace, flow.get("steps"))
        if problem:
            raise ValueError(problem)
        if any(step.get("state") != StateEnum.Success.value for step in flow["steps"]):
            raise ValueError("handoff requires a complete successful flow")
    if not any(
        isinstance(step, dict) and step.get("name") == "sim" and normalize_state(step.get("state")) == "success"
        for step in flow["steps"]
    ):
        raise ValueError("a successful simulation is required")
    sim = step_directory(directory, "sim")
    report = sim / "report"
    cases = _passing_cases(report)
    digests = {}
    provenance = {}
    if verify:
        provenance = _verified_simulation(workspace, flow["steps"])
        digests = provenance.get("coverage_sources")
        if not isinstance(digests, dict) or not digests or not all(digests.values()):
            raise ValueError("missing coverage source hashes, rerun simulation")
    evidence = _check_cases(cases, policy, workspace, provenance) if policy is not None else {}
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
    return identity, sources, points, digests, evidence


def _difftest_evidence(cases: dict, workspace: dict, provenance: dict) -> dict:
    if cases.get("kind") == "testbench" or cases.get("suite") != "cpu_tests" or not cases["cases"]:
        raise ValueError("require_difftest requires the CPU test suite")
    totals = {"cases": 0, "commits": 0, "compared": 0}
    skipped_totals = Counter()
    for case in cases["cases"]:
        name = case["name"]
        metrics = case.get("metrics")
        diff = metrics.get("difftest") if isinstance(metrics, dict) else None
        if not isinstance(diff, dict) or diff.get("enabled") is not True:
            reason = diff.get("reason") if isinstance(diff, dict) else None
            detail = f" ({reason})" if reason else ""
            raise ValueError(f"{name}: difftest disabled or missing{detail}")
        commits, compared = diff.get("commits"), diff.get("compared")
        if (
            diff.get("status") != "passed" or diff.get("first_mismatch") is not None
            or diff.get("register_round_trip") is not True
            or type(commits) is not int or type(compared) is not int or not 0 < compared <= commits
        ):
            raise ValueError(f"{name}: difftest incomplete or inconsistent")
        skipped = diff.get("skipped", {})
        if (
            not isinstance(skipped, dict) or set(skipped) - {"boot", "uart"}
            or any(type(count) is not int or count <= 0 for count in skipped.values())
            or sum(skipped.values()) != commits - compared
        ):
            raise ValueError(f"{name}: difftest skips unexplained or unapproved: {skipped}")
        skipped_totals.update(skipped)
        totals["cases"] += 1
        totals["commits"] += commits
        totals["compared"] += compared
    inputs = difftest_inputs(workspace)
    harness = inputs.get("harness_sha256")
    if not inputs.get("reference_sha256") or not harness or not all(harness.values()):
        raise ValueError("difftest needs an explicit absolute --ref and readable harness sources")
    if provenance.get("difftest_inputs") != inputs:
        raise ValueError("difftest reference or harness changed or lacks hashes, rerun simulation")
    from fecompiler.tools.verilator.riscv import reference_contract
    from fecompiler.tools.verilator.sim_settings import _sim_run_args

    reference = reference_contract(workspace, _sim_run_args(workspace))
    if cases.get("reference") != reference:
        raise ValueError("difftest reference contract changed or missing, rerun simulation")
    return {**totals, "skipped": dict(skipped_totals), "reference": reference, **inputs}


def _check_cpu_suite(cases: dict, workspace: dict, provenance: dict) -> None:
    """Verify the full program set independently of whether comparison is required."""
    if cases.get("kind") == "testbench" or cases.get("suite") != "cpu_tests":
        raise ValueError("project requires the full CPU test suite")
    names = [case.get("name") for case in cases["cases"]]
    if not names or not all(isinstance(n, str) and n.strip() for n in names) or len(names) != len(set(names)):
        raise ValueError("invalid or duplicate CPU case")
    configuration = provenance.get("configuration", {})
    selection = configuration.get("program_selection") if isinstance(configuration, dict) else None
    if workspace.get("sim_build_all_programs") is True:
        if not isinstance(selection, dict) or selection.get("mode") != "all":
            raise ValueError("missing full CPU program selection")
        selected = selection.get("selected")
        if (
            cases.get("program_selection") != selection or not isinstance(selected, list)
            or not all(isinstance(item, str) for item in selected)
            or len(selected) != len(names) or set(selected) != set(names)
        ):
            raise ValueError("CPU program selection differs from executed cases")
        return
    # The runner uses prebuilt images only when no source programs were selected.
    if workspace.get("sim_all_tests") is not True or selection or cases.get("program_selection"):
        raise ValueError("project requires the full CPU test suite")
    from fecompiler.tools.verilator.cases import _sim_cases_from_images
    from fecompiler.tools.verilator.programs import _sim_images

    expected = _sim_cases_from_images(_sim_images(workspace), [])
    if not expected or [(case["name"], case.get("image")) for case in cases["cases"]] != [
        (case["name"], case["image"]) for case in expected
    ]:
        raise ValueError("prebuilt CPU image selection differs from executed cases")


def _check_cases(cases: dict, policy: dict, workspace: dict, provenance: dict) -> dict:
    names = {case["name"] for case in cases["cases"]}
    missing = sorted(set(policy.get("required_cases", [])) - names)
    if missing:
        raise ValueError("required cases missing: " + ", ".join(missing))
    if workspace.get("frontend_design_kind") != GENERIC_RTL:
        _check_cpu_suite(cases, workspace, provenance)
    elif cases.get("kind") != "testbench":
        raise ValueError("expected RTL testbench results")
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
    if policy.get("require_difftest"):
        return {"difftest": _difftest_evidence(cases, workspace, provenance)}
    return {}


def check_verification(workspace: dict, steps: list[dict], policy: dict) -> dict:
    """Check project verification requirements even without code coverage."""
    provenance = _verified_simulation(workspace, steps)
    cases = _passing_cases(step_directory(workspace["directory"], "sim") / "report")
    return _check_cases(cases, policy, workspace, provenance)


def _passing_cases(report: Path, *, require_testbench: bool = False) -> dict:
    data = (report / "cases.json").read_bytes()
    cases = json.loads(data)
    if not isinstance(cases, dict) or not isinstance(cases.get("cases"), list):
        raise ValueError("invalid simulation report")
    if require_testbench and cases.get("kind") != "testbench":
        raise ValueError("expected RTL testbench results")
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
            identity, sources, points, digests, evidence = _read_run(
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
            trend.append({"kind": "coverage_run", "run": name, "delta_pp": delta, **metrics, **evidence})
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
