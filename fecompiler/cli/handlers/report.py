from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from fecompiler.allflow.steps import step_directory, step_names
from fecompiler.analysis.ci_export import exported_diagnostics, junit_xml, sarif_log
from fecompiler.analysis.failure import FAILED_STATES, diagnose
from fecompiler.analysis.review_checks import CORE_CHECKS, OPTIONAL_CHECKS, REVIEW_TARGETS, review_outcome
from fecompiler.cli.handlers.coverage_history import coverage_history
from fecompiler.cli.core.inputs import (
    CommandInput,
    ReportCompareInput,
    ReportCoverageInput,
    ReportExportInput,
    ReportFailureInput,
    ReportFilesInput,
    ReportLintBaselineInput,
    ReportQorInput,
)
from fecompiler.tools.verilator.coverage import REPORT_NAME as COVERAGE_REPORT
from fecompiler.tools.verilator.functional import failure_message
from fecompiler.tools.verilator.lint import BASELINE_SCHEMA_VERSION, lint_baseline_entries
from fecompiler.tools.verilator.regression import _simulation_regression
from fecompiler.cli.project.config import load_run_parameter_overrides, run_setting_differences
from fecompiler.cli.project.layout import RUN_ID_RULE, is_valid_run_id, resolve_run_dir
from fecompiler.cli.core.records import (
    disclosure_cmd,
    error_record,
    failure_record,
    normalize_state,
)
from fecompiler.cli.core.types import CommandContext, CommandResult
from fecompiler.cli.workspace_access import (
    flow_evidence_problem,
    flow_profile_problem,
    load_existing_workspace,
    read_json_object,
    read_profile_flow,
)
from fecompiler.data.step import StateEnum
from fecompiler.utility.program import invoked
from fecompiler.utility.workspace_lock import workspace_lock_owner

_FLOW_STEPS = step_names()
_QOR_ARTIFACTS = {
    "metrics": ("qor_metrics.json", 3),
    "summary": ("qor_summary.json", 4),
    "hotspots": ("qor_hotspots.json", 3),
}


def _qor_freshness(workspace: dict, flow: dict, context: CommandContext) -> dict[str, object]:
    from fecompiler.cli.commands import _inspect_staleness, _target_cmd

    if workspace_lock_owner(context.workspace_dir) is not None:
        return {"freshness": "unknown", "freshness_reason": "workspace busy"}
    steps = flow.get("steps", [])
    problem = flow_evidence_problem(workspace, steps)
    if problem:
        return {"freshness": "unknown", "freshness_reason": problem}
    stale, checked = _inspect_staleness(workspace, steps)
    if stale:
        return {
            "freshness": "stale",
            "stale_steps": list(stale),
            "stale_reasons": stale,
            "resume_cmd": _target_cmd("ecc-fe run --resume", context),
        }
    if not checked:
        return {"freshness": "unknown", "freshness_reason": "could not verify step inputs or outputs"}
    if not steps or any(
        not isinstance(step, dict) or step.get("state") != StateEnum.Success.value for step in steps
    ):
        return {"freshness": "unknown", "freshness_reason": "flow has unfinished or failed steps"}
    return {"freshness": "current"}


def _doctor_cmd(context: CommandContext, step: str) -> str:
    """Point at the run behind this report, including an implicit default run."""
    return disclosure_cmd(
        f"ecc-fe doctor --step {step}",
        context.workspace_dir if context.workspace_mode else None,
        project=context.project,
        run_id=None if context.workspace_mode else context.run_id or "default",
    )


def _review_scope(context: CommandContext) -> dict[str, object]:
    """Use the fingerprinted step report, even in workspaces without frontend_detail.json."""
    path = _report_directory(Path(context.workspace_dir), "review") / "review.rpt"
    names = CORE_CHECKS + OPTIONAL_CHECKS
    unknown = {"status": "unknown", "outcomes": dict.fromkeys(names, "unknown")}
    try:
        summary = read_json_object(path).get("summary")
    except (OSError, TypeError, ValueError) as error:
        return {**unknown, "reason": f"cannot read review.rpt: {error}"}
    if not isinstance(summary, dict):
        return {**unknown, "reason": "missing review.rpt summary"}

    checks = {}
    for name in names:
        check = summary.get(name)
        if (not isinstance(check, dict) or not isinstance(check.get("status"), str)
                or not check["status"].strip()):
            check = {"status": "unknown", "reason": "missing check result"}
        checks[name] = check
    status = summary.get("status") or "unknown"
    if not isinstance(status, str) or any(checks[name]["status"] == "unknown" for name in CORE_CHECKS):
        status = "unknown"
    outcomes = {name: review_outcome(name, check) for name, check in checks.items()}
    scope = {"status": status, "checks": checks, "outcomes": outcomes}
    if "unavailable" in outcomes.values():
        scope["doctor_cmd"] = _doctor_cmd(context, "review")
    return scope


def qor(command_input: CommandInput, context: CommandContext) -> CommandResult:
    assert isinstance(command_input, ReportQorInput)
    loaded = _load_workspace(context.workspace_dir)
    if isinstance(loaded, CommandResult):
        return loaded
    workspace, flow = loaded
    steps: dict[str, str] = {}
    summaries: dict[str, object] = {}
    details: dict[str, str] = {}
    qor_steps: dict[str, object] = {}
    malformed: list[dict[str, object]] = []
    raw_steps = flow.get("steps")
    for raw_step in raw_steps if isinstance(raw_steps, list) else []:
        if not isinstance(raw_step, dict):
            continue
        name = str(raw_step.get("name", ""))
        if name not in _FLOW_STEPS:
            continue
        steps[name] = normalize_state(raw_step.get("state"))
        detail_path = (
            _report_directory(Path(context.workspace_dir), name)
            / "frontend_detail.json"
        )
        if not detail_path.is_file():
            detail = None
        else:
            try:
                detail = read_json_object(detail_path)
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
                malformed.append(
                    error_record(
                        "invalid_report",
                        step=name,
                        path=str(detail_path),
                        reason=str(error),
                    )
                )
                detail = None
        if detail is not None:
            summary = detail.get("summary", {})
            summaries[name] = summary if isinstance(summary, dict) else {}
            details[name] = str(detail_path)
        qor, qor_error = _read_qor_artifacts(Path(context.workspace_dir), name)
        if qor_error is not None:
            malformed.append(qor_error)
        elif qor is not None:
            qor_steps[name] = qor
    states = list(steps.values())
    if any(state in {"incomplete", "invalid"} for state in states):
        status = "failed"
    elif (
        states and all(state == "success" for state in states)
        and not flow_profile_problem(workspace, raw_steps)
    ):
        status = "complete"
    else:
        status = "partial"
    record: dict[str, object] = {
        "kind": "frontend_qor",
        "report": "qor",
        "status": status,
        **_qor_freshness(workspace, flow, context),
        "workspace": context.workspace_dir,
        "design": workspace.get("design", ""),
        "top_module": workspace.get("top_module", ""),
        "steps": steps,
        "summaries": summaries,
        "detail_paths": details,
        "generated_steps": len(details),
        "qor": qor_steps,
        "qor_generated_steps": len(qor_steps),
        "total_steps": len(steps),
    }
    if steps.get("review") in {"success", *FAILED_STATES}:
        record["review_scope"] = _review_scope(context)
    if command_input.output_path:
        destination = Path(command_input.output_path).expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        content = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
        destination.write_text(content, encoding="utf-8")
        record["path"] = str(destination)
        record["bytes"] = len(content.encode("utf-8"))
        record["view_cmd"] = f"cat {shlex.quote(str(destination))}"
    records = [record, *malformed]
    return (
        CommandResult.err(records)
        if malformed or status == "failed"
        else CommandResult.ok(records)
    )


def _diagnostic_files(root: Path, selector: str | None) -> list[dict[str, object]]:
    """List isolated reports newest first. Never follow a project-provided link."""
    records = []
    for folder in root.iterdir():
        name, _, suffix = folder.name.partition("-")
        if name not in REVIEW_TARGETS or (selector and name != selector):
            continue
        if not re.fullmatch(r"[a-z0-9_]+", suffix):
            continue
        path = folder / "review_fe" / "report" / "selected_review.json"
        if any(p.is_symlink() for p in (folder, path.parent.parent, path.parent, path)):
            continue
        if not path.is_file():
            continue
        info = path.stat()
        records.append({
            "kind": "report_file", "step": name, "section": "diagnostic",
            "path": str(path), "relative_path": str(path.relative_to(root)),
            "bytes": info.st_size, "format": "json", "modified_ns": info.st_mtime_ns,
            "view_cmd": f"cat {shlex.quote(str(path))}",
        })
    return sorted(records, key=lambda r: (r["modified_ns"], r["path"]), reverse=True)


def files(command_input: CommandInput, context: CommandContext) -> CommandResult:
    assert isinstance(command_input, ReportFilesInput)
    loaded = _load_workspace(context.workspace_dir)
    if isinstance(loaded, CommandResult):
        return loaded
    if command_input.step and command_input.step not in (*_FLOW_STEPS, *REVIEW_TARGETS):
        return CommandResult.err(
            [
                error_record(
                    "unknown_step", step=command_input.step, expected=[*_FLOW_STEPS, *REVIEW_TARGETS]
                )
            ],
            exit_code=2,
        )
    selected = [command_input.step] if command_input.step else list(_FLOW_STEPS)
    records: list[dict[str, object]] = []
    if not command_input.step or command_input.step in REVIEW_TARGETS:
        records.extend(_diagnostic_files(Path(context.workspace_dir), command_input.step))
    if command_input.step in REVIEW_TARGETS:
        selected = []
    for step in selected:
        for section, directory in _result_directories(
            Path(context.workspace_dir), step
        ):
            if not directory.is_dir():
                continue
            for path in sorted(directory.rglob("*")):
                if path.is_symlink() or not path.is_file():
                    continue
                records.append(
                    {
                        "kind": "report_file",
                        "step": step,
                        "section": section,
                        "path": str(path.resolve()),
                        "relative_path": str(path.relative_to(context.workspace_dir)),
                        "bytes": path.stat().st_size,
                        "format": path.suffix.removeprefix(".") or "text",
                        "view_cmd": f"cat {shlex.quote(str(path.resolve()))}",
                    }
                )
    if records:
        return CommandResult.ok(records)
    return CommandResult.err(
        [
            error_record(
                "report_files_not_found",
                workspace=context.workspace_dir,
                step=command_input.step,
                remediation_cmd=invoked("ecc-fe run"),
            )
        ]
    )


def compare(command_input: CommandInput, context: CommandContext) -> CommandResult:
    """Compare quality metrics and RTL case outcomes across two project runs."""
    assert isinstance(command_input, ReportCompareInput)
    if context.workspace_mode:
        return CommandResult.err(
            [
                error_record(
                    "project_not_found",
                    project=context.project_dir,
                    reason="runs are compared inside a project",
                )
            ]
        )
    names = (command_input.base, command_input.candidate)
    invalid = [name for name in names if not is_valid_run_id(name)]
    if invalid:
        return CommandResult.err(
            [error_record("invalid_run_id", run=name, reason=RUN_ID_RULE) for name in invalid],
            exit_code=2,
        )
    sides: list[_RunQor] = []
    for name in names:
        loaded = _load_run_qor(context.project_dir, name)
        if isinstance(loaded, CommandResult):
            return loaded
        sides.append(loaded)
    base, candidate = sides
    step_records: list[dict[str, object]] = []
    metric_records: list[dict[str, object]] = []
    for step in _FLOW_STEPS:
        if step not in base.states and step not in candidate.states:
            continue
        base_qor, run_qor = base.qor.get(step), candidate.qor.get(step)
        base_score, run_score = _score(base_qor), _score(run_qor)
        base_inputs, run_inputs = _comparison_key(base_qor), _comparison_key(run_qor)
        step_records.append(
            {
                "kind": "qor_step",
                "step": step,
                "base_state": base.states.get(step),
                "run_state": candidate.states.get(step),
                "base_quality": _quality(base_qor),
                "run_quality": _quality(run_qor),
                "base_score": base_score,
                "run_score": run_score,
                # Scores of different scoring versions are on different scales.
                "score_delta": (
                    _delta(base_score, run_score)
                    if _scoring_version(base_qor) == _scoring_version(run_qor)
                    else None
                ),
                # False when the two results were produced from different
                # inputs or configuration, so their numbers measure different things.
                "same_inputs": (
                    base_inputs == run_inputs
                    if base_inputs is not None and run_inputs is not None
                    else None
                ),
            }
        )
        metric_records.extend(
            _metric_records(step, base_qor, run_qor, command_input.all_metrics)
        )
    verdicts = [str(record["verdict"]) for record in metric_records]
    regressed = verdicts.count("regressed") + sum(
        _state_rank(record["run_state"]) < _state_rank(record["base_state"])
        for record in step_records
    )
    improved = verdicts.count("improved")
    changed = sum(verdict != "same" for verdict in verdicts)
    comparison = _compare_verification(base, candidate)
    if comparison and comparison.get("comparable"):
        regressed += len(comparison["new_failures"])
        improved += len(comparison["fixed"])
    summary: dict[str, object] = {
        "kind": "qor_compare",
        "project": context.project_dir,
        "base": base.name,
        "run": candidate.name,
        "status": "regressed" if regressed else "improved" if improved else "changed" if changed else "same",
        "regressed": regressed,
        "improved": improved,
        "changed_metrics": changed,
        "parameter_changes": _parameter_changes(base.parameters, candidate.parameters),
    }
    if comparison:
        summary["verification"] = comparison
        if summary["status"] == "same" and (comparison.get("added") or comparison.get("removed")):
            summary["status"] = "changed"
    records = [summary, *step_records, *metric_records, *base.errors, *candidate.errors]
    failed = bool(base.errors or candidate.errors) or (
        command_input.fail_on_regression and regressed > 0
    )
    return CommandResult.err(records) if failed else CommandResult.ok(records)


@dataclass(frozen=True, slots=True)
class _RunQor:
    name: str
    states: dict[str, str]
    qor: dict[str, dict[str, object]]
    parameters: dict[str, object]
    errors: list[dict[str, object]]
    verification: dict | None


def _compare_verification(base: _RunQor, candidate: _RunQor) -> dict | None:
    before, after = base.verification, candidate.verification
    if not before and not after:
        return None
    if not before or not after:
        return {"comparable": False, "reason": "both runs need an RTL suite report"}
    if before["verification"].get("partial") or after["verification"].get("partial"):
        return {"comparable": False, "reason": "diagnostic selection"}
    if not before["verification"].get("scheduled") or not after["verification"].get("scheduled"):
        return {"comparable": False, "reason": "suite scheduling failed"}
    delta = _simulation_regression(before, after["cases"])
    return {
        "comparable": True,
        **{key: delta[key] for key in ("new_failures", "persistent_failures", "fixed", "added", "removed")},
    }


def _suite_results(directory: Path) -> dict | None:
    report = _report_directory(directory, "sim")
    data = (report / "cases.json").read_bytes()
    payload = json.loads(data)
    if not isinstance(payload, dict) or payload.get("kind") != "testbench":
        raise ValueError("expected RTL testbench results")
    if "verification" not in payload:
        return None  # Legacy suites predate selection and integrity metadata.
    verdict = read_json_object(report / "sim.rpt")
    if verdict.get("cases_sha256") != hashlib.sha256(data).hexdigest():
        raise ValueError("verification results changed or incomplete")
    cases = payload.get("cases")
    if not isinstance(payload["verification"], dict) or not isinstance(cases, list) or not cases:
        raise ValueError("invalid verification report")
    names = set()
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("ok"), bool):
            raise ValueError("invalid case result")
        name = case.get("name")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError("missing or duplicate case name")
        names.add(name)
    return payload


def _load_run_qor(project_dir: str, name: str) -> _RunQor | CommandResult:
    directory, _ = resolve_run_dir(project_dir, name)
    try:
        workspace = load_existing_workspace(directory)
        if workspace is None:
            return CommandResult.err(
                [error_record("run_not_found", run=name, workspace=directory)]
            )
        flow = read_profile_flow(workspace)
        parameters = read_json_object(Path(workspace["parameters_path"]))
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        return CommandResult.err(
            [failure_record("workspace_unreadable", error, run=name, workspace=directory)]
        )
    states: dict[str, str] = {}
    qor: dict[str, dict[str, object]] = {}
    errors: list[dict[str, object]] = []
    for raw_step in flow.get("steps", []):
        if not isinstance(raw_step, dict) or raw_step.get("name") not in _FLOW_STEPS:
            continue
        step = str(raw_step["name"])
        states[step] = normalize_state(raw_step.get("state"))
        artifacts, error = _read_qor_artifacts(Path(directory), step)
        if error is not None:
            errors.append({**error, "run": name})
        elif artifacts is not None:
            qor[step] = artifacts
    verification = None
    if parameters.get("testbench_suite") and states.get("sim") in {"success", *FAILED_STATES}:
        try:
            verification = _suite_results(Path(directory))
        except (OSError, ValueError, TypeError) as error:
            errors.append(failure_record("invalid_verification_report", error, run=name))
    return _RunQor(name, states, qor, parameters, errors, verification)


def _summary(qor: dict[str, object] | None) -> dict[str, object]:
    summary = qor.get("summary") if isinstance(qor, dict) else None
    return summary if isinstance(summary, dict) else {}


def _quality(qor: dict[str, object] | None) -> object:
    return _summary(qor).get("quality_status")


def _score(qor: dict[str, object] | None) -> object:
    score = _summary(qor).get("score")
    return score.get("value") if isinstance(score, dict) else None


def _comparison_key(qor: dict[str, object] | None) -> object:
    context = _summary(qor).get("context")
    comparison = context.get("comparison") if isinstance(context, dict) else None
    return comparison.get("fingerprint") if isinstance(comparison, dict) else None


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _scoring_version(qor: dict[str, object] | None) -> object:
    score = _summary(qor).get("score")
    return score.get("scoring_version") if isinstance(score, dict) else None


def _delta(base: object, run: object) -> object:
    if _is_number(base) and _is_number(run):
        return round(run - base, 6)  # type: ignore[operator]
    return None


_STATE_RANK = {"success": 2, "unstart": 1}


def _state_rank(state: object) -> int:
    # A lower rank than in the base run is a step regression.
    return _STATE_RANK.get(str(state), 0 if state in {"incomplete", "invalid"} else 1)


def _metrics(qor: dict[str, object] | None) -> dict[str, dict[str, object]]:
    payload = qor.get("metrics") if isinstance(qor, dict) else None
    entries = payload.get("metrics") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return {}
    return {
        str(entry["id"]): entry
        for entry in entries
        if isinstance(entry, dict) and entry.get("id")
    }


def _metric_records(
    step: str,
    base_qor: dict[str, object] | None,
    run_qor: dict[str, object] | None,
    all_metrics: bool,
) -> list[dict[str, object]]:
    base_metrics, run_metrics = _metrics(base_qor), _metrics(run_qor)
    records: list[dict[str, object]] = []
    for metric in dict.fromkeys([*base_metrics, *run_metrics]):
        base_entry = base_metrics.get(metric, {})
        run_entry = run_metrics.get(metric, {})
        base_value, run_value = base_entry.get("value"), run_entry.get("value")
        direction = str((run_entry or base_entry).get("direction", "trend_only"))
        verdict = _verdict(base_value, run_value, direction)
        if verdict == "same" and not all_metrics:
            continue
        records.append(
            {
                "kind": "qor_metric",
                "step": step,
                "metric": metric,
                "unit": (run_entry or base_entry).get("unit"),
                "direction": direction,
                "base": base_value,
                "run": run_value,
                "delta": _delta(base_value, run_value),
                "verdict": verdict,
            }
        )
    return records


def _verdict(base: object, run: object, direction: str) -> str:
    if base == run:
        return "same"
    if not (_is_number(base) and _is_number(run)):
        return "changed"
    higher = run > base  # type: ignore[operator]
    if direction == "higher_is_better":
        return "improved" if higher else "regressed"
    if direction == "lower_is_better":
        return "regressed" if higher else "improved"
    return "changed"


def _parameter_changes(
    base: dict[str, object], run: dict[str, object]
) -> dict[str, list[object]]:
    return {
        key: [base.get(key), run.get(key)]
        for key in sorted({*base, *run})
        if base.get(key) != run.get(key) and not _is_run_path(base.get(key), run.get(key))
    }


def _is_run_path(base: object, run: object) -> bool:
    # Each run records its own directory; that difference is not a setting.
    return (
        isinstance(base, str)
        and isinstance(run, str)
        and os.sep in base
        and os.sep in run
        and os.path.basename(base) == os.path.basename(run)
    )


def lint_baseline(command_input: CommandInput, context: CommandContext) -> CommandResult:
    """Write the lint warnings of a run as a baseline file."""
    assert isinstance(command_input, ReportLintBaselineInput)
    loaded = _load_workspace(context.workspace_dir)
    if isinstance(loaded, CommandResult):
        return loaded
    summary_path = (
        _report_directory(Path(context.workspace_dir), "lint") / "lint_summary.json"
    )
    try:
        summary = read_json_object(summary_path)
        diagnostics = summary["diagnostics"]
        if not isinstance(diagnostics, list):
            raise TypeError("diagnostics must be a list")
    except (OSError, TypeError, ValueError, KeyError) as error:
        return CommandResult.err(
            [
                failure_record(
                    "lint_result_not_found",
                    error,
                    workspace=context.workspace_dir,
                    remediation_cmd=invoked("ecc-fe run --to lint"),
                )
            ]
        )
    entries = lint_baseline_entries(
        [item for item in diagnostics if isinstance(item, dict)], loaded[0]
    )
    base = Path(context.project_dir if not context.workspace_mode else context.workspace_dir)
    destination = Path(command_input.output_path or "lint-baseline.json").expanduser()
    if not destination.is_absolute():
        destination = (Path.cwd() / destination).resolve()
    payload = {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "tool": "verilator",
        "top_module": summary.get("top_module", ""),
        "entries": entries,
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    destination.write_text(content, encoding="utf-8")
    # Inside the project the setting is written relative, so it moves with it.
    try:
        setting = str(destination.relative_to(base.resolve()))
    except ValueError:
        setting = str(destination)
    return CommandResult.ok(
        [
            {
                "kind": "lint_baseline",
                "path": str(destination),
                "warnings": sum(int(entry["count"]) for entry in entries),
                "entries": len(entries),
                "set_cmd": invoked("ecc-fe param set lint.baseline ") + shlex.quote(setting),
            }
        ]
    )


def _functional_records(path: Path, limit: int) -> list[dict]:
    if not path.is_file():
        return []
    result = read_json_object(path).get("functional")
    if result is None:
        return []
    goals = result["goals"]
    if not isinstance(goals, list) or not all(
        isinstance(goal, dict) and {"point", "status", "hits", "min_hits"} <= goal.keys()
        for goal in goals
    ):
        raise TypeError("invalid functional coverage goals")
    ordered = sorted(goals, key=lambda goal: goal["status"] in {"met", "waived"})
    return [
        {
            "kind": "functional_coverage",
            **{key: result[key] for key in ("status", "met", "required", "waived", "percent")},
            "report": str(path), "shown": min(limit, len(goals)),
        },
        *({"kind": "coverage_goal", **goal} for goal in ordered[:limit]),
    ]


def coverage(command_input: CommandInput, context: CommandContext) -> CommandResult:
    """Show the coverage a simulation collected: totals, then the least covered files."""
    assert isinstance(command_input, ReportCoverageInput)
    if command_input.limit < 0:
        return CommandResult.err(
            [error_record("invalid_limit", limit=command_input.limit, reason="must be 0 or more")],
            exit_code=2,
        )
    loaded = _load_workspace(context.workspace_dir)
    if isinstance(loaded, CommandResult):
        return loaded
    if (
        command_input.merge_runs or command_input.gaps or command_input.fail_on_regression
        or command_input.annotate is not None
        or command_input.min_line is not None or command_input.min_toggle is not None
    ):
        return coverage_history(command_input, context)
    path = _report_directory(Path(context.workspace_dir), "sim") / COVERAGE_REPORT
    try:
        goals = []
        if command_input.ownership is None:
            goals = _functional_records(path.with_name("cases.json"), command_input.limit)
            if goals and not path.exists():
                return CommandResult.ok(goals)
        report = read_json_object(path)
        files = report["files"]
        if not isinstance(files, list) or not isinstance(report.get("kinds"), dict):
            raise TypeError("not a coverage report")
    except (OSError, TypeError, ValueError, KeyError) as error:
        return CommandResult.err(
            [
                failure_record(
                    "coverage_not_found",
                    error,
                    workspace=context.workspace_dir,
                    reason="coverage is collected when sim.coverage (CPU) or "
                    "testbench.coverage (RTL design) is true, or testbench.coverage_plan is set",
                )
            ]
        )
    owners = report.get("by_ownership") if isinstance(report.get("by_ownership"), dict) else {}
    selected = command_input.ownership
    if selected is not None and selected not in owners:
        return CommandResult.err(
            [error_record("unknown_ownership", ownership=selected, expected=sorted(owners))],
            exit_code=2,
        )
    listed = [
        item
        for item in files
        if isinstance(item, dict) and (selected is None or item.get("ownership") == selected)
    ]
    # Least covered first: that is where a missing test shows.
    listed.sort(key=lambda item: (_percent(item, "line"), _percent(item, "toggle"), str(item.get("file"))))
    shown = listed[: command_input.limit]
    summary: dict[str, object] = {
        "kind": "coverage",
        "status": report.get("status"),
        "reason": report.get("reason"),
        "cases": report.get("cases"),
        "cases_with_data": report.get("cases_with_data"),
        "ownership": selected,
        "kinds": owners[selected] if selected is not None else report["kinds"],
        "by_ownership": None if selected is not None else owners,
        "files": len(listed),
        "shown": len(shown),
        "report": str(path),
        "data": report.get("data") or None,
    }
    if report.get("data"):
        summary["annotate_cmd"] = (
            f"verilator_coverage --annotate coverage-annotated {shlex.quote(str(report['data']))}"
        )
    return CommandResult.ok(
        [summary, *({"kind": "coverage_file", **item} for item in shown), *goals]
    )


def _percent(item: dict[str, object], kind: str) -> float:
    numbers = item.get(kind)
    value = numbers.get("percent") if isinstance(numbers, dict) else None
    # A file without points of a kind is not the least covered one.
    return float(value) if isinstance(value, (int, float)) else 101.0


def _case_commands(context: CommandContext, detail: dict, shown: list[dict]) -> None:
    sim = detail.get("sim")
    if context.workspace_mode or not isinstance(sim, dict) or sim.get("suite") != "testbench":
        return
    plan = sim.get("verification")
    if not isinstance(plan, dict) or not isinstance(plan.get("scheduled"), list):
        return
    try:
        overrides = load_run_parameter_overrides(context.workspace_dir)
        differences = run_setting_differences(context.workspace_dir, config_directory=context.config_dir)
    except (OSError, ValueError, TypeError):
        return
    for difference in differences:
        overrides[str(difference["param"])] = difference["run"]
    overrides.pop("testbench.case", None)
    flags = []
    for key, value in overrides.items():
        if value is None or value == "":
            # Empty strings cannot be restored through --set.
            return
        raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        flags.extend(["--set", f"{key}={raw}"])
    scheduled = {name for name in plan["scheduled"] if isinstance(name, str)}
    prefix = (context.run_id or "default")[:42]
    for index, cause in enumerate(shown, 1):
        name = cause.get("case")
        if not isinstance(name, str) or name not in scheduled:
            continue
        run_id = f"{prefix}-debug-{index}"
        suffix = 1
        while (Path(context.project_dir) / "runs" / run_id).exists():
            suffix += 1
            run_id = f"{prefix}-debug-{index}-{suffix}"
        command = disclosure_cmd("ecc-fe run", project=context.project, run_id=run_id)
        cause["case_cmd"] = command + " " + shlex.join([*flags, "--set", f"testbench.case={name}"])


def _diagnostic_failure(context: CommandContext, selector: str) -> CommandResult:
    reports = _diagnostic_files(Path(context.workspace_dir), selector)
    rerun = disclosure_cmd(
        f"ecc-fe run --only {selector}", context.workspace_dir if context.workspace_mode else None,
        project=context.project, run_id=None if context.workspace_mode else context.run_id or "default",
    )
    if not reports:
        return CommandResult.err([error_record("report_files_not_found", step=selector, remediation_cmd=rerun)])
    path = Path(str(reports[0]["path"]))
    try:
        item = read_json_object(path)["selection"]
        if (not isinstance(item, dict) or item.get("selector") != selector
                or item.get("target") != REVIEW_TARGETS[selector]):
            raise ValueError("Mismatched Review diagnostic")
        check = item.get("blocked_by") or item["target"]
        result = item["checks"][check]
        outcome = item["outcome"]
        if not isinstance(result, dict) or not isinstance(outcome, str) or not outcome:
            raise ValueError("Invalid Review diagnostic")
        reason = result.get("reason") or result["status"]
    except (KeyError, TypeError, ValueError, OSError) as error:
        return CommandResult.err([failure_record("invalid_review_report", error, path=str(path))])
    return CommandResult.ok([{
        "kind": "failure", "step": selector, "section": "diagnostic", "failed": outcome != "passed",
        "state": outcome, "reason": f"{check}: {reason}", "detail": str(path),
        "doctor_cmd": _doctor_cmd(context, selector), "rerun_cmd": rerun,
    }])


def failure(command_input: CommandInput, context: CommandContext) -> CommandResult:
    """Say why a step failed: the first failed step, or the one named."""
    assert isinstance(command_input, ReportFailureInput)
    if command_input.step and command_input.step not in (*_FLOW_STEPS, *REVIEW_TARGETS):
        return CommandResult.err(
            [error_record("unknown_step", step=command_input.step, expected=[*_FLOW_STEPS, *REVIEW_TARGETS])],
            exit_code=2,
        )
    if command_input.limit < 1:
        return CommandResult.err(
            [error_record("invalid_limit", limit=command_input.limit, reason="must be 1 or more")],
            exit_code=2,
        )
    loaded = _load_workspace(context.workspace_dir)
    if isinstance(loaded, CommandResult):
        return loaded
    if command_input.step in REVIEW_TARGETS:
        return _diagnostic_failure(context, command_input.step)
    _, flow = loaded
    states = {
        str(raw.get("name")): normalize_state(raw.get("state"))
        for raw in (flow.get("steps") if isinstance(flow.get("steps"), list) else [])
        if isinstance(raw, dict)
    }
    step = command_input.step or next(
        (name for name, state in states.items() if state in FAILED_STATES), None
    )
    target: dict[str, str | None] = (
        {"workspace": context.workspace_dir}
        if context.workspace_mode
        else {"project": context.project, "run_id": context.run_id}
    )
    if step is None:
        return CommandResult.ok(
            [
                {
                    "kind": "failure",
                    "failed": False,
                    "step": None,
                    "reason": "no step of this run has failed",
                    "states": states,
                    "status_cmd": disclosure_cmd("ecc-fe status", **target),
                }
            ]
        )
    if step not in states:
        return CommandResult.err(
            [error_record("step_not_in_flow", step=step, steps=list(states))]
        )
    state = states[step]
    detail_path = _report_directory(Path(context.workspace_dir), step) / "frontend_detail.json"
    try:
        detail = read_json_object(detail_path) if detail_path.is_file() else {}
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        detail = {}
    # The flow state is the verdict; the detail explains it.
    diagnosis = diagnose({**detail, "step": step, "state": state})
    causes = diagnosis["causes"]
    shown = causes[: command_input.limit]
    record: dict[str, object] = {
        "kind": "failure",
        "failed": state in FAILED_STATES,
        "step": step,
        "tool": detail.get("tool"),
        "state": state,
        "reason": diagnosis["reason"],
        "causes": len(causes),
        "shown": len(shown),
        "advice": diagnosis["advice"],
        "detail": str(detail_path) if detail else None,
        "log_cmd": disclosure_cmd(f"ecc-fe log --step {step}", **target),
    }
    if step == "sim" and causes:
        if any(cause["category"] == "sim_preflight" for cause in causes):
            record["doctor_cmd"] = _doctor_cmd(context, "sim")
        _case_commands(context, detail, shown)
        counts: dict[str, int] = {}
        for cause in causes:
            if cause.get("case"):
                key = str(cause.get("failure") or "unknown")
                counts[key] = counts.get(key, 0) + 1
        if counts:
            record["failure_counts"] = counts
    if state in FAILED_STATES:
        record["rerun_cmd"] = disclosure_cmd(f"ecc-fe run --from {step}", **target)
    if len(shown) < len(causes):
        record["more_cmd"] = (
            disclosure_cmd(f"ecc-fe report failure --step {step}", **target)
            + f" --limit {len(causes)}"
        )
    return CommandResult.ok(
        [record, *({"kind": "failure_cause", "step": step, **cause} for cause in shown)]
    )


# What each export format is made from, and the file it is written to.
EXPORT_FORMATS = {
    "sarif": ("lint", "lint.sarif"),
    "junit": ("sim", "sim.junit.xml"),
}


def export(command_input: CommandInput, context: CommandContext) -> CommandResult:
    """Write lint diagnostics as SARIF, or simulation cases as JUnit XML."""
    assert isinstance(command_input, ReportExportInput)
    selected = EXPORT_FORMATS.get(command_input.export_format)
    if selected is None:
        return CommandResult.err(
            [
                error_record(
                    "unknown_export_format",
                    format=command_input.export_format,
                    expected=list(EXPORT_FORMATS),
                )
            ],
            exit_code=2,
        )
    step, default_name = selected
    loaded = _load_workspace(context.workspace_dir)
    if isinstance(loaded, CommandResult):
        return loaded
    workspace, flow = loaded
    report_dir = _report_directory(Path(context.workspace_dir), step)
    properties = {
        "design": workspace.get("design", ""),
        "top_module": workspace.get("top_module", ""),
        "run": None if context.workspace_mode else (context.run_id or "default"),
    }
    record: dict[str, object] = {
        "kind": "report_export",
        "format": command_input.export_format,
        "step": step,
        "state": _step_state(flow, step),
    }
    try:
        if step == "lint":
            summary = read_json_object(report_dir / "lint_summary.json")
            diagnostics = summary["diagnostics"]
            if not isinstance(diagnostics, list):
                raise TypeError("diagnostics must be a list")
            listed = [item for item in diagnostics if isinstance(item, dict)]
            carried = exported_diagnostics(listed, everything=command_input.everything)
            base_dir = Path(command_input.base_dir or Path.cwd()).expanduser()
            content = (
                json.dumps(
                    sarif_log(carried, base_dir=base_dir, properties=properties),
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n"
            )
            record.update(
                {
                    "results": len(carried),
                    "errors": sum(item.get("severity") == "error" for item in carried),
                    "warnings": sum(item.get("severity") == "warning" for item in carried),
                    # Warnings in sources the user does not own; --all carries them.
                    "left_out": len(listed) - len(carried),
                    "base_dir": os.path.abspath(base_dir),
                }
            )
        else:
            payload = read_json_object(report_dir / "cases.json")
            cases = payload.get("cases")
            if not isinstance(cases, list):
                raise TypeError("cases must be a list")
            verification = payload.get("verification", {})
            skipped = verification.get("skipped", []) if isinstance(verification, dict) else []
            if not isinstance(skipped, list) or not all(isinstance(item, str) for item in skipped):
                raise TypeError("skipped must be a list of case names")
            if isinstance(verification, dict) and verification.get("partial"):
                properties["partial"] = "true"
            listed = [case for case in cases if isinstance(case, dict)]
            functional = payload.get("functional")
            if isinstance(functional, dict):
                properties["functional_coverage"] = functional["status"]
                if functional["status"] == "failed":
                    listed.append({
                        "name": "[functional coverage]", "ok": False,
                        "failure": {"kind": "functional_coverage", "message": failure_message(functional)},
                    })
            content, counts = junit_xml(
                listed,
                suite=str(payload.get("suite") or "sim"),
                skipped=skipped,
                design=str(workspace.get("design") or ""),
                properties=properties,
                step_error=_step_error(record["state"], step),
            )
            record.update(counts)
    except (OSError, TypeError, ValueError, KeyError) as error:
        return CommandResult.err(
            [
                failure_record(
                    f"{step}_result_not_found",
                    error,
                    workspace=context.workspace_dir,
                    remediation_cmd=invoked(f"ecc-fe run --to {step}"),
                )
            ]
        )
    destination = Path(command_input.output_path or default_name).expanduser()
    if not destination.is_absolute():
        destination = (Path.cwd() / destination).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(content, encoding="utf-8")
    record["path"] = str(destination)
    record["bytes"] = len(content.encode("utf-8"))
    return CommandResult.ok([record])


def _step_state(flow: dict[str, object], step: str) -> str:
    steps = flow.get("steps")
    for raw in steps if isinstance(steps, list) else []:
        if isinstance(raw, dict) and raw.get("name") == step:
            return normalize_state(raw.get("state"))
    return "unknown"


def _step_error(state: object, step: str) -> str | None:
    """Why a report without a failing case is still not a pass."""
    if state in {"incomplete", "invalid"}:
        return f"the {step} step failed; see `{invoked(f'ecc-fe log --step {step}')}`"
    return None


def _load_workspace(
    directory: str,
) -> tuple[dict[str, object], dict[str, object]] | CommandResult:
    try:
        workspace = load_existing_workspace(directory)
        if workspace is None:
            return CommandResult.err(
                [error_record("workspace_not_found", workspace=directory)]
            )
        flow = read_json_object(Path(workspace["flow_path"]))
        return workspace, flow
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        return CommandResult.err([failure_record("workspace_unreadable", error, workspace=directory)])


def _report_directory(workspace: Path, step: str) -> Path:
    return _step_directory(workspace, step) / "report"


def _result_directories(workspace: Path, step: str) -> tuple[tuple[str, Path], ...]:
    root = _step_directory(workspace, step)
    return (("report", root / "report"), ("analysis", root / "analysis"))


def _step_directory(workspace: Path, step: str) -> Path:
    return step_directory(workspace, step)


def _read_qor_artifacts(
    workspace: Path, step: str
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    analysis_dir = _step_directory(workspace, step) / "analysis"
    paths = {
        name: analysis_dir / filename for name, (filename, _) in _QOR_ARTIFACTS.items()
    }
    present = {name for name, path in paths.items() if path.is_file()}
    if not present:
        return None, None
    if present != set(paths):
        return None, error_record(
            "incomplete_qor_artifacts",
            step=step,
            path=str(analysis_dir),
            missing=sorted(set(paths) - present),
        )
    payloads: dict[str, dict[str, object]] = {}
    try:
        for name, path in paths.items():
            payloads[name] = read_json_object(path)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        return None, error_record(
            "invalid_qor_artifact",
            step=step,
            path=str(analysis_dir),
            reason=str(error),
        )
    for name, (_, expected_schema) in _QOR_ARTIFACTS.items():
        if payloads[name].get("schema_version") != expected_schema:
            return None, error_record(
                "invalid_qor_schema",
                step=step,
                artifact=name,
                expected=expected_schema,
                actual=payloads[name].get("schema_version"),
            )
    generations = {str(payload.get("generation", "")) for payload in payloads.values()}
    if len(generations) != 1 or not next(iter(generations)):
        return None, error_record(
            "qor_generation_mismatch",
            step=step,
            path=str(analysis_dir),
        )
    return {
        **payloads,
        "paths": {name: str(path) for name, path in paths.items()},
    }, None
