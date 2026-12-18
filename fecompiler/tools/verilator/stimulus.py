"""Generate bounded, reproducible exploratory stimulus from the simulation interface."""

from __future__ import annotations

import hashlib
import random
import re
import tempfile
from pathlib import Path
from typing import Any

from fecompiler.tools.common.rtl_inputs import rtl_files
from fecompiler.tools.common.sv_module import is_simple_sv_identifier
from fecompiler.tools.common.tool_config import (
    config_list, config_text, design_parameter_overrides,
)
from fecompiler.tools.slang.discovery import simulation_interface
from fecompiler.tools.verilator.scoreboard import Scoreboard

TOP = "ecc_fe_stimulus_tb"


def generate(workspace: dict, directory: Path, mode: str) -> dict[str, Any]:
    if mode not in ("auto", "fifo"):
        raise ValueError("testbench.stimulus must be auto, fifo or off")
    for option in ("top", "suite", "case", "coverage_plan", "pass_pattern"):
        if config_text(workspace, f"testbench_{option}"):
            raise ValueError(f"Generated stimulus conflicts with testbench.{option}")
    for option in ("files", "required", "extra_args"):
        if config_list(workspace, f"testbench_{option}"):
            raise ValueError(f"Generated stimulus conflicts with testbench.{option}")
    if config_text(workspace, "testbench_strict").lower() in ("true", "1"):
        raise ValueError("Exploratory stimulus cannot satisfy testbench.strict. Supply a self-checking testbench.")
    top = config_text(workspace, "top_module") or config_text(workspace, "Top module")
    if not is_simple_sv_identifier(top) or top == TOP:
        raise ValueError(f"Unsupported design top for generated stimulus: {top!r}")
    overrides = design_parameter_overrides(workspace)
    # Only validated integer literals are embedded in the generated instance.
    for item in overrides:
        name, value = item.split("=", 1)
        if not is_simple_sv_identifier(name) or not re.fullmatch(r"-?[0-9]+", value):
            raise ValueError("Generated stimulus supports decimal integer design.parameters only")
    interface = simulation_interface(
        workspace, top, config_text(workspace, "Clock") or None, rtl_files(workspace), overrides,
    )
    return write_bench(
        directory, interface, overrides, mode,
        reset=config_text(workspace, "testbench_reset"),
        edge=config_text(workspace, "testbench_edge", "auto"),
        samples=int(config_text(workspace, "testbench_samples", "256")),
        seed=int(config_text(workspace, "testbench_seed", "1")),
        depth=int(config_text(workspace, "testbench_fifo_depth", "0")),
    )


def _timing(interface: dict, reset: str, edge: str) -> tuple[str, str, int]:
    clock = interface["clock"]
    edges = interface["edges"]
    name, _, level = reset.partition(":")
    inputs = {p["name"] for p in interface["ports"] if p["direction"] == "input" and p["width"] == 1}
    if reset and (name not in inputs or name == clock or level not in ("high", "low")):
        raise ValueError("Set testbench.reset to a one-bit input and active level, e.g. rst_n:low")
    if set(interface["reset_candidates"]) - {name}:
        raise ValueError("Confirm the single reset and polarity with testbench.reset=PORT:low or PORT:high")
    if reset and name in edges and edges[name] != ["posedge" if level == "high" else "negedge"]:
        raise ValueError("testbench.reset polarity conflicts with the observed reset edge")
    if set(interface["clock_candidates"]) - {clock, name}:
        raise ValueError("Multiple clocks require a user testbench")
    if not clock:
        if reset or edges or edge != "auto":
            raise ValueError("Clocked stimulus needs a clock. Specify --clock at init.")
        return "", "", 0
    observed = edges.get(clock, [])
    if edge == "auto" and len(observed) == 1:
        edge = observed[0]
    if edge not in ("posedge", "negedge") or (observed and observed != [edge]):
        raise ValueError("Specify a single matching testbench.edge=posedge or negedge, or supply a testbench")
    return edge, name, int(level == "high")


def _vectors(bits: int, samples: int, seed: int, clocked: bool) -> tuple[str, list[int]]:
    if not bits:
        return "clock_only", [0] * samples
    if not clocked and (1 << bits) <= samples:
        return "exhaustive", list(range(1 << bits))
    mask = (1 << bits) - 1
    rng = random.Random(seed)
    values = [0, mask, 1, mask - 1, 1 << (bits - 1), mask >> 1][:samples]
    values.extend(rng.getrandbits(bits) for _ in range(samples - len(values)))
    return "boundary_random", values


def _fifo_vectors(width: int, samples: int, seed: int, depth: int) -> list[int]:
    """Each word contains reset, offer, accept and payload, most significant bit first."""
    if not 1 <= depth <= 4096:
        raise ValueError("Set testbench.fifo_depth to the declared depth (1..4096)")
    rng = random.Random(seed)
    # Empty read, fill, stall, simultaneous traffic across a wrap, then drain.
    controls = [1] + [2] * (depth + 1) + [3] * (depth + 1) + [1] * (depth + 1)
    restart = rng.randrange(samples)
    controls.extend(4 if i == restart or rng.randrange(32) == 0 else rng.randrange(4)
                    for i in range(samples))
    # A stalled offer must still be accepted. A full single slot needs pop, push, pop.
    controls.extend([1] * max(3, depth + 1))
    return [(control << width) | rng.getrandbits(width) for control in controls]


def write_vectors(path: Path, values: list[int]) -> dict:
    """Bind the plan to this round before the simulator can read or change it."""
    digest = hashlib.sha256()
    with path.open("wb") as stream:
        for value in values:
            line = f"{value:x}\n".encode("ascii")
            digest.update(line)
            stream.write(line)
    return {"vectors": str(path), "vectors_sha256": digest.hexdigest(), "input_check": "incomplete"}


def write_bench(
    directory: Path, interface: dict, overrides: list[str], mode: str, *,
    reset: str, edge: str, samples: int, seed: int, depth: int,
) -> dict[str, Any]:
    if not 1 <= samples <= 65536 or not 0 <= seed <= 2147483647:
        raise ValueError("Invalid testbench.samples or testbench.seed")
    ports = interface["ports"]
    widths = {}
    wires = {}
    for i, port in enumerate(ports):
        name, width = port["name"], port["width"]
        if (not is_simple_sv_identifier(name) or not width
                or port["direction"] not in ("input", "output")):
            raise ValueError(f"Port {name!r} needs a user testbench (unknown width or unsupported direction)")
        widths[name] = width
        wires[name] = f"p{i}"
    if sum(widths.values()) > 4096:
        raise ValueError("Generated stimulus supports up to 4096 total port bits. Supply a testbench.")
    edge, rst, active = _timing(interface, reset, edge)
    clk = interface["clock"]
    inputs = [p["name"] for p in ports if p["direction"] == "input" and p["name"] not in (clk, rst)]
    outputs = [p["name"] for p in ports if p["direction"] == "output"]
    if not outputs or not (inputs or clk):
        raise ValueError("Generated stimulus needs a driven input or clock and an observable output")
    fifo = mode == "fifo"
    if fifo:
        if (not clk or not rst or set(inputs) != {"in_data", "in_valid", "out_ready"}
                or set(outputs) != {"out_data", "out_valid", "in_ready"}
                or widths["in_data"] != widths["out_data"]
                or any(widths[n] != 1 for n in ("in_valid", "in_ready", "out_valid", "out_ready"))):
            raise ValueError("FIFO needs one clock, reset and matching in_data/in_valid/in_ready and out_data/out_valid/out_ready")
        bits = widths["in_data"] + 3
        strategy = "fifo"
        values = _fifo_vectors(bits - 3, samples, seed, depth)
    else:
        if depth:
            raise ValueError("testbench.fifo_depth requires testbench.stimulus=fifo")
        bits = sum(widths[n] for n in inputs)
        strategy, values = _vectors(bits, samples, seed, bool(clk))

    # A fresh directory prevents reusing traces from an interrupted or failed run.
    folder = Path(tempfile.mkdtemp(prefix="stimulus-", dir=directory))
    source = folder / "tb.sv"
    vectors = folder / "vectors.hex"
    trace = folder / "samples.tsv"
    plan = write_vectors(vectors, values)
    targets = []
    if not fifo:
        offset = bits
        for name in inputs:
            offset -= widths[name]
            for target in interface.get("branch_targets", []):
                if target["input"] == name and target["value"].bit_length() <= widths[name]:
                    targets.append({**target, "offset": offset, "width": widths[name]})
    lines = ["`timescale 1ns/1ps", f"module {TOP};"]
    for name, width in widths.items():
        lines.append(f"  logic [{width - 1}:0] {wires[name]};")
    bindings = ", ".join(f".{n}({wire})" for n, wire in wires.items())
    params = ", ".join(f".{n}({v})" for n, v in (item.split("=", 1) for item in overrides))
    args = f" #({params})" if params else ""
    count = len(values)
    lines += [
        f"  {interface['top']}{args} dut ({bindings});",
        f"  logic [{max(1, bits) - 1}:0] vectors [0:{count - 1}];",
        "  integer fd;",
        "  bit stalled, restart;",
        "  initial begin",
        '    $readmemh("vectors.hex", vectors);',
        '    fd = $fopen("samples.tsv", "w");',
        '    if (!fd) $fatal(1, "Cannot open stimulus trace");',
    ]
    for name in inputs:
        lines.append(f"    {wires[name]} = '0;")
    if clk:
        idle = int(edge == "negedge")
        tick = f"#5; {wires[clk]} = {1-idle}; #5; {wires[clk]} = {idle};"
        lines.append(f"    {wires[clk]} = {idle};")
        if rst:
            lines += [f"    {wires[rst]} = {active};", f"    repeat (2) begin {tick} end",
                      f"    {wires[rst]} = {1-active};"]
    lines.append(f"    for (int i = 0; i < {count}; ++i) begin")
    if fifo:
        valid, ready, data = (wires[n] for n in ("in_valid", "in_ready", "in_data"))
        lines += [
            f"      restart = vectors[i][{bits - 1}];",
            f"      {wires[rst]} = restart ? {active} : {1-active};",
            f"      {wires['out_ready']} = vectors[i][{bits - 3}];",
            "      if (!stalled || restart) begin",
            f"        {valid} = vectors[i][{bits - 2}];",
            f"        {data} = vectors[i][{bits - 4}:0];",
            "      end",
            "      #4;",
            f"      stalled = !restart && {valid} && !{ready};",
        ]
    elif inputs:
        lines.append("      {" + ", ".join(wires[n] for n in inputs) + "} = vectors[i];")
    if not fifo:
        lines.append(f"      #5; {wires[clk]} = {1-idle}; #1;" if clk else "      #1;")
    # Ready/valid handshakes use pre-edge values. Plain registers are sampled after the edge.
    signals = ([rst] if rst else []) + inputs + outputs
    fmt = r"\t".join(["%0d"] + ["%h"] * len(signals))
    observed = [wires[n] if n in outputs else f"dut.{n}" for n in signals]
    lines.append(f'      $fdisplay(fd, "{fmt}", i, ' + ", ".join(observed) + ");")
    if clk:
        if fifo:
            lines.append(f"      #1; {wires[clk]} = {1-idle}; #5;")
        else:
            lines.append("      #4;")
        lines.append(f"      {wires[clk]} = {idle};")
    lines += [
        "    end", "    $fclose(fd);",
        f'    $display("ECC_FE_STIMULUS_DONE {count}");',
        "    $finish;", "  end", "endmodule",
    ]
    source.write_text("\n".join(lines) + "\n", encoding="ascii")
    return {
        "strategy": strategy, "seed": seed, "expected_samples": count, "samples": 0,
        "input_bits": bits, "inputs": inputs, "budget": samples, "sampling": "not_sampled",
        "activity": "unknown",
        "branch_targets": targets,
        "clock": clk, "edge": edge or None, "reset": reset or None, "columns": signals,
        "input_widths": {name: widths[name] for name in inputs},
        "outputs": {name: widths[name] for name in outputs},
        "reference_check": "not_performed", "source": str(source),
        **plan, "trace": str(trace), "fifo_depth": depth,
    }


class InputCheck:
    """Unpack the scheduled word and apply FIFO backpressure before comparing it."""

    def __init__(self, info: dict):
        self.info = info
        self.held: int | None = None
        self.digest = hashlib.sha256()

    def observe(self, index: int, line: bytes, sample: dict) -> None:
        self.digest.update(line)
        if len(line) > 1025 or not re.fullmatch(rb"[0-9a-f]+\n", line):
            raise ValueError(f"Missing or malformed input vector at sample {index}")
        word = int(line, 16)
        info = self.info
        if word.bit_length() > info["input_bits"]:
            raise ValueError(f"Input vector exceeds port width at sample {index}")
        expected = {}
        restart = 0
        if info["strategy"] == "fifo":
            width = info["input_widths"]["in_data"]
            restart = word >> (width + 2)
            offer = word & ((1 << width) - 1)
            valid = (word >> (width + 1)) & 1
            if self.held is not None and not restart:
                valid, offer = 1, self.held
            self.held = offer if not restart and valid and not sample["in_ready"] else None
            expected.update(in_valid=valid, in_data=offer, out_ready=(word >> width) & 1)
        else:
            for name in reversed(info["inputs"]):
                width = info["input_widths"][name]
                expected[name] = word & ((1 << width) - 1)
                word >>= width
        if info.get("reset"):
            rst, level = info["reset"].split(":")
            expected[rst] = restart ^ int(level == "low")
        for name, value in expected.items():
            if sample[name] != value:
                raise ValueError(f"Stimulus sample {index}: {name} expected {value}, got {sample[name]}")

    def finish(self, extra: bytes) -> None:
        if extra or self.digest.hexdigest() != self.info["vectors_sha256"]:
            raise ValueError("Generated input vectors changed during simulation")


def check_trace(info: dict, output: str, board: Scoreboard | None = None) -> dict | None:
    """Require every scheduled observation, including a normal completion marker."""
    expected = info["expected_samples"]
    columns = info["columns"]
    stats = dict(input_not_ready=0, output_not_valid=0, simultaneous=0,
                 depth_writes=0, stalls=0, resets=0)
    writes = 0
    accepted = 0
    first = None
    changed = False
    start = int(bool(info.get("reset")))
    end = start + len(info.get("inputs", []))
    check = InputCheck(info)
    with Path(info["trace"]).open(encoding="ascii") as stream, Path(info["vectors"]).open("rb") as vectors:
        for line in stream:
            index, *values = line.rstrip("\n").split("\t")
            if (info["samples"] >= expected or index != str(info["samples"]) or len(values) != len(columns)
                    or any(not re.fullmatch(r"[0-9a-fA-F]+", value) for value in values)):
                raise ValueError("Missing or malformed stimulus samples")
            info["samples"] += 1
            info["sampling"] = "partial"
            current = values[start:end]
            if first is None:
                first = current
            changed |= current != first
            sample = dict(zip(columns, (int(v, 16) for v in values)))
            check.observe(int(index), vectors.readline(1026), sample)
            if board:
                board.observe(int(index), sample)
            if info["strategy"] == "fifo":
                rst, level = info["reset"].split(":")
                if sample[rst] == int(level == "high"):
                    stats["resets"] += 1
                    writes = 0
                    continue
                push = sample["in_valid"] and sample["in_ready"]
                pop = sample["out_valid"] and sample["out_ready"]
                stats["output_not_valid"] += int(not sample["out_valid"])
                stats["input_not_ready"] += int(not sample["in_ready"])
                stats["stalls"] += int(sample["out_valid"] and not sample["out_ready"])
                stats["simultaneous"] += int(push and pop)
                writes += push
                accepted += push
                stats["depth_writes"] += int(push and writes % info["fifo_depth"] == 0)
        if info["samples"] == expected:
            check.finish(vectors.read(1))
    if info["samples"] != expected or f"ECC_FE_STIMULUS_DONE {expected}" not in output.splitlines():
        raise ValueError(f"Incomplete generated stimulus: expected {expected} samples and completion marker")
    info["sampling"] = "complete"
    info["input_check"] = "passed" if start or info["inputs"] else "clock_only"
    if info["strategy"] == "fifo":
        stats["accepted"] = accepted
        info["activity"] = "accepted" if accepted else "no_transfers"
        info["observations"] = stats
    elif not info.get("inputs"):
        info["activity"] = "clock_only"
    else:
        info["activity"] = "varied" if changed else "constant"
    return board.finish() if board else None
