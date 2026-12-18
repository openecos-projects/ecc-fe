"""Measure Icarus SDF path annotation and timing-check support independently."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

from fecompiler.resources import activate_managed_resources

BENCH = """`timescale 1ns/1ps
module BUF(input A, output Y);
  assign Y = A;
  specify
    (A => Y) = (1, 1);
  endspecify
endmodule
module tb;
  reg a = 0;
  wire y;
  BUF u_buf(a, y);
  always @(y) if ($time >= 10) $display("EDGE %b %0d", y, $time);
  initial begin
    if ($test$plusargs("annotate")) $sdf_annotate("probe.sdf", u_buf);
    #10 a = 1;
    #10 a = 0;
    #10 $display("DONE");
    $finish;
  end
endmodule
"""

SDF = """(DELAYFILE (SDFVERSION "3.0") (TIMESCALE 1ns)
 (CELL (CELLTYPE "BUF") (INSTANCE)
  (DELAY (ABSOLUTE (IOPATH A Y (4:4:4) (6:6:6))))))
"""

TIMING = """`timescale 1ns/1ps
module timing_cell(input clk, d);
  reg notifier = 0;
  specify
    $setuphold(posedge clk, d, 2, 2, notifier);
  endspecify
  always @(notifier) if ($time > 0) $display("VIOLATION");
endmodule
module tb;
  reg clk = 0, d = 0;
  timing_cell u_timing(clk, d);
  initial begin
    if ($test$plusargs("setup")) begin
      #9 d = 1;
      #1 clk = 1;
    end else begin
      #10 clk = 1;
      #1 d = 1;
    end
    #5 $display("DONE");
    $finish;
  end
endmodule
"""


def main() -> None:
    activate_managed_resources()
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-sdf-"))
    print("artifacts", root, flush=True)

    def run(name: str, *args: str, cwd: Path = root) -> str:
        proc = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=30)
        (root / f"{name}.log").write_text(proc.stdout)
        proc.check_returncode()
        if args[0] == "vvp" and "DONE" not in proc.stdout.splitlines():
            raise RuntimeError(f"{name}: simulation incomplete")
        return proc.stdout

    def compile_bench(name: str, source: str) -> str:
        (root / f"{name}.sv").write_text(source)
        return run(name, "iverilog", "-g2012", "-gspecify", "-Ttyp", "-s", "tb",
                   "-o", f"{name}.vvp", f"{name}.sv")

    report = {"version": run("version", "iverilog", "-V").splitlines()[0]}
    compile_bench("path", BENCH)
    for name, sdf, expected in [
        ("baseline", "", [1, 1]),
        ("annotated", SDF, [4, 6]),
        ("mismatch", SDF.replace("(INSTANCE)", "(INSTANCE missing)"), [1, 1]),
    ]:
        folder = root / name
        folder.mkdir()
        if sdf:
            (folder / "probe.sdf").write_text(sdf)
        flags = ["+annotate"] if sdf else []
        log = run(name, "vvp", "-N", "../path.vvp", *flags, cwd=folder)
        edges = re.findall(r"^EDGE (\S+) (\d+)$", log, re.M)
        if [bit for bit, _ in edges] != ["1", "0"]:
            raise RuntimeError(f"{name}: unexpected edges {edges}")
        delays = [int(t) - start for (_, t), start in zip(edges, [10, 20], strict=True)]
        diagnostic = re.search(r"^.*SDF (?:ERROR|WARNING).*", log, re.M | re.I)
        if delays != expected or bool(diagnostic) != (name == "mismatch"):
            raise RuntimeError(f"{name}: unexpected delays or diagnostic: {log}")
        if diagnostic and "missing" not in diagnostic.group():
            raise RuntimeError(f"unexpected SDF error: {log}")
        report[name] = {"rise_fall_ns": delays, "diagnostic": diagnostic.group() if diagnostic else None}

    warnings = compile_bench("timing", TIMING)
    for mode in ("setup", "hold"):
        log = run(mode, "vvp", "-N", "timing.vvp", f"+{mode}")
        if "Timing checks are not supported" in warnings:
            report[mode] = "unsupported"
        elif "VIOLATION" in log.splitlines():
            report[mode] = "notifier_observed"
        else:
            raise RuntimeError(f"{mode}: no violation or explicit unsupported warning")
    data = json.dumps(report, indent=2)
    (root / "report.json").write_text(data + "\n")
    print(data)


if __name__ == "__main__":
    main()
