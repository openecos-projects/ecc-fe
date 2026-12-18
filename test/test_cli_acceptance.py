"""Verify reporting and failure isolation without requiring the HDL tools."""
import json
import shlex

import cli_acceptance as acceptance


def test_missing_dependencies_are_reported_in_check_mode(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(acceptance, "preflight", lambda suite: ({}, ["slang"]))
    monkeypatch.setattr("sys.argv", ["cli_acceptance.py", "--suite", "combinational",
                                    "--check-tools", "--output", str(tmp_path)])
    assert acceptance.main() == 1
    out = capsys.readouterr()
    summary = json.loads(out.out)
    saved, = tmp_path.glob("*/summary.json")
    assert json.loads(saved.read_text()) == summary
    row, = summary["suites"]
    assert row["status"] == "missing_dependencies" and row["missing"] == ["slang"]
    assert row["logs"] == row["bundles"] == []
    assert row["replay_command"] in out.err
    assert shlex.split(row["replay_command"])[-3:] == ["--output", str(tmp_path), "--check-tools"]


def test_failed_regression_is_logged_and_other_suite_finishes(monkeypatch, tmp_path, capsys):
    output = tmp_path / "with spaces"
    entry = tmp_path / "entry.py"
    (tmp_path / "bad.py").write_text('print("mismatch from CLI")\nraise SystemExit(7)\n')
    (tmp_path / "good.py").write_text('print("verified CLI run")\n')
    monkeypatch.setattr(acceptance, "SCRIPT", entry)
    monkeypatch.setattr(acceptance, "preflight", lambda suite: ({"ecc-fe": "local"}, []))
    monkeypatch.setattr(acceptance, "SUITES", {
        "combinational": (("bad.py",),), "sequential": (("good.py",),),
    })
    monkeypatch.setattr(acceptance, "evidence", lambda directory, suite: [{"top": "fifo"}])
    monkeypatch.setattr("sys.argv", ["cli_acceptance.py", "--output", str(output)])
    assert acceptance.main() == 1
    out = capsys.readouterr()
    summary = json.loads(out.out)
    bad, good = summary["suites"]
    assert summary["status"] == bad["status"] == "failed" and bad["exit_code"] == 7
    assert good["status"] == "passed" and good["bundles"] == [{"top": "fifo"}]
    log, = output.glob("*/combinational/bad.log")
    assert bad["logs"] == [str(log)] and log.read_text() == "mismatch from CLI\n"
    assert shlex.split(bad["replay_command"])[-4:] == ["--suite", "combinational", "--output", str(output)]


def test_explicit_missing_riscv_prefix_does_not_fall_back(monkeypatch, tmp_path):
    monkeypatch.setenv("RISCV_PREFIX", str(tmp_path / "custom-"))
    monkeypatch.setattr(acceptance, "compiler_name", lambda env: "")
    monkeypatch.setattr(acceptance.shutil, "which",
                        lambda name: None if str(tmp_path) in name else "/bin/" + name)
    found, missing = acceptance.preflight("cpu")
    assert [name for name in missing if name.startswith("riscv-")] == [
        "riscv-gcc", "riscv-ld", "riscv-objdump", "riscv-objcopy",
    ]
    assert "riscv-gcc" not in found


def test_specialized_suites_are_opt_in_and_list_their_own_dependencies(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(acceptance, "preflight", lambda suite: (
        ({}, ["sby"]) if suite == "cdc" else ({"ecc-fe": "local"}, [])
    ))
    argv = ["cli_acceptance.py", "--check-tools", "--output", str(tmp_path)]
    monkeypatch.setattr("sys.argv", argv)
    assert acceptance.main() == 0
    assert [row["suite"] for row in json.loads(capsys.readouterr().out)["suites"]] == [
        "combinational", "sequential", "cpu",
    ]
    monkeypatch.setattr("sys.argv", [*argv, "--suite", "cdc"])
    assert acceptance.main() == 1
    row, = json.loads(capsys.readouterr().out)["suites"]
    assert row["suite"] == "cdc" and row["missing"] == ["sby"]
    assert row["status"] == "missing_dependencies"


def test_crossing_preflight_only_needs_static_tools(monkeypatch):
    monkeypatch.setattr(acceptance.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(acceptance, "tool_executable", lambda name: (
        None if name == "clockcross" else f"/bin/{name}"
    ))
    tools, missing = acceptance.preflight("crossings")
    assert set(tools) == {"ecc-fe", "yosys", "rtl-buddy-cdc"}
    assert missing == ["clockcross"]
