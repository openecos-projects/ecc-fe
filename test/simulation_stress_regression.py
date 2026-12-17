"""Exercise maximum sampling and interrupt four real Verilator cases on Linux."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from reference_regression import verify
from stimulus_regression import ADDER, cli, project

from fecompiler.runtime.recovery import recover_interrupted_operations


BENCH = """module tb;
  wire [7:0] y;
  adder dut(.a(8'd5), .b(8'd4), .y(y));
  integer seed, fd;
  initial begin
    if (!$value$plusargs("seed=%d", seed)) $fatal;
    #1;
    if (y != 9) $fatal;
    fd = $fopen(RELEASE_FILE, "r");
    if (!fd) begin
      fd = $fopen("active", "w");
      $fclose(fd);
      forever #1;
    end
    $fclose(fd);
    $display("PASS %0d", seed);
    $finish;
  end
endmodule
"""


def workers(sim: Path) -> set[Path]:
    """Match only processes running inside this test's active case directories."""
    active = {p.parent for p in sim.rglob("active")}
    if len(active) < 4:
        return set()
    result = set()
    for cwd in Path("/proc").glob("[0-9]*/cwd"):
        try:
            directory = cwd.readlink()
        except OSError:
            continue  # Process exited or belongs to another user.
        if directory in active:
            result.add(cwd.parent)
    return result


def check_resume(path: Path, interrupt: signal.Signals) -> None:
    release = path / "release"
    (path / "tb.sv").write_text(BENCH.replace("RELEASE_FILE", json.dumps(str(release))))
    seeds = list(range(1, 33))
    case = {"name": "stress", "top": "tb", "files": ["tb.sv"], "seeds": seeds, "pass_pattern": "^PASS"}
    (path / "suite.json").write_text(json.dumps({"cases": [case]}))
    args = ["run", "--project", str(path), "--run-id", "parallel"]
    settings = ["--set", "testbench.suite=suite.json", "--set", "testbench.case_jobs=4"]
    run = path / "runs/parallel"
    sim = run / "sim_verilator"
    env = dict(os.environ, ECOS_FE_TIMEOUT_SIM_CASE="20")
    with (path / "interrupt.log").open("w") as log, subprocess.Popen(
        ["ecc-fe", *args, *settings, "--json"], env=env, stdout=log, stderr=subprocess.STDOUT,
    ) as process:
        deadline = time.monotonic() + 120
        try:
            while len(running := workers(sim)) != 4:
                assert process.poll() is None and time.monotonic() < deadline, log.name
                time.sleep(0.05)
            assert recover_interrupted_operations(run, active_operation_ids=set()) == {"recovered": []}
            assert workers(sim) == running
            process.send_signal(interrupt)
            process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise
    if interrupt == signal.SIGKILL:
        try:
            assert process.returncode == -signal.SIGKILL and workers(sim) == running, log.name
            recovered = recover_interrupted_operations(run, active_operation_ids=set())["recovered"]
            assert [step["step"] for step in recovered] == ["sim"]
            deadline = time.monotonic() + 5
            while workers(sim) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not workers(sim)
        finally:
            # A killed parent cannot enforce the case timeout if recovery fails.
            for pid in running & workers(sim):
                os.kill(int(pid.name), signal.SIGKILL)
    else:
        assert process.returncode == 130, log.name
        assert not any(pid.exists() for pid in running), running
    assert not list(sim.rglob(".tool-session"))
    steps = json.loads((run / "home/flow.json").read_text())["steps"]
    assert steps[-1]["state"] == "Incomplete", steps[-1]
    print(interrupt.name, "four workers exited, simulation incomplete", flush=True)

    # Let the same testbench finish on its next invocation without editing sources.
    release.touch()
    cli(*args, "--resume")
    report = json.loads((sim / "report/cases.json").read_text())
    assert report["verification"]["case_jobs"] == 4
    cases = report["cases"]
    assert [c["seed"] for c in cases] == seeds
    assert len({c["log"] for c in cases}) == len(seeds)
    for c in cases:
        assert c["ok"] and f"PASS {c['seed']}" in Path(c["log"]).read_text().splitlines(), c
    print("Resumed 32 seeds in order with distinct passing logs", flush=True)


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-simulation-stress-")).resolve()
    print(root, flush=True)
    path = project(root, "add", ADDER.replace("W=4", "W=8"))
    info = verify(path, "adder", "testbench.samples=65536")["stimulus"]
    assert info["strategy"] == "exhaustive" and info["input_check"] == "passed"
    assert info["scoreboard"] == {"compared": 65536, "mismatches": 0}
    assert info["columns"] == ["a", "b", "y"]
    with Path(info["trace"]).open() as trace:
        pairs = {(int(a, 16), int(b, 16)) for _, a, b, _ in map(str.split, trace)}
    assert len(pairs) == 65536 and all(a < 256 and b < 256 for a, b in pairs)
    check_resume(Path(path), signal.SIGINT)
    crash = project(root, "crash", ADDER.replace("W=4", "W=8"))
    check_resume(Path(crash), signal.SIGKILL)


if __name__ == "__main__":
    main()
