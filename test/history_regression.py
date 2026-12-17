"""Exercise report history with a local, throwaway design repository and real tools."""

import json
import subprocess
import tempfile
from pathlib import Path


def main():
    if not __debug__:
        raise RuntimeError("Run without -O to keep validation enabled")
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-history-"))
    print(root, flush=True)
    project = root / "project"
    design = root / "rtl"
    design.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=History test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", *args], cwd=design, text=True,
        ).strip()

    def cli(*args):
        result = subprocess.run(["ecc-fe", *args, "--json"], capture_output=True, text=True, timeout=180)
        if result.returncode:
            raise RuntimeError(f"{args}: {result.stdout}\n{result.stderr}")
        return json.loads(result.stdout)["records"]

    git("init", "-q")
    # Keep .git and tests outside the input include search tree.
    (design / "src").mkdir()
    rtl = design / "src" / "choose.sv"
    rtl.write_text("""module choose(input logic a, b, output logic y);
  logic orphan;
  always_comb begin
    if (a) y = b;
    else y = 0;
  end
endmodule
""")
    (design / "tb.sv").write_text("""module tb;
  logic a, b, y;
  choose dut(.*);
  initial begin
    a = 0; b = $test$plusargs("high"); #1;
    a = 1; #1;
    if (y !== b) $fatal;
    $display("PASS");
    $finish;
  end
endmodule
""")
    base = dict(files=["tb.sv"], top="tb", pass_pattern="^PASS", seeds=[17])
    suite = design / "suite.json"
    cases = [dict(base, name="low"), dict(base, name="high", plusargs=["+high"])]
    suite.write_text(json.dumps({"cases": cases}))
    cli("init", str(project), "--kind", "rtl", "--top", "choose", "--rtl", str(rtl))
    history = ("report", "history", "--project", str(project))
    assert cli(*history)[0]["runs"] == 0
    for index, run in enumerate(("base", "extend", "remove", "fix"), 1):
        if run == "extend":
            rtl.write_text(rtl.read_text().replace("    else y", "    else if (b) y = 1;\n    else y"))
        if run == "remove":
            suite.write_text(json.dumps({"cases": cases[:1]}))
        if run == "fix":
            rtl.write_text(rtl.read_text().replace("  logic orphan;\n", ""))
        git("add", "src/choose.sv", "tb.sv", "suite.json")
        git("commit", "-qm", run)
        commit = git("rev-parse", "HEAD")
        cli("run", "--project", str(project), "--run-id", run, "--set", f"testbench.suite={suite}",
            "--set", "testbench.coverage=true", "--set", "testbench.strict=true")
        record = (*history, "--record", run, "--commit", commit)
        summary, *rows = cli(*record)
        assert summary["runs"] == index and summary["status"] == "recorded"
        assert rows[-1]["commit"] == commit
        assert cli(*record)[0]["status"] == "duplicate"
        print(run, commit, rows[-1]["coverage"], rows[-1]["changes"],
              rows[-1]["steps"]["lint"]["metrics"], flush=True)
    summary, first, extended, removed, fixed = cli(*history)
    assert summary["runs"] == 4 and summary["advisory_only"]
    assert extended["changes"]["new_line"]["total"] > 0
    assert extended["changes"]["new_line"]["percent"] == 100
    assert extended["cases"]["high[seed=17]"]["seed"] == 17
    assert extended["steps"]["sim"]["tool_fingerprint"]
    assert all(Path(report).is_file() for report in extended["reports"])
    assert extended["coverage"]["line"]["total"] > first["coverage"]["line"]["total"]
    assert removed["changes"]["removed"] == ["high[seed=17]"]
    assert removed["changes"]["same_input_fingerprint"] is True
    assert removed["changes"]["same_config_fingerprint"] is False
    assert removed["coverage"]["line"]["covered"] < extended["coverage"]["line"]["covered"]
    assert removed["coverage"]["toggle"]["covered"] == fixed["coverage"]["toggle"]["covered"]
    assert removed["coverage"]["toggle"]["total"] > fixed["coverage"]["toggle"]["total"]
    assert removed["changes"]["new_line"]["total"] == fixed["changes"]["new_line"]["total"] == 0
    assert fixed["steps"]["lint"]["metrics"]["design_lint_warning_count"] == 0
    assert removed["steps"]["lint"]["metrics"]["design_lint_warning_count"] > 0
    old = cli(*history, "--record", "base", "--commit", first["commit"])
    assert old[0]["status"] == "duplicate" and old[1:] == [first, extended, removed, fixed]


if __name__ == "__main__":
    main()
