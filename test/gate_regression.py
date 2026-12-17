"""Compare generic RTL and synthesized zero-delay netlists with shared stimulus."""

from __future__ import annotations

import json
import shlex
import subprocess
import tempfile
from pathlib import Path

from stimulus_regression import ADDER as PARAMETER_ADDER, FIFO, cli, project

ADDER = """module adder(input [3:0] a, b, output [3:0] y);
`ifdef SYNTHESIS
  assign y = a - b;
`else
  assign y = a + b;
`endif
endmodule
"""

COUNTER = """module counter(input clk, reset, en, output logic [3:0] q);
  always_ff @(posedge clk) if (reset) q <= 0; else if (en) q <= q + 1;
endmodule
"""


def run(path: str, name: str, *flags: str, failed: bool = False, rtl: bool = False,
        mode: str = "auto") -> dict:
    settings = [f"testbench.stimulus={mode}", "testbench.gate=true", *flags]
    if rtl:
        settings.extend(("testbench.samples=32", "testbench.reset=reset:high"))
    result = subprocess.run(
        ["ecc-fe", "run", "--project", path, "--run-id", name, "--to", "sim",
         *(arg for item in settings for arg in ("--set", item)), "--json"],
        text=True, capture_output=True,
    )
    assert (result.returncode != 0) == failed, result.stdout + result.stderr
    records = json.loads(result.stdout)["records"]
    sim = next(item for item in records if item.get("step") == "sim")
    cases_path = Path(sim["report"]).with_name("cases.json")
    cases = json.loads(cases_path.read_text())["cases"]
    case = cases[-1]
    comparison = case["gate_equivalence"]
    if failed:
        assert comparison["status"] == "failed", comparison
        assert comparison["first_difference"]["signal"] == "y", comparison
        assert comparison["first_difference"] == {
            "sample": 1, "signal": "y", "rtl": "0001", "gate": "1111",
        }, comparison
        assert comparison["compared"] == 2
    else:
        for case in cases:
            evidence = case["gate_equivalence"]
            assert case["ok"] and evidence["status"] == "passed", case
            assert evidence["samples_rtl"] == evidence["samples_gate"] > 0
            assert evidence["netlist_sha256"]
            assert Path(evidence["artifacts"]["rtl_trace"]).parent == Path(case["stimulus"]["vectors"]).parent
    print(name, comparison["status"], comparison.get("compared"),
          comparison.get("first_difference"), flush=True)
    return sim


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-gate-"))
    good = project(root, "adder", ADDER.replace(
        "`ifdef SYNTHESIS\n  assign y = a - b;\n`else\n  assign y = a + b;\n`endif",
        "assign y = a + b;",
    ))
    run(good, "adder_pass")
    handoff = cli("handoff", "--project", good, "--run-id", "adder_pass", "--bundle")[-1]
    assert handoff["status"] == "complete" and handoff["standalone_check"] == "pass"
    bundle = Path(handoff["path"]).parent / "rtl"
    assert {p.name: p.read_bytes() for p in bundle.rglob("*") if p.is_file()} == {
        "adder.sv": (root / "adder.sv").read_bytes()
    }
    faulty = project(root, "adder_fault", ADDER)
    failed = run(faulty, "adder_mismatch", failed=True)
    replay = cli(*shlex.split(failed["feedback"]["replay_cmd"])[1:], fail="gate_equivalence")
    replay_sim = next(item for item in replay if item.get("step") == "sim")
    replay_case = json.loads(Path(replay_sim["report"]).with_name("cases.json").read_text())["cases"][0]
    assert replay_case["failure"]["kind"] == "gate_equivalence"
    records = cli("handoff", "--project", faulty, "--run-id", "adder_mismatch", fail="gate")
    assert records[0]["error"] == "handoff_not_ready", records
    switched = project(root, "switched", ADDER.replace(
        "assign y = a + b;", 'assign y = $test$plusargs("fault") ? a + b : a - b;',
    ))
    run(switched, "switch_off")
    run(switched, "switch_on", 'testbench.plusargs=["+fault"]', failed=True)
    counter = project(root, "counter", COUNTER)
    run(counter, "counter_pass", rtl=True)
    falling = project(root, "falling", COUNTER.replace("posedge clk", "negedge clk or posedge reset"))
    run(falling, "falling_async", rtl=True)
    parameterized = project(root, "wide", PARAMETER_ADDER)
    run(parameterized, "wide", 'design.parameters=["W=12"]', "testbench.samples=32",
        "testbench.reference=adder")
    multi = project(root, "multi", PARAMETER_ADDER)
    result = run(multi, "rounds", "testbench.rounds=5")
    rounds = result["feedback"]["rounds"]
    assert len(rounds) > 1, rounds
    assert len({r["gate_equivalence"]["vectors_sha256"] for r in rounds}) == len(rounds)
    fifo = project(root, "queue", FIFO)
    run(fifo, "fifo", "testbench.reset=rst_n:low", "testbench.fifo_depth=4",
        "testbench.samples=32", "testbench.reference=fifo", mode="fifo")
    print("artifacts", root, flush=True)


if __name__ == "__main__":
    main()
