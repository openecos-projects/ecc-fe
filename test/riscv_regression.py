"""Run a PicoRV32 RV32IM image against the repository's trusted Spike model."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from reference_regression import verify
from stimulus_regression import cli

FIXTURES = Path(__file__).resolve().with_name("riscv")
THIRD_PARTY = FIXTURES.parents[1] / "fecompiler/thirdparty"
CORE = THIRD_PARTY / "picorv32/picorv32.v"
SPIKE = THIRD_PARTY / "SoC/tools/riscv32-spike-so"
# YosysHQ/riscv-formal c992aa61fdfe0846c5ed90324c596202a1c69b76
MODELS = {
    "addi": "3229150956457796347fd8d5a1d9f6d879a737bc383015b2b7197d8aa29c5eba",
    "lw": "8b93aaed487c638bf0c6eefc2da14d9cb1aa6eccc3d544be0c9a514b7b66724f",
    "sw": "23140c83f15d0ec5bb52e834f8d00097a9f73707ab63b11b44ee380c1234a9e4",
}


def assemble(root, source):
    prefix = next((p for p in ("riscv64-unknown-elf-", "riscv32-unknown-elf-")
                   if all(shutil.which(p + tool) for tool in ("gcc", "objcopy", "objdump"))), None)
    if not prefix:
        raise RuntimeError("Need a RISC-V ELF toolchain with gcc, objcopy and objdump")
    elf = root / f"{source.stem}.elf"
    image = elf.with_suffix(".bin")
    subprocess.run([prefix + "gcc", "-march=rv32im_zicsr", "-mabi=ilp32", "-nostdlib",
                    "-Wl,-Ttext=0x80000000,--no-relax", "-I", CORE.parent / "firmware",
                    "-o", elf, source], check=True)
    subprocess.run([prefix + "objcopy", "-O", "binary", "-j", ".text", elf, image], check=True)
    with elf.with_suffix(".dis").open("w") as stream:
        subprocess.run([prefix + "objdump", "-d", "-M", "no-aliases", elf], stdout=stream, check=True)
    return image


def rom(image):
    raw = image.read_bytes()
    words = [int.from_bytes(raw[i:i+4], "little") for i in range(0, len(raw), 4)]
    cases = "\n".join(f"        BASE + {4*i}: rom = 32'h{word:08x};" for i, word in enumerate(words))
    return f"""localparam PROGRAM_BYTES = {len(raw)};
    function automatic [31:0] rom(input [31:0] a);
        case (a)
{cases}
            default: rom = 32'h0000_0013;
        endcase
    endfunction
"""


def spike(root, image, library, *, missing=False):
    output = root / ("missing.json" if missing else "expected.json")
    result = subprocess.run([sys.executable, FIXTURES / "spike_trace.py", library, image, output],
                            capture_output=True, text=True, timeout=30)
    if missing:
        assert result.returncode and "Missing Spike reference model" in result.stderr and not output.exists()
        print("Missing-library test passed:", result.stderr.strip(), flush=True)
        return
    if result.returncode or not output.is_file():
        raise RuntimeError(f"Spike did not produce a trace (exit {result.returncode}): {result.stderr}")
    return output


def executed_instructions(disassembly, events):
    # Count only instructions reached by Spike and matched by the RTL.
    decoded = {}
    for line in disassembly.read_text().splitlines():
        match = re.match(r"\s*([0-9a-f]+):\s+([0-9a-f]{8})\s+(\S+)", line)
        if match:
            pc, word, mnemonic = match.groups()
            decoded[int(pc, 16), int(word, 16)] = mnemonic
    return sorted({decoded[e["pc"], e["insn"]] for e in events})


def rejected_handoff(path, run):
    records = cli("handoff", "--project", str(path), "--run-id", run, fail="failed")
    error = records[0]
    assert error["error"] == "handoff_not_ready" and {"step": "sim", "reason": "failed"} in error["blockers"], records
    assert not (path / "handoff" / run / "handoff.json").exists()
    return "blocked"


def compare(root, expected, rtl, *, bad=False):
    name = "writeback" if bad else "baseline"
    path = root / name
    source = root / f"{name}.sv"
    bug = "`define PICORV32_TESTBUG_002\n" if bad else ""
    source.write_text("`define RISCV_FORMAL\n" + bug + rtl.read_text() + "\n" + (FIXTURES / "trace.sv").read_text())
    cli("init", str(path), "--auto", "--top", "trace_top", "--rtl", str(source))
    step = verify(str(path), "trace", f"testbench.expected={expected}", "testbench.reset=resetn:low",
                  "testbench.edge=posedge", "testbench.samples=1536", bad=bad)
    board = step["stimulus"]["scoreboard"]
    events = json.loads(expected.read_text())["events"]
    if bad:
        diff = board["first_difference"]
        assert (diff["event"], diff["signal"], diff["expected"], diff["actual"]) == (1, "data", 8, 7)
        event = events[diff["event"]]
        board["instruction"] = {key: event[key] for key in ("pc", "insn", "rd")}
        board["handoff"] = rejected_handoff(path, "verify")
    else:
        assert board["compared"] == len(events) and not board["mismatches"]
        board["loads"] = sum(bool(e["reads"]) for e in events)
        board["stores"] = sum(bool(e["writes"]) for e in events)
        assert (board["loads"], board["stores"]) == (5, 3)
        board["instructions"] = executed_instructions(root / "rv32im.dis", events)
        print(f"Matched {len(events)} events, {len(board['instructions'])} distinct instructions", flush=True)
    return board


def check_events(root, rtl):
    image = assemble(root, FIXTURES / "events.S")
    (root / "events.svh").write_text(rom(image))
    shutil.copyfile(FIXTURES / "events.sv", root / "events.sv")
    core = root / "picorv32.v"
    core.write_text("`define RISCV_FORMAL\n" + rtl.read_text())
    path = root / "events"
    cli("init", str(path), "--kind", "rtl", "--top", "picorv32", "--clock", "clk",
        "--rtl", str(core), "--testbench", str(root / "events.sv"), "--testbench-top", "events_tb")
    results = {}
    for irq, name in enumerate(("counters", "irq")):
        pattern = "IRQ_PASS" if irq else "COUNTERS_PASS"
        flags = [f'design.parameters=["ENABLE_IRQ={irq}","PROGADDR_IRQ=128"]',
                 "testbench.strict=true", f"testbench.pass_pattern={pattern}"]
        result = subprocess.run(["ecc-fe", "run", "--project", path, "--run-id", name, "--json",
                                 *(arg for flag in flags for arg in ("--set", flag))],
                                capture_output=True, text=True, timeout=180)
        report = path / "runs" / name / "sim_verilator/report/cases.json"
        if not report.is_file():
            raise RuntimeError(result.stdout + result.stderr)
        case, = json.loads(report.read_text())["cases"]
        log = Path(case["log"]).read_text()
        if case.get("parameter_check", {}).get("status") != "matched":
            raise RuntimeError(f"Unverified configuration: {case}")
        if not irq:
            for marker in ("ECALL_TRAP", "TRAP offset=00000020", "TRAP offset=00000030",
                           "TRAP offset=00000040", "TRAPS_PASS"):
                assert marker in log, log
            results["traps"] = ["ecall", "ebreak", "illegal", "misaligned_lw"]
        if case["ok"] and not result.returncode and pattern in log:
            results[name] = {"status": "passed"}
        elif not irq and result.returncode and not case["ok"] and "INSTRET mismatch" in log:
            results[name] = {"status": "failed", "handoff": rejected_handoff(path, name), "differences": [
                line for line in log.splitlines() if line.startswith("INSTRET pc=")
            ]}
        else:
            raise RuntimeError(f"{case}\n{log}")
        print(name, results[name], flush=True)
    return results


def check_formal(root, checkout, rtl):
    template = (FIXTURES / "instruction.sby").read_text()
    jobs = []
    for name, digest in MODELS.items():
        model = checkout / "insns" / f"insn_{name}.v"
        raw = model.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"Unexpected riscv-formal model: {model}")
        (root / model.name).write_bytes(raw)
        config = root / f"{name}.sby"
        config.write_text(template.replace("NAME", name))
        checks = ["trap_check", "operands", "writeback", "successor", "effects"]
        if name in ("lw", "sw"):
            checks.append("address")
        if name == "sw":
            checks.append("store")
        jobs.extend([
            dict(name=name, config=config.name, task="bounded", mode="bmc", min_depth=16, properties=checks),
            dict(name=f"{name}_reach", config=config.name, task="reach", mode="cover", properties=["retired"]),
        ])
    shutil.copyfile(FIXTURES / "instruction.sv", root / "instruction.sv")
    shutil.copyfile(rtl, root / "picorv32.v")
    project = root / "formal"
    cli("init", str(project), "--kind", "rtl", "--top", "picorv32", "--clock", "clk",
        "--rtl", str(root / "picorv32.v"))
    results = {}
    for name, suite in (("rules", jobs), ("fault", [{**jobs[0], "task": "fault"}])):
        manifest = root / f"{name}.json"
        manifest.write_text(json.dumps({"formal": suite}))
        records = cli("run", "--project", str(project), "--run-id", name,
                      "--set", f"testbench.suite={manifest}", "--set", "testbench.strict=true",
                      "--set", "testbench.case_jobs=2", fail="counterexample" if name == "fault" else "")
        results[name] = records[-2]["formal_results"]
        report = project / "runs" / name / "sim_verilator/report/cases.json"
        cases = json.loads(report.read_text())["cases"]
        assert len(cases) == len(suite)
        for case in cases:
            evidence = case["formal_evidence"]
            assert not evidence["gaps"], evidence
            if name == "fault":
                assert case["formal_result"] == "counterexample" and case["waves"], case
                assert any(o["name"] == "instruction.writeback" for o in evidence["observations"])
            elif case["task"] == "reach":
                assert case["formal_result"] == "reached" and case["waves"], case
            else:
                assert case["formal_result"] == "bounded_pass", case
        print(name, results[name], flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, default=CORE, help="Candidate PicoRV32 RTL (default: pinned source)")
    parser.add_argument("--spike", type=Path, default=SPIKE, help="Trusted RV32 difftest shared library")
    parser.add_argument("--riscv-formal", type=Path, help="Optional checkout of the pinned instruction models")
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-riscv-"))
    print(root, flush=True)
    if not args.core.is_file():
        sys.exit(f"Missing PicoRV32 source: {args.core}")
    if not args.spike.is_file():
        sys.exit(f"Missing Spike reference model: {args.spike}")
    if not __debug__:
        sys.exit("Test assertions require Python without -O")
    # Keep one immutable input for the different simulations and formal jobs.
    rtl = root / "candidate" / "picorv32.v"
    rtl.parent.mkdir()
    shutil.copyfile(args.core, rtl)
    image = assemble(root, FIXTURES / "rv32im.S")
    (root / "program.svh").write_text(rom(image))
    expected = spike(root, image, args.spike)
    spike(root, image, root / "absent.so", missing=True)
    report = {"sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                         for p in (rtl, args.spike, image, expected)},
              "missing_reference": "detected"}
    report["baseline"] = compare(root, expected, rtl)
    report["writeback"] = compare(root, expected, rtl, bad=True)
    report.update(check_events(root, rtl))
    report["sha256"]["events.bin"] = hashlib.sha256((root / "events.bin").read_bytes()).hexdigest()
    report["formal"] = {"status": "not_run"}
    if args.riscv_formal:
        folder = root / "instruction"
        folder.mkdir()
        report["formal"] = check_formal(folder, args.riscv_formal, rtl)
    (root / "results.json").write_text(json.dumps(report, indent=2))
    if report["counters"]["status"] != "passed":
        sys.exit(f"Counter verification failed. See {root / 'results.json'}")


if __name__ == "__main__":
    main()
