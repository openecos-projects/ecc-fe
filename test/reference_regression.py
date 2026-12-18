"""Check independent references on real generated Verilator simulations."""

from __future__ import annotations

import json
import shlex
import tempfile
from pathlib import Path

from stimulus_regression import ADDER, FIFO, cli, project


def verify(path, model, *flags, mode="auto", bad=False):
    records = cli("run", "--project", path, "--run-id", "verify",
                  "--set", f"testbench.stimulus={mode}", "--set", f"testbench.reference={model}",
                  *(arg for f in flags for arg in ("--set", f)), fail="mismatch" if bad else "")
    step = records[-2]
    assert step["step"] == "sim" and "feedback" in step, records
    info = step["stimulus"]
    feedback = step["feedback"]
    status = "failed" if bad else "passed"
    assert info["reference_check"] == feedback["reference_check"] == status, step
    assert feedback["rounds"][-1]["scoreboard"] == info["scoreboard"]
    if bad:
        assert feedback["first_failure"]["kind"] == "reference_mismatch"
        assert feedback["first_failure"]["first_difference"] == info["scoreboard"]["first_difference"]
    print(Path(path).name, status, info["scoreboard"], flush=True)
    return step


# Fetch three instructions, then a fourth to retire the third. Stall further fetches.
WRAPPER = """
module demo(input clk, resetn, output valid, output [31:0] pc, data, output [4:0] rd);
  wire [31:0] addr;
  wire [31:0] insn = addr == 0 ? 32'h00500093 : // addi x1,x0,5
                     addr == 4 ? 32'h00308113 : // addi x2,x1,3
                     addr == 8 ? 32'h002081b3 : // add  x3,x1,x2
                                 32'h00000013;
  picorv32 cpu(.clk(clk), .resetn(resetn), .mem_ready(addr < 16),
      .mem_addr(addr), .mem_rdata(insn), .irq(0), .pcpi_wr(1'b0), .pcpi_rd(0),
      .pcpi_wait(1'b0), .pcpi_ready(1'b0), .rvfi_valid(valid), .rvfi_pc_rdata(pc),
      .rvfi_rd_addr(rd), .rvfi_rd_wdata(data));
endmodule
"""


def check_cpu(root: Path, bad: bool):
    core = Path(__file__).resolve().parents[1] / "fecompiler/thirdparty/picorv32/picorv32.v"
    name = "cpu_bad" if bad else "cpu"
    source = root / f"{name}.sv"
    bug = "`define PICORV32_TESTBUG_002\n" if bad else ""
    source.write_text("`define RISCV_FORMAL\n" + bug + core.read_text() + WRAPPER)
    path = root / name
    cli("init", str(path), "--auto", "--top", "demo", "--rtl", str(source))
    events = [{"pc": 0, "rd": 1, "data": 5}, {"pc": 4, "rd": 2, "data": 8},
              {"pc": 8, "rd": 3, "data": 13}]
    (path / "golden.json").write_text(json.dumps({"valid": "valid", "events": events}))
    step = verify(str(path), "trace", "testbench.expected=golden.json",
                  "testbench.reset=resetn:low", "testbench.edge=posedge", "testbench.samples=32", bad=bad)
    result = step["stimulus"]["scoreboard"]
    assert result["compared"] == 3
    if bad:
        diff = result["first_difference"]
        assert (diff["event"], diff["signal"], diff["expected"], diff["actual"]) == (1, "data", 8, 7)


def main():
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-reference-"))
    print(root, flush=True)
    check_cpu(root, False)
    check_cpu(root, True)
    adder = project(root, "add", ADDER)
    passed = verify(adder, "adder", "testbench.rounds=3")
    assert len(passed["feedback"]["rounds"]) == 2
    assert all(r["scoreboard"]["compared"] == 256 for r in passed["feedback"]["rounds"])
    faulty = project(root, "sub", ADDER.replace("a + b", "a - b"))
    failed = verify(faulty, "adder", bad=True)
    assert failed["stimulus"]["scoreboard"]["mismatches"] == 224
    replay = cli(*shlex.split(failed["feedback"]["replay_cmd"])[1:], fail="mismatch")
    assert failed["feedback"]["first_failure"] == replay[-2]["feedback"]["first_failure"]

    options = ("testbench.reset=rst_n:low", "testbench.fifo_depth=4", "testbench.seed=37")
    fifo = project(root, "queue", FIFO)
    passed = verify(fifo, "fifo", *options, "testbench.rounds=2", mode="fifo")
    assert passed["stimulus"]["scoreboard"]["reads"] > 0
    faulty = project(root, "corrupt", FIFO.replace("mem[rd];", "mem[rd] ^ 8'h01;"))
    failed = verify(faulty, "fifo", *options, mode="fifo", bad=True)
    assert failed["stimulus"]["scoreboard"]["first_difference"]["signal"] == "out_data"


if __name__ == "__main__":
    main()
