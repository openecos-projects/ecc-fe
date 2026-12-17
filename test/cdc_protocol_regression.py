"""Run the dual-clock bridge and its negative controls through ECC-FE and SBY.

Run python test/cdc_protocol_regression.py --output ./protocol-results from
the checkout. Use a new directory to retain projects and counterexamples.
Requires the RTL simulation tools, Clockcross, rtl-buddy-cdc and a Yosys
suite with SBY, yosys-smtbmc and Bitwuzla. Formal checks use 64 steps,
4:10 clock periods and five offsets with distinct rising edges.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

FIXTURES = Path(__file__).with_name("cdc_protocols").resolve()
CASES = {
    0: "PROTOCOL_PASS",
    1: "FIFO_OVERFLOW",
    2: "HANDSHAKE_DUPLICATE",
    3: "BUS_COHERENCE",
    4: "RESET_ORDER",
    5: "HANDSHAKE_DRAIN",
    6: "FIFO_ORDER",
}


def simulate(base: Path, fault: int, expected: str) -> None:
    project = base / expected.lower()
    subprocess.run([
        "ecc-fe", "init", str(project), "--kind", "rtl", "--top", "bridge",
        "--clock", "src_clk", "--rtl", str(FIXTURES / "bridge.sv"),
        "--testbench", str(FIXTURES / "tb.sv"), "--testbench-top", "tb", "--plain",
    ], check=True, stdout=subprocess.PIPE, text=True)
    parameter = f"FAULT={fault}"
    result = subprocess.run([
        "ecc-fe", "run", "--project", str(project), "--run-id", "check", "--plain",
        "--set", f"design.parameters={json.dumps([parameter])}",
        "--set", "testbench.pass_pattern=PROTOCOL_PASS",
        "--set", f"testbench.coverage_plan={FIXTURES / 'coverage.json'}",
        "--set", f"review.sdc={FIXTURES / 'bridge.sdc'}",
    ], capture_output=True, text=True)
    run = project / "runs/check"
    report = run / "sim_verilator/report/cases.json"
    if not report.is_file():
        raise RuntimeError(f"{expected}: missing simulation report\n{result.stdout}\n{result.stderr}")
    payload = json.loads(report.read_text())
    case, = payload["cases"]
    functional = payload["functional"]
    if functional["required"] != 3 or functional["met"] != (0 if fault else 3):
        raise RuntimeError(f"{expected}: unexpected functional coverage {functional}")
    log = Path(case["log"]).read_text()
    marker = f"FAIL {expected} " if fault else "PROTOCOL_PASS "
    if (
        result.returncode != int(bool(fault)) or case["ok"] != (fault == 0)
        or case["returncode"] != 0 or case["design_parameters"]["applied"] != [parameter]
        or not any(line.startswith(marker) for line in log.splitlines())
        or (fault and (case["failure"] or {}).get("kind") != "fail_pattern")
    ):
        raise RuntimeError(f"{expected}: {case}\n{log}")
    review = json.loads((run / "review_fe/report/rtl_review.json").read_text())
    primary = review["clockcross"]
    buddy = review["rtl_buddy_cdc"]
    if (
        primary["status"] != "completed" or primary["constraints"]["status"] != "checked"
        or buddy["status"] not in {"completed", "violations"}
    ):
        raise RuntimeError(f"{expected}: incomplete crossing checks: {primary['status']}, {buddy['status']}")
    rules = sorted({v["rule_id"] for v in buddy.get("violations", [])})
    print(f"{expected}: {log.splitlines()[0]}  rtl-buddy-cdc={rules}", flush=True)


def formal(base: Path) -> None:
    failures = {
        "fifo": "fifo_capacity", "duplicate": "single_delivery",
        "bus": "coherent_bus", "reset": "dst_release",
        "lost": "delivery_deadline", "order": "ordered_data",
        "pulse": "delivery_deadline", "rejoin": "coherent_bus",
    }
    # SBY expects FAIL only on the deliberately faulty tasks. Also require
    # the specific counterexample so an unrelated failure cannot pass.
    result = subprocess.run([
        "sby", "--prefix", str(base / "formal"), "-j", "3", "bridge.sby",
    ], cwd=FIXTURES, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"Formal regression failed\n{result.stdout[-3000:]}\n{result.stderr}")
    for task in ["good", "short", "reach", "duplicate_reach", *failures]:
        directory = base / f"formal_{task}"
        status = "FAIL" if task in failures else "PASS"
        summary = (directory / status).read_text()
        if task in failures:
            expected = f"failed assertion formal_top.{failures[task]} "
            if expected not in summary or not (directory / "engine_0/trace.vcd").is_file():
                raise RuntimeError(f"{task}: expected {expected}\n{summary}")
        if task in ("reach", "duplicate_reach"):
            for goal in ("released", "full_queue", "read_word", "delivered", "next_request"):
                if f"reached cover statement formal_top.{goal} " not in summary:
                    raise RuntimeError(f"Missing coverage for {goal}\n{summary}")
        print(f"{task}: {status} as expected", flush=True)


def run(base: Path) -> None:
    for fault, expected in CASES.items():
        simulate(base, fault, expected)
    formal(base)
    print("All protocol simulations and bounded formal checks matched expectations.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Keep projects and traces in a new directory")
    args = parser.parse_args()
    if args.output:
        args.output.mkdir(parents=True)
        run(args.output.resolve())
    else:
        with tempfile.TemporaryDirectory() as directory:
            run(Path(directory).resolve())


if __name__ == "__main__":
    main()
