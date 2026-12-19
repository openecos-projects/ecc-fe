"""`ecc-fe handoff`: describe a finished run for whoever takes the design next.

The handoff manifest is the one contract between the frontend and a consumer
such as ECC. It names the user's design only (a CPU project hands off the CPU,
not the SoC harness it is simulated in), with everything needed to compile it
the way the frontend did, and records what the frontend concluded about it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fecompiler.allflow.profile import GENERIC_RTL, has_testbench, user_top_module
from fecompiler.allflow.steps import step_definitions, step_directory
from fecompiler.cli.core.inputs import CommandInput, HandoffInput, ReportCoverageInput
from fecompiler.cli.core.locking import with_workspace_lock
from fecompiler.cli.core.records import (
    FAILED_STATES,
    disclosure_cmd,
    error_record,
    failure_record,
    flow_state,
    normalize_state,
)
from fecompiler.cli.core.types import CommandContext, CommandResult
from fecompiler.cli.core.version_info import ecc_fe_version
from fecompiler.cli.handlers.approvals import check_approvals
from fecompiler.cli.handlers.coverage_history import _passing_cases, check_verification, coverage_history
from fecompiler.cli.handlers.handoff_includes import dynamic_headers, export_root
from fecompiler.cli.handlers.handoff_timing import timing_notes
from fecompiler.cli.project.config import load_project_config, run_setting_differences
from fecompiler.cli.project.layout import enclosing_project
from fecompiler.cli.workspace_access import flow_evidence_problem, load_existing_workspace, read_json_object
from fecompiler.data.workspace import flow_step_problem, read_workspace_object
from fecompiler.resources import tool_executable
from fecompiler.tools.common.filelist import Filelist, include_dirs, library_files, parse_filelist
from fecompiler.tools.common.sv_includes import include_matches, include_names
from fecompiler.tools.common.sv_module import macro_names, module_port_contract_from_files
from fecompiler.tools.common.tool_config import (
    config_text,
    design_parameter_overrides,
    resolve_config_path,
    tool_config,
)
from fecompiler.tools.slang.discovery import DiscoveryError, read_interface
from fecompiler.tools.verilator.build_tools import build_commands
from fecompiler.utility.atomic_write import atomic_write_json
from fecompiler.utility.program import invoked

HANDOFF_SCHEMA_VERSION = 1
HANDOFF_KIND = "ecc-fe-handoff"
MANIFEST_NAME = "handoff.json"
FILELIST_NAME = "design.f"
# Where a bundled handoff keeps the timing constraints.
CONSTRAINTS_DIR = "constraints"
# Defines the frontend adds itself when it elaborates and lints.
FRONTEND_DEFINES = ("SYNTHESIS",)
# Time scale the frontend gives modules that do not declare one.
FRONTEND_TIMESCALE = "1ns/1ps"

_CLOCK_PORT = re.compile(r"^(?:clk|clock)(?:_i|_in)?$|^(?:i_|in_)?(?:clk|clock)$", re.IGNORECASE)
# An input with such a name may be a clock even when it is not taken as one.
_CLOCK_LIKE = re.compile(r"clk|clock", re.IGNORECASE)


def _reference_passed(case: object, model: str) -> bool:
    if not isinstance(case, dict) or case.get("ok") is not True:
        return False
    info = case.get("stimulus")
    if not isinstance(info, dict) or info.get("reference") != model or info.get("reference_check") != "passed":
        return False
    result = info.get("scoreboard")
    return (isinstance(result, dict) and type(result.get("compared")) is int
            and result["compared"] > 0 and type(result.get("mismatches")) is int
            and result["mismatches"] == 0)


def _stimulus_complete(case: dict[str, Any]) -> bool:
    info = case.get("stimulus")
    return (isinstance(info, dict) and type(info.get("samples")) is int
            and info.get("sampling") == "complete"
            and info.get("input_check") == ("clock_only" if info.get("strategy") == "clock_only"
                                             and not info.get("reset") else "passed")
            and isinstance(info.get("vectors_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", info["vectors_sha256"]) is not None
            and type(info.get("expected_samples")) is int
            and info["samples"] == info["expected_samples"] > 0)


def _gate_passed(case: object) -> bool:
    if not isinstance(case, dict) or case.get("ok") is not True or not _stimulus_complete(case):
        return False
    evidence = case.get("gate_equivalence")
    return (isinstance(evidence, dict) and evidence.get("status") == "passed"
            and evidence.get("vectors_sha256") == case["stimulus"]["vectors_sha256"]
            and type(evidence.get("samples_rtl")) is int
            and evidence["samples_rtl"] == case["stimulus"]["samples"]
            and all(type(evidence.get(key)) is int and evidence[key] == evidence["samples_rtl"]
                    for key in ("samples_gate", "compared", "expected_samples"))
            and "first_difference" in evidence and evidence["first_difference"] is None)


def handoff(command_input: CommandInput, context: CommandContext) -> CommandResult:
    assert isinstance(command_input, HandoffInput)
    return with_workspace_lock(context.workspace_dir, lambda: _handoff(command_input, context))


def _handoff(command_input: HandoffInput, context: CommandContext) -> CommandResult:
    from fecompiler.cli.commands import _inspect_staleness, _target_cmd

    destination = _destination(command_input, context)
    try:
        workspace = load_existing_workspace(context.workspace_dir)
        if workspace is None:
            return _reject_handoff(context, destination, error_record(
                "workspace_not_found", workspace=context.workspace_dir,
                remediation_cmd=invoked("ecc-fe run"),
            ))
        flow = read_workspace_object(Path(workspace["flow_path"]))
        parameters = read_workspace_object(Path(workspace["parameters_path"]))
    except (OSError, TypeError, ValueError) as error:
        return _reject_handoff(context, destination, failure_record(
            "workspace_unreadable", error, workspace=context.workspace_dir,
        ))

    parent = enclosing_project(context.workspace_dir) if context.workspace_mode else None
    try:
        config = load_project_config(parent or context.config_dir)
    except (OSError, ValueError, TypeError) as error:
        return _reject_handoff(context, destination, failure_record("invalid_project_config", error))
    policy = config.handoff if config else {}
    raw_steps = flow.get("steps")
    problem = flow_evidence_problem(workspace, raw_steps)
    stale, checked = _inspect_staleness(workspace, raw_steps) if not problem else ({}, False)
    steps = _flow_records(workspace, flow, stale)
    blockers = [
        {"step": step["step"], "reason": reason}
        for step in steps
        if (reason := _blocker(step)) is not None
    ]
    rtl = parameters.get("frontend_design_kind") == GENERIC_RTL
    selected = rtl and str(parameters.get("testbench_case") or "").strip()
    generated = (parameters.get("testbench_stimulus") or "off") != "off"
    reference = parameters.get("testbench_reference") or "off"
    gate = str(parameters.get("testbench_gate") or "").lower() in {"true", "1", "yes", "on"}
    simulated = any(step["step"] == "sim" for step in steps)
    check_report = rtl and not blockers and (has_testbench(parameters) or simulated)
    if selected:
        blockers.append({"step": "sim", "reason": "diagnostic testbench.case selection, run the full suite"})
    elif problem or not checked:
        blockers.append({"step": "flow", "reason": problem or "could not verify step inputs or outputs"})
    elif check_report:
        report = step_directory(context.workspace_dir, "sim") / "report"
        try:
            cases = _passing_cases(report, require_testbench=True)["cases"]
        except (OSError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as error:
            blockers.append({"step": "sim", "reason": f"verification results unavailable: {error}"})
        except ValueError as error:
            blockers.append({"step": "sim", "reason": str(error)})
        else:
            if generated and not all(_stimulus_complete(case) for case in cases):
                blockers.append({"step": "sim", "reason": "stimulus samples incomplete"})
            if reference != "off" or parameters.get("testbench_expected"):
                if reference == "off" or not all(_reference_passed(case, reference) for case in cases):
                    blockers.append({"step": "sim", "reason": "required reference comparison incomplete"})
            if gate and not all(_gate_passed(case) for case in cases):
                blockers.append({"step": "sim", "reason": "required RTL-to-gate comparison incomplete"})
    partial = None if blockers else _partial_suite_blocker(tool_config(workspace), steps)
    if partial is not None:
        blockers.append(partial)
    evidence = {}
    if (policy or not rtl) and not blockers:
        policy_context = replace(context, workspace_mode=False, project_dir=parent) if parent else context
        evidence = _check_policy(policy, policy_context, workspace, flow.get("steps", []))
        blockers.extend({"step": "sim", "reason": reason} for reason in evidence["failures"])
    strict = bool(policy.get("require_strict"))
    require_check = policy.get("require_standalone") or strict
    skipped_required = require_check and not command_input.check
    if skipped_required:
        blockers.append({"step": "handoff", "reason": "standalone elaboration required: --no-check"})
    if blockers and not command_input.allow_incomplete:
        advice = (
            {
                "reason": "the CPU passed a selection of its test suite, not all of it",
                # A project run keeps the settings it was created with.
                **(
                    {
                        "remediation_cmd": invoked("ecc-fe param set sim.cases all"),
                        "then_cmd": invoked("ecc-fe run"),
                    }
                    if context.workspace_mode
                    else {
                        "new_run_cmd": invoked(
                            "ecc-fe run --run-id <new-run> --set sim.cases=all"
                        ),
                        "then_cmd": invoked("ecc-fe handoff --run-id <new-run>"),
                    }
                ),
            }
            if partial is not None
            else {
                "reason": "every step must have succeeded on the current inputs",
                "remediation_cmd": _target_cmd("ecc-fe run --resume", context),
            }
        )
        if problem and flow_step_problem(raw_steps):
            advice = {
                "reason": "restore home/flow.json from a consistent backup or start a new run",
                "path": workspace["flow_path"],
            }
        elif evidence or skipped_required:
            advice = {
                "reason": "project handoff requirements unmet",
                "policy": policy,
                "evidence": evidence,
            }
        elif selected:
            advice = {
                "reason": "a diagnostic case selection cannot establish full verification",
                "remediation_cmd": invoked("ecc-fe param unset testbench.case"),
                "then_cmd": invoked(
                    "ecc-fe run --from sim" if context.workspace_mode else "ecc-fe run --run-id <new-run>"
                ),
            }
        elif check_report and checked:
            advice["remediation_cmd"] = _target_cmd("ecc-fe run --from sim", context)
        return _not_ready(context, destination, blockers, advice)

    try:
        design_inputs = _design_inputs(parameters)
    except (OSError, ValueError) as error:
        return _reject_handoff(context, destination, failure_record(
            "handoff_inputs_unavailable", error, workspace=context.workspace_dir,
        ))
    top = _top_module(parameters, design_inputs)
    clock = _design_clock(parameters, design_inputs, top, named=command_input.clock)
    if clock.problem is not None:
        return _reject_handoff(context, destination, _clock_problem(clock, top))

    constraints = _constraints_file(command_input, workspace)
    if constraints is not None and not constraints.is_file():
        return _reject_handoff(context, destination, error_record(
            "handoff_sdc_not_found",
            path=str(constraints),
            reason="named by --sdc" if command_input.sdc else "named by design.sdc of this run",
        ))

    if constraints is not None and (
        (command_input.bundle and constraints.is_relative_to(destination / "rtl"))
        or constraints in (destination / FILELIST_NAME, destination / MANIFEST_NAME, destination / "standalone_check.log")
    ):
        return _reject_handoff(context, destination, error_record(
            "handoff_inputs_unavailable", path=str(constraints),
            reason="The timing input overlaps files rebuilt during export. Choose another --output directory.",
        ))

    try:
        design = _design(parameters, workspace, design_inputs, top, clock)
    except ValueError as error:
        return _reject_handoff(context, destination, failure_record(
            "handoff_inputs_unavailable", error, workspace=context.workspace_dir,
        ))
    tools = _tools(steps, parameters, flow)
    require_approvals = bool(policy.get("require_approvals"))
    snapshot = None
    if not blockers:
        try:
            snapshot = _export_snapshot(design_inputs, design, constraints, tools, require_approvals)
        except (OSError, ValueError) as error:
            return _reject_handoff(context, destination, failure_record(
                "handoff_inputs_unavailable", error, workspace=context.workspace_dir,
            ))
    if config and require_approvals and snapshot:
        try:
            if design_inputs["unresolved_includes"]:
                raise ValueError("unresolved includes cannot establish approval scope")
            audit = check_approvals(config.path.parent, workspace, flow["steps"], policy, snapshot)
        except (OSError, ValueError, KeyError, TypeError) as error:
            audit = {"failures": [f"approval inputs: {error}"]}
        evidence["approvals"] = audit
        evidence["failures"].extend(audit["failures"])
        blockers.extend({"step": "handoff", "reason": reason} for reason in audit["failures"])
        if blockers and not command_input.allow_incomplete:
            return _not_ready(context, destination, blockers, {
                "reason": "project approvals required", "policy": policy, "evidence": evidence,
            })

    try:
        destination.mkdir(parents=True, exist_ok=True)
        previous_sdc = _previous_constraints(destination, context.workspace_dir)
        # A manifest from an earlier call must not outlive a failed one.
        (destination / MANIFEST_NAME).unlink(missing_ok=True)
        if command_input.bundle:
            rtl = _bundle(design_inputs, destination)
        else:
            rtl = dict(snapshot["rtl"]) if snapshot else _reference(design_inputs)
        (destination / FILELIST_NAME).write_text(
            _filelist_text(rtl, design["parameters"]), encoding="utf-8"
        )
        rtl["filelist"] = FILELIST_NAME
        handed_constraints = {
            "sdc": _handed_off_constraints(
                constraints, destination, bundle=command_input.bundle, previous=previous_sdc,
            )
        }
        if not command_input.check:
            check = {"status": "skipped", "reason": "--no-check"}
        elif strict or clock.source == "none":
            # ECC removes its default timing clock for an explicitly clockless
            # design. Check that claim against the exported RTL before import.
            with TemporaryDirectory(prefix="ecc-fe-clock-") as scratch:
                ast = Path(scratch).resolve() / "design.json"
                check = _standalone_check(rtl, design, destination, ast=ast)
                if check["status"] == "pass":
                    try:
                        _verify_clock(ast, design)
                    except DiscoveryError as error:
                        reason = f"clock verification failed ({error.code}): {error}"
                        blockers.append({"step": "handoff", "reason": reason})
                        if not command_input.allow_incomplete:
                            return _not_ready(context, destination, blockers, {"reason": reason})
        else:
            check = _standalone_check(rtl, design, destination)
        if require_check and command_input.check and check["status"] == "skipped":
            reason = f"standalone elaboration required: {check['reason']}"
            if not command_input.allow_incomplete:
                return CommandResult.err([error_record("handoff_not_ready", reason=reason)])
            blockers.append({"step": "handoff", "reason": reason})
        if check["status"] == "fail" and not command_input.allow_incomplete:
            return CommandResult.err(
                [
                    error_record(
                        "handoff_design_incomplete",
                        path=str(destination),
                        reason="the design as described does not elaborate on its own",
                        top=design["top"],
                        errors=check.get("errors"),
                        log=check.get("log"),
                        override="--allow-incomplete",
                    )
                ]
            )
        if check["status"] == "fail":
            blockers.append({"step": "handoff", "reason": "standalone elaboration failed"})
        sdc = handed_constraints["sdc"]
        timing_issues = timing_notes(destination / sdc["path"], design, inputs=clock.inputs) if sdc else []
        if snapshot and not blockers:
            # The workspace lock cannot prevent an editor changing external RTL
            # or a file in the bundle during copying or standalone elaboration.
            stale, checked = _inspect_staleness(workspace, raw_steps)
            try:
                matches = _matches_snapshot(
                    snapshot, destination, rtl, handed_constraints["sdc"], require_approvals,
                )
            except (OSError, ValueError):
                matches = False
            if stale or not checked or not matches:
                return CommandResult.err([error_record(
                    "handoff_not_ready", reason="inputs changed during export or could not be verified",
                    remediation_cmd=_target_cmd("ecc-fe run --resume", context),
                )])
        manifest = {
            "schema_version": HANDOFF_SCHEMA_VERSION,
            "kind": HANDOFF_KIND,
            "generator": {"name": "ecc-fe", "version": ecc_fe_version()},
            "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "source": {
                "project": None if context.workspace_mode else context.project_dir,
                "run": None if context.workspace_mode else (context.run_id or "default"),
                "workspace": context.workspace_dir,
            },
            "design": design,
            # Added within schema version 1; `design.sdc` stays null there.
            "constraints": handed_constraints,
            "rtl": rtl,
            "standalone_check": check,
            "excluded": design_inputs["excluded"],
            "flow": {
                "status": "incomplete" if blockers else "complete",
                "state": flow_state(
                    [str(step["state"]) for step in steps], running=False
                ),
                "blockers": blockers,
                "steps": steps,
                "lint": _lint_conclusion(Path(context.workspace_dir)),
            },
            "tools": tools,
            "conventions": {
                "frontend_defines": list(FRONTEND_DEFINES),
                "default_timescale": FRONTEND_TIMESCALE,
            },
        }
        if policy:
            manifest["flow"]["handoff_policy"] = {"requirements": policy, "evidence": evidence}
        if config and require_approvals and snapshot and not blockers:
            # The ledger, merged runs and external reports can change while
            # elaboration runs. Even an unchanged grant can expire meanwhile.
            try:
                current = load_project_config(str(config.path.parent))
                if current is None or current.handoff != policy:
                    raise ValueError("handoff policy changed")
                verified = check_approvals(config.path.parent, workspace, flow["steps"], policy, snapshot)
                if verified["failures"] or verified != evidence["approvals"]:
                    raise ValueError("; ".join(verified["failures"]) or "approval evidence changed")
            except (OSError, ValueError, KeyError, TypeError) as error:
                return CommandResult.err([error_record(
                    "handoff_not_ready", reason=f"approval recheck failed during export: {error}",
                    remediation_cmd=_target_cmd("ecc-fe handoff", context),
                )])
        path = destination / MANIFEST_NAME
        atomic_write_json(path, manifest)
    except OSError as error:
        return CommandResult.err(
            [failure_record("handoff_write_failed", error, path=str(destination))]
        )
    return CommandResult.ok(
        [
            *_setting_notes(context),
            *_clock_notes(clock, top),
            *timing_issues,
            {
                "kind": "handoff",
                "status": manifest["flow"]["status"],
                "path": str(path),
                "filelist": str(destination / FILELIST_NAME),
                "bundled": bool(command_input.bundle),
                "top": manifest["design"]["top"],
                "clock_port": clock.port,
                "clock_port_source": clock.source,
                "rtl_files": len(rtl["files"]),
                "headers": len(rtl["headers"]),
                "unresolved_includes": len(rtl["unresolved_includes"]),
                "standalone_check": check["status"],
                "sdc": (handed_constraints["sdc"] or {}).get("path"),
                "view_cmd": f"cat {shlex.quote(str(path))}",
            }
        ]
    )


# ── readiness ─────────────────────────────────────────────────────────────────


def _not_ready(
    context: CommandContext, destination: Path, blockers: list, advice: dict,
) -> CommandResult:
    return _reject_handoff(context, destination, error_record(
        "handoff_not_ready", workspace=context.workspace_dir, blockers=blockers,
        override="--allow-incomplete", **advice,
    ))


def _reject_handoff(context: CommandContext, destination: Path, record: dict) -> CommandResult:
    try:
        _retire_previous_manifest(destination, context.workspace_dir)
    except (OSError, TypeError, ValueError) as error:
        return CommandResult.err([failure_record("handoff_write_failed", error, path=str(destination))])
    return CommandResult.err([record])


def _retire_previous_manifest(destination: Path, workspace: str) -> None:
    """Invalidate only this workspace's previous manifest when its checks fail."""
    path = destination / MANIFEST_NAME
    if not path.is_file() or path.is_symlink():
        return
    previous = read_json_object(path)
    source = previous.get("source")
    if (
        previous.get("kind") == HANDOFF_KIND
        and isinstance(source, dict) and source.get("workspace") == workspace
    ):
        path.unlink(missing_ok=True)


def _check_policy(policy: dict, context: CommandContext, workspace: dict, steps: list[dict]) -> dict:
    if "min_line" in policy or "min_toggle" in policy or policy.get("merge_runs"):
        options = ReportCoverageInput(
            workspace=context.workspace_dir, output_mode=context.output_mode,
            min_line=policy.get("min_line"), min_toggle=policy.get("min_toggle"),
            merge_runs=tuple(policy.get("merge_runs", [])),
            fail_on_regression=policy.get("fail_on_regression", False),
        )
        result = coverage_history(options, context, policy=policy)
        summary = result.records[0]
        if summary["kind"] == "error":
            reason = summary.get("message") or summary.get("reason") or summary["error"]
            return {"failures": [f"coverage for {summary.get('run', 'project')}: {reason}"]}
        return {**summary, "trend": list(result.records[1:])}
    if (
        workspace.get("frontend_design_kind") != GENERIC_RTL
        or policy.get("required_cases") or policy.get("require_strict") or policy.get("require_difftest")
        or policy.get("require_plan") or not policy.get("allow_waivers", True)
    ):
        try:
            return {"failures": [], **check_verification(workspace, steps, policy)}
        except (OSError, KeyError, TypeError, ValueError) as error:
            return {"failures": [f"verification: {error}"]}
    return {"failures": []}


def _flow_records(workspace: dict[str, Any], flow: dict[str, Any], stale: dict) -> list[dict[str, Any]]:
    raw_steps = flow.get("steps", [])
    records: list[dict[str, Any]] = []
    for step in raw_steps if isinstance(raw_steps, list) else []:
        if not isinstance(step, dict):
            continue
        name = str(step.get("name", ""))
        provenance = step.get("provenance") if isinstance(step.get("provenance"), dict) else {}
        summary = _qor_summary(Path(str(workspace["directory"])), name)
        score = summary.get("score") if isinstance(summary.get("score"), dict) else {}
        records.append(
            {
                "step": name,
                "tool": str(step.get("tool", "")),
                "state": normalize_state(step.get("state")),
                "stale": name in stale,
                "stale_reason": stale.get(name),
                "quality": summary.get("quality_status"),
                "score": score.get("value"),
                "signature": provenance.get("signature"),
                "input_fingerprint": provenance.get("input_fingerprint"),
                "finished_at": provenance.get("finished_at"),
            }
        )
    return records


def _blocker(step: dict[str, Any]) -> str | None:
    state = str(step["state"])
    if state in FAILED_STATES:
        return "failed"
    if state != "success":
        return f"not finished ({state})"
    if step["stale"]:
        return f"stale: {step['stale_reason']}"
    return None


def _partial_suite_blocker(
    parameters: dict[str, Any], steps: list[dict[str, Any]]
) -> dict[str, str] | None:
    """What stands in the way when a CPU was simulated on part of its suite.

    A run simulates a quick selection of the CPU test suite unless it is set
    to run all of it (``sim.cases``). The selection says little about the
    CPU, so it is not what a design is handed off on. A design with its own
    testbench has no suite to complete.
    """
    if str(parameters.get("frontend_design_kind", "")).strip() == "generic_rtl":
        return None
    if not any(step["step"] == "sim" for step in steps):
        return {"step": "sim", "reason": "CPU simulation step missing from flow"}
    if has_testbench(parameters):
        return {"step": "sim", "reason": "CPU verification requires the SoC harness without testbench.*"}
    if parameters.get("sim_build_all_programs") is True or parameters.get("sim_all_tests") is True:
        return None
    return {"step": "sim", "reason": "ran a selection of the CPU test suite, not all of it"}


def _qor_summary(workspace: Path, step: str) -> dict[str, Any]:
    try:
        return read_json_object(step_directory(workspace, step) / "analysis" / "qor_summary.json")
    except (OSError, TypeError, ValueError, KeyError):
        return {}


def _lint_conclusion(workspace: Path) -> dict[str, Any] | None:
    try:
        summary = read_json_object(
            step_directory(workspace, "lint") / "report" / "lint_summary.json"
        )
    except (OSError, TypeError, ValueError, KeyError):
        return None
    counts = summary.get("summary") if isinstance(summary.get("summary"), dict) else {}
    baseline = summary.get("baseline") if isinstance(summary.get("baseline"), dict) else {}
    return {
        "status": summary.get("status"),
        "errors": counts.get("errors"),
        "warnings": counts.get("warnings"),
        "actionable_diagnostics": counts.get("actionable_diagnostics"),
        "baseline_gate": baseline.get("gate", "off"),
        "new_warnings": baseline.get("new", 0),
    }


def _tools(steps: list[dict[str, Any]], parameters: dict[str, Any], flow: dict) -> dict[str, Any]:
    from fecompiler.cli.commands import _tool_version

    used = {step["step"] for step in steps}
    raw_steps = flow.get("steps")
    for step in raw_steps if isinstance(raw_steps, list) else []:
        if isinstance(step, dict) and step.get("name") == "sim":
            provenance = step.get("provenance")
            config = provenance.get("configuration") if isinstance(provenance, dict) else None
            programs = config.get("testbench_suite:tools") if isinstance(config, dict) else None
            allowed = ("verilator", "iverilog", "vvp", "cocotb-config", "yosys", "sby")
            if isinstance(programs, list) and programs and all(name in allowed for name in programs):
                parameters = {**parameters, "testbench_suite:tools": programs}

    def describe(name: str, path: str | None) -> dict[str, Any]:
        return {
            "path": str(Path(path).resolve()) if path else None,
            "version": _tool_version(path, name) if path else None,
        }

    tools: dict[str, Any] = {}
    for definition in step_definitions():
        if definition.name not in used:
            continue
        for name in definition.executables_for(parameters):
            if name not in tools:
                tools[name] = describe(name, tool_executable(name))
            if definition.name == "sim" and name == "verilator":
                commands = build_commands(tools[name]["path"])
                tools[name]["build_tools"] = {
                    key: describe(key, shutil.which(commands[key])) for key in ("cxx", "make")
                }
    return tools


# ── what is handed off ────────────────────────────────────────────────────────


def _scope_files(parsed: Filelist, headers: list[Path]) -> set[Path]:
    files = set(parsed.files).union(headers)
    for directory in parsed.libdirs:
        if directory.is_dir():
            files.update(path.resolve() for path in library_files(directory, parsed.libexts))
    return files


def _check_cpu_scope(
    parameters: dict[str, Any], cpu: Filelist, soc: Filelist,
    headers: list[Path],
) -> None:
    """Do not let the simulation harness become a CPU input, even via -y or includes."""
    harness_top = str(parameters.get("soc_wrapper_top") or "").strip() or "ecos_sim_top"
    if user_top_module(parameters) == harness_top:
        raise ValueError(f"CPU top must not be the SoC simulation top: {harness_top}")
    missing = (*soc.missing, *soc.missing_incdirs)
    if missing or not soc.sources:
        raise ValueError(f"cannot verify SoC filelist: {missing[0] if missing else soc.path}")

    # Filelist entries and include targets are already resolved. A library
    # search, however, can also pick up a symlink to an environment file.
    soc_dirs = include_dirs(soc)
    soc_headers, _ = _collect_headers(soc, soc_dirs, scope_only=True)
    harness = _scope_files(soc, soc_headers)
    overlap = sorted(_scope_files(cpu, headers) & harness)
    if overlap:
        raise ValueError("CPU inputs also used by the SoC simulation harness: "
                         + ", ".join(map(str, overlap)))


def _design_inputs(parameters: dict[str, Any]) -> dict[str, Any]:
    """Collect the user's design from the filelist it was created with.

    A CPU project hands off the CPU filelist; the SoC harness around it is a
    simulation environment and must stay separate. An RTL project hands off its
    one filelist.
    """
    is_cpu = str(parameters.get("frontend_design_kind", "")).strip() != "generic_rtl"
    cpu_filelist = str(parameters.get("cpu_filelist", "") or "").strip()
    soc_filelist = str(parameters.get("soc_filelist", "") or "").strip()
    source = str(parameters.get("input_filelist", "") or "").strip()
    if is_cpu and cpu_filelist:
        source = cpu_filelist
    origin = str(parameters.get("origin_verilog", "") or "").strip()
    if is_cpu and not cpu_filelist and (source or soc_filelist):
        # A CPU workspace points input_filelist at the merged CPU+SoC list.
        raise ValueError("this workspace has no CPU filelist to hand off")
    if source:
        parsed = parse_filelist(source)
        if not parsed.filelists:
            raise ValueError(f"filelist not found: {parsed.path}")
        if parsed.missing:
            raise ValueError(
                "files listed in the filelist were not found: "
                + ", ".join(str(path) for path in parsed.missing)
            )
    elif origin and Path(origin).is_file():
        path = Path(origin).resolve()
        parsed = Filelist(
            path=path, filelists=(), files=(path,), missing=(), incdirs=(), defines=()
        )
    else:
        raise ValueError("the workspace records no RTL input")
    if not parsed.sources:
        raise ValueError("the filelist lists no .v or .sv source file")

    incdirs = include_dirs(parsed)
    headers, unresolved = _collect_headers(parsed, incdirs)
    excluded: dict[str, Any] = {}
    if is_cpu and soc_filelist:
        soc = parse_filelist(soc_filelist)
        _check_cpu_scope(parameters, parsed, soc, headers)
        excluded["soc_harness"] = {
            "filelist": soc_filelist,
            "rtl_files": len(soc.sources),
            "reason": "simulation environment of a CPU project, not part of the design",
        }
    return {
        "is_cpu": is_cpu,
        "source_filelist": source or None,
        "sources": list(parsed.sources),
        "headers": headers,
        "incdirs": incdirs,
        "libdirs": list(parsed.libdirs),
        "libexts": list(parsed.libexts),
        "defines": list(parsed.defines),
        "unresolved_includes": unresolved,
        "not_passed_on": list(parsed.unsupported),
        "excluded": excluded,
    }


def _collect_headers(
    parsed: Filelist, incdirs: list[Path], *, scope_only: bool = False,
) -> tuple[list[Path], list[dict[str, str]]]:
    # Library files stay searchable by name, but their includes travel too.
    files = [*parsed.sources, *parsed.headers]
    for directory in parsed.libdirs:
        if directory.is_dir():
            files.extend(library_files(directory, parsed.libexts))
    lookups: list[tuple[Path, str, Path]] = []
    dynamic: set[Path] = set()
    headers, unresolved = _include_closure(
        files, incdirs, scope_only=scope_only, lookups=lookups, dynamic=dynamic,
    )
    headers = list(dict.fromkeys([*parsed.headers, *headers]))
    if dynamic:
        try:
            active = dynamic_headers(
                parsed, headers, incdirs, tool_executable("slang"), FRONTEND_DEFINES, scope_only=scope_only,
            )
        except ValueError as error:
            raise ValueError(f"checking include directives in {', '.join(map(str, sorted(dynamic)))}: {error}") from error
        headers = list(dict.fromkeys([*headers, *active]))
    if lookups and not scope_only:
        _check_include_layout(parsed, headers, incdirs, lookups)
    return headers, unresolved


def _check_include_layout(
    parsed: Filelist, headers: list[Path], incdirs: list[Path], lookups: list[tuple[Path, str, Path]],
) -> None:
    base = export_root(parsed, headers, incdirs)
    for source, name, match in lookups:
        target = match.resolve()
        if (
            Path(name).is_absolute() or not match.is_relative_to(base)
            or Path(os.path.normpath(match.relative_to(base))) != target.relative_to(base)
        ):
            raise ValueError(
                f"include {name!r} in {source} cannot be relocated with {target}. "
                "Use a relative path to the actual header or add its directory to +incdir and rerun."
            )


def _include_closure(
    files: list[Path], incdirs: list[Path], *, scope_only: bool = False,
    lookups: list[tuple[Path, str, Path]] | None = None,
    dynamic: set[Path] | None = None,
) -> tuple[list[Path], list[dict[str, str]]]:
    """Follow `include directives to every header the design reads."""
    found: dict[Path, None] = {}
    unresolved: list[dict[str, str]] = []
    pending = list(files)
    visited: set[Path] = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        try:
            text = current.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for name in include_names(text):
            if name is None:
                if dynamic is not None:
                    dynamic.add(current)
                continue
            matches = include_matches(name, current.parent, incdirs)
            targets = tuple(dict.fromkeys(path.resolve() for path in matches))
            if lookups is not None:
                lookups.extend((current, name, path) for path in matches)
            if not targets:
                unresolved.append({"include": name, "from": str(current)})
            # For CPU/SoC overlap checks, include both possible dependencies
            # without requiring the excluded simulation harness to be portable.
            if len(targets) > 1 and not scope_only:
                raise ValueError(
                    f"ambiguous include {name!r} in {current}: local {targets[0]} "
                    f"differs from the first include path match {targets[1]}. "
                    "Use a unique include path or adjust +incdir order and rerun the flow."
                )
            for target in targets:
                if target not in visited:
                    found[target] = None
                    pending.append(target)
    return list(found), unresolved


def _top_module(parameters: dict[str, Any], inputs: dict[str, Any]) -> str:
    return user_top_module(
        {**parameters, "frontend_design_kind": "cpu_core" if inputs["is_cpu"] else GENERIC_RTL}
    )


def _design(
    parameters: dict[str, Any],
    workspace: dict[str, Any],
    inputs: dict[str, Any],
    top: str,
    clock: ClockPort,
) -> dict[str, Any]:
    frequency = parameters.get("Frequency max [MHz]")
    try:
        frequency = float(frequency) if frequency not in (None, "") else None
    except (TypeError, ValueError):
        frequency = None
    return {
        "name": str(parameters.get("Design", "") or ""),
        "kind": "cpu" if inputs["is_cpu"] else "rtl",
        "top": top,
        "clock_port": clock.port,
        # "parameter": named for the design; "detected": the top's only
        # clock-named input; "none": the design has no clock; None: not
        # known, the consumer must be told.
        "clock_port_source": clock.source,
        "frequency_mhz": frequency,
        "parameters": design_parameter_overrides(workspace),
        # Always null in schema version 1; see the manifest's `constraints`.
        "sdc": None,
    }


def _constraints_file(command_input: HandoffInput, workspace: dict[str, Any]) -> Path | None:
    """The SDC to hand off: the one given now, else the run's ``design.sdc``."""
    if command_input.sdc:
        return Path(command_input.sdc).expanduser().resolve()
    configured = config_text(workspace, "design_sdc").strip()
    return resolve_config_path(workspace, configured) if configured else None


def _previous_constraints(destination: Path, workspace: str) -> dict | None:
    """Identify only a direct bundled copy from this workspace before retiring its manifest."""
    path = destination / MANIFEST_NAME
    if not path.is_file() or path.is_symlink():
        return None
    try:
        manifest = read_json_object(path)
    except (ValueError, TypeError, RecursionError):
        return None
    source, rtl, constraints = (manifest.get(key) for key in ("source", "rtl", "constraints"))
    if (manifest.get("kind") != HANDOFF_KIND or not isinstance(source, dict)
            or source.get("workspace") != workspace or not isinstance(rtl, dict)
            or rtl.get("bundled") is not True or not isinstance(constraints, dict)):
        return None
    sdc = constraints.get("sdc")
    if (isinstance(sdc, dict) and isinstance(sdc.get("path"), str)
            and "\x00" not in sdc["path"] and Path(sdc["path"]).parent == Path(CONSTRAINTS_DIR)):
        return sdc
    return None


def _handed_off_constraints(
    constraints: Path | None, destination: Path, *, bundle: bool, previous: dict | None,
) -> dict[str, str] | None:
    """Describe the constraints file and pass it on unchanged."""
    directory = destination / CONSTRAINTS_DIR
    if directory.is_symlink():
        raise OSError(f"Cannot manage a linked constraints directory: {directory}")
    if previous:
        old = destination / previous["path"]
        if (old != constraints and not old.is_symlink() and old.is_file()
                and _sha256(old) == previous.get("sha256")):
            old.unlink()
            if not any(directory.iterdir()):
                directory.rmdir()
    if constraints is None:
        return None
    if not bundle:
        return {"path": str(constraints), "sha256": _sha256(constraints)}
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / constraints.name
    index = 0
    while target.exists() or target.is_symlink():
        index += 1
        target = directory / f"ecc-fe-{index}-{constraints.name}"
    with constraints.open("rb") as source, target.open("xb") as output:
        shutil.copyfileobj(source, output)
    shutil.copystat(constraints, target)
    return {"path": target.relative_to(destination).as_posix(), "sha256": _sha256(target)}


@dataclass(frozen=True, slots=True)
class ClockPort:
    """The clock input of a top module, as far as it can be told.

    ``source`` is ``parameter`` (named for the design), ``detected`` (the
    only clock-named input), ``none`` (nothing named and no input has clk or
    clock in its name: the design has no clock) or ``None`` (not known; with
    ``candidates``, because those inputs may be clocks). ``problem`` is set
    instead when no answer may be given: the named port is not an input
    (``clock_port_not_an_input``), or several inputs are named like a clock
    and none is named for the design (``clock_port_ambiguous``).
    """

    port: str | None
    source: str | None
    named: str = ""
    inputs: tuple[str, ...] = ()
    candidates: tuple[str, ...] = ()
    problem: str | None = None


def clock_port_of(
    sources: Sequence[str | Path],
    top: str,
    *,
    named: str = "",
    defines: Sequence[str] = (),
    is_cpu: bool = False,
) -> ClockPort:
    """Tell the clock input of *top*: the named one, else its only clock-named input.

    An RTL design that names no clock and has no input with clk or clock in
    its name has no clock. A CPU always has one, so for a CPU that case stays
    unknown, as it does whenever the ports of *top* cannot be read.
    """
    files = list(sources)
    _, ports = module_port_contract_from_files(
        files, top, defined_macros=macro_names([*FRONTEND_DEFINES, *defines])
    )
    if not ports:
        _, ports = module_port_contract_from_files(files, top)
    inputs = tuple(str(port["name"]) for port in ports if port.get("direction") == "input")
    candidates = tuple(name for name in inputs if _CLOCK_PORT.fullmatch(name))
    named = named.strip()
    if named:
        if ports and named not in inputs:
            return ClockPort(None, None, named, inputs, (), "clock_port_not_an_input")
        return ClockPort(named, "parameter", named, inputs)
    if len(candidates) == 1:
        return ClockPort(candidates[0], "detected", named, inputs, candidates)
    if is_cpu or not ports:
        return ClockPort(None, None, named, inputs)
    if candidates:
        return ClockPort(None, None, named, inputs, candidates, "clock_port_ambiguous")
    possible = tuple(name for name in inputs if _CLOCK_LIKE.search(name))
    if possible:
        return ClockPort(None, None, named, inputs, possible)
    return ClockPort(None, "none", named, inputs)


def _design_clock(
    parameters: dict[str, Any], inputs: dict[str, Any], top: str, *, named: str | None = None
) -> ClockPort:
    """The clock named now, else the design's own; a CPU project's names the harness."""
    if not named:
        # In a CPU project the project clock names the SoC harness's port.
        named = "" if inputs["is_cpu"] else str(parameters.get("Clock", "") or "")
    return clock_port_of(
        inputs["sources"], top, named=named, defines=inputs["defines"], is_cpu=inputs["is_cpu"]
    )


def _clock_problem(clock: ClockPort, top: str) -> dict[str, object]:
    remediation = invoked("ecc-fe handoff --clock <port>")
    if clock.problem == "clock_port_ambiguous":
        return error_record(
            "handoff_clock_port_ambiguous",
            top=top,
            candidates=list(clock.candidates),
            reason="several inputs of the top module look like a clock; name the clock",
            remediation_cmd=remediation,
        )
    return error_record(
        "handoff_clock_port_not_found",
        top=top,
        clock_port=clock.named,
        inputs=list(clock.inputs),
        reason="the clock port named for the design is not an input of its top module",
        remediation_cmd=remediation,
    )


def _setting_notes(context: CommandContext) -> list[dict[str, object]]:
    """Warn when the project's settings changed after the run was created."""
    if context.workspace_mode:
        return []
    try:
        differences = run_setting_differences(
            context.workspace_dir, config_directory=context.config_dir
        )
    except (OSError, TypeError, ValueError):
        return []
    if not differences:
        return []
    run = context.run_id or "default"
    listed = "; ".join(
        f"{item['param']}: run {json.dumps(item['run'])}, "
        f"project {json.dumps(item['project'])}"
        for item in differences
    )
    return [
        {
            "kind": "handoff_issue",
            "severity": "warning",
            "code": "run_settings_differ",
            "message": (
                f"Run {run} keeps the settings it was created with, and the "
                f"project has changed since ({listed}): the manifest carries "
                "the run's values."
            ),
            "settings": differences,
            "remediation_cmd": disclosure_cmd(
                "ecc-fe run --overwrite", project=context.project, run_id=context.run_id
            ),
            "then_cmd": disclosure_cmd(
                "ecc-fe handoff", project=context.project, run_id=context.run_id
            ),
        }
    ]


def _clock_notes(clock: ClockPort, top: str) -> list[dict[str, object]]:
    """Warn when the manifest says there is no clock, or leaves a likely one open."""
    if clock.source == "none":
        code = "no_clock_port"
        message = (
            f"No clock is named and no input of {top} looks like one: "
            "the manifest says the design has no clock."
        )
    elif clock.source is None and clock.candidates:
        code = "clock_port_unknown"
        message = (
            f"No clock is named; {', '.join(clock.candidates)} of {top} may be one: "
            "the manifest leaves the clock open."
        )
    else:
        return []
    return [
        {
            "kind": "handoff_issue",
            "severity": "warning",
            "code": code,
            "message": message,
            "inputs": list(clock.inputs),
            "remediation_cmd": invoked("ecc-fe handoff --clock <port>"),
        }
    ]


# ── output ────────────────────────────────────────────────────────────────────


def _destination(command_input: HandoffInput, context: CommandContext) -> Path:
    if command_input.output_dir:
        return Path(command_input.output_dir).expanduser().resolve()
    if context.workspace_mode:
        return Path(context.workspace_dir) / "handoff"
    return Path(context.project_dir) / "handoff" / (context.run_id or "default")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _reference(inputs: dict[str, Any]) -> dict[str, Any]:
    """Describe the design by absolute paths, where it is."""
    return {
        "bundled": False,
        "root": None,
        "files": [{"path": str(path), "sha256": _sha256(path)} for path in inputs["sources"]],
        "headers": [{"path": str(path), "sha256": _sha256(path)} for path in inputs["headers"]],
        "incdirs": [str(path) for path in inputs["incdirs"]],
        "libdirs": [str(path) for path in inputs["libdirs"]],
        "libexts": inputs["libexts"],
        "defines": inputs["defines"],
        "unresolved_includes": inputs["unresolved_includes"],
        "not_passed_on": inputs["not_passed_on"],
        "source_filelist": inputs["source_filelist"],
    }


def _library_digests(rtl: dict, root: Path, require_approvals: bool) -> list:
    # Preserve search order and file names, but allow a bundle to relocate.
    result = []
    incdirs = [root / directory for directory in rtl["incdirs"]]
    for directory in rtl["libdirs"]:
        path = root / directory
        files = library_files(path, rtl["libexts"]) if require_approvals or path.is_dir() else []
        headers, unresolved = _include_closure(files, incdirs)
        if unresolved and require_approvals:
            raise ValueError("unresolved library includes cannot establish approval scope")
        result.append([(path.name, _sha256(path)) for path in [*files, *headers]])
    return result


def _export_snapshot(
    inputs: dict, design: dict, constraints: Path | None, tools: dict, require_approvals: bool,
) -> dict:
    """Bind the actual export, including choices made after the flow ran."""
    return {
        **design, "rtl": _reference(inputs), "tools": tools, "ecc_fe": ecc_fe_version(),
        "libraries": _library_digests(inputs, Path(), require_approvals),
        "sdc": _sha256(constraints) if constraints else None,
    }


def _matches_snapshot(
    snapshot: dict, destination: Path, rtl: dict, sdc: dict | None, require_approvals: bool,
) -> bool:
    expected = _filelist_text(rtl, snapshot["parameters"])
    if (destination / FILELIST_NAME).read_text(encoding="utf-8") != expected:
        return False
    if (sdc or {}).get("sha256") != snapshot["sdc"]:
        return False
    if sdc and _sha256(destination / sdc["path"]) != snapshot["sdc"]:
        return False
    for key in ("files", "headers"):
        for source, exported in zip(snapshot["rtl"][key], rtl[key], strict=True):
            if (exported["sha256"] != source["sha256"]
                    or _sha256(destination / exported["path"]) != source["sha256"]):
                return False
    return _library_digests(rtl, destination, require_approvals) == snapshot["libraries"]


def _bundle(inputs: dict[str, Any], destination: Path) -> dict[str, Any]:
    """Copy the design below ``rtl/`` and describe it by relative paths.

    The layout below the common directory of all inputs is kept, so files
    with the same name do not collide and relative includes keep working.
    """
    everything = [*inputs["sources"], *inputs["headers"], *inputs["incdirs"], *inputs["libdirs"]]
    common = Path(os.path.commonpath([str(path) for path in everything]))
    if common.is_file():
        common = common.parent
    root = destination / "rtl"
    if root.exists():
        shutil.rmtree(root)

    def placed(path: Path) -> str:
        relative = path.relative_to(common)
        return (Path("rtl") / relative).as_posix() if str(relative) != "." else "rtl"

    def copy(path: Path) -> dict[str, str]:
        target = destination / placed(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        return {"path": placed(path), "sha256": _sha256(target)}

    root.mkdir(parents=True)
    files = [copy(path) for path in inputs["sources"]]
    headers = [copy(path) for path in inputs["headers"]]
    for directory in inputs["libdirs"]:
        # A library directory is searched by module name: take its RTL along.
        if directory.is_dir():
            for candidate in library_files(directory, inputs["libexts"]):
                copy(candidate)
    for directory in (*inputs["incdirs"], *inputs["libdirs"]):
        (destination / placed(directory)).mkdir(parents=True, exist_ok=True)
    return {
        "bundled": True,
        "root": "rtl",
        "files": files,
        "headers": headers,
        "incdirs": [placed(path) for path in inputs["incdirs"]],
        "libdirs": [placed(path) for path in inputs["libdirs"]],
        "libexts": inputs["libexts"],
        "defines": inputs["defines"],
        "unresolved_includes": inputs["unresolved_includes"],
        "not_passed_on": inputs["not_passed_on"],
        "source_filelist": inputs["source_filelist"],
    }


def _verify_clock(ast: Path, design: dict) -> None:
    port = design["clock_port"]
    if design["clock_port_source"] is None:
        raise DiscoveryError("clock_port_unknown", "Specify the primary clock with --clock.", "clock")
    read_interface(ast, design["top"], port, verify_clock=True)


def _standalone_check(
    rtl: dict[str, Any], design: dict[str, Any], destination: Path, *, ast: Path | None = None,
) -> dict[str, Any]:
    """Elaborate exactly what the manifest describes, and nothing else.

    Inside a flow the design is compiled together with its surroundings and
    with include directories the frontend adds by itself. This compiles it
    from the manifest alone, the way a consumer will.
    """
    slang = tool_executable("slang")
    if not slang:
        return {"status": "skipped", "reason": "slang is not installed"}
    command = [
        slang,
        "--top", str(design["top"]),
        "--allow-use-before-declare",
        "--timescale", FRONTEND_TIMESCALE,
    ]
    if ast is not None:
        command.extend(["--ast-json", str(ast), "--ast-json-detailed-types"])
    for define in (*FRONTEND_DEFINES, *rtl["defines"]):
        command.extend(["-D", str(define)])
    for incdir in rtl["incdirs"]:
        command.extend(["-I", str(incdir)])
    for libdir in rtl["libdirs"]:
        command.extend(["-y", str(libdir)])
    for extension in rtl["libexts"]:
        command.extend(["-Y", str(extension)])
    for override in design["parameters"]:
        command.extend(["-G", str(override)])
    command.extend(str(entry["path"]) for entry in rtl["files"])
    log_path = destination / "standalone_check.log"
    try:
        result = subprocess.run(
            command,
            cwd=destination,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"status": "skipped", "reason": f"slang could not be run: {error}"}
    output = (result.stdout or "") + (result.stderr or "")
    log_path.write_text(output, encoding="utf-8")
    errors = len(re.findall(r"(?m): error: ", output))
    return {
        "status": "pass" if result.returncode == 0 else "fail",
        "tool": "slang",
        "errors": errors,
        "log": log_path.name,
        "defines": [*FRONTEND_DEFINES, *rtl["defines"]],
    }


def _filelist_text(rtl: dict[str, Any], parameters: list[str]) -> str:
    """Render the design as a filelist; paths are relative to it when bundled."""
    lines = ["# Generated by ecc-fe handoff. Paths are "
             + ("relative to this file." if rtl["bundled"] else "absolute.")]
    lines.extend(f"+incdir+{path}" for path in rtl["incdirs"])
    lines.extend(f"+define+{define}" for define in rtl["defines"])
    lines.extend(f"-y {path}" for path in rtl["libdirs"])
    if rtl["libexts"]:
        lines.append("+libext+" + "+".join(rtl["libexts"]))
    for override in parameters:
        # Slang and Verilator both accept the joined form. Protect SV
        # apostrophes and quoted strings from the command file tokenizer.
        option = f"-G{override}"
        if not re.fullmatch(r"[\w=.+-]+", option):
            option = json.dumps(option, ensure_ascii=False)
        lines.append(option)
    lines.extend(entry["path"] for entry in rtl["files"])
    return "\n".join(lines) + "\n"
