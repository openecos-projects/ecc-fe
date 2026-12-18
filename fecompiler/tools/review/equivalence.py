"""Prove equivalence of the elaborated RTL and this review's mapped netlist."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.review.yosys_env import _yosys_runtime_env
from fecompiler.utility.atomic_write import atomic_write_json

_DEPTH = 6


def _config(top: str) -> str:
    # Hide internal match points so that even feedback through a second output
    # stays inside a single proof. Preserve clock edges on both sides.
    prepare = f"""prep -top {top} -flatten
check -assert
clk2fflogic
memory_map -formal
opt_clean
rename -hide"""
    return f"""[gold]
read_rtlil original.il
{prepare}

[gate]
read_liberty -ignore_miss_func -ignore_miss_data_latch cells.lib
read_verilog mapped.v
{prepare}

[collect *]
group *

[strategy induction]
use sat
depth {_DEPTH}
"""


def _outputs(probe: dict) -> dict[str, int]:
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
    return outputs


def _append_diagnostics(job: Path, log: Path) -> None:
    """Retain bounded diagnostics before removing the private EQY workspace."""
    sources = [*job.glob("*.log"), *job.glob("strategies/*/induction/run.log")]
    with log.open("ab") as target:
        for source in sorted(sources):
            if source.name == "logfile.txt":
                continue
            target.write(f"\n--- {source.relative_to(job)} (tail) ---\n".encode())
            with source.open("rb") as stream:
                stream.seek(max(0, source.stat().st_size - 16384))
                shutil.copyfileobj(stream, target)


def _verdict(work: Path, result: dict, code: int, trace: Path) -> None:
    """EQY v0.68 returns FAIL for both an unsuccessful induction and a witness."""
    job = work / "proof"
    lines = (job / "partition.list").read_text(encoding="utf-8").splitlines()
    if len(lines) != 1:
        raise ValueError(f"expected one joint EQY partition, got {len(lines)}")
    module, name, *_ = lines[0].split()
    if module != result["top"] or not re.fullmatch(r"[A-Za-z0-9_]+\.[A-Za-z0-9_]+", name):
        raise ValueError("unexpected EQY partition name")
    info = json.loads((job / "partitions" / f"{name}.json").read_text(encoding="utf-8"))["partition"]
    expected = {port: list(range(width)) for port, width in result["outputs"].items()}
    if info["name"] != name or info["outbits"] != expected or info["crossbits"]:
        raise ValueError("EQY partition does not cover all top output bits together")
    strategy = job / "strategies" / name / "induction"
    status = (strategy / "status").read_text(encoding="utf-8").strip()
    result.update(partition=name, solver_status=status)
    if code == 0 and status == "PASS" and (job / "PASS").is_file() and not (job / "FAIL").exists():
        result.update(status="proven", reason="")
    elif code == 2 and (job / "FAIL").is_file() and not (job / "PASS").exists() and status in {"UNKNOWN", "FAIL"}:
        if status == "UNKNOWN":
            result.update(status="unknown", reason=f"induction was inconclusive for {name}")
            return
        witness = strategy / "trace.vcd"
        if not witness.is_file() or not witness.stat().st_size:
            raise ValueError(f"missing EQY counterexample for {name}")
        witness.replace(trace)
        result.update(status="counterexample", reason=f"RTL and mapped outputs differ in {name}", trace=str(trace))
    else:
        raise ValueError(f"inconsistent EQY result for {name}: exit {code}, strategy {status}")


def run_equivalence(step: Any, probe: dict, mapping: dict, work: Path) -> dict:
    report = Path(step.report["dir"])
    path = report / "equivalence.json"
    log = report / "equivalence.log"
    result = {
        "status": "tool_error", "top": probe.get("top_module"), "report": str(path),
        "strategy": "sat", "depth": _DEPTH, "group": "all_outputs",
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
            result["outputs"] = _outputs(probe)
            mapped = work / "mapped.v"
            shutil.copyfile(mapping["netlist"], mapped)
            for key, source in (("rtlil", work / "original.il"), ("netlist", mapped)):
                with source.open("rb") as stream:
                    result[f"{key}_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            (work / "proof.eqy").write_text(_config(result["top"]), encoding="utf-8")
            run = run_tool(
                [executable, "proof.eqy"], cwd=work, log_path=log, session_dir=Path(step.script["dir"]),
                env=_yosys_runtime_env(probe["command"][0]), timeout=tool_timeout("equivalence"),
            )
            result["returncode"] = run.returncode
            if run.returncode:
                _append_diagnostics(work / "proof", log)
            if run.timed_out:
                result.update(status="timeout", reason="EQY equivalence check timed out")
            elif run.returncode not in (0, 2):
                result["reason"] = next(
                    (line for line in run.output.splitlines() if "ERROR:" in line),
                    f"EQY exited with code {run.returncode}",
                )
            else:
                _verdict(work, result, run.returncode, report / "counterexample.vcd")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            result["reason"] = f"EQY check failed: {error}"
    if log.is_file():
        result["log"] = str(log)
    atomic_write_json(path, result)
    return result
