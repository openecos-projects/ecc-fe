"""The CPU simulation step: build the simulator, build the programs, run the cases."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from fecompiler.catalog.capabilities import difftest_unavailable_reason
from fecompiler.data.workspace import WorkspaceStep
from fecompiler.tools.common.build_policy import clean_build_requested
from fecompiler.tools.common.filelist import library_files
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.rtl_inputs import (
    incdirs,
    library_dirs,
    library_extensions,
    rtl_files,
    verilator_define_args,
    verilator_incdir_args,
    verilator_library_args,
)
from fecompiler.tools.common.rtl_ownership import (
    rtl_ownership_map,
    rtl_source_ownership,
)
from fecompiler.tools.common.sv_includes import included_files
from fecompiler.tools.common.tool_config import tool_config
from fecompiler.tools.fe.base import BaseStep
from fecompiler.tools.fe.subflow import update_substep_ok
from fecompiler.tools.verilator import coverage
from fecompiler.tools.verilator.build_stamp import (
    build_status,
    record_build,
    stamp_path,
)
from fecompiler.tools.verilator.cases import (
    _apply_case_wave_arg,
    _case_logs,
    _case_output_ok,
    _case_terminal_output,
    _difftest_pass_counts,
    _effective_sim_cases,
    _large_case_output,
    _sim_case_metrics,
    _sim_suite_name,
    _simulation_failure,
)
from fecompiler.tools.verilator.command import verilator_cmd as _verilator_cmd
from fecompiler.tools.verilator.coremark import (
    _coremark_metrics,
    _is_coremark_case,
)
from fecompiler.tools.verilator.lint import (  # noqa: F401
    VerilatorLintStep,
    build_lint_summary,
    parse_verilator_diagnostics,
)
from fecompiler.tools.verilator.memory import MemoryMap, memory_map
from fecompiler.tools.verilator.parallel import (
    _map_in_order,
)
from fecompiler.tools.verilator.programs import (
    _prepare_sim_images,
    _sim_case_program,
    program_plan,
)
from fecompiler.tools.verilator.regression import (
    _case_image_sha256,
    _previous_simulation_run,
    _prune_run_history,
    _run_tag,
    _simulation_history,
    _simulation_regression,
)
from fecompiler.tools.verilator.riscv import check_soc_driver, reference_contract
from fecompiler.tools.verilator.sim_settings import (
    _arg_present,
    _bool_workspace_value,
    _coverage_requested,
    _setting_int,
    _sim_cflags_args,
    _sim_ldflags_args,
    _sim_run_args,
    sim_cpp_sources,
)
from fecompiler.tools.verilator.subflow import (
    SimSubFlowEnum,
    init_sim_subflow,
    passing_sim_report,
)
from fecompiler.utility.atomic_write import atomic_write_json
from fecompiler.utility.json import json_read


def _rtl_build_inputs(workspace: dict[str, Any], files: list[str]) -> list[str]:
    """A previous dependency file cannot name a new, higher-priority search hit."""
    sources = [Path(path) for path in files]
    directories = library_dirs(workspace)
    if directories:
        extensions = library_extensions(workspace)
        for directory in map(Path, directories):
            if directory.is_dir():
                sources.extend(library_files(directory, extensions))
    headers = included_files(sources, incdirs(workspace), local_first_only=False, track_dynamic=True)
    return [str(path) for path in (*sources, *headers)]


def _run_sim_process(
    cmd: list[str], *, log_path: Path, session_dir: Path, raw_log: Path
) -> tuple[int, str]:
    result = run_tool(
        cmd,
        log_path=log_path,
        timeout=tool_timeout("sim_case"),
        session_dir=session_dir,
    )
    if result.truncated:
        # The caller replaces log_path with the case report. Keep the original
        # alongside the historical run before building the compact report.
        shutil.move(log_path, raw_log)
        return result.returncode, _large_case_output(raw_log)
    return result.returncode, result.output


class VerilatorSimStep(BaseStep):
    """Compile RTL to a simulation binary and run it.

    Requires workspace["testbench"] to point to a valid testbench file.
    Sub-steps: compile → simulate → report
    Success condition: the selected suite reports an explicit success outcome.
    """

    def run(self, step: WorkspaceStep, workspace: dict[str, Any]) -> None:
        init_sim_subflow(step)
        try:
            args = _sim_run_args(workspace)
            reference = reference_contract(workspace, args)
            if reference:
                check_soc_driver(workspace)
            sources, selection = program_plan(workspace)
            memory = memory_map(tool_config(workspace), args, reference, built=bool(sources))
        except (OSError, ValueError) as error:
            self._preflight_failed(step, workspace, SimSubFlowEnum.compile, str(error))
            self._write_report(step)
            return
        compiled = self._run_compile(step, workspace)
        self._run_simulate(step, workspace, compiled, reference, sources, selection, memory)
        self._write_report(step)

    @staticmethod
    def _preflight_failed(step: WorkspaceStep, workspace: dict[str, Any], phase: SimSubFlowEnum,
                          error: str) -> None:
        message = f"CPU simulation preflight failed: {error}"
        (Path(step.report["dir"]) / "log.txt").write_text(message + "\n", encoding="utf-8")
        with (Path(step.log["dir"]) / "log.txt").open("a", encoding="utf-8") as stream:
            stream.write(message + "\n")
        atomic_write_json(Path(step.report["dir"]) / "cases.json", {
            "schema_version": 1, "suite": _sim_suite_name(workspace),
            "run_id": "", "cases": [], "preflight_error": error,
        })
        update_substep_ok(step, phase.value, False, info={"error": message})

    def check_result(self, step: WorkspaceStep) -> bool:
        compile_state, _ = self._substep_status(step, SimSubFlowEnum.compile.value)
        if compile_state != "Success":
            return False
        cases = passing_sim_report(step, "simulate").get("cases")
        return isinstance(cases, list) and bool(cases) and all(self._case_report_ok(case) for case in cases)

    def _run_compile(self, step: WorkspaceStep,
                     workspace: dict[str, Any]) -> bool:
        sim_bin = Path(step.output["dir"]) / f"{workspace['design']}_sim"
        cpp_sources = sim_cpp_sources(workspace)
        if not cpp_sources:
            message = (
                "simulation testbench is not configured; provide workspace.testbench "
                "or create a frontend SoC workspace so defaults can be inferred"
            )
            (Path(step.log["dir"]) / "log.txt").write_text(message + "\n", encoding="utf-8")
            (Path(step.report["dir"]) / "log.txt").write_text(message + "\n", encoding="utf-8")
            update_substep_ok(
                step,
                SimSubFlowEnum.compile.value,
                False,
                info={"error": "missing sim testbench"},
            )
            return False
        missing = [src for src in cpp_sources if not Path(src).exists()]
        if missing:
            update_substep_ok(
                step,
                SimSubFlowEnum.compile.value,
                False,
                info={"error": "missing sim C++ source", "missing_sources": missing},
            )
            return False

        files   = rtl_files(workspace)
        top     = workspace.get("top_module", "top")
        obj_dir = Path(step.directory) / "obj_dir"

        # The number of jobs is not part of what gets built.
        jobs = ["-j", str(_setting_int(workspace, "sim_build_jobs", 0, minimum=0))]
        cmd = [
            _verilator_cmd(), "--cc", "--exe", "--build",
            "-Wno-fatal",
            "--timing",
            "--trace",
            *(coverage.BUILD_ARGS if _coverage_requested(workspace) else ()),
            *verilator_incdir_args(workspace),
            *verilator_library_args(workspace),
            *verilator_define_args(workspace),
            *_sim_cflags_args(workspace),
            *_sim_ldflags_args(workspace),
            "--top", top,
            "--Mdir", str(obj_dir),
            "-o", str(sim_bin),
        ] + files + cpp_sources
        build_inputs = [*_rtl_build_inputs(workspace, files), *cpp_sources]

        rebuild_note = ""
        incremental = False
        if clean_build_requested():
            rebuild_note = "clean build requested: rebuilding from scratch\n"
        else:
            status = build_status(sim_bin, cmd, build_inputs)
            incremental = obj_dir.is_dir() and status.incremental
            if workspace.get("sim_reuse_binary") and status.stale_reason is None:
                (Path(step.log["dir"]) / "log.txt").write_text(
                    f"reuse existing sim binary: {sim_bin}\n",
                    encoding="utf-8",
                )
                update_substep_ok(
                    step,
                    SimSubFlowEnum.compile.value,
                    True,
                    info={"skipped": "reuse binary", "sim_bin": str(sim_bin)},
                )
                return True
            if workspace.get("sim_reuse_binary"):
                rebuild_note = f"not reusing {sim_bin}: {status.stale_reason}; rebuilding\n"

        if obj_dir.exists() and not incremental:
            shutil.rmtree(obj_dir)
        stamp_path(sim_bin).unlink(missing_ok=True)
        log_path = Path(step.log["dir"]) / "log.txt"
        result = run_tool(
            [cmd[0], *cmd[1:4], *jobs, *cmd[4:]],
            log_path=log_path,
            timeout=tool_timeout("sim_compile"),
            session_dir=Path(step.log["dir"]),
        )
        ok = result.returncode == 0
        if ok:
            record_build(sim_bin, obj_dir, cmd, build_inputs)
        if rebuild_note:
            previous = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
            log_path.write_text(rebuild_note + previous, encoding="utf-8")
        info: dict[str, Any] = {"build": "incremental" if incremental else "clean"}
        if rebuild_note:
            info["rebuilt"] = rebuild_note.strip()
        update_substep_ok(step, SimSubFlowEnum.compile.value, ok, info=info)
        return ok

    @staticmethod
    def _case_report_ok(case: Any) -> bool:
        if not isinstance(case, dict) or case.get("ok") is not True or case.get("returncode") != 0:
            return False
        log_path = case.get("log")
        return isinstance(log_path, str) and Path(log_path).is_file()

    def _run_simulate(self, step: WorkspaceStep, workspace: dict[str, Any],
                      compiled: bool, reference: dict[str, Any], sources: list[Path],
                      selection: dict[str, Any], memory: MemoryMap | None) -> None:
        sim_bin = Path(step.output["dir"]) / f"{workspace['design']}_sim"
        sim_log = Path(step.report["dir"]) / "log.txt"
        build_log = Path(step.report["dir"]) / "build_programs.log.txt"
        cases_json = Path(step.report["dir"]) / "cases.json"
        case_root = Path(step.report["dir"]) / "cases"
        runs_root = Path(step.report["dir"]) / "runs"
        history_json = Path(step.report["dir"]) / "history.json"
        output_cases_root = Path(step.output["dir"]) / "cases"
        suite = _sim_suite_name(workspace)

        if not compiled or not sim_bin.exists():
            previous_log = sim_log.read_text(encoding="utf-8") if sim_log.exists() else ""
            sim_log.write_text(
                previous_log
                + ("\n" if previous_log and not previous_log.endswith("\n") else "")
                + "simulation binary was not compiled; see compile sub-step\n",
                encoding="utf-8",
            )
            atomic_write_json(
                str(cases_json),
                {"schema_version": 1, "suite": suite, "run_id": "", "cases": []},
            )
            update_substep_ok(
                step,
                SimSubFlowEnum.simulate.value,
                False,
                info={"skipped": "not compiled"},
            )
            return

        images, build_ok = _prepare_sim_images(
            workspace,
            sources=sources,
            build_log_path=build_log,
            case_output_root=output_cases_root,
        )
        if not build_ok:
            sim_log.write_text(
                "build test programs failed; see build_programs.log.txt\n",
                encoding="utf-8",
            )
            atomic_write_json(
                str(cases_json),
                {"schema_version": 1, "suite": suite, "run_id": "", "cases": []},
            )
            update_substep_ok(
                step,
                SimSubFlowEnum.simulate.value,
                False,
                info={"error": "build programs failed", "log": str(build_log)},
            )
            return

        run_args = _sim_run_args(workspace)
        disabled_reason = difftest_unavailable_reason(workspace) or "Difftest was not requested"
        cases = _effective_sim_cases(images, run_args)
        # Validate the whole selection before starting even the first parallel case.
        for case in cases:
            case["program"] = _sim_case_program(workspace, case["image"], sources)
            if memory:
                try:
                    case["memory"] = memory.check(case["program"], built=bool(sources))
                except (OSError, ValueError) as error:
                    self._preflight_failed(step, workspace, SimSubFlowEnum.simulate,
                                           f"{case['name']}: {error}")
                    return
        runs_root.mkdir(parents=True, exist_ok=True)
        case_root.mkdir(parents=True, exist_ok=True)
        run_id = _run_tag()
        run_root = runs_root / run_id
        run_case_root = run_root / "cases"
        run_case_root.mkdir(parents=True, exist_ok=True)

        all_ok = True
        failed_cases: list[str] = []
        summary_lines: list[str] = []
        cases_report: list[dict[str, Any]] = []

        settings = tool_config(workspace)
        dump_waveform = _bool_workspace_value(settings.get("sim_dump_waveform"), True)
        trace_commits = _bool_workspace_value(settings.get("sim_commit_trace"), False)
        collect_coverage = _coverage_requested(workspace)
        # The model only counts; the harness has to write the counts out.
        coverage_unavailable = ""
        if collect_coverage and not coverage.harness_writes_coverage(sim_cpp_sources(workspace)):
            collect_coverage = False
            coverage_unavailable = (
                "the simulation harness of this SoC does not write coverage data; "
                "update the SoC resource"
            )
        case_jobs = min(_setting_int(workspace, "sim_case_jobs", 1, minimum=1), max(len(cases), 1))

        def run_case(case: dict[str, Any]) -> tuple[dict[str, Any], str]:
            case_name = str(case["name"])
            image = str(case["image"])
            logs = _case_logs(case_root, run_case_root, output_cases_root, case_name)
            run_args, wave = _apply_case_wave_arg(
                case_name,
                image,
                list(case["args"]),
                logs["output_dir"] / "wave.vcd",
                dump=dump_waveform,
            )
            coverage_data = logs["output_dir"] / coverage.MERGED_NAME
            if collect_coverage:
                coverage_data.unlink(missing_ok=True)
                run_args = [*run_args, "--coverage", str(coverage_data)]

            trace = logs["run_log"].with_name("commits.jsonl")
            raw_log = logs["run_log"].with_name("raw.log")
            if trace_commits and _arg_present(run_args, "--diff"):
                run_args = [*run_args, "--commit-trace", str(trace)]

            if trace_commits and not _arg_present(run_args, "--diff"):
                output = f"sim.commit_trace requires difftest: {disabled_reason}\n"
                rc = 1
            elif image and not Path(image).exists():
                output = f"image not found: {image}\n"
                rc = 1
            else:
                rc, output = _run_sim_process(
                    [str(sim_bin), *run_args],
                    log_path=logs["output_log"],
                    raw_log=raw_log,
                    # Side by side, each case needs a session of its own.
                    session_dir=logs["output_dir"] if case_jobs > 1 else Path(step.log["dir"]),
                )

            if trace_commits and rc == 0 and (not trace.is_file() or not trace.stat().st_size):
                output += "\nMissing commit trace from the SoC driver\n"
                rc = 1
            case_ok, validation = _case_output_ok(case_name, image, rc, output)
            if (
                case_ok
                and _arg_present(run_args, "--diff")
                and _difftest_pass_counts(output) is None
            ):
                case_ok = False
            metrics = _sim_case_metrics(run_args, rc, output, case_ok)
            if "memory" in case:
                metrics["memory"] = case["memory"]
            if reference and case_ok and not metrics["difftest"].get("register_round_trip"):
                output += "\nFAILED: missing reference ABI check, update the SoC driver\n"
                case_ok = False
                metrics["difftest"]["status"] = "incomplete"
                metrics["termination"] = "difftest_incomplete"
            if trace_commits and trace.is_file():
                metrics["difftest"]["trace"] = str(trace)
            if metrics["difftest"]["status"] == "disabled":
                metrics["difftest"]["reason"] = disabled_reason
            if _is_coremark_case(case_name, image):
                metrics.update(_coremark_metrics(workspace, output, case_ok))
            terminal_output = _case_terminal_output(
                suite=suite,
                case_name=case_name,
                image=image,
                returncode=rc,
                ok=case_ok,
                validation=validation,
                metrics=metrics,
                wave=wave,
                output=output,
            )
            if raw_log.is_file():
                terminal_output += f"Full simulator output: {raw_log}\n"
            for log_path in (logs["latest_log"], logs["run_log"], logs["output_log"]):
                log_path.write_text(terminal_output, encoding="utf-8")

            case_report = {
                "name": case_name,
                "suite": suite,
                "image": image,
                "image_sha256": _case_image_sha256(image),
                "program": case["program"],
                "returncode": rc,
                "ok": case_ok,
                "log": str(logs["output_log"]),
                "latest_log": str(logs["output_log"]),
                "report_log": str(logs["latest_log"]),
                "run_log": str(logs["run_log"]),
                "wave": wave,
                "run_id": run_id,
            }
            if collect_coverage and coverage_data.is_file():
                # Until the cases are merged; the report keeps only the sum.
                case_report["coverage_data"] = str(coverage_data)
            if validation:
                case_report["validation"] = validation
            if metrics:
                case_report["metrics"] = metrics
            if not case_ok:
                case_report["failure"] = _simulation_failure(
                    returncode=rc,
                    output=output,
                    validation=validation,
                    metrics=metrics,
                    wave=wave,
                )
            return case_report, (
                f"[{case_name}] status={'PASS' if case_ok else 'FAIL'} rc={rc} suite={suite} image={image or '-'} log={logs['output_log']} wave={wave} run_log={logs['run_log']}"
            )

        for case_report, summary_line in _map_in_order(
            cases,
            run_case,
            case_jobs,
            lambda case: output_cases_root / str(case["name"]),
        ):
            cases_report.append(case_report)
            summary_lines.append(summary_line)
            if not case_report["ok"]:
                all_ok = False
                failed_cases.append(str(case_report["name"]))

        summary_text = "\n".join(summary_lines) + "\n"
        sim_log.write_text(summary_text, encoding="utf-8")
        (run_root / "log.txt").write_text(summary_text, encoding="utf-8")
        previous_run = _previous_simulation_run(runs_root, suite)
        regression = _simulation_regression(previous_run, cases_report)
        cases_payload = {
            "schema_version": 1,
            "suite": suite,
            "run_id": run_id,
            "cases": cases_report,
            "regression": regression,
        }
        if reference:
            cases_payload["reference"] = reference
        if selection:
            cases_payload["program_selection"] = selection
        report_dir = Path(step.report["dir"])
        if collect_coverage:
            ownership = rtl_ownership_map(workspace)
            cases_payload["coverage"] = coverage.brief(
                coverage.write_report(
                    [
                        case.pop("coverage_data")
                        for case in cases_report
                        if case.get("coverage_data")
                    ],
                    report_dir=report_dir,
                    merged_path=Path(step.output["dir"]) / coverage.MERGED_NAME,
                    ownership_of=lambda source: rtl_source_ownership(workspace, source, ownership),
                    cases=len(cases_report),
                ),
                report_dir,
            )
        elif coverage_unavailable:
            cases_payload["coverage"] = coverage.brief(
                coverage.write_unavailable(report_dir, coverage_unavailable), report_dir
            )
            summary_text += f"ecc-fe: coverage not collected: {coverage_unavailable}\n"
            sim_log.write_text(summary_text, encoding="utf-8")
        else:
            (report_dir / coverage.REPORT_NAME).unlink(missing_ok=True)
        atomic_write_json(str(cases_json), cases_payload)
        atomic_write_json(str(run_root / "cases.json"), cases_payload)
        _prune_run_history(runs_root, _setting_int(workspace, "sim_history_limit", 20, minimum=1))
        atomic_write_json(str(history_json), _simulation_history(runs_root, run_id))
        update_substep_ok(
            step,
            SimSubFlowEnum.simulate.value,
            all_ok,
            info={
                "cases": len(cases_report),
                "failed_cases": failed_cases,
                "run_id": run_id,
                "run_dir": str(run_root),
                "suite": suite,
                "regression": regression,
            },
        )

    def _write_report(self, step: WorkspaceStep) -> None:
        cases_json = Path(step.report["dir"]) / "cases.json"
        compile_state, compile_info = self._substep_status(step, SimSubFlowEnum.compile.value)
        data = cases_json.read_bytes()
        cases_payload = json.loads(data)
        cases = cases_payload.get("cases") if isinstance(cases_payload, dict) else None
        if not isinstance(cases, list):
            cases = []
        failed_cases = [
            str(case.get("name", "")) if isinstance(case, dict) else ""
            for case in cases if not self._case_report_ok(case)
        ]
        total_cases = len(cases)
        sim_ok = compile_state == "Success" and total_cases > 0 and not failed_cases

        if compile_info.get("skipped"):
            compile_status = "skipped"
        elif compile_state == "Success":
            compile_status = "done"
        else:
            compile_status = "fail"

        payload: dict[str, Any] = {
            "compile":  compile_status,
            "simulate": "pass" if sim_ok else "fail",
            "cases_sha256": hashlib.sha256(data).hexdigest(),
        }
        if isinstance(cases_payload, dict) and cases_payload.get("suite"):
            payload["suite"] = str(cases_payload.get("suite"))
        if isinstance(cases_payload, dict) and cases_payload.get("run_id"):
            payload["run_id"] = str(cases_payload.get("run_id"))
        if isinstance(cases_payload, dict) and cases_payload.get("regression"):
            payload["regression"] = cases_payload.get("regression")
        if total_cases > 0:
            payload["cases"] = total_cases
            payload["failed_cases"] = failed_cases
        atomic_write_json(step.report["step"], payload)
        update_substep_ok(step, SimSubFlowEnum.report.value, True)

    @staticmethod
    def _substep_status(step: WorkspaceStep, name: str) -> tuple[str, dict[str, Any]]:
        data = json_read(step.subflow.get("path", ""))
        for entry in data.get("steps", []):
            if entry.get("name") == name:
                return str(entry.get("state", "")), dict(entry.get("info", {}) or {})
        return "", {}
