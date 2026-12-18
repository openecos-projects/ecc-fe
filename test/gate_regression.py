"""Compare generic RTL and synthesized zero-delay netlists with shared stimulus."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fecompiler.resources import tool_executable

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


def external_structure_check(path: str, name: str, source: Path) -> dict:
    """Exercise the external report and approval contract with real Yosys output."""
    root = Path(path)
    with (root / "ecc-fe.toml").open("a", encoding="utf-8") as config:
        config.write('\n[handoff]\nrequire_approvals = true\nexternal_checks = ["structure"]\n')
    command = ["ecc-fe", "handoff", "--project", path, "--run-id", name, "--bundle", "--json"]
    ledger = root.parent / "approval-fixture.json"
    manifest = root / "handoff" / name / "handoff.json"

    def handoff(*, approval: bool = False, expected: int = 1) -> dict:
        env = {**os.environ, "ECOS_FE_APPROVALS": str(ledger) if approval else ""}
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        assert result.returncode == expected, result
        records = json.loads(result.stdout)["records"]
        if not expected:
            assert manifest.is_file()
            return records[-1]
        assert records[0]["error"] == "handoff_not_ready", records
        assert not manifest.exists()
        return records[0]["evidence"]["approvals"]

    initial = handoff()
    assert "missing or unsafe external report" in initial["failures"][0], initial
    yosys = tool_executable("yosys")
    assert yosys
    version = subprocess.check_output([yosys, "-V"], text=True).strip()
    result = subprocess.check_output(
        [yosys, "-p", f"read_verilog -sv {source.name}; hierarchy -check -top fifo; proc; check -assert"],
        cwd=source.parent, text=True, stderr=subprocess.STDOUT,
    )
    assert "Found and reported 0 problems." in result, result
    report = root / "evidence" / name / "structure.json"
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({
        "rule": "structure", "rule_version": "check-assert-v1", "tool": "yosys",
        "tool_version": version, "status": "pass", "scope": "fifo",
        "binding": initial["bindings"][name], "result": result.strip(),
    }), encoding="utf-8")

    pending = handoff()
    request, = pending["requests"]
    assert request["report_sha256"] == hashlib.sha256(report.read_bytes()).hexdigest()
    assert "trusted absolute ledger" in pending["failures"][0], pending
    ledger.write_text(json.dumps({
        "schema_version": 1,
        "grants": [{"reviewer": "fixture-reviewer", "rule": request["rule"], "scope": "fifo"}],
        "approvals": [{
            "fingerprint": request["fingerprint"], "owner": "fixture-owner",
            "reviewer": "fixture-reviewer", "reason": "Acceptance fixture for the report contract",
            "expires": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }],
    }), encoding="utf-8")
    handoff(approval=True, expected=0)
    original = report.read_bytes()
    report.write_bytes(original + b"\n")
    changed = handoff(approval=True)
    assert "missing approval or evidence changed" in changed["failures"][0], changed
    report.write_bytes(original)
    print("external structure report: missing and modified evidence blocked, approved report accepted", flush=True)
    return handoff(approval=True, expected=0)


def export(path: str, name: str, source: Path, *, handoff: dict | None = None) -> None:
    options = ("--project", path, "--run-id", name)
    if handoff is None:
        handoff = cli("handoff", *options, "--bundle")[-1]
    assert handoff["status"] == "complete" and handoff["standalone_check"] == "pass", handoff
    bundle = Path(handoff["path"]).parent / "rtl"
    assert [p.read_bytes() for p in bundle.rglob("*") if p.is_file()] == [source.read_bytes()]
    records = cli("report", "coverage", *options)
    assert records[0]["status"] == "ok", records


def combinational(root: Path) -> None:
    good = project(root, "adder", ADDER.replace(
        "`ifdef SYNTHESIS\n  assign y = a - b;\n`else\n  assign y = a + b;\n`endif",
        "assign y = a + b;",
    ))
    result = run(good, "adder_pass", "testbench.reference=adder", "testbench.coverage=true")
    assert result["stimulus"]["scoreboard"] == {"compared": 256, "mismatches": 0}
    export(good, "adder_pass", root / "adder.sv")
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
    parameterized = project(root, "wide", PARAMETER_ADDER)
    run(parameterized, "wide", 'design.parameters=["W=12"]', "testbench.samples=32",
        "testbench.reference=adder")
    multi = project(root, "multi", PARAMETER_ADDER)
    result = run(multi, "rounds", "testbench.rounds=5")
    rounds = result["feedback"]["rounds"]
    assert len(rounds) > 1, rounds
    assert len({r["gate_equivalence"]["vectors_sha256"] for r in rounds}) == len(rounds)


def sequential(root: Path) -> None:
    counter = project(root, "counter", COUNTER)
    run(counter, "counter_pass", rtl=True)
    falling = project(root, "falling", COUNTER.replace("posedge clk", "negedge clk or posedge reset"))
    run(falling, "falling_async", rtl=True)
    fifo = project(root, "queue", FIFO)
    options = ("testbench.reset=rst_n:low", "testbench.fifo_depth=4", "testbench.seed=37",
               "testbench.reference=fifo", "testbench.coverage=true")
    result = run(fifo, "fifo", *options, mode="fifo")
    board = result["stimulus"]["scoreboard"]
    assert board["compared"] > 0 and board["reads"] > 0 and board["mismatches"] == 0, board
    source = root / "queue.sv"
    export(fifo, "fifo", source, handoff=external_structure_check(fifo, "fifo", source))
    faulty = project(root, "queue_fault", FIFO.replace("mem[rd];", "mem[rd] ^ 8'h01;"))
    select = ("--project", faulty, "--run-id", "fifo_mismatch")
    records = cli("run", *select, "--set", "testbench.stimulus=fifo",
                  *(arg for item in options for arg in ("--set", item)), fail="reference")
    sim = next(item for item in records if item.get("step") == "sim")
    case, = json.loads(Path(sim["report"]).with_name("cases.json").read_text())["cases"]
    assert not case["ok"] and case["failure"]["kind"] == "reference_mismatch", case
    blocked = cli("handoff", *select, "--bundle", fail="reference")
    assert blocked[0]["error"] == "handoff_not_ready", blocked
    assert not (Path(faulty) / "handoff/fifo_mismatch/handoff.json").exists()
    print("fifo_mismatch rejected and handoff blocked", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("combinational", "sequential"))
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without -O to keep validation enabled")
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-gate-"))
    print("artifacts", root, flush=True)
    if args.suite in (None, "combinational"):
        combinational(root)
    if args.suite in (None, "sequential"):
        sequential(root)


if __name__ == "__main__":
    main()
