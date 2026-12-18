"""Run the ECC-FE CLI acceptance suites and retain the evidence."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fecompiler.resources import tool_executable
from fecompiler.tools.slang.runner import _slang_cmd
from fecompiler.tools.verilator.command import verilator_cmd
from fecompiler.tools.verilator.program_build import compiler_name

SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
THIRDPARTY = ROOT / "fecompiler/thirdparty"
SUITES = {
    "combinational": (("gate_regression.py", "--suite", "combinational"),),
    "sequential": (("gate_regression.py", "--suite", "sequential"), ("stimulus_regression.py",)),
    "cpu": (("cross_core_regression.py",),),
    "cdc": (("cdc_protocol_regression.py",), ("formal_regression.py",)),
    "crossings": (("cdc_regression.py",),),
}
OPT_IN = {"cdc", "crossings"}


def preflight(suite: str) -> tuple[dict[str, str], list[str]]:
    tools = {"ecc-fe": shutil.which("ecc-fe")}
    if suite == "crossings":
        tools.update((name, tool_executable(name)) for name in ("yosys", "clockcross", "rtl-buddy-cdc"))
        return (
            {name: path for name, path in tools.items() if path},
            [name for name, path in tools.items() if not path],
        )
    tools.update((name, shutil.which(name)) for name in ("g++", "make"))
    tools["slang"] = shutil.which(_slang_cmd())
    tools["verilator"] = shutil.which(verilator_cmd())
    if suite == "cpu":
        compiler = compiler_name(os.environ)
        prefix = os.getenv("RISCV_PREFIX") or compiler.removesuffix("gcc") or "riscv64-unknown-elf-"
        for name in ("gcc", "ld", "objdump", "objcopy"):
            tools[f"riscv-{name}"] = shutil.which(prefix + name)
        tools["hexdump"] = shutil.which(os.getenv("HEXDUMP_BIN") or "hexdump")
    elif suite == "cdc":
        tools.update((name, tool_executable(name)) for name in (
            "yosys", "clockcross", "rtl-buddy-cdc", "sby", "yosys-smtbmc", "bitwuzla",
        ))
    else:
        tools.update((name, tool_executable(name)) for name in ("yosys", "iverilog", "vvp"))
    missing = [name for name, path in tools.items() if not path]
    found = {name: path for name, path in tools.items() if path is not None}
    if suite == "cpu":
        for name, relative in (
            ("Spike reference", "SoC/tools/riscv32-spike-so"),
            ("ysyxSoC build script", "SoC/scripts/build_test.sh"),
            ("PicoRV32 submodule", "picorv32/picorv32.v"),
            ("Ibex submodule", "ibex/rtl/ibex_core.sv"),
        ):
            path = THIRDPARTY / relative
            if path.is_file():
                found[name] = str(path)
            else:
                missing.append(f"{name} ({path})")
    return found, missing


def evidence(directory: Path, suite: str) -> list[dict]:
    manifests = sorted(directory.glob("**/handoff/*/handoff.json"))
    assert len(manifests) == {"cpu": 4, "cdc": 2}.get(suite, 1), manifests
    rows = []
    for path in manifests:
        manifest = json.loads(path.read_text())
        flow = manifest["flow"]
        assert flow["status"] == "complete" and manifest["standalone_check"]["status"] == "pass"
        report = path.parents[2] / "runs" / path.parent.name / "sim_verilator/report/cases.json"
        row = {"manifest": str(path), "cases_report": str(report), "top": manifest["design"]["top"]}
        if suite == "cpu":
            row["difftest"] = flow["handoff_policy"]["evidence"]["difftest"]
        elif suite == "cdc":
            cases = json.loads(report.read_text())["cases"]
            assert cases and all(case["ok"] for case in cases), cases
            row["formal_results"] = {case["name"]: case["formal_result"] for case in cases}
        else:
            assert [step["step"] for step in flow["steps"]] == ["prepare", "review", "elab", "lint", "sim"]
            assert all(step["state"] == "success" and not step["stale"] for step in flow["steps"])
            case, = json.loads(report.read_text())["cases"]
            assert case["stimulus"]["reference_check"] == case["gate_equivalence"]["status"] == "passed"
            row["scoreboard"] = case["stimulus"]["scoreboard"]
            row["gate_samples"] = case["gate_equivalence"]["compared"]
        rows.append(row)
    return rows


def run_suite(suite: str, directory: Path, output: Path, check_tools: bool) -> dict:
    tools, missing = preflight(suite)
    argv = [sys.executable, "-B", str(SCRIPT), "--suite", suite, "--output", str(output)]
    if check_tools:
        argv.append("--check-tools")
    result = {"suite": suite, "status": "ready", "tools": tools, "missing": missing,
              "logs": [], "bundles": [], "replay_command": shlex.join(argv)}
    if missing:
        result["status"] = "missing_dependencies"
    elif not check_tools:
        directory.mkdir()
        env = {**os.environ, "TMPDIR": str(directory), "XDG_STATE_HOME": str(directory / "state")}
        for script, *args in SUITES[suite]:
            if script == "cdc_protocol_regression.py":
                args.extend(("--output", str(directory / "protocol")))
            if script == "cdc_regression.py":
                args.extend(("--output", str(directory / "static")))
            log = directory / Path(script).with_suffix(".log")
            result["logs"].append(str(log))
            with log.open("w") as stream:
                child = subprocess.run([sys.executable, "-B", str(SCRIPT.with_name(script)), *args],
                                       cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT)
            if child.returncode != 0:
                result["status"] = "failed"
                result["exit_code"] = child.returncode
                return result
        try:
            if suite == "crossings":
                from cdc_regression import CASES

                reports = sorted((directory / "static").glob("*/runs/check/review_fe/report/rtl_review.json"))
                assert {path.parents[4].name for path in reports} == CASES.keys(), reports
                result["review_reports"] = [str(path) for path in reports]
            else:
                result["bundles"] = evidence(directory, suite)
            if suite == "cdc":
                protocol = directory / "protocol"
                result["protocol_reports"] = [
                    str(path) for path in sorted(protocol.glob("*/runs/check/sim_verilator/report/cases.json"))
                ]
                result["formal_job_statuses"] = [
                    str(path) for path in sorted(protocol.glob("formal_*/status"))
                ]
                assert len(result["protocol_reports"]) == 7
                assert len(result["formal_job_statuses"]) == 12
        except (AssertionError, KeyError, OSError, ValueError, TypeError) as error:
            result["status"] = "invalid_evidence"
            result["error"] = f"{type(error).__name__}: {error}"
        else:
            result["status"] = "passed"
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=SUITES, action="append", help="Repeat to select suites (cdc and crossings are opt-in)")
    parser.add_argument("--output", type=Path, default=ROOT / "build/cli-acceptance",
                        help="Parent directory for a fresh run and its summary")
    parser.add_argument("--check-tools", action="store_true", help="Check dependencies without running the suites")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without -O or PYTHONOPTIMIZE to keep validation enabled")

    output = args.output.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(dir=output, prefix="run-"))
    print(f"Run directory {run}", file=sys.stderr, flush=True)
    suites = list(dict.fromkeys(args.suite or [name for name in SUITES if name not in OPT_IN]))
    with ThreadPoolExecutor(max_workers=len(suites)) as pool:
        futures = [pool.submit(run_suite, name, run / name, output, args.check_tools) for name in suites]
        results = [future.result() for future in futures]
    expected = "ready" if args.check_tools else "passed"
    ok = all(row["status"] == expected for row in results)
    summary = {"schema_version": 1, "status": expected if ok else "failed", "suites": results}
    payload = json.dumps(summary, indent=2) + "\n"
    (run / "summary.json").write_text(payload, encoding="utf-8")
    print(payload, end="")
    for row in results:
        print(f"{row['suite']} {row['status']}", file=sys.stderr)
        if row["status"] != expected:
            if row["missing"]:
                print(f"Missing dependencies: {', '.join(row['missing'])}", file=sys.stderr)
            print(f"Replay: {row['replay_command']}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
