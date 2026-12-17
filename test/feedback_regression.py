"""Exercise coverage-guided RTL simulation and replay via the installed CLI."""

from __future__ import annotations

import json
import shlex
import tempfile
from pathlib import Path

from stimulus_regression import ADDER, FIFO, check_fifo, cli, project


BRANCH = """module branch(input logic [15:0] a, input logic [7:0] b, output logic [15:0] y);
  always_comb begin
    if (a == 16'h1234) y = 16'hffff;
    else y = a ^ {8'b0,b};
  end
endmodule
"""


def explore(path, name, *flags, mode="auto", limit=5, fail=""):
    records = cli(
        "run", "--project", path, "--run-id", name, "--set", f"testbench.stimulus={mode}",
        "--set", f"testbench.rounds={limit}", *(arg for f in flags for arg in ("--set", f)),
        fail=fail,
    )
    assert records[-2]["step"] == "sim", records
    feedback = records[-2]["feedback"]
    assert feedback == json.loads(Path(feedback["report"]).read_text())
    assert feedback["reference_check"] == "not_performed"
    print(name, feedback["stop"], [(r["seed"], r["new_points"]) for r in feedback["rounds"]], flush=True)
    return feedback


def main():
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-feedback-"))
    print(root, flush=True)
    add = project(root, "sum", ADDER)
    result = explore(add, "toggle")
    first, second = result["rounds"]
    assert result["stop"] == "all_covered"
    assert first["remaining"] == {"toggle": 1}
    assert second["new_points"] == 1 and second["strategy"] == "toggle_pairs"
    assert "a[3]:1->0" in Path(second["points"]).read_text()
    history = cli("report", "coverage", "--project", add, "--run-id", "toggle", "--gaps")[0]
    assert history["uncovered"] == 0
    assert history["combined"]["toggle"]["covered"] == first["new_points"] + second["new_points"]
    branch = project(root, "rare", BRANCH)
    guided = explore(branch, "guided", "testbench.samples=8")
    first, second = guided["rounds"][:2]
    assert first["remaining"]["branch"] == 1
    assert second["strategy"] == "branch_inputs" and second["new_by_kind"]["branch"] == 1
    assert Path(second["trace"]).read_text().splitlines()[0].split()[1] == "1234"

    faulty = project(root, "faulty", BRANCH.replace("endmodule", """`ifndef SYNTHESIS
  always_comb if (a == 16'h1234) $display("FAIL rare input");
`endif
endmodule"""))
    failed = explore(faulty, "fault", "testbench.samples=8", "testbench.seed=37", fail="rare input")
    assert failed["stop"] == "failure" and failed["first_failure"]["seed"] == 38
    assert failed["first_failure"]["kind"] == "fail_pattern"
    args = shlex.split(failed["replay_cmd"])
    assert args[0] == "ecc-fe" and "--overwrite" not in args
    cli("param", "set", "testbench.fail_pattern", "none", "--project", faulty)
    cli("param", "set", "testbench.reset", "rst_n:low", "--project", faulty)
    cli("param", "set", "testbench.expected", "later.json", "--project", faulty)
    replay = cli(*args[1:], fail="rare input")[-2]["feedback"]
    assert replay["first_failure"] == failed["first_failure"]
    for before, after in zip(failed["rounds"], replay["rounds"], strict=True):
        assert before["vectors_sha256"] == after["vectors_sha256"]
        assert Path(before["trace"]).read_bytes() == Path(after["trace"]).read_bytes()
    print("failure reproduced", replay["first_failure"], flush=True)

    fifo = project(root, "fifo", FIFO)
    bounded = explore(fifo, "bounded", "testbench.fifo_depth=4", "testbench.reset=rst_n:low",
                      "testbench.samples=1", mode="fifo", limit=2)
    assert bounded["stop"] == "round_limit"
    columns = json.loads((Path(fifo) / "runs/bounded/sim_verilator/report/cases.json").read_text())[
        "cases"][0]["stimulus"]["columns"]
    for row in bounded["rounds"]:
        assert row["activity"] == "accepted"
        check_fifo([dict(zip(columns, (int(v, 16) for v in line.split()[1:]), strict=True))
                    for line in Path(row["trace"]).read_text().splitlines()])
    blocked = project(root, "blocked", FIFO.replace("assign in_ready = count != 4;", "assign in_ready = 0;"))
    idle = explore(blocked, "idle", "testbench.fifo_depth=4", "testbench.reset=rst_n:low",
                   mode="fifo", fail="accepted no input")
    assert idle["first_failure"]["kind"] == "no_transfers"
    assert idle["rounds"][0]["sampling"] == "complete"
    assert idle["rounds"][0]["activity"] == "no_transfers"
    early = project(root, "early", ADDER.replace("endmodule", """`ifndef SYNTHESIS
  initial $finish;
`endif
endmodule"""))
    empty = explore(early, "empty", fail="stimulus")
    assert empty["first_failure"]["kind"] == "stimulus_incomplete"
    assert empty["rounds"][0]["sampling"] == "not_sampled"
    stuck = project(root, "stuck", BRANCH.replace("a == 16'h1234", "(a ^ {8'b0,b}) == 16'h1234"))
    plateau = explore(stuck, "plateau", "testbench.samples=16", limit=8)
    assert plateau["stop"] == "no_progress"
    assert [item["new_points"] for item in plateau["rounds"][-2:]] == [0, 0]


if __name__ == "__main__":
    main()
