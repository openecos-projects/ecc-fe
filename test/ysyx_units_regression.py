"""Exercise hard-to-reach YSYX paths through the public generic RTL flow."""

import json
import tempfile
from pathlib import Path

from stimulus_regression import cli

ROOT = Path(__file__).resolve().parents[1]
# Change one observable behavior in a private RTL copy. No faults in the DUT inputs on disk.
FAULTS = {
    "decode": ("inst == 32'h3020_0073", "inst == 32'h3020_1073", "legality 30200073"),
    "csr": ("<= trap_cause;", "<= trap_pc;", "CSR 342"),
    "axi": ("io_master_awvalid = !aw_done;", "io_master_awvalid = !w_done;", "write handshake"),
}


def exercise(root, unit, fault, *, timer=False):
    top = f"ysyx_00000000_{unit}"
    source = ROOT / "examples/ysyx_00000000/rtl" / f"{top}.sv"
    tb = ROOT / "test/riscv" / f"{unit}_tb.sv"
    old, new, diagnostic = FAULTS[unit]
    if fault:
        text = source.read_text()
        assert text.count(old) == 1
        source = root / source.name
        source.write_text(text.replace(old, new))
    name = unit + ("_timer" if timer else "")
    project = root / (name + ("_fault" if fault else ""))
    clock = [] if unit == "decode" else ["--clock", "clock"]
    cli("init", str(project), "--kind", "rtl", "--top", top, *clock, "--rtl", str(source),
        "--testbench", str(tb), "--testbench-top", tb.stem)
    options = ("--project", str(project), "--run-id", "check")
    params = ["--set", 'design.parameters=["LEGACY_RTC=1"]'] if timer else []
    cli("run", *options, *params, "--set", "testbench.coverage=true", "--set", "testbench.strict=true",
        "--set", "testbench.pass_pattern=UNIT_PASS", fail=diagnostic if fault else "")
    report = project / "runs/check/sim_verilator/report"
    case, = json.loads((report / "cases.json").read_text())["cases"]
    log = Path(case["log"]).read_text()
    if fault:
        assert not case["ok"] and diagnostic in log and "UNIT_PASS" not in log, log
        error, = cli("handoff", *options, fail="blocked")
        assert {"step": "sim", "reason": "failed"} in error["blockers"], error
        print(unit, diagnostic, "detected, handoff blocked", flush=True)
        return
    assert case["ok"] and "UNIT_PASS" in log
    coverage = json.loads((report / "coverage.json").read_text())
    assert coverage["status"] == "ok" and coverage["cases_with_data"] == 1
    dut, = [item for item in coverage["files"] if Path(item["file"]).name == source.name]
    for kind in ("line", "branch"):
        metric = dut[kind]
        assert metric["covered"] > 0, metric
        print(name, kind, metric, flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run without -O to keep validation enabled")
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-units-"))
    print(root, flush=True)
    for unit in FAULTS:
        exercise(root, unit, False)
        exercise(root, unit, True)
    exercise(root, "axi", False, timer=True)
