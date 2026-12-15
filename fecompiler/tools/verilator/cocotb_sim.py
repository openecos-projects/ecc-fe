"""Build one Verilator DUT and check cocotb's per-test XML in isolated runs."""

from __future__ import annotations

import math
import os
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from fecompiler.resources import frontend_repo_root
from fecompiler.tools.common.process import ToolResult, run_tool, tool_timeout
from fecompiler.tools.common.rtl_inputs import (
    rtl_files, verilator_define_args, verilator_incdir_args, verilator_library_args,
)
from fecompiler.tools.common.tool_config import config_text, design_parameter_overrides
from fecompiler.tools.verilator import coverage, functional
from fecompiler.tools.verilator.command import verilator_cmd
from fecompiler.utility.atomic_write import atomic_write_json


def _environment() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "PYTEST_CURRENT_TEST", "PYTHONOPTIMIZE", "COCOTB_TESTCASE", "COCOTB_TEST_FILTER",
        "COCOTB_RANDOM_SEED", "RANDOM_SEED", "WAVES", "GUI", "PYTHONHOME",
    ):
        env.pop(key, None)
    # A packaged CLI must let the simulator load the external Python libraries.
    if "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    elif "_PYI_APPLICATION_HOME_DIR" in env:
        env.pop("LD_LIBRARY_PATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _invoke(python: str, job: dict, log: Path, session_dir: Path, timeout: str) -> ToolResult:
    runner = frontend_repo_root() / "fecompiler/tools/verilator/cocotb_runner.py"
    config = log.parent / "runner.json"
    atomic_write_json(config, job)
    env = _environment()
    # Ignore project bytecode from an older test with the same size and mtime.
    env["PYTHONPYCACHEPREFIX"] = str(log.parent / "pycache")
    return run_tool(
        [python, str(runner), str(config)], env=env, cwd=log.parent,
        log_path=log, timeout=tool_timeout(timeout), session_dir=session_dir,
    )


def build(
    workspace: dict, directory: Path, session_dir: Path, *, waves: bool,
    code_coverage: bool, goals: list[dict],
) -> dict[str, Any]:
    directory.mkdir()
    log = directory / "compile.log"
    top = config_text(workspace, "top_module")
    parameters = design_parameter_overrides(workspace)
    result = {
        "kind": "cocotb", "top": top, "compile_log": str(log), "log": str(log),
        "design_parameters": {"applied": parameters, "not_applied": []},
        "ok": False, "failure": None, "returncode": None, "metrics": None,
    }
    try:
        config = run_tool(
            ["cocotb-config", "--python-bin"], env=_environment(), cwd=directory,
            timeout=10, session_dir=session_dir,
        )
        python = config.output.strip()
        if config.timed_out or config.returncode or not Path(python).is_file():
            raise OSError(f"cocotb-config --python-bin failed: {python}")
        verilator = shutil.which(verilator_cmd())
        if not verilator:
            raise OSError("Verilator executable not found")
        job = {
            "top": top, "verilator": str(Path(verilator).absolute()),
            "build": str(directory / "obj_dir"), "waves": waves,
            "sources": rtl_files(workspace),
            "args": [
                "--timing", "-Wno-fatal",
                *verilator_incdir_args(workspace), *verilator_library_args(workspace),
                *verilator_define_args(workspace), *(f"-G{item}" for item in parameters),
                *(coverage.BUILD_ARGS if code_coverage else ()),
                *(functional.BUILD_ARGS if goals else ("--assert",)),
            ],
        }
        tool = _invoke(python, job, log, session_dir, "sim_compile")
        if tool.timed_out or tool.returncode:
            result["failure"] = {
                "kind": "timeout" if tool.timed_out else "compile",
                "message": f"cocotb build failed, see {log}",
            }
        else:
            result["python"] = python
            result["verilator"] = job["verilator"]
    except OSError as error:
        message = f"could not build cocotb simulation: {error}"
        log.write_text(message + "\n", encoding="utf-8")
        result["failure"] = {"kind": "tool_error", "message": message}
    return result


def check_xml(path: Path, case: dict, *, strict: bool) -> dict[str, str] | None:
    """Require exactly one matching result. Filtered siblings are reported as skipped."""
    spec = case["cocotb"]
    script = Path(spec["file"])
    expected = f"{script.stem}.{spec['test']}"
    try:
        root = ET.parse(path).getroot()
        if root.tag != "testsuites":
            raise ValueError("expected testsuites")
        matches = []
        for test in root.findall("./testsuite/testcase"):
            if test.get("classname") == script.stem and test.get("name") == spec["test"]:
                matches.append(test)
            elif test.find("skipped") is None:
                raise ValueError(f"unexpected test {test.get('name')}")
        if len(matches) != 1:
            raise ValueError(f"expected one matching test, found {len(matches)}")
        test = matches[0]
        if test.find("skipped") is not None:
            return {"kind": "not_run", "message": f"cocotb skipped {expected}"}
        if Path(test.get("file", "")).resolve() != script:
            raise ValueError("test source differs from the manifest")
        seeds = root.findall("./testsuite/property[@name='random_seed']")
        if len(seeds) != 1:
            raise ValueError("expected one random seed")
        case["random_seed"] = int(seeds[0].get("value", ""))
        if "seed" in case and case["random_seed"] != case["seed"]:
            raise ValueError(f"expected seed {case['seed']}")
        for child in test:
            if child.tag in {"failure", "error"}:
                reason = child.get("error_msg") or child.get("message") or child.text or child.tag
                return {"kind": "cocotb", "message": f"{expected}: {reason[:500]}"}
            if child.tag not in {"system-out", "system-err"}:
                raise ValueError(f"unexpected result {child.tag}")
        if strict:
            elapsed = float(test.get("sim_time_ns", ""))
            if not math.isfinite(elapsed) or elapsed <= 0:
                raise ValueError("strict verification requires simulation time to advance")
    except (OSError, ET.ParseError, ValueError, LookupError, RuntimeError) as error:
        return {"kind": "unverified", "message": f"cannot verify {expected}: {error}"}
    return None


def simulate(
    case: dict, directory: Path, session_dir: Path, goals: list[dict], *, strict: bool,
) -> None:
    spec = case["cocotb"]
    results = directory / "results.xml"
    case.update(results_xml=str(results), judged_by=["exit_status", "cocotb_xml"], assertions_requested=True)
    job = {
        **spec, "top": case["top"], "verilator": case["verilator"],
        "build": str(Path(case["compile_log"]).parent / "obj_dir"),
        "seed": case.get("seed"), "waves": spec.get("waves", False),
        "plusargs": case["plusargs"],
    }
    log = Path(case["log"])
    try:
        result = _invoke(case["python"], job, log, session_dir, "sim_case")
    except OSError as error:
        log.write_text(str(error) + "\n", encoding="utf-8")
        case["failure"] = {"kind": "tool_error", "message": str(error)}
        return
    case["returncode"] = result.returncode
    if result.timed_out:
        failure = {"kind": "timeout", "message": "cocotb simulation timed out"}
    else:
        failure = check_xml(results, case, strict=strict)
        if result.returncode and (not failure or failure["kind"] != "cocotb"):
            failure = {"kind": "tool_error", "message": f"cocotb exited with status {result.returncode}"}
    case.update(ok=failure is None, failure=failure)
    if goals:
        case["functional_hits"] = functional.collect(directory / "coverage.dat", goals, case=case)
