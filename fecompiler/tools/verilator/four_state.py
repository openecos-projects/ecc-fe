"""Icarus Verilog sampling for clocked four-state RTL verification cases."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.rtl_inputs import defines, incdirs, library_dirs, library_extensions, rtl_files
from fecompiler.tools.common.tool_config import design_parameter_overrides

_MONITOR = "ecc_fe_four_state_monitor"


def _monitor(top: str, check: dict) -> str:
    """Use a separate root so the original testbench remains the parameterized top."""
    clock = f"{top}.{check['clock']}"
    signals = [f"{top}.{name}" for name in check["signals"]]
    tests = []
    for index, signal in enumerate(signals):
        # XOR reduction becomes X if any bit is X or Z. Preserve the original
        # vector so a floating input is distinguishable from an unknown value.
        tests.append(f"""      if (^{signal} === 1'bx) begin
        $fdisplay(fd, "%0d {index} %b", cycle, {signal});
        $fclose(fd);
        disable sample;
      end""")
    body = "\n".join(tests)
    return f"""`timescale 1ns/1ps
module {_MONITOR};
  integer fd;
  reg [63:0] cycle;
  initial begin : sample
    fd = $fopen("four-state.txt", "w");
    if (!fd) $fatal(1, "Cannot write four-state evidence");
    if ($bits({clock}) != 1) $fatal(1, "four_state.clock must be one bit");
    $dumpfile("four-state.vcd");
    $dumpvars(0, {clock}, {", ".join(signals)});
    cycle = {check["start_cycle"]};
    repeat ({check["start_cycle"] - 1}) @(posedge {clock});
    repeat ({check["cycles"]}) begin
      @(posedge {clock});
      if ({clock} !== 1'b1) $fatal(1, "Invalid four-state clock rising edge");
      @(negedge {clock});
      if ({clock} !== 1'b0) $fatal(1, "Invalid four-state clock falling edge");
{body}
      cycle = cycle + 1;
    end
    $fdisplay(fd, "complete");
    $fclose(fd);
  end
endmodule
"""


def _variants(program: Path, top: str) -> list[dict[str, str]]:
    """Read module scopes and resolved parameter constants from Icarus VVP text."""
    variants = []
    current = None
    with program.open(encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("S_"):
                current = None
                scope = re.match(r'S_\S+ \.scope module, "[^"]+" "([^"]+)" ', line)
                if scope and scope[1] == top:
                    current = {}
                    variants.append(current)
            elif current is not None and line.startswith("P_"):
                param = re.fullmatch(r'P_\S+ \.param/\w+ "([^"]+)" ([01]) \d+ \d+, (.+);', line.strip())
                if not param:
                    raise ValueError(f"unrecognized Icarus parameter record for {top}")
                if param[2] == "0":  # exclude localparam
                    current[param[1]] = param[3]
    if not variants:
        raise ValueError(f"no elaborated {top} instance in {program.name}")
    return variants


def _compile(command: list[str], program: Path, session: Path, log: Path) -> dict | None:
    result = run_tool(
        [command[0], "-o", str(program), *command[1:]], log_path=log, cwd=program.parent,
        session_dir=session, timeout=tool_timeout("sim_compile"),
    )
    if result.timed_out:
        return {"kind": "timeout", "message": "Icarus Verilog compilation timed out"}
    if result.returncode or not program.is_file():
        lines = result.output.strip().splitlines()
        return {"kind": "compile", "message": lines[0][:300] if lines else "Icarus Verilog build failed"}
    return None


def build(workspace: dict, settings: dict, case: dict, directory: Path, session: Path) -> Path | None:
    top = settings["top"]
    monitor = directory / "monitor.sv"
    program = directory / "simulation.vvp"
    log = Path(case["compile_log"])
    case.update(kind="four_state", four_state=settings["four_state"])
    base = [tool_executable("iverilog") or "iverilog", "-g2012"]
    for path in incdirs(workspace):
        base.extend(["-I", path])
    for macro in defines(workspace):
        base.extend(["-D", macro])
    for path in library_dirs(workspace):
        base.extend(["-y", path])
    for suffix in library_extensions(workspace):
        base.extend(["-Y", suffix])
    design = rtl_files(workspace)
    command = [*base, "-s", top, "-s", _MONITOR]
    for path in dict.fromkeys(Path(src).parent for src in settings["files"]):
        command.extend(["-I", str(path)])
    command.extend(f"-P{top}.{item}" for item in settings["parameters"])
    try:
        monitor.write_text(_monitor(top, settings["four_state"]), encoding="utf-8")
        case["failure"] = _compile([*command, *design, *settings["sources"], str(monitor)], program, session, log)
        if case["failure"]:
            return None
        if settings["strict"]:
            dut = workspace["top_module"]
            reference = directory / "design.vvp"
            overrides = design_parameter_overrides(workspace)
            args = [*base, "-s", dut, *(f"-P{dut}.{item}" for item in overrides), *design]
            case["parameter_check"] = {"top": dut, "status": "unverified"}
            ref_log = directory / "design.log"
            case["failure"] = _compile(args, reference, session, ref_log)
            if case["failure"]:
                case["log"] = str(ref_log)
                return None
            expected = _variants(reference, dut)[0]
            actual = _variants(program, dut)
            case["parameter_check"].update(design=[expected], simulation=actual)
            if any(item.split("=", 1)[0] not in expected for item in overrides):
                raise ValueError(f"missing declared parameter in {dut}")
            if any(values != expected for values in actual):
                case["parameter_check"]["status"] = "mismatch"
                case["failure"] = {
                    "kind": "parameter_mismatch",
                    "message": f"{dut} parameter mismatch: design {expected}, simulation {actual}",
                }
                return None
            case["parameter_check"]["status"] = "matched"
    except (OSError, ValueError) as error:
        case["failure"] = {"kind": "tool_error" if isinstance(error, OSError) else "unverified",
                           "message": str(error)}
        with log.open("a", encoding="utf-8") as stream:
            stream.write(f"Icarus Verilog: {error}\n")
        return None
    return program


def evidence(directory: Path, case: dict[str, Any]) -> dict | None:
    check = case["four_state"]
    try:
        result = (directory / "four-state.txt").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        result = ""
    if result == "complete":
        return None
    match = re.fullmatch(r"(\d{1,10}) (\d{1,10}) ([01xz]+)", result)
    if (match and int(match[2]) < len(check["signals"])
            and check["start_cycle"] <= int(match[1]) < check["start_cycle"] + check["cycles"]
            and ("x" in match[3] or "z" in match[3])):
        cycle = int(match[1])
        signal = f'{case["top"]}.{check["signals"][int(match[2])]}'
        value = match[3]
        return {
            "kind": "four_state", "cycle": cycle, "signal": signal, "value": value,
            "message": f"cycle {cycle}: {signal} = {value} (X/Z detected)",
        }
    return {"kind": "unverified", "message": "four-state sampling window did not complete"}
