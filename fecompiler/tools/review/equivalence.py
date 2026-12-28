"""Prove equivalence of the elaborated RTL and this review's mapped netlist."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from fecompiler.allflow.steps import EQY_TOOLS
from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.review.yosys_env import _yosys_runtime_env
from fecompiler.utility.atomic_write import atomic_write_json


def _config(top: str, *, strengthen: bool) -> str:
    # Map words before lowering clock edges so that their state is sampled
    # like the flip-flops in the mapped implementation. Keep all comparisons
    # in one partition. Internal matches are assertions, never assumptions.
    prepare = f"""prep -top {top} -flatten
check -assert
memory_map -formal
clk2fflogic
opt_clean"""
    if not strengthen:
        prepare += "\nrename -hide"
    match = r"""[match *]
nodefault
gold-match /[A-Za-z_][A-Za-z0-9_]*(?:\[[0-9]+\])?/
""" if strengthen else ""
    # EQY v0.68's SAT strategy combines -set-init-undef with -set-def-formal.
    # For $anyinit cells this can make the base case unsatisfiable. SBY's
    # explicit X propagation keeps arbitrary initial gate state representable.
    return f"""[gold]
read_rtlil original.il
{prepare}

[gate]
read_liberty -ignore_miss_func -ignore_miss_data_latch cells.lib
read_verilog mapped.v
{prepare}

{match}[collect *]
group *

[strategy pdr]
use sby
engine abc pdr
xprop on
option vcd_sim on
"""


def _port_widths(probe: dict) -> tuple[dict[str, int], dict[str, int]]:
    top = probe["top_module"]
    with Path(probe["artifacts"]["netlist"]).open(encoding="utf-8") as stream:
        ports = json.load(stream)["modules"][top]["ports"]
    # EQY uses these identifiers in generated Make targets and partition paths.
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in (top, *ports)):
        raise ValueError("EQY requires simple top and port names without special characters")
    if any(port["direction"] == "inout" for port in ports.values()):
        raise ValueError("EQY does not support bidirectional ports in this flow")
    outputs = {name: len(port["bits"]) for name, port in ports.items() if port["direction"] == "output"}
    if not outputs or not all(outputs.values()):
        raise ValueError("EQY requires at least one output bit")
    inputs = {name: len(port["bits"]) for name, port in ports.items() if port["direction"] == "input"}
    return inputs, outputs


def _append_diagnostics(job: Path, log: Path) -> None:
    """Retain bounded diagnostics before removing the private EQY workspace."""
    sources = [*job.glob("*.log"), *job.glob("strategies/*/pdr/*/logfile.txt")]
    with log.open("ab") as target:
        for source in sorted(sources):
            if source == job / "logfile.txt":
                continue
            target.write(f"\n--- {source.relative_to(job)} (tail) ---\n".encode())
            with source.open("rb") as stream:
                stream.seek(max(0, source.stat().st_size - 16384))
                shutil.copyfileobj(stream, target)


def _verdict(job: Path, result: dict, code: int, trace: Path, *, strengthen: bool = False) -> None:
    """Check the proof boundary and both tools' verdicts before accepting evidence."""
    lines = (job / "partition.list").read_text(encoding="utf-8").splitlines()
    if len(lines) != 1:
        raise ValueError(f"expected one joint EQY partition, got {len(lines)}")
    module, name, *_ = lines[0].split()
    if module != result["top"] or not re.fullmatch(r"[A-Za-z0-9_]+\.[A-Za-z0-9_]+", name):
        raise ValueError("unexpected EQY partition name")
    info = json.loads((job / "partitions" / f"{name}.json").read_text(encoding="utf-8"))["partition"]
    expected = {port: list(range(width)) for port, width in result["outputs"].items()}
    outbits = info["outbits"]
    if (info["name"] != name or info["crossbits"] or not isinstance(outbits, dict)
            or any(outbits.get(port) != bits for port, bits in expected.items())
            or (not strengthen and outbits != expected)):
        raise ValueError("EQY partition does not cover all top output bits together")
    for port, bits in info["inbits"].items():
        if port not in result["inputs"] or not set(bits) <= set(range(result["inputs"][port])):
            raise ValueError("unexpected internal input to EQY partition")
    result["internal_bits"] = sum(len(bits) for port, bits in outbits.items() if port not in expected)
    strategy = job / "strategies" / name / "pdr"
    status = (strategy / "status").read_text(encoding="utf-8").strip()
    solver = strategy / name
    if (solver / "status").read_text(encoding="utf-8").split()[:1] != [status]:
        raise ValueError("inconsistent EQY and SBY status")
    result.update(partition=name, solver_status=status)
    if code == 0 and status == "PASS" and (job / "PASS").is_file() and not (job / "FAIL").exists():
        result.update(status="proven", reason="")
    elif code == 2 and (job / "FAIL").is_file() and not (job / "PASS").exists() and status in {"UNKNOWN", "TIMEOUT", "FAIL"}:
        if status == "TIMEOUT":
            result.update(status="timeout", reason="EQY equivalence check timed out")
            return
        if status == "UNKNOWN":
            result.update(status="unknown", reason=f"PDR was inconclusive for {name}")
            return
        witness = solver / "engine_0/trace.vcd"
        if not witness.is_file() or not witness.stat().st_size:
            raise ValueError(f"missing EQY counterexample for {name}")
        if strengthen and result["internal_bits"]:
            # An internal mismatch does not establish a top-level difference.
            result.update(status="unknown", reason="additional internal signals could not be proven equivalent")
            return
        witness.replace(trace)
        result.update(status="counterexample", reason=f"RTL and mapped outputs differ in {name}", trace=str(trace))
    else:
        raise ValueError(f"inconsistent EQY result for {name}: exit {code}, strategy {status}")


def _attempt(
    work: Path, executable: str, env: dict[str, str], step: Any, result: dict,
    log: Path, timeout: float | None, *, strengthen: bool,
) -> None:
    job = "proof" if strengthen else "outputs"
    config = f"{job}.eqy"
    (work / config).write_text(_config(result["top"], strengthen=strengthen), encoding="utf-8")
    run_log = log if strengthen else work / "outputs.log"
    run = run_tool(
        [executable, config], cwd=work, log_path=run_log, session_dir=Path(step.script["dir"]),
        env=env, timeout=timeout,
    )
    result["returncode"] = run.returncode
    if run.returncode:
        _append_diagnostics(work / job, run_log)
    if not strengthen:
        with log.open("ab") as target, run_log.open("rb") as source:
            target.write(b"\n--- Checking top outputs alone after an inconclusive joint proof ---\n")
            shutil.copyfileobj(source, target)
    if run.timed_out:
        result.update(status="timeout", reason="EQY equivalence check timed out")
    elif run.returncode not in (0, 2):
        result.update(status="tool_error", reason=next(
            (line for line in run.output.splitlines() if "ERROR:" in line),
            f"EQY exited with code {run.returncode}",
        ))
    else:
        _verdict(work / job, result, run.returncode, log.parent / "counterexample.vcd", strengthen=strengthen)


def run_equivalence(step: Any, probe: dict, mapping: dict, work: Path) -> dict:
    report = Path(step.report["dir"])
    path = report / "equivalence.json"
    log = report / "equivalence.log"
    result = {
        "status": "tool_error", "top": probe.get("top_module"), "report": str(path),
        "strategy": "abc_pdr", "group": "all_outputs",
        "liberty_sha256": mapping.get("liberty_sha256"),
    }
    if mapping.get("status") != "complete":
        result.update(status="not_run", reason="review.equivalence requires a complete mapping with review.liberty")
    else:
        try:
            executable = tool_executable("eqy")
            if not executable:
                result["missing_tool"] = "eqy"
                raise ValueError("EQY executable not found on PATH")
            env = _yosys_runtime_env(probe["command"][0])
            for name in EQY_TOOLS:
                if not shutil.which(name, path=env["PATH"]):
                    result["missing_tool"] = name
                    raise ValueError(f"EQY requires {name} on PATH")
            result["inputs"], result["outputs"] = _port_widths(probe)
            mapped = work / "mapped.v"
            shutil.copyfile(mapping["netlist"], mapped)
            for key, source in (("rtlil", work / "original.il"), ("netlist", mapped)):
                with source.open("rb") as stream:
                    result[f"{key}_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            timeout = tool_timeout("equivalence")
            start = time.monotonic()
            _attempt(work, executable, env, step, result, log, timeout, strengthen=True)
            if result.get("internal_bits"):
                result["group"] = "all_outputs_and_internals"
            if result["status"] == "unknown" and result["internal_bits"]:
                # Recheck only the interface before claiming a counterexample.
                remaining = None if timeout is None else timeout - (time.monotonic() - start)
                if remaining is not None and remaining <= 0:
                    result.update(status="timeout", reason="EQY equivalence check timed out")
                else:
                    result["initial_attempt"] = {
                        key: result.pop(key) for key in (
                            "group", "internal_bits", "partition", "solver_status", "returncode", "reason", "status",
                        )
                    }
                    result["group"] = "all_outputs"
                    _attempt(work, executable, env, step, result, log, remaining, strengthen=False)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            result.update(status="tool_error", reason=f"EQY check failed: {error}")
    if log.is_file():
        result["log"] = str(log)
    atomic_write_json(path, result)
    return result
