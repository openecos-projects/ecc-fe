"""Run the optional ECC-FE estimates with a caller-supplied Liberty library."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from fecompiler.allflow.steps import EQY_TOOLS
from fecompiler.resources import tool_executable
from fecompiler.tools.review.equivalence import run_equivalence

COUNTER = """module counter(input clk, rst, en, output reg [7:0] count);
  always @(posedge clk) if (rst) count <= 0; else if (en) count <= count + 1;
endmodule
"""


def check_memory_proof(root: Path, liberty: Path) -> None:
    """A write followed by a read must expose a bad data bit despite unknown initial state."""
    design = """module store(input clk, we, addr, input [1:0] din, output [1:0] dout);
  reg [1:0] mem [0:1];
  always @(posedge clk) if (we) mem[addr] <= din;
  assign dout = mem[addr];
endmodule
"""
    yosys = tool_executable("yosys")
    assert yosys
    (root / "store.v").write_text(design, encoding="utf-8")
    subprocess.run(
        [yosys, "-q", "-p", "read_verilog store.v; prep -top store; write_rtlil store.il; write_json store.json"],
        cwd=root, check=True,
    )
    probe = {"command": [yosys], "top_module": "store", "artifacts": {"netlist": root / "store.json"}}
    for expected, data in (("proven", "din"), ("counterexample", "{din[1], din[1]}")):
        work = root / expected
        work.mkdir()
        shutil.copyfile(liberty, work / "cells.lib")
        shutil.copyfile(root / "store.il", work / "original.il")
        gate = work / "gate.v"
        gate.write_text(design.replace("<= din", f"<= {data}"), encoding="utf-8")
        step = SimpleNamespace(report={"dir": work}, script={"dir": work})
        result = run_equivalence(step, probe, {"status": "complete", "netlist": gate}, work)
        assert result["status"] == expected, result
        if expected == "counterexample":
            assert Path(result["trace"]).stat().st_size > 0, result


def run(root: Path, liberty: Path, period: float) -> dict:
    check_memory_proof(root, liberty)
    source = root / "counter.sv"
    source.write_text(COUNTER, encoding="utf-8")
    project = root / "design"
    subprocess.run(
        ["ecc-fe", "init", str(project), "--auto", "--rtl", str(source), "--plain"],
        check=True, stdout=subprocess.PIPE, text=True,
    )

    def review(name: str, *settings: str, expected: int = 0, **outcomes: str) -> dict:
        command = [
            "ecc-fe", "run", "--project", str(project), "--to", "review", "--run-id", name,
            *(arg for setting in settings for arg in ("--set", setting)), "--plain",
        ]
        result = subprocess.run(command, text=True, capture_output=True)
        (root / f"{name}.log").write_text(result.stdout + result.stderr, encoding="utf-8")
        assert result.returncode == expected, result.stdout + result.stderr
        path = project / "runs" / name / "review_fe/report/rtl_review.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        qor = subprocess.run(
            ["ecc-fe", "report", "qor", "--project", str(project), "--run-id", name, "--json"],
            text=True, capture_output=True,
        )
        assert qor.returncode == expected, qor.stdout + qor.stderr
        scope = json.loads(qor.stdout)["records"][0]["review_scope"]
        for key in ("mapping", "equivalence", "timing", "power"):
            assert scope["outcomes"][key] == outcomes.get(key, "not_requested"), scope
            if key in raw:
                assert scope["checks"][key]["status"] == raw[key]["status"], scope
        return raw

    basic = review("without_liberty")
    assert all(name not in basic for name in ("mapping", "timing", "power")), basic.keys()
    library = f"review.liberty={liberty}"
    settings = (library, "review.timing=true", "review.power=true")
    constraints = (
        "set_input_delay 0.5 -clock main [get_ports {rst en}]\n"
        "set_output_delay 0.5 -clock main [all_outputs]\n"
    )
    for name, value in (("normal", period), ("tight", 0.1)):
        (project / f"{name}.sdc").write_text(
            f"create_clock -name main -period {value:g} [get_ports clk]\n" + constraints,
            encoding="utf-8",
        )

    with liberty.open("rb") as stream:
        library_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    good = review(
        "normal", *settings, "review.equivalence=true", "review.sdc=normal.sdc",
        mapping="passed", equivalence="passed", timing="passed", power="passed",
    )
    mapping, timing, power = (good[key] for key in ("mapping", "timing", "power"))
    assert mapping["status"] == "complete" and mapping["area"] > 0, mapping
    assert good["equivalence"]["status"] == "proven", good["equivalence"]
    corner, = timing["corners"]
    assert timing["status"] == corner["status"] == "met", timing
    assert power["status"] == "estimated" and power["total_w"] > 0, power
    assert power["activity"]["source"] == "opensta_default", power["activity"]
    assert mapping["liberty_sha256"] == corner["liberty_sha256"] == power["liberty_sha256"] == library_hash
    assert math.isclose(
        power["total_w"], sum(power[key] for key in ("internal_w", "switching_w", "leakage_w")),
        rel_tol=1e-5,
    ), power

    tight = review(
        "tight", library, "review.timing=true", "review.sdc=tight.sdc", expected=1,
        mapping="passed", timing="violations",
    )
    slack = tight["timing"]["corners"][0]["setup"]["worst_slack_ns"]
    assert tight["timing"]["status"] == "violated" and slack < 0, tight["timing"]
    missing = review(
        "missing_constraints", *settings, expected=1,
        mapping="passed", timing="skipped", power="skipped",
    )
    assert missing["timing"]["status"] == missing["power"]["status"] == "not_run", missing

    return {
        "status": "passed", "liberty_sha256": library_hash, "liberty": str(liberty),
        "area": mapping["area"], "equivalence": "proven", "setup_slack_ns": corner["setup"]["worst_slack_ns"],
        "power_w": power["total_w"], "tight_setup_slack_ns": slack,
        "missing_constraints": "blocked",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--liberty", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("build/ppa-regression"))
    parser.add_argument("--period", type=float, default=5.0, help="Passing clock period in ns")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without -O to keep validation enabled")
    if not args.liberty.is_file():
        parser.error(f"Liberty library does not exist: {args.liberty}")
    if not math.isfinite(args.period) or args.period <= 0.5:
        parser.error("Passing clock period must be finite and greater than 0.5 ns")
    missing = [name for name in ("ecc-fe", "make", *EQY_TOOLS) if not shutil.which(name)]
    missing.extend(name for name in ("yosys", "eqy", "sta") if not tool_executable(name))
    if missing:
        parser.error("Missing tools: " + ", ".join(missing))
    output = args.output.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="run-", dir=output))
    print(f"Run directory {root}", flush=True)
    summary = json.dumps(run(root, args.liberty.resolve(), args.period), indent=2)
    (root / "summary.json").write_text(summary + "\n", encoding="utf-8")
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
