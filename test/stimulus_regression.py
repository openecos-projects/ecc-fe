"""Exercise the installed ECC-FE CLI with Slang and Verilator in a new directory."""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections import deque
from pathlib import Path

ADDER = """module adder #(parameter W=4)(input [W-1:0] a,b, output [W-1:0] y);
  assign y = a + b;
endmodule
"""

COUNTER = """module counter(input clk, reset, en, output logic [3:0] q);
  always_ff @(negedge clk) if (reset) q <= 0; else if (en) q <= q + 1;
endmodule
"""

HIERARCHY = """module flop(input ck, clear_n, d, output logic q);
  always_ff @(posedge ck or negedge clear_n)
    if (!clear_n) q <= 0; else q <= d;
endmodule
module pair(input clk, phase, rst_n, d, output q, r);
  flop a(.ck(clk), .clear_n(rst_n), .d, .q);
  for (genvar i=0; i<1; i++) begin : g
    flop b(.ck(phase), .clear_n(rst_n), .d, .q(r));
  end
endmodule
"""

FIFO = """module fifo(input clk, rst_n, input [7:0] in_data, input in_valid, out_ready,
  output in_ready, out_valid, output [7:0] out_data);
  logic [7:0] mem[0:3];
  logic [1:0] wr, rd;
  logic [2:0] count;
  assign out_valid = count != 0;
  assign in_ready = count != 4;
  assign out_data = mem[rd];
  wire push = in_valid && in_ready;
  wire pop = out_valid && out_ready;
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) begin wr <= 0; rd <= 0; count <= 0; end
    else begin
      if (push) begin mem[wr] <= in_data; wr <= wr + 1; end
      if (pop) rd <= rd + 1;
      if (push && !pop) count <= count + 1;
      if (pop && !push) count <= count - 1;
    end
endmodule
"""


def cli(*args: str, fail: str = "") -> list[dict]:
    result = subprocess.run(["ecc-fe", *args, "--json"], text=True, capture_output=True)
    if fail:
        assert result.returncode != 0, result
    else:
        assert result.returncode == 0, result
    return json.loads(result.stdout)["records"]


def project(root: Path, name: str, rtl: str) -> str:
    source = root / f"{name}.sv"
    source.write_text(rtl)
    path = str(root / name)
    cli("init", path, "--auto", "--rtl", str(source))
    return path


def run(path: str, name: str, *options: str, mode: str = "auto", fail: str = ""):
    settings = [f"testbench.stimulus={mode}", *options]
    records = cli("run", "--project", path, "--run-id", name,
                  *(arg for item in settings for arg in ("--set", item)), fail=fail)
    if fail:
        assert records[-2]["step"] == "sim", records
        report = Path(records[-2]["report"]).with_name("cases.json")
        case, = json.loads(report.read_text())["cases"]
        assert not case["ok"] and fail in case["failure"]["message"], case
        print(name, "rejected:", fail, flush=True)
        return
    info = records[-2]["stimulus"]
    assert info["input_check"] == ("passed" if info["inputs"] or info.get("reset") else "clock_only")
    assert info["reference_check"] == "not_performed"
    lines = Path(info["trace"]).read_text().splitlines()
    assert len(lines) == info["samples"] == info["expected_samples"]
    rows = []
    for i, line in enumerate(lines):
        index, *values = line.split("\t")
        assert int(index) == i
        rows.append(dict(zip(info["columns"], (int(v, 16) for v in values), strict=True)))
    print(name, info["strategy"], len(rows), info.get("observations", {}), flush=True)
    return info, rows


def check_fifo(rows: list[dict]) -> None:
    queue: deque[int] = deque()
    held = None
    for r in rows:
        if not r["rst_n"]:
            queue.clear()
            held = None
            continue
        assert r["in_ready"] == (len(queue) < 4)
        assert r["out_valid"] == bool(queue)
        if held is not None:
            assert r["in_valid"] and held == r["in_data"]
        held = r["in_data"] if r["in_valid"] and not r["in_ready"] else None
        if r["out_valid"] and r["out_ready"]:
            assert queue.popleft() == r["out_data"]
        if r["in_valid"] and r["in_ready"]:
            queue.append(r["in_data"])
    assert not queue


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-stimulus-check-"))
    print(root, flush=True)
    add = project(root, "add", ADDER)
    info, rows = run(add, "small", "testbench.coverage=true")
    assert info["strategy"] == "exhaustive"
    assert {(r["a"], r["b"]) for r in rows} == {(a, b) for a in range(16) for b in range(16)}
    assert all(r["y"] == (r["a"] + r["b"]) % 16 for r in rows)
    _, wide = run(add, "wide", 'design.parameters=["W=40"]', "testbench.samples=64", "testbench.seed=7")
    assert wide[1]["a"] == wide[1]["b"] == (1 << 40) - 1
    assert all(r["y"] == (r["a"] + r["b"]) % (1 << 40) for r in wide)
    run(add, "strict", "testbench.strict=true", fail="testbench.strict")
    counter = project(root, "cnt", COUNTER)
    run(counter, "missing", fail="testbench.reset")
    run(counter, "wrong_edge", "testbench.reset=reset:high", "testbench.edge=posedge", fail="testbench.edge")
    info, rows = run(counter, "falling", "testbench.reset=reset:high")
    assert info["edge"] == "negedge"
    count = 0
    for r in rows:
        count = (count + r["en"]) % 16
        assert r["q"] == count
    tick = project(root, "tick", """module tick(input clk, output logic q);
  always_ff @(posedge clk) q <= ~q;
endmodule
""")
    info, rows = run(tick, "tick", "testbench.samples=8")
    assert info["input_check"] == "clock_only" and len(rows) == 8
    assert all(a["q"] != b["q"] for a, b in zip(rows, rows[1:]))
    single = project(root, "single", HIERARCHY.replace("phase, ", "").replace(".ck(phase)", ".ck(clk)"))
    run(single, "polarity", "testbench.reset=rst_n:high", fail="polarity conflicts")
    info, rows = run(single, "shared", "testbench.reset=rst_n:low")
    assert info["edge"] == "posedge" and all(r["q"] == r["r"] == r["d"] for r in rows)
    aliased = HIERARCHY.replace("  for (genvar", """  wire tmp = phase;
  wire hidden;
  assign hidden = tmp;
  for (genvar""").replace(".ck(phase)", ".ck(hidden)")
    for name, source in [("dual", HIERARCHY), ("aliased", aliased)]:
        rtl = root / f"{name}.sv"
        rtl.write_text(source)
        path = str(root / name)
        records = cli("init", path + "_ambiguous", "--auto", "--rtl", str(rtl), fail="clock")
        assert records[1]["code"] == "clock_port_ambiguous", records
        interface = cli("init", path, "--auto", "--rtl", str(rtl), "--clock", "clk")[0]
        assert interface["clock_candidates"] == ["clk", "phase"]
        run(path, name, "testbench.reset=rst_n:low", "testbench.edge=posedge", fail="Multiple clocks")
    inverted = project(root, "inverted", """module inverted(input clk, rst_n, d, output logic q);
  wire c = ~clk;
  wire reset;
  assign reset = !rst_n;
  always_ff @(posedge c or posedge reset) if (reset) q <= 0; else q <= d;
endmodule
""")
    run(inverted, "wrong", "testbench.reset=rst_n:high", fail="polarity conflicts")
    info, rows = run(inverted, "auto", "testbench.reset=rst_n:low")
    assert info["edge"] == "negedge" and all(r["q"] == r["d"] for r in rows)
    gated = aliased.replace("tmp = phase", "tmp = clk & phase")
    divided = aliased.replace("tmp = phase", "tmp = q").replace(".d, .q);", ".d(~q), .q);")
    for name, source in [("gated", gated), ("divided", divided)]:
        derived = project(root, name, source)
        run(derived, name, "testbench.reset=rst_n:low", "testbench.edge=posedge", fail="Cannot trace")
    fifo = project(root, "queue", FIFO)
    run(fifo, "wrong_reset", "testbench.reset=rst_n:high", fail="polarity conflicts")
    run(fifo, "missing_depth", "testbench.reset=rst_n:low", mode="fifo", fail="testbench.fifo_depth")
    options = ("testbench.reset=rst_n:low", "testbench.fifo_depth=4", "testbench.seed=37")
    info, rows = run(fifo, "traffic", *options, mode="fifo")
    assert all(info["observations"].values())
    check_fifo(rows)
    _, repeated = run(fifo, "replay", *options, mode="fifo")
    assert rows == repeated
    early = project(root, "early", ADDER.replace("endmodule", """`ifndef SYNTHESIS
  initial #3 $finish;
`endif
endmodule"""))
    run(early, "premature", fail="Incomplete generated stimulus")


if __name__ == "__main__":
    main()
