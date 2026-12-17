"""Simulate an RTL design with a supplied or generated testbench.

Verilator builds the default SystemVerilog cases. Four-state cases use
Icarus Verilog and a clocked monitor. Each simulation passes
when it exits with status 0, prints nothing that matches ``testbench.fail_pattern``
and, when ``testbench.pass_pattern`` is set, prints something that matches it.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fecompiler.allflow.steps import step_directory
from fecompiler.data.workspace import WorkspaceStep
from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, stop_session, tool_timeout
from fecompiler.tools.common.filelist import RTL_HEADER_SUFFIXES
from fecompiler.tools.common.rtl_inputs import (
    defines,
    rtl_files,
    verilator_define_args,
    verilator_incdir_args,
    verilator_library_args,
)
from fecompiler.tools.common.sv_module import (
    macro_names,
    module_definitions,
    module_parameter_names,
)
from fecompiler.tools.common.tool_config import (
    PATTERN_OFF,
    TESTBENCH_DEFAULT_FAIL_PATTERN,
    config_list,
    config_paths,
    config_text,
    design_parameter_overrides,
    resolve_config_path,
)
from fecompiler.tools.common.rtl_ownership import rtl_ownership_map, rtl_source_ownership
from fecompiler.tools.common.verification_suite import read_coverage_plan, read_suite
from fecompiler.tools.fe.base import BaseStep
from fecompiler.tools.fe.subflow import update_substep_ok
from fecompiler.tools.verilator import (
    cocotb_sim, coverage, feedback, four_state, functional, scoreboard, stimulus, verification,
)
from fecompiler.tools.verilator.command import verilator_cmd
from fecompiler.tools.verilator.formal import crossing_context, run_formal
from fecompiler.tools.verilator.parallel import _map_in_order
from fecompiler.tools.verilator.sim_settings import _setting_int
from fecompiler.tools.verilator.subflow import SimSubFlowEnum, init_sim_subflow
from fecompiler.utility.atomic_write import atomic_write_json
from fecompiler.utility.json import json_read

REPORT_KIND = "testbench"
_MODULE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
# How much of the output a failure quotes.
_EVIDENCE_LIMIT = 300


class TestbenchSettingsError(ValueError):
    """The testbench settings cannot be used as they are."""


def _coverage_enabled(workspace: dict) -> bool:
    return config_text(workspace, "testbench_coverage").strip().lower() in {"1", "true", "yes", "on"}


def testbench_settings(workspace: dict[str, Any], *, icarus: bool = False) -> dict[str, Any]:
    """Return the validated ``testbench.*`` settings of *workspace*."""
    top = config_text(workspace, "testbench_top")
    if not _MODULE_NAME.fullmatch(top):
        raise TestbenchSettingsError(
            f"testbench.top must be a module name, got {top!r}"
        )
    files = config_paths(workspace, "testbench_files")
    if not files:
        raise TestbenchSettingsError(
            "testbench.files is empty; name the files that define the testbench"
        )
    missing = [str(path) for path in files if not path.is_file()]
    if missing:
        raise TestbenchSettingsError(
            "testbench.files not found: " + ", ".join(missing)
        )
    patterns: dict[str, re.Pattern[str] | None] = {}
    fail_pattern_is_default = False
    for name in ("pass_pattern", "fail_pattern"):
        text = config_text(workspace, f"testbench_{name}").strip()
        if text.lower() == PATTERN_OFF:
            text = ""
        elif not text and name == "fail_pattern":
            # A project that names no rule is judged by the default one.
            text = TESTBENCH_DEFAULT_FAIL_PATTERN
            fail_pattern_is_default = True
        try:
            patterns[name] = re.compile(text, re.MULTILINE) if text else None
        except re.error as error:
            raise TestbenchSettingsError(
                f"testbench.{name} is not a valid regular expression: {error}"
            ) from error
    try:
        overrides = design_parameter_overrides(workspace)
    except ValueError as error:
        raise TestbenchSettingsError(str(error)) from error
    sources = [str(path) for path in files if path.suffix.lower() not in RTL_HEADER_SUFFIXES]
    if not sources:
        raise TestbenchSettingsError(
            "testbench.files names only headers; name the file that defines the testbench"
        )
    applied, not_applied = split_parameter_overrides(
        overrides, testbench_parameters(sources, top, defines(workspace), icarus=icarus)
    )
    return {
        "top": top,
        # Every listed file is tracked; a header is included, not compiled.
        "files": [str(path) for path in files],
        "sources": sources,
        "parameters": applied,
        "parameters_not_applied": not_applied,
        "coverage": not icarus and _coverage_enabled(workspace),
        "fail_pattern_is_default": fail_pattern_is_default,
        "plusargs": config_list(workspace, "testbench_plusargs"),
        "extra_args": config_list(workspace, "testbench_extra_args"),
        **patterns,
    }


def testbench_parameters(
    sources: list[str], top: str, defines: list[str] | None = None, *, icarus: bool = False,
) -> list[str]:
    """Return the parameters the testbench module *top* declares."""
    macros = macro_names(defines) | ({"__ICARUS__"} if icarus else {"VERILATOR"})
    for path in module_definitions(sources, top, defined_macros=macros):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        return module_parameter_names(text, top, defined_macros=macros)
    return []


def split_parameter_overrides(
    overrides: list[str], declared: list[str]
) -> tuple[list[str], list[str]]:
    """Split ``design.parameters`` into what the testbench takes and the rest.

    The simulated top module is the testbench, and a tool can override the
    parameters of the top module only. An override reaches the design when
    the testbench declares a parameter of that name and passes it on.
    """
    applied = [item for item in overrides if item.split("=", 1)[0].strip() in declared]
    return applied, [item for item in overrides if item not in applied]


def judge_run(
    returncode: int,
    output: str,
    *,
    timed_out: bool,
    pass_pattern: re.Pattern[str] | None,
    fail_pattern: re.Pattern[str] | None,
    fail_pattern_is_default: bool = False,
) -> dict[str, str] | None:
    """Return why the run failed, or ``None`` when it passed."""
    if timed_out:
        return {
            "kind": "timeout",
            "message": "the simulation did not finish; does the testbench call $finish?",
        }
    if returncode != 0:
        return {
            "kind": "exit_status",
            "message": f"the simulation exited with status {returncode}",
        }
    if fail_pattern is not None:
        match = fail_pattern.search(output)
        if match is not None:
            return {
                "kind": "fail_pattern",
                "message": (
                    "the output matches the default testbench.fail_pattern: "
                    if fail_pattern_is_default
                    else "the output matches testbench.fail_pattern: "
                )
                + _line_of(output, match.start()),
                **(
                    {
                        "hint": "set testbench.fail_pattern to a rule of your own, "
                        f"or to `{PATTERN_OFF}` to switch it off"
                    }
                    if fail_pattern_is_default
                    else {}
                ),
            }
    if pass_pattern is not None and pass_pattern.search(output) is None:
        return {
            "kind": "pass_pattern_missing",
            "message": "the output does not match testbench.pass_pattern",
        }
    return None


def _line_of(text: str, position: int) -> str:
    start = text.rfind("\n", 0, position) + 1
    end = text.find("\n", position)
    return text[start : end if end >= 0 else len(text)].strip()[:_EVIDENCE_LIMIT]


def _sv_case_settings(workspace: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    params = dict(workspace)
    for key in ("top", "files", "pass_pattern", "fail_pattern", "plusargs"):
        if key in entry:
            params[f"testbench_{key}"] = entry[key]
    overrides = {item.split("=", 1)[0]: item for item in design_parameter_overrides(workspace)}
    for item in entry.get("parameters", []):
        overrides[item.split("=", 1)[0]] = item
    params["design_parameters"] = list(overrides.values())
    settings = testbench_settings(params, icarus="four_state" in entry)
    if "four_state" in entry:
        settings["four_state"] = entry["four_state"]
    unused = [item for item in entry.get("parameters", []) if item not in settings["parameters"]]
    if unused:
        raise TestbenchSettingsError("unknown testbench parameter: " + ", ".join(unused))
    return settings


def _case_settings(workspace: dict, entry: dict) -> dict:
    if "cocotb" in entry:
        spec = entry["cocotb"]
        for path in (spec["file"], *spec["inputs"]):
            if not Path(path).is_file():
                raise TestbenchSettingsError(f"missing cocotb input: {path}")
        settings = {
            "plusargs": entry.get("plusargs", config_list(workspace, "testbench_plusargs")),
            "coverage": _coverage_enabled(workspace),
        }
    else:
        settings = _sv_case_settings(workspace, entry)
    if "seeds" in entry and any(
        arg.startswith(("+verilator+seed+", "+seed=")) for arg in settings["plusargs"]
    ):
        raise TestbenchSettingsError("seeds conflict with a seed in plusargs")
    return settings


def _waves(case: dict[str, Any], directory: Path) -> None:
    paths = sorted(
        str(path) for path in directory.rglob("*")
        if path.suffix.lower() in {".vcd", ".fst"} and path.is_file()
    )
    if paths:
        case.update(wave=paths[0], waves=paths)


def _settings_failure(name: str, log: Path, error: Exception) -> dict[str, Any]:
    log.write_text(f"%Error: {error}\n", encoding="utf-8")
    return {
        "name": name, "ok": False, "returncode": None, "metrics": None, "log": str(log),
        "failure": {"kind": "settings", "message": str(error)},
    }


@dataclass
class _Job:
    directory: Path
    session: Path
    case: dict[str, Any]
    program: Path | None = None
    settings: dict[str, Any] | None = None
    formal: dict[str, Any] | None = None


class TestbenchSimStep(BaseStep):
    """Build each testbench once per parameter set and gate all verification cases."""

    def run(self, step: WorkspaceStep, workspace: dict[str, Any]) -> None:
        init_sim_subflow(step)
        report_dir = Path(step.report["dir"])
        output_dir = Path(step.output["dir"])
        report_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        sessions = Path(step.log["dir"]) / "case-sessions"
        # A killed run may have used more slots or a different selection.
        for marker in sessions.glob("*/.tool-session"):
            stop_session(marker.parent)
        suite_path = config_text(workspace, "testbench_suite")
        strict = config_text(workspace, "testbench_strict").lower() in {"true", "1"}
        required = config_list(workspace, "testbench_required")
        selected = config_text(workspace, "testbench_case")
        plan_path = config_text(workspace, "testbench_coverage_plan")
        goals = []
        cases: list[dict[str, Any]] = []
        data: list[Path] = []
        sources: set[str] = set()
        mode = config_text(workspace, "testbench_stimulus", "off")
        gate_enabled = config_text(workspace, "testbench_gate").lower() in {"true", "1", "yes", "on"}
        reference = config_text(workspace, "testbench_reference", "off")
        expected = config_text(workspace, "testbench_expected")
        generated = None
        rounds = 1
        if gate_enabled and mode == "off":
            case = _settings_failure(
                "testbench.gate", report_dir / "log.txt",
                ValueError("testbench.gate requires testbench.stimulus=auto or fifo"),
            )
            update_substep_ok(step, SimSubFlowEnum.compile.value, False, info={"error": case["failure"]["message"]})
            self._report(step, {
                "schema_version": 1, "kind": REPORT_KIND, "suite": REPORT_KIND, "cases": [case],
            }, "")
            return
        if (mode != "off" or config_text(workspace, "testbench_rounds", "1") != "1"
                or reference != "off" or expected):
            setting = "testbench.stimulus"
            try:
                rounds = feedback.round_limit(workspace, mode)
                if mode == "off":
                    raise ValueError("Reference comparison requires testbench.stimulus=auto or fifo")
                generated = stimulus.generate(workspace, output_dir, mode)
                setting = "testbench.reference"
                expectations = scoreboard.configure(workspace, generated, reference, expected, rounds)
            except (ValueError, OSError, RuntimeError) as error:
                case = _settings_failure(setting, report_dir / "log.txt", error)
                update_substep_ok(step, SimSubFlowEnum.compile.value, False, info={"error": str(error)})
                self._report(step, {
                    "schema_version": 1, "kind": REPORT_KIND, "suite": REPORT_KIND, "cases": [case],
                }, "")
                return
        if suite_path:
            root = Path(tempfile.mkdtemp(prefix="suite-", dir=output_dir))
            try:
                suite = read_suite(resolve_config_path(workspace, suite_path))
            except (OSError, ValueError, RuntimeError) as error:
                cases.append(_settings_failure("testbench.suite", root / "log.txt", error))
                suite = {"cases": [], "formal": []}
        else:
            root = output_dir
            name = stimulus.TOP if generated else config_text(workspace, "testbench_top") or "testbench"
            suite = {"cases": [{"name": name}], "formal": []}

        setting = "testbench.coverage_plan"
        try:
            if plan_path:
                if not suite["cases"]:
                    raise ValueError("functional coverage requires a simulation")
                goals = read_coverage_plan(resolve_config_path(workspace, plan_path))
            setting = "testbench.case"
            scheduled = verification.select_jobs(suite, selected)
            if (not selected and (goals or _coverage_enabled(workspace))
                    and suite["cases"] and all("four_state" in entry for entry in suite["cases"])):
                setting = "testbench.suite"
                raise ValueError("coverage collection needs at least one Verilator case")
        except (OSError, ValueError, RuntimeError) as error:
            cases.append(_settings_failure(setting, root / "selection.log", error))
            suite = {"cases": [], "formal": []}
            scheduled = []

        detailed = bool(suite_path or strict or selected or required or plan_path)
        builds = []
        python_build = None
        with_waves = any(entry.get("cocotb", {}).get("waves") for entry in suite["cases"])
        for index, entry in enumerate(suite["cases"]):
            directory = root / f"build-{index}" if suite_path else root
            build_log = report_dir / ("testbench.log" if detailed else "log.txt")
            if suite_path:
                build_log = directory / "compile.log"
            try:
                if generated:
                    # The generated instance binds the DUT parameters directly.
                    settings = testbench_settings({
                        **workspace, "testbench_top": stimulus.TOP,
                        "testbench_files": [generated["source"]], "design_parameters": [],
                    })
                    settings["stimulus"] = generated
                    settings["expectations"] = expectations
                    settings["gate"] = gate_enabled
                    settings["gate_workspace"] = workspace
                    settings["coverage"] |= rounds > 1
                else:
                    settings = _case_settings(workspace, entry) if suite_path else testbench_settings(workspace)
                if "cocotb" in entry:
                    if python_build is None:
                        python_build = cocotb_sim.build(
                            workspace, root / "cocotb", Path(step.log["dir"]),
                            waves=with_waves, code_coverage=settings["coverage"], goals=goals,
                        )
                    build = {**python_build, "name": entry["name"], "cocotb": entry["cocotb"]}
                    builds.append((entry, directory, build, None, settings))
                    continue
            except (ValueError, OSError, RuntimeError) as error:
                directory.mkdir(exist_ok=True)
                build = _settings_failure(entry["name"], build_log, error)
                program = None
                settings = None
            else:
                directory.mkdir(exist_ok=True)
                build = {
                    "name": entry["name"], "ok": False, "returncode": None,
                    "log": str(build_log), "metrics": None, "failure": None,
                }
                if suite_path:
                    build.update(kind="simulation", top=settings["top"], compile_log=str(build_log))
                settings["strict"] = strict
                settings["goals"] = [] if "four_state" in settings else goals
                program = self._compile(step, workspace, settings, build, directory)
            builds.append((entry, directory, build, program, settings))
        errors = [case["failure"] for case in cases]
        errors.extend(build["failure"] for _, _, build, _, _ in builds if build["failure"])
        update_substep_ok(
            step, SimSubFlowEnum.compile.value, not errors,
            info={"error": errors[0]["message"]} if errors else {},
        )

        pending: list[_Job] = []
        for entry, directory, build, program, settings in builds:
            for seed in entry.get("seeds", [None]):
                case = dict(build)
                cases.append(case)
                if seed is not None:
                    case.update(name=f"{entry['name']}[seed={seed}]", seed=seed)
                if settings is None or case["failure"]:
                    continue
                cwd = directory
                args = settings["plusargs"]
                if generated:
                    cwd = Path(generated["source"]).parent
                    if rounds > 1:
                        case["log"] = str(cwd / "log.txt")
                if suite_path:
                    cwd = root / f"case-{len(cases)}"
                    cwd.mkdir()
                    if seed is not None:
                        if "four_state" not in settings:
                            args = [*args, f"+verilator+seed+{seed}"]
                        args = [*args, f"+seed={seed}"]
                    case.update(log=str(cwd / "log.txt"), plusargs=args)
                pending.append(_Job(
                    cwd, sessions / str(len(cases)), case, program, {**settings, "plusargs": args},
                ))
                if settings["coverage"]:
                    if program is None:
                        data.append(cwd / "coverage.dat")
                    else:
                        data.append(_coverage_data(cwd / program.name))
                        sources.update(settings["sources"])

        crossings = None
        if any(job.get("crossings") for job in suite["formal"]):
            crossings = crossing_context(step_directory(workspace["directory"], "review") / "report")
        for index, job in enumerate(suite["formal"]):
            directory = root / f"formal-{index}"
            directory.mkdir()
            case = {}
            cases.append(case)
            pending.append(_Job(directory, sessions / str(len(cases)), case, formal=job))

        def execute(job: _Job) -> None:
            start = time.monotonic()
            case = job.case
            if job.formal is not None:
                case.update(run_formal(job.formal, job.directory, job.session, strict=strict, crossings=crossings))
            elif "cocotb" in case:
                cocotb_sim.simulate(case, job.directory, job.session, goals, strict=strict)
            else:
                assert job.program is not None and job.settings is not None
                self._simulate(job.session, job.program, job.settings, case, job.directory)
            if suite_path:
                case["elapsed_s"] = round(time.monotonic() - start, 6)
                _waves(case, job.directory)

        jobs = min(_setting_int(workspace, "testbench_case_jobs", 1, minimum=1), 256, len(pending))
        started = time.monotonic()
        progress = None
        if generated and pending:
            job, = pending
            assert job.settings is not None and job.program is not None
            progress = feedback.Feedback(workspace, generated, rounds, job.settings)
            template = dict(job.case)
            for index in range(rounds):
                if index:
                    info = feedback.next_round(progress.base, index, progress.gaps, progress.targets)
                    cwd = Path(info["vectors"]).parent
                    case = {**template, "stimulus": info, "log": str(cwd / "log.txt")}
                    cases.append(case)
                    job = _Job(cwd, sessions / str(index + 1), case, job.program,
                               {**job.settings, "stimulus": info})
                    data.append(_coverage_data(cwd / job.program.name))
                seed = job.case["stimulus"]["seed"]
                if rounds > 1:
                    job.case.update(name=f"{stimulus.TOP}[seed={seed}]", seed=seed)
                execute(job)
                progress.record(job.case, data[-1] if data else None)
                if progress.summary["stop"]:
                    break
        else:
            _map_in_order(pending, execute, jobs, lambda job: job.session)
        elapsed = time.monotonic() - started

        report: dict[str, Any] = {
            "schema_version": 1, "kind": REPORT_KIND, "suite": REPORT_KIND, "cases": cases,
        }
        if progress:
            report["feedback"] = progress.save()
            if rounds > 1:
                lines = [
                    f"seed={item['seed']} samples={item['samples']} new_points={item['new_points']} log={item['log']}"
                    for item in progress.summary["rounds"]
                ]
                lines.append(f"stop={progress.summary['stop']} reference_check={progress.summary['reference_check']}")
                if cases[-1]["failure"]:
                    lines.append(cases[-1]["failure"]["message"])
                (report_dir / "log.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        if detailed:
            missing = sorted(set(required) - set(scheduled))
            for name in missing:
                error = ValueError(f"required case {name!r} is missing from this verification suite")
                path = root / f"missing-{len(cases)}.log"
                cases.append(_settings_failure(name, path, error))
            for case in cases:
                case["status"] = verification.case_status(case)
            report["verification"] = {
                "scheduled": scheduled,
                "strict": strict, "required": required, "missing": missing,
                "selected": selected, "partial": bool(selected),
                "skipped": [name for name in scheduled if selected and name != selected],
            }
            if suite_path:
                report["verification"].update(
                    case_jobs=jobs, elapsed_s=round(elapsed, 6),
                    status_counts=dict(Counter(case["status"] for case in cases)),
                )
        if goals:
            report["functional"] = functional.evaluate(goals, cases, partial=bool(selected))
        if data:
            report["coverage"] = self._coverage(step, workspace, data, sources)
        else:
            (report_dir / coverage.REPORT_NAME).unlink(missing_ok=True)
        self._report(step, report, suite_path)

    def _report(self, step: WorkspaceStep, report: dict[str, Any], suite_path: str) -> None:
        cases = report["cases"]
        report_dir = Path(step.report["dir"])
        failures = [case for case in cases if not case["ok"]]
        failure = failures[0]["failure"] if failures else None
        result = report.get("functional")
        if result and result["status"] == "failed" and not failure:
            failure = {"kind": "functional_coverage", "message": functional.failure_message(result)}
        if "verification" in report:
            plan = report["verification"]
            report["summary"] = {
                "total": len(cases), "passed": len(cases) - len(failures),
                "failed": len(failures), "failed_cases": [case["name"] for case in failures],
            }
            lines = [f"{len(cases) - len(failures)}/{len(cases)} passed"]
            if suite_path:
                lines.append(
                    f"case_jobs={plan['case_jobs']} elapsed_s={plan['elapsed_s']} "
                    f"statuses={plan['status_counts']}"
                )
            if plan["partial"]:
                lines.insert(0, "PARTIAL: diagnostic selection only")
                lines.extend(f"SKIPPED {name}" for name in plan["skipped"])
            for case in cases:
                verdict = "PASS" if case["ok"] else case["status"].upper()
                lines.append(f"{verdict} {case['name']} log={case['log']}")
                if details := case.get("formal_evidence"):
                    lines.append(
                        f"  result={case['formal_result']} mode={details['mode']} depth={details['depth']} "
                        f"properties={details.get('counts', 'unknown')}"
                    )
                    for event in details["observations"]:
                        index = event["step"] if event["step"] is not None else "unknown"
                        lines.append(f"  {event['kind']} {event['name']} step={index} {event['source']}")
                    for gap in details["gaps"]:
                        lines.append(f"  gap={gap}")
                if case["failure"]:
                    lines.append("  " + case["failure"]["message"])
                lines.extend(f"  wave={path}" for path in case.get("waves", []))
            if result:
                lines.append(
                    f"Functional coverage {result['status']}: "
                    f"{result['met']}/{result['required']} targets met, {result['waived']} waived"
                )
                for goal in result["goals"]:
                    lines.append(
                        f"  {goal['status']} {goal['point']} hits={goal['hits']} target={goal['min_hits']}"
                    )
                    if goal.get("detail"):
                        lines.append(f"    {goal['detail']}")
            summary = "\n".join(lines) + "\n"
            (report_dir / "log.txt").write_text(summary, encoding="utf-8")
            Path(step.log["file"]).write_text(summary, encoding="utf-8")
        case_file = report_dir / "cases.json"
        atomic_write_json(case_file, report)
        verdict = {
            "sim": "fail" if failure else "pass",
            "cases_sha256": hashlib.sha256(case_file.read_bytes()).hexdigest(),
            "testbench": suite_path or (stimulus.TOP if "feedback" in report else cases[0]["name"]),
            "failure": failure,
        }
        if cases[0].get("stimulus"):
            verdict["stimulus"] = cases[-1]["stimulus"]
        if "feedback" in report:
            verdict["feedback"] = report["feedback"]
        if suite_path:
            plan = report["verification"]
            formal = {case["name"]: case["formal_result"] for case in cases if "formal_result" in case}
            if formal:
                verdict["formal_results"] = formal
            verdict["verification"] = {
                "passed": report["summary"]["passed"], "total": len(cases),
                "partial": plan["partial"], "case_jobs": plan["case_jobs"],
                "elapsed_s": plan["elapsed_s"], "status_counts": plan["status_counts"],
            }
        atomic_write_json(step.report["step"], verdict)
        info = {"error": failure["message"]} if failure else {}
        if not suite_path:
            info["returncode"] = cases[0]["returncode"]
        update_substep_ok(step, SimSubFlowEnum.simulate.value, not failure, info=info)
        update_substep_ok(step, SimSubFlowEnum.report.value, True)

    def check_result(self, step: WorkspaceStep) -> bool:
        report = json_read(str(Path(step.report["dir"]) / "cases.json"))
        cases = report.get("cases") if isinstance(report, dict) else None
        if not isinstance(cases, list) or not cases:
            return False
        summary = report.get("summary", {})
        if not isinstance(summary, dict) or summary.get("total", len(cases)) != len(cases):
            return False
        if not all(isinstance(case, dict) and case.get("ok") is True for case in cases):
            return False
        plan = report.get("verification")
        if plan is None:
            return True
        if not isinstance(plan, dict) or plan.get("missing"):
            return False
        if "functional" in report:
            result = report["functional"]
            status = "partial" if plan.get("partial") else "passed"
            if not isinstance(result, dict) or result.get("status") != status:
                return False
        expected = [plan["selected"]] if plan.get("selected") else plan.get("scheduled")
        return [case.get("name") for case in cases] == expected

    def _compile(
        self,
        step: WorkspaceStep,
        workspace: dict[str, Any],
        settings: dict[str, Any],
        case: dict[str, Any],
        output_dir: Path,
    ) -> Path | None:
        case["design_parameters"] = {
            "applied": settings["parameters"],
            "not_applied": settings["parameters_not_applied"],
        }
        if "stimulus" in settings:
            case["stimulus"] = settings["stimulus"]
            case["design_parameters"]["applied"] = design_parameter_overrides(workspace)
        if "four_state" in settings:
            return four_state.build(workspace, settings, case, output_dir, Path(step.log["dir"]))
        single = output_dir == Path(step.output["dir"])
        build_dir = (Path(step.directory) if single else output_dir) / "obj_dir"
        if build_dir.exists():
            shutil.rmtree(build_dir)
        program = output_dir / f"{settings['top']}_sim"
        program.unlink(missing_ok=True)
        # A testbench includes its own headers relative to where it is.
        testbench_dirs = list(dict.fromkeys(str(Path(path).parent) for path in settings["files"]))
        base = [
            verilator_cmd(), "--timing", "--trace", "-Wno-fatal",
            *verilator_incdir_args(workspace),
            *verilator_library_args(workspace),
            *verilator_define_args(workspace),
        ]
        design = rtl_files(workspace)
        simulation = [
            *(f"+incdir+{directory}" for directory in testbench_dirs),
            *(f"-G{item}" for item in settings["parameters"]),
            *settings["extra_args"],
            *(functional.BUILD_ARGS if settings["goals"] else ()),
            "--top-module",
            settings["top"],
        ]
        sources = [*design, *settings["sources"]]
        if settings["strict"]:
            with tempfile.TemporaryDirectory(dir=output_dir) as scratch:
                failure = verification.compare_parameters(
                    workspace, case, Path(scratch), Path(step.log["dir"]), base,
                    design, [*simulation, *sources],
                )
            if failure:
                case["failure"] = failure
                Path(case["log"]).write_text(failure["message"] + "\n", encoding="utf-8")
                return None
        compile_log = Path(case.get("compile_log", Path(step.log["dir"]) / "log.txt"))
        if single and (settings["strict"] or settings["goals"]):
            compile_log = output_dir / "compile.log"
            case["compile_log"] = str(compile_log)
        compile_log.parent.mkdir(parents=True, exist_ok=True)
        timeout = tool_timeout("sim_compile")
        failure_kind = "compile"
        try:
            # Verilator passes --Mdir and -o to Make without shell quoting.
            # Keep the user paths intact for diagnostics and simulation.
            unsafe_path = re.search(r"[^a-zA-Z0-9_./+-]", str(build_dir)) or re.search(
                r"[^a-zA-Z0-9_./+-]", str(program)
            )
            with (tempfile.TemporaryDirectory(prefix="ecc-fe-build-") if unsafe_path else nullcontext()) as tmp:
                target = Path(tmp) / "simulation" if tmp else program
                objects = Path(tmp) / "obj_dir" if tmp else build_dir
                command = [
                    *base, "--binary", *(coverage.BUILD_ARGS if settings["coverage"] else ()),
                    "-j", "0", *simulation, "--Mdir", str(objects), "-o", str(target), *sources,
                ]
                result = run_tool(
                    command, log_path=compile_log, timeout=timeout, session_dir=Path(step.log["dir"]),
                )
                ok = not result.timed_out and result.returncode == 0 and target.is_file()
                if ok and tmp:
                    shutil.move(target, program)
            output = result.output
            if result.timed_out:
                failure_kind = "timeout"
                output += f"\n%Error: the build did not finish within {timeout:g}s\n"
        except OSError as error:
            ok = False
            output = f"%Error: failed to execute verilator: {error}\n"
        if ok:
            return program
        Path(case["log"]).write_text(output, encoding="utf-8")
        case["failure"] = {
            "kind": failure_kind,
            "message": _first_error(output) or "the testbench did not build",
        }
        return None

    def _simulate(
        self,
        session_dir: Path,
        program: Path,
        settings: dict[str, Any],
        case: dict[str, Any],
        cwd: Path,
    ) -> None:
        timeout = tool_timeout("sim_case")
        coverage_args: list[str] = []
        if settings["coverage"] or settings["goals"]:
            data = _coverage_data(cwd / program.name)
            data.unlink(missing_ok=True)
            # The program Verilator builds writes its coverage where this says.
            coverage_args = [f"+verilator+coverage+file+{data}"]
        if settings["goals"]:
            case["assertions_requested"] = True
        launch_error = None
        truncated = False
        command = [str(program), *settings["plusargs"], *coverage_args]
        if "four_state" in settings:
            command = [tool_executable("vvp") or "vvp", "-N", *command]
        try:
            result = run_tool(
                command,
                log_path=Path(case["log"]),
                timeout=timeout,
                session_dir=session_dir,
                cwd=cwd,
            )
            returncode, output, timed_out = result.returncode, result.output, result.timed_out
            truncated = result.truncated
        except OSError as error:
            launch_error = f"%Error: failed to run {program}: {error}"
            returncode, output, timed_out = 127, launch_error, False
        verdict_text = ""
        try:
            if not timed_out and not returncode:
                if truncated:
                    verdict_text = verification.large_log_evidence(Path(case["log"]), settings)
                else:
                    verdict_text = verification.verdict_output(output, four_state="four_state" in settings)
            failure = judge_run(
                returncode,
                verdict_text,
                timed_out=timed_out,
                pass_pattern=settings["pass_pattern"],
                fail_pattern=settings["fail_pattern"],
                fail_pattern_is_default=settings["fail_pattern_is_default"],
            )
        except (OSError, ValueError) as error:
            failure = {"kind": "unverified", "message": str(error)}
        if "four_state" in settings and not timed_out and not launch_error:
            sample_error = four_state.evidence(cwd, case)
            if sample_error and (failure is None or sample_error["kind"] == "four_state"):
                failure = sample_error
        if failure is None and settings["strict"]:
            failure = verification.positive_evidence(verdict_text, settings["pass_pattern"])
        if "stimulus" in settings:
            info = settings["stimulus"]
            board = None
            if failure is None and info.get("reference", "off") != "off":
                board = scoreboard.Scoreboard(info, settings["expectations"])
            try:
                comparison = stimulus.check_trace(info, verdict_text, board)
                if failure is None and comparison:
                    failure = comparison
                if failure is None and info["activity"] == "no_transfers":
                    failure = {
                        "kind": "no_transfers", "message": "FIFO accepted no input during the entire stimulus",
                    }
            except (OSError, ValueError) as error:
                if failure is None:
                    failure = {"kind": "stimulus_incomplete", "message": str(error)}
            if settings.get("gate") and failure is None:
                from fecompiler.tools.verilator.gate import compare

                gate_result = compare(settings["gate_workspace"], info, plusargs=settings["plusargs"])
                case["gate_equivalence"] = gate_result
                if gate_result["status"] != "passed":
                    difference = gate_result.get("first_difference") or {}
                    failure = {
                        "kind": "gate_equivalence",
                        "message": gate_result.get("reason") or (
                            f"RTL and zero-delay netlist differ at sample "
                            f"{difference.get('sample')}, signal {difference.get('signal')}"
                        ),
                    }
        if launch_error:
            failure = {"kind": "tool_error", "message": launch_error}
        # Say how the run was judged where the run output and `log` show it.
        if failure is not None:
            verdict = f"simulation failed: {failure['message']}"
        elif "stimulus" in settings:
            verdict = f"observed {info['samples']} samples. "
            if info["reference_check"] == "passed":
                verdict += f"Reference {info['reference']} matched {info['scoreboard']['compared']} events."
            else:
                verdict += "No reference comparison performed."
            if "gate_equivalence" in case:
                verdict += (f" RTL and zero-delay netlist matched "
                            f"{case['gate_equivalence']['compared']} samples.")
        elif "four_state" not in settings and settings["pass_pattern"] is None and settings["fail_pattern"] is None:
            verdict = (
                "simulation passed on its exit status alone; set testbench.pass_pattern "
                "or testbench.fail_pattern to judge what the testbench prints"
            )
        else:
            verdict = "simulation passed"
        notes = [verdict]
        if failure is not None and failure.get("hint"):
            notes.append(failure["hint"])
        if settings["parameters"]:
            notes.append(
                "design.parameters applied through the testbench: "
                + " ".join(settings["parameters"])
            )
        if settings["parameters_not_applied"]:
            notes.append(
                "design.parameters not applied to the simulation: "
                + " ".join(settings["parameters_not_applied"])
                + f"; module {settings['top']} declares no parameter of that name to pass on"
            )
        with Path(case["log"]).open("a" if truncated else "w", encoding="utf-8") as log:
            if not truncated:
                log.write(output.rstrip("\n"))
            log.write("".join(f"\necc-fe: {note}" for note in notes) + "\n")
        case["judged_by"] = [
            "exit_status",
            *(["stimulus_trace"] if "stimulus" in settings else []),
            *(["reference"] if "scoreboard" in case.get("stimulus", {}) else []),
            *(["gate_equivalence"] if "gate_equivalence" in case else []),
            *(["four_state"] if "four_state" in settings else []),
            *(name for name in ("pass_pattern", "fail_pattern") if settings[name] is not None),
        ]
        if settings["fail_pattern"] is not None:
            case["fail_pattern_source"] = (
                "default" if settings["fail_pattern_is_default"] else "project"
            )
        case.update(ok=failure is None, returncode=returncode, failure=failure)
        if settings["goals"]:
            case["functional_hits"] = functional.collect(data, settings["goals"], case=case)

    def _coverage(
        self,
        step: WorkspaceStep,
        workspace: dict[str, Any],
        data: list[Path],
        sources: set[str],
    ) -> dict[str, Any]:
        output_dir = Path(step.output["dir"])
        ownership = rtl_ownership_map(workspace)
        report_dir = Path(step.report["dir"])
        return coverage.brief(
            coverage.write_report(
                data,
                report_dir=report_dir,
                merged_path=output_dir / coverage.MERGED_NAME,
                ownership_of=lambda source: rtl_source_ownership(workspace, source, ownership),
                # The testbench is not the design whose coverage is asked for.
                exclude=sources,
                cases=len(data),
            ),
            report_dir,
        )


def _coverage_data(program: Path) -> Path:
    return program.with_name(program.name + ".coverage.dat")


def _first_error(output: str) -> str:
    for line in output.splitlines():
        if line.startswith("%Error"):
            return line.strip()[:_EVIDENCE_LIMIT]
    return ""


__all__ = [
    "REPORT_KIND",
    "TestbenchSettingsError",
    "TestbenchSimStep",
    "judge_run",
    "split_parameter_overrides",
    "testbench_parameters",
    "testbench_settings",
]
