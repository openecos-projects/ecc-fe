"""Compare generated RTL stimulus against a generic zero-delay Yosys netlist."""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.allflow.profile import user_top_module
from fecompiler.tools.common import rtl_inputs
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.tool_config import design_parameter_overrides
from fecompiler.tools.verilator.stimulus import InputCheck
from fecompiler.tools.review.probe_script import _paths_with_whitespace, read_design
from fecompiler.tools.review.yosys_env import (
    _resolve_yosys, _select_yosys_frontend, _yosys_runtime_env,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rows(path: Path, columns: list[str]) -> list[list[str]]:
    rows = []
    with path.open(encoding="ascii") as stream:
        for line_number, line in enumerate(stream):
            fields = line.rstrip("\n").split("\t")
            if len(fields) != len(columns) + 1 or fields[0] != str(line_number):
                raise ValueError(f"malformed sample {line_number} in {path.name}")
            if any(not re.fullmatch(r"[01xXzZ]+", value) for value in fields[1:]):
                raise ValueError(f"invalid four-state value at sample {line_number} in {path.name}")
            rows.append([value.lower() for value in fields[1:]])
    return rows


def compare(
    workspace: dict[str, Any], info: dict[str, Any], *, plusargs: list[str],
) -> dict[str, Any]:
    """Synthesize this workspace and compare Icarus traces using the same bench."""
    folder = Path(info["vectors"]).parent
    netlist = folder / "gate_netlist.v"
    script = folder / "gate_synth.ys"
    yosys_log = folder / "gate_synth.log"
    rtl_trace = folder / "rtl_samples.tsv"
    gate_trace = folder / "gate_samples.tsv"
    iverilog = tool_executable("iverilog") or shutil.which("iverilog")
    vvp = tool_executable("vvp") or shutil.which("vvp")
    yosys = _resolve_yosys()
    result: dict[str, Any] = {
        "status": "incomplete", "tool": "yosys + iverilog", "top": user_top_module(workspace),
        "expected_samples": info["expected_samples"],
        "tools": {"yosys": yosys, "iverilog": iverilog, "vvp": vvp},
        "artifacts": {"script": str(script), "yosys_log": str(yosys_log),
                      "netlist": str(netlist), "rtl_trace": str(rtl_trace),
                      "gate_trace": str(gate_trace)},
    }
    if not (iverilog and vvp and yosys):
        result["reason"] = "Yosys, Icarus Verilog and VVP are required when testbench.gate=true"
        return result
    inputs = {
        "rtl_files": rtl_inputs.rtl_files(workspace),
        "incdirs": rtl_inputs.incdirs(workspace), "defines": rtl_inputs.defines(workspace),
        "libdirs": rtl_inputs.library_dirs(workspace),
        "libexts": rtl_inputs.library_extensions(workspace),
    }
    top = result["top"]
    files = inputs.get("rtl_files", [])
    if not top or not files:
        result["reason"] = "could not resolve the prepared RTL sources and top module"
        return result
    if _paths_with_whitespace(inputs):
        result["reason"] = "Yosys synthesis cannot safely read source paths containing whitespace"
        return result
    tokens = [top, str(folder), *design_parameter_overrides(workspace),
              *(str(value) for values in inputs.values() for value in values)]
    if any(re.search(r'[;#\r\n\\"]', token) for token in tokens):
        result["reason"] = "Yosys inputs contain unsupported script control characters"
        return result
    frontend = _select_yosys_frontend(yosys, inputs)
    try:
        lines = read_design(inputs, top, frontend, tuple(design_parameter_overrides(workspace)))
    except (OSError, ValueError, RuntimeError) as error:
        result["reason"] = f"could not prepare Yosys inputs: {error}"
        return result
    try:
        result["vectors_sha256"] = _sha256(Path(info["vectors"]))
        if result["vectors_sha256"] != info["vectors_sha256"]:
            raise ValueError("input vectors changed before gate comparison")
        script.write_text("\n".join([
            *lines, "proc", "flatten", "opt", "check -assert",
            # Techmap produces generic gates. Avoid an unnecessary ABC subprocess
            # that can hang with long temporary paths on some Yosys builds.
            f"synth -noabc -top {top}",
            "check -assert", f'write_verilog -noattr "{netlist}"', "",
        ]), encoding="utf-8")
        for stale in (netlist, rtl_trace, gate_trace):
            stale.unlink(missing_ok=True)
        synthesis = run_tool(
            [yosys, "-s", str(script)], log_path=yosys_log, cwd=folder,
            env=_yosys_runtime_env(yosys), timeout=tool_timeout("mapping"),
            session_dir=folder / "tool_session",
        )
        if synthesis.timed_out or synthesis.returncode or not netlist.is_file():
            result["reason"] = "Yosys synthesis failed or timed out"
            return result
        original_bench = Path(info["source"])
        rtl_bench = folder / "rtl_tb.sv"
        gate_bench = folder / "gate_tb.sv"
        # Hex formatting would merge distinct values such as x000 and x001 into X.
        bench_text = original_bench.read_text(encoding="ascii").replace("%h", "%b")
        rtl_bench.write_text(bench_text.replace('"samples.tsv"', '"rtl_samples.tsv"'), encoding="ascii")
        # Yosys has already elaborated parameter overrides into the netlist.
        gate_text = re.sub(
            rf"(  {re.escape(top)}) #\([^\n]*\)( dut \()", r"\1\2", bench_text, count=1,
        )
        gate_bench.write_text(gate_text.replace('"samples.tsv"', '"gate_samples.tsv"'), encoding="ascii")
        common_args = []
        for incdir in inputs.get("incdirs", []):
            common_args.extend(["-I", str(incdir)])
        for define in inputs.get("defines", []):
            common_args.extend(["-D", str(define)])
        for libdir in inputs.get("libdirs", []):
            common_args.extend(["-y", str(libdir)])
        for suffix in inputs.get("libexts", []):
            common_args.extend(["-Y", str(suffix)])
        sources = [str(rtl_bench), *files]
        compile_rtl = run_tool(
            [iverilog, "-g2012", *common_args, "-s", "ecc_fe_stimulus_tb",
             "-o", "rtl.vvp", *sources],
            log_path=folder / "rtl_compile.log", cwd=folder, timeout=tool_timeout("sim_compile"),
            session_dir=folder / "tool_session",
        )
        if compile_rtl.timed_out or compile_rtl.returncode:
            result["reason"] = "Icarus could not compile the RTL reference simulation"
            return result
        compile_gate = run_tool(
            [iverilog, "-g2012", "-I", str(folder), *common_args, "-s",
             "ecc_fe_stimulus_tb", "-o", "gate.vvp", str(gate_bench), str(netlist)],
            log_path=folder / "gate_compile.log", cwd=folder, timeout=tool_timeout("sim_compile"),
            session_dir=folder / "tool_session",
        )
        if compile_gate.timed_out or compile_gate.returncode:
            result["reason"] = "Icarus could not compile the synthesized netlist simulation"
            return result
        for program, trace, label in (
            ("rtl.vvp", rtl_trace, "RTL"), ("gate.vvp", gate_trace, "gate netlist"),
        ):
            simulation = run_tool(
                [vvp, "-N", program, *plusargs], log_path=folder / f"{label.replace(' ', '_')}_sim.log",
                cwd=folder, timeout=tool_timeout("sim_case"),
                session_dir=folder / "tool_session",
            )
            if (simulation.timed_out or simulation.returncode
                    or not trace.is_file()
                    or f"ECC_FE_STIMULUS_DONE {info['expected_samples']}" not in simulation.output.splitlines()):
                result["reason"] = f"{label} simulation failed or produced incomplete samples"
                return result
        rtl_rows = _rows(rtl_trace, info["columns"])
        gate_rows = _rows(gate_trace, info["columns"])
        # Matching traces alone could mean both simulations drove the same wrong
        # inputs. For equal traces it is sufficient to check the schedule once.
        if rtl_rows == gate_rows and len(rtl_rows) == info["expected_samples"]:
            check = InputCheck(info)
            signals = [*info["inputs"]]
            if info.get("reset"):
                signals.append(info["reset"].partition(":")[0])
            if info["strategy"] == "fifo":
                signals.append("in_ready")
            with Path(info["vectors"]).open("rb") as vectors:
                for index, row in enumerate(rtl_rows):
                    sample = dict(zip(info["columns"], row, strict=True))
                    check.observe(index, vectors.readline(1026), {k: int(sample[k], 2) for k in signals})
                check.finish(vectors.read(1))
        compared = 0
        difference = None
        for index, (rtl, gate) in enumerate(zip(rtl_rows, gate_rows)):
            compared += 1
            for column, rtl_value, gate_value in zip(info["columns"], rtl, gate, strict=True):
                if rtl_value != gate_value:
                    difference = {
                        "sample": index, "signal": column,
                        "rtl": rtl_value, "gate": gate_value,
                    }
                    break
            if difference:
                break
        result.update(
            status=("passed" if len(rtl_rows) == len(gate_rows) == info["expected_samples"]
                    and difference is None else "failed"),
            samples_rtl=len(rtl_rows), samples_gate=len(gate_rows), compared=compared,
            first_difference=difference, netlist_sha256=_sha256(netlist),
        )
        if result["status"] != "passed" and difference is None:
            result["reason"] = "RTL and gate traces have different or incomplete sample counts"
        return result
    except (OSError, ValueError, RuntimeError) as error:
        result["reason"] = f"gate simulation comparison failed: {error}"
        return result
