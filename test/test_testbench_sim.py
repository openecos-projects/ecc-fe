"""Simulating an RTL design with the testbench its project names."""

from __future__ import annotations

import json
import re
import sys
import threading
import tomllib
from pathlib import Path

import pytest

from fecompiler.allflow.profile import flow_steps, parameter_groups_outside
from fecompiler.analysis.qor import write_step_qor
from fecompiler.cli import main as cli_main
from fecompiler.tools.common.process import ToolResult
from fecompiler.tools.fe.builder import build_step, build_step_space
from fecompiler.tools.verilator import cocotb_sim, formal, four_state, testbench, verification
from fecompiler.tools.verilator.sim import SimStep
from fecompiler.tools.verilator.testbench import judge_run

_COUNTER = "module counter(input clk, output logic [3:0] q);\n  always_ff @(posedge clk) q <= q + 1;\nendmodule\n"
_TESTBENCH = "module tb_counter;\n  logic clk = 0;\n  logic [3:0] q;\n  counter dut (.*);\n  initial $finish;\nendmodule\n"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path) -> None:
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)


@pytest.fixture
def sources(tmp_path) -> Path:
    root = tmp_path / "src"
    (root / "tb").mkdir(parents=True)
    (root / "counter.sv").write_text(_COUNTER, encoding="utf-8")
    (root / "tb" / "tb_counter.sv").write_text(_TESTBENCH, encoding="utf-8")
    return root


def _call(capsys, *args: str) -> tuple[int, list[dict[str, object]]]:
    exit_code = cli_main.run([*args, "--json"])
    return exit_code, json.loads(capsys.readouterr().out)["records"]


def _init(capsys, directory: Path, sources: Path, *extra: str):
    return _call(
        capsys,
        "init",
        str(directory),
        "--kind",
        "rtl",
        "--top",
        "counter",
        "--rtl",
        str(sources / "counter.sv"),
        *extra,
    )


@pytest.fixture
def project(tmp_path, sources, capsys) -> Path:
    directory = tmp_path / "project"
    exit_code, records = _init(
        capsys,
        directory,
        sources,
        "--testbench",
        str(sources / "tb" / "tb_counter.sv"),
        "--testbench-top",
        "tb_counter",
    )
    assert exit_code == 0, records
    return directory


def _flow_steps(workspace: Path) -> list[str]:
    flow = json.loads((workspace / "home" / "flow.json").read_text(encoding="utf-8"))
    return [step["name"] for step in flow["steps"]]


# --- which designs have a sim step ---------------------------------------


def test_a_testbench_adds_the_sim_step_to_an_rtl_design() -> None:
    rtl = {"frontend_design_kind": "generic_rtl"}

    assert [name for name, _ in flow_steps(rtl)] == ["prepare", "review", "elab", "lint"]
    assert [name for name, _ in flow_steps({**rtl, "testbench_top": "tb"})] == [
        "prepare",
        "review",
        "elab",
        "lint",
        "sim",
    ]
    # A CPU is simulated on its harness whatever the testbench setting says.
    assert flow_steps({"testbench_top": "tb"}) == flow_steps({})


def test_parameter_groups_follow_the_design() -> None:
    rtl = {"frontend_design_kind": "generic_rtl"}

    assert parameter_groups_outside(rtl) == {"sim"}
    assert parameter_groups_outside({**rtl, "testbench_top": "tb"}) == {"sim"}
    assert parameter_groups_outside({}) == {"testbench"}


# --- init -----------------------------------------------------------------


def test_init_with_a_testbench_creates_a_five_step_project(project, sources) -> None:
    template = project / ".ecc-fe" / "template"
    parameters = json.loads((template / "home" / "parameters.json").read_text())
    config = tomllib.loads((project / "ecc-fe.toml").read_text(encoding="utf-8"))

    assert _flow_steps(template) == ["prepare", "review", "elab", "lint", "sim"]
    assert parameters["testbench_top"] == "tb_counter"
    # Referenced where it is, like the design sources.
    assert parameters["testbench_files"] == [str(sources / "tb" / "tb_counter.sv")]
    assert config["defaults"]["testbench.top"] == "tb_counter"
    assert not any(key.startswith("sim.") for key in config["defaults"])


def test_init_without_a_testbench_has_no_sim_step(tmp_path, sources, capsys) -> None:
    exit_code, records = _init(capsys, tmp_path / "plain", sources)

    assert exit_code == 0, records
    assert _flow_steps(tmp_path / "plain" / ".ecc-fe" / "template") == [
        "prepare",
        "review",
        "elab",
        "lint",
    ]


@pytest.mark.parametrize(
    ("options", "code"),
    [
        (("--testbench-top", "tb_counter"), "init_input_required"),
        (("--testbench", "TB"), "init_input_required"),
    ],
)
def test_init_needs_both_testbench_options(tmp_path, sources, capsys, options, code) -> None:
    options = tuple(
        str(sources / "tb" / "tb_counter.sv") if item == "TB" else item for item in options
    )

    exit_code, records = _init(capsys, tmp_path / "project", sources, *options)

    assert (exit_code, records[0]["error"]) == (2, code)
    assert not (tmp_path / "project").exists()


@pytest.mark.parametrize(
    ("file", "top", "issue"),
    [
        ("tb/missing.sv", "tb_counter", "testbench_file_not_found"),
        ("tb/tb_counter.sv", "tb_other", "testbench_top_not_found"),
    ],
)
def test_init_checks_the_testbench(tmp_path, sources, capsys, file, top, issue) -> None:
    exit_code, records = _init(
        capsys,
        tmp_path / "project",
        sources,
        "--testbench",
        str(sources / file),
        "--testbench-top",
        top,
    )

    assert exit_code == 1
    assert records[0]["error"] == "init_failed"
    assert [record["code"] for record in records[1:]] == [issue]
    assert not (tmp_path / "project").exists()


def test_a_cpu_project_takes_no_testbench(tmp_path, sources, capsys) -> None:
    exit_code, records = _call(
        capsys,
        "init",
        str(tmp_path / "cpu"),
        "--kind",
        "cpu",
        "--testbench",
        str(sources / "tb" / "tb_counter.sv"),
        "--testbench-top",
        "tb_counter",
    )

    assert (exit_code, records[0]["error"]) == (2, "init_option_conflict")


# --- parameters -----------------------------------------------------------


def test_rtl_project_lists_testbench_parameters_not_cpu_ones(project, capsys) -> None:
    exit_code, records = _call(capsys, "param", "list", "--all", "--project", str(project))

    groups = {record["group"] for record in records if record.get("kind") == "param"}
    assert exit_code == 0
    assert "testbench" in groups
    assert "sim" not in groups


def test_cpu_project_refuses_testbench_parameters(tmp_path, capsys) -> None:
    cpu = tmp_path / "cpu"
    assert _call(capsys, "init", str(cpu))[0] == 0

    listed = _call(capsys, "param", "list", "--all", "--project", str(cpu))[1]
    exit_code, records = _call(
        capsys, "param", "set", "testbench.top", "tb", "--project", str(cpu)
    )

    assert "testbench" not in {record.get("group") for record in listed}
    assert (exit_code, records[0]["error"]) == (2, "parameter_not_applicable")
    assert "SoC harness" in records[0]["reason"]


def test_rtl_project_refuses_cpu_program_parameters(project, capsys) -> None:
    exit_code, records = _call(
        capsys, "param", "set", "sim.compile_preset", "speed", "--project", str(project)
    )

    assert (exit_code, records[0]["error"]) == (2, "parameter_not_applicable")
    assert "testbench.*" in records[0]["reason"]


def test_naming_a_testbench_later_adds_the_sim_step(tmp_path, sources, capsys) -> None:
    workspace = tmp_path / "ws"
    exit_code, records = _call(
        capsys,
        "init",
        "--workspace",
        str(workspace),
        "--kind",
        "rtl",
        "--top",
        "counter",
        "--rtl",
        str(sources / "counter.sv"),
    )
    assert exit_code == 0, records
    assert _flow_steps(workspace) == ["prepare", "review", "elab", "lint"]

    for name, value in (
        ("testbench.files", json.dumps([str(sources / "tb" / "tb_counter.sv")])),
        ("testbench.top", "tb_counter"),
    ):
        exit_code, records = _call(
            capsys, "param", "set", name, value, "--workspace", str(workspace)
        )
        assert exit_code == 0, records
    _, status = _call(capsys, "status", "--workspace", str(workspace))

    assert [record["step"] for record in status if "step" in record] == [
        "prepare",
        "review",
        "elab",
        "lint",
        "sim",
    ]


def test_doctor_does_not_ask_an_rtl_design_for_a_riscv_toolchain(project, capsys) -> None:
    _, records = _call(capsys, "doctor", "--project", str(project))

    checks = {record.get("check") for record in records}
    assert {"verilator", "cxx", "make"} <= checks
    assert "riscv" not in checks


# --- the verdict ----------------------------------------------------------


@pytest.mark.parametrize(
    ("returncode", "output", "timed_out", "patterns", "expected"),
    [
        (0, "anything", False, (None, None), None),
        (1, "TEST PASSED", False, ("PASSED", None), "exit_status"),
        (0, "TEST PASSED", True, ("PASSED", None), "timeout"),
        (0, "TEST PASSED", False, ("PASSED", "FAILED"), None),
        (0, "ok\nTEST FAILED: q=3\n", False, (None, "FAILED"), "fail_pattern"),
        (0, "TEST PASSED\nTEST FAILED\n", False, ("PASSED", "FAILED"), "fail_pattern"),
        (0, "finished", False, ("PASSED", None), "pass_pattern_missing"),
        (0, "a\nsummary: 0 errors\n", False, (r"^summary: 0 errors$", None), None),
    ],
)
def test_judge_run(returncode, output, timed_out, patterns, expected) -> None:
    pass_pattern, fail_pattern = (
        re.compile(text, re.MULTILINE) if text else None for text in patterns
    )

    failure = judge_run(
        returncode,
        output,
        timed_out=timed_out,
        pass_pattern=pass_pattern,
        fail_pattern=fail_pattern,
    )

    assert (failure or {}).get("kind") == expected


def test_a_matched_failure_quotes_the_line() -> None:
    failure = judge_run(
        0,
        "start\nTEST FAILED: q=3 expected=5\nend\n",
        timed_out=False,
        pass_pattern=None,
        fail_pattern=re.compile("FAILED"),
    )

    assert failure == {
        "kind": "fail_pattern",
        "message": "the output matches testbench.fail_pattern: TEST FAILED: q=3 expected=5",
    }


def _workspace(tmp_path: Path, sources: Path, **parameters) -> dict:
    directory = tmp_path / "ws"
    (directory / "home").mkdir(parents=True, exist_ok=True)
    path = directory / "home" / "parameters.json"
    stored = {
        "frontend_design_kind": "generic_rtl",
        "testbench_top": "tb_counter",
        "testbench_files": [str(sources / "tb" / "tb_counter.sv")],
        **parameters,
    }
    path.write_text(json.dumps(stored), encoding="utf-8")
    return {"directory": str(directory), "design": "counter", "parameters_path": str(path)}


@pytest.mark.parametrize(
    ("parameters", "message"),
    [
        ({"testbench_top": "tb counter"}, "testbench.top must be a module name"),
        ({"testbench_files": []}, "testbench.files is empty"),
        ({"testbench_files": ["nowhere.sv"]}, "testbench.files not found"),
        ({"testbench_pass_pattern": "(unclosed"}, "testbench.pass_pattern is not a valid"),
        ({"testbench_fail_pattern": "[z-a]"}, "testbench.fail_pattern is not a valid"),
    ],
)
def test_unusable_settings_are_named(tmp_path, sources, parameters, message) -> None:
    with pytest.raises(testbench.TestbenchSettingsError, match=re.escape(message)):
        testbench.testbench_settings(_workspace(tmp_path, sources, **parameters))


def test_relative_testbench_files_are_resolved(tmp_path, sources) -> None:
    workspace = _workspace(tmp_path, sources, testbench_files=["tb.sv"])
    (Path(workspace["directory"]) / "tb.sv").write_text(_TESTBENCH, encoding="utf-8")

    assert testbench.testbench_settings(workspace)["files"] == [
        str(Path(workspace["directory"]) / "tb.sv")
    ]


# --- the step -------------------------------------------------------------


def _fake_tools(monkeypatch, *, build: int = 0, run: tuple[int, str] = (0, "TEST PASSED\n")):
    """Stand in for Verilator and the program it builds; return the commands run."""
    commands: list[list[str]] = []

    def run_tool(command, **_options):
        commands.append([str(item) for item in command])
        if "--binary" in command:
            if build == 0:
                program = Path(command[command.index("-o") + 1])
                program.write_text("#!/bin/sh\n", encoding="utf-8")
            return ToolResult(build, "%Error: tb.sv:3: syntax error\n" if build else "", False)
        return ToolResult(run[0], run[1], False)

    monkeypatch.setattr(testbench, "run_tool", run_tool)
    monkeypatch.setattr(testbench, "rtl_files", lambda _workspace: ["/design/counter.sv"])
    for name in ("verilator_incdir_args", "verilator_library_args", "verilator_define_args"):
        monkeypatch.setattr(testbench, name, lambda _workspace: [])
    return commands


def _sim_step(workspace: dict):
    step = build_step(workspace=workspace, step_name="sim", tool="verilator")
    build_step_space(step)
    return step


def _report(step) -> dict:
    return json.loads((Path(step.report["dir"]) / "cases.json").read_text(encoding="utf-8"))


def test_step_builds_the_design_with_its_testbench_and_runs_it(
    tmp_path, sources, monkeypatch
) -> None:
    workspace = _workspace(tmp_path, sources, testbench_plusargs=["+seed=3"])
    commands = _fake_tools(monkeypatch)
    step = _sim_step(workspace)

    SimStep().run(step, workspace)

    build, run = commands
    testbench_file = str(sources / "tb" / "tb_counter.sv")
    assert build[build.index("--top-module") + 1] == "tb_counter"
    # The design first, then the testbench, whose own directory is searched for includes.
    assert build[-2:] == ["/design/counter.sv", testbench_file]
    assert f"+incdir+{sources / 'tb'}" in build
    assert run[1:] == ["+seed=3"]
    assert _report(step) == {
        "schema_version": 1,
        "kind": "testbench",
        "suite": "testbench",
        "cases": [
            {
                "name": "tb_counter",
                "ok": True,
                "returncode": 0,
                "log": str(Path(step.report["dir"]) / "log.txt"),
                "metrics": None,
                "failure": None,
                "design_parameters": {"applied": [], "not_applied": []},
                # A project that names no rule is judged by the default one.
                "judged_by": ["exit_status", "fail_pattern"],
                "fail_pattern_source": "default",
            }
        ],
    }
    assert SimStep().check_result(step) is True
    assert (Path(step.report["dir"]) / "log.txt").read_text(encoding="utf-8").endswith(
        "ecc-fe: simulation passed\n"
    )


def test_step_fails_on_a_matching_fail_pattern(tmp_path, sources, monkeypatch) -> None:
    workspace = _workspace(tmp_path, sources, testbench_fail_pattern="FAILED")
    _fake_tools(monkeypatch, run=(0, "TEST FAILED q=3\n"))
    step = _sim_step(workspace)

    SimStep().run(step, workspace)

    case = _report(step)["cases"][0]
    assert (case["ok"], case["failure"]["kind"]) == (False, "fail_pattern")
    assert case["judged_by"] == ["exit_status", "fail_pattern"]
    assert SimStep().check_result(step) is False
    assert (Path(step.report["dir"]) / "log.txt").read_text(encoding="utf-8").endswith(
        "ecc-fe: simulation failed: the output matches testbench.fail_pattern: "
        "TEST FAILED q=3\n"
    )


def test_step_reports_a_testbench_that_does_not_build(tmp_path, sources, monkeypatch) -> None:
    workspace = _workspace(tmp_path, sources)
    commands = _fake_tools(monkeypatch, build=1)
    step = _sim_step(workspace)

    SimStep().run(step, workspace)

    assert len(commands) == 1
    assert _report(step)["cases"][0]["failure"] == {
        "kind": "compile",
        "message": "%Error: tb.sv:3: syntax error",
    }
    assert SimStep().check_result(step) is False


def test_step_reports_unusable_settings_without_running_anything(
    tmp_path, sources, monkeypatch
) -> None:
    workspace = _workspace(tmp_path, sources, testbench_files=["nowhere.sv"])
    commands = _fake_tools(monkeypatch)
    step = _sim_step(workspace)

    SimStep().run(step, workspace)

    assert commands == []
    assert _report(step)["cases"][0]["failure"]["kind"] == "settings"
    assert SimStep().check_result(step) is False


# --- quality --------------------------------------------------------------


@pytest.mark.parametrize(("output", "state"), [("TEST PASSED\n", "pass"), ("TEST FAILED\n", "failed")])
def test_testbench_result_is_gated_and_not_scored(
    tmp_path, sources, monkeypatch, output, state
) -> None:
    workspace = _workspace(tmp_path, sources, testbench_fail_pattern="FAILED")
    _fake_tools(monkeypatch, run=(0, output))
    step = _sim_step(workspace)
    testbench.TestbenchSimStep().run(step, workspace)

    write_step_qor(step, workspace, state == "pass")

    summary = json.loads(Path(step.analysis["qor_summary"]).read_text(encoding="utf-8"))
    gates = {gate["id"]: gate["state"] for gate in summary["gates"]}
    assert gates["all_required_cases_pass"] == state
    assert gates["simulation_cases_present"] == "pass"
    assert "score" not in summary


# --- the default fail rule ---------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "FAIL q=3",
        "FAILED",
        "TEST FAILED",
        "  [FAIL] counter overflow",
        "[ FAILED ] 2 checks",
        "ERROR: data mismatch at 40ns",
        "%Error: tb.sv:12: Assertion failed in tb: q != 4",
        "FAILED: 3",
    ],
)
def test_the_default_rule_fails_a_verdict_line(line) -> None:
    pattern = re.compile(testbench.TESTBENCH_DEFAULT_FAIL_PATTERN, re.MULTILINE)

    assert pattern.search(f"starting\n{line}\ndone\n") is not None


@pytest.mark.parametrize(
    "line",
    [
        "TEST PASSED",
        "FAILED: 0",
        "FAIL = 0",
        "FAILED 0",
        "ERROR: 0",
        "ERRORS: 0",
        "0 errors, 0 failures",
        "FAILURES: 2",
        "ERROR_COUNT=4",
        "checks passed, none FAILED",
        "no ERROR found",
        "Test failed",
        "error: lowercase is not a verdict",
        "- tb.sv:20: Verilog $finish",
    ],
)
def test_the_default_rule_leaves_other_lines_alone(line) -> None:
    pattern = re.compile(testbench.TESTBENCH_DEFAULT_FAIL_PATTERN, re.MULTILINE)

    assert pattern.search(f"starting\n{line}\ndone\n") is None


def test_a_testbench_that_prints_fail_and_finishes_is_failed_by_default(
    tmp_path, sources, monkeypatch
) -> None:
    workspace = _workspace(tmp_path, sources)
    _fake_tools(monkeypatch, run=(0, "checking\nFAIL q=3\n"))
    step = _sim_step(workspace)

    SimStep().run(step, workspace)

    case = _report(step)["cases"][0]
    assert case["ok"] is False
    assert case["failure"] == {
        "kind": "fail_pattern",
        "message": "the output matches the default testbench.fail_pattern: FAIL q=3",
        "hint": "set testbench.fail_pattern to a rule of your own, or to `none` to switch it off",
    }
    log = (Path(step.report["dir"]) / "log.txt").read_text(encoding="utf-8")
    assert log.endswith(
        "ecc-fe: simulation failed: the output matches the default testbench.fail_pattern: FAIL q=3\n"
        "ecc-fe: set testbench.fail_pattern to a rule of your own, or to `none` to switch it off\n"
    )


def test_the_default_rule_can_be_switched_off(tmp_path, sources, monkeypatch) -> None:
    workspace = _workspace(tmp_path, sources, testbench_fail_pattern="none")
    _fake_tools(monkeypatch, run=(0, "FAIL q=3\n"))
    step = _sim_step(workspace)

    SimStep().run(step, workspace)

    case = _report(step)["cases"][0]
    assert case["ok"] is True
    assert case["judged_by"] == ["exit_status"]
    assert "fail_pattern_source" not in case
    # With nothing but the exit status to go by, the log says so.
    assert "passed on its exit status alone" in (
        Path(step.report["dir"]) / "log.txt"
    ).read_text(encoding="utf-8")


def test_a_rule_of_the_projects_own_replaces_the_default(tmp_path, sources, monkeypatch) -> None:
    workspace = _workspace(tmp_path, sources, testbench_fail_pattern="MISMATCH")
    _fake_tools(monkeypatch, run=(0, "FAIL is only a word here\n"))
    step = _sim_step(workspace)

    SimStep().run(step, workspace)

    case = _report(step)["cases"][0]
    assert case["ok"] is True
    assert case["fail_pattern_source"] == "project"


@pytest.mark.parametrize("stored", ["", "   ", None])
def test_a_project_that_stores_no_rule_gets_the_default(tmp_path, sources, stored) -> None:
    parameters = {} if stored is None else {"testbench_fail_pattern": stored}

    settings = testbench.testbench_settings(_workspace(tmp_path, sources, **parameters))

    assert settings["fail_pattern"].pattern == testbench.TESTBENCH_DEFAULT_FAIL_PATTERN
    assert settings["fail_pattern_is_default"] is True
    assert settings["pass_pattern"] is None


def test_none_also_switches_a_pass_pattern_off(tmp_path, sources) -> None:
    settings = testbench.testbench_settings(
        _workspace(tmp_path, sources, testbench_pass_pattern="NONE", testbench_fail_pattern="None")
    )

    assert settings["pass_pattern"] is None and settings["fail_pattern"] is None
    assert settings["fail_pattern_is_default"] is False


def test_the_rule_is_applied_by_the_step_and_the_parameter_stays_unset(project, capsys) -> None:
    _, records = _call(capsys, "param", "show", "testbench.fail_pattern", "--project", str(project))

    # An empty value means "not set"; the description says what applies then.
    assert records[0]["value"] == "" and records[0]["default"] == ""
    assert "FAIL, FAILED or ERROR" in records[0]["description"]
    assert "`none` switches it off" in records[0]["description"]

    exit_code, _ = _call(capsys, "param", "set", "testbench.fail_pattern", "none", "--project", str(project))
    assert exit_code == 0
    _, records = _call(capsys, "param", "show", "testbench.fail_pattern", "--project", str(project))
    assert records[0]["value"] == "none"


def test_a_project_that_recorded_an_empty_rule_is_still_valid(project, capsys) -> None:
    with (project / "ecc-fe.toml").open("rb") as stream:
        config = tomllib.load(stream)

    # What projects created before the default rule existed hold, too.
    assert config["defaults"]["testbench.fail_pattern"] == ""
    exit_code, records = _call(capsys, "param", "list", "--project", str(project))
    assert exit_code == 0, records


# --- RTL verification suites ------------------------------------------------


def _suite(tmp_path, sources, manifest, **parameters):
    path = tmp_path / "verify.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return _workspace(tmp_path, sources, testbench_suite="../verify.json", **parameters)


def test_four_state_simulation_tools(project, capsys):
    case = {"name": "reset", "four_state": {"clock": "clk", "signals": ["dut.q"], "cycles": 3}}
    manifest = project / "verify.json"
    manifest.write_text(json.dumps({"cases": [case]}))
    assert _call(capsys, "param", "set", "testbench.suite", "verify.json",
                 "--project", str(project))[0] == 0
    _, records = _call(capsys, "doctor", "--step", "sim", "--project", str(project))
    checks = {record.get("check") for record in records if record.get("required")}
    assert {"iverilog", "vvp"} <= checks
    assert not {"cxx", "make", "verilator"} & checks
    manifest.write_text(json.dumps({"cases": [case, {"name": "fast"}]}))
    _, (sim,) = _call(capsys, "flow", "show", "sim", "--project", str(project))
    assert set(sim["programs"]) == {"iverilog", "vvp", "verilator"}


@pytest.mark.parametrize("invalid", [
    {"clock": "clk)"}, {"signals": ["dut.q", "dut.q"]}, {"signals": []},
    {"signals": ["q[0]"]}, {"cycles": True}, {"start_cycle": 0}, {"cycle": 2},
])
def test_four_state_invalid_window_rejected_before_build(tmp_path, sources, invalid):
    settings = {"clock": "clk", "signals": ["dut.q"], "cycles": 2, **invalid}
    workspace = _suite(tmp_path, sources, {"cases": [{"name": "reset", "four_state": settings}]})
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    case, = _report(step)["cases"]
    assert case["failure"]["kind"] == "settings" and "four_state" in case["failure"]["message"]


@pytest.mark.parametrize("result,status", [
    ("complete", "passed"), ("2 0 0x11", "failed"), ("3 1 z", "failed"),
    ("", "unverified"), ("2 0 01", "unverified"), ("1 0 x", "unverified"),
    ("3 2 z", "unverified"), ("4 0 x", "unverified"),
])
def test_four_state_verdict_requires_sampling_even_when_tb_passes(
    tmp_path, sources, monkeypatch, result, status,
):
    check = {"clock": "clk", "signals": ["dut.q", "floating"], "start_cycle": 2, "cycles": 2}
    workspace = _suite(tmp_path, sources, {"cases": [
        {"name": "reset", "four_state": check, "pass_pattern": "PASS", "seeds": [17, 19]},
    ]}, testbench_strict=True)
    workspace["top_module"] = "counter"
    builds = []

    def compile_case(command, **kwargs):
        builds.append(command)
        program = Path(command[command.index("-o") + 1])
        program.write_text('S_1 .scope module, "dut" "counter" 1 1;\n')
        return ToolResult(0, "")

    def simulate(command, *, cwd, **kwargs):
        assert command[1] == "-N" and command[3:] in (["+seed=17"], ["+seed=19"])
        (cwd / "four-state.txt").write_text(result)
        (cwd / "four-state.vcd").touch()
        return ToolResult(0, "PASS\n")

    monkeypatch.setattr(four_state, "run_tool", compile_case)
    monkeypatch.setattr(testbench, "run_tool", simulate)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    first, second = _report(step)["cases"]
    assert len(builds) == 2 and "tb_counter" in builds[0] and "counter" in builds[1]
    assert first["wave"] != second["wave"]
    assert first["status"] == second["status"] == status
    assert first["kind"] == "four_state" and first["parameter_check"]["status"] == "matched"
    assert SimStep().check_result(step) == (status == "passed")
    if status == "failed":
        cycle, index, value = result.split()
        assert first["failure"]["signal"] == "tb_counter." + check["signals"][int(index)]
        assert first["failure"]["value"] == value
        assert first["failure"]["cycle"] == int(cycle)


def test_four_state_strict_checks_all_dut_variants(tmp_path):
    program = tmp_path / "test.vvp"
    program.write_text(
        'S_1 .scope module, "u1" "counter" 1 1;\n'
        'P_1 .param/l "W" 0 3 1, +C4<01>;\n'
        'P_2 .param/l "LOCAL" 1 3 2, +C4<00>;\n'
        'S_2 .scope module, "u2" "counter" 1 2;\n'
        'P_3 .param/l "W" 0 3 1, +C4<10>;\n'
    )
    assert four_state._variants(program, "counter") == [{"W": "+C4<01>"}, {"W": "+C4<10>"}]
    with pytest.raises(ValueError, match="no elaborated"):
        four_state._variants(program, "other")


def test_four_state_only_cannot_supply_verilator_coverage(tmp_path, sources):
    check = {"clock": "clk", "signals": ["q"], "cycles": 1}
    workspace = _suite(tmp_path, sources, {"cases": [
        {"name": "reset", "four_state": check},
    ]}, testbench_coverage=True)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    assert "at least one Verilator" in _report(step)["cases"][0]["failure"]["message"]


def test_suite_reuses_each_build_and_gates_every_seed(tmp_path, sources, monkeypatch):
    (tmp_path / "alt.sv").write_text("module alt #(parameter WIDTH=8); endmodule\n")
    workspace = _suite(tmp_path, sources, {"cases": [
        {"name": "bad", "pass_pattern": "missing"},
        {"name": "wide", "top": "alt", "files": ["alt.sv"], "parameters": ["WIDTH=16"],
         "seeds": [2, 7], "plusargs": ["+verbose"]},
    ]}, design_parameters=["WIDTH=8"])
    commands = _fake_tools(monkeypatch)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    report = _report(step)
    assert report["summary"] == {"total": 3, "passed": 2, "failed": 1, "failed_cases": ["bad"]}
    assert not SimStep().check_result(step)
    bad, first, second = report["cases"]
    assert bad["failure"]["kind"] == "pass_pattern_missing"
    assert first["name"] == "wide[seed=2]" and second["seed"] == 7
    assert first["log"] != second["log"]
    assert all(Path(case["log"]).is_file() for case in report["cases"])
    assert len(commands) == 5
    builds = [cmd for cmd in commands if "--binary" in cmd]
    assert len(builds) == 2
    wide, = [cmd for cmd in builds if cmd[cmd.index("--top-module") + 1] == "alt"]
    assert "-GWIDTH=16" in wide and "-GWIDTH=8" not in wide
    program = wide[wide.index("-o") + 1]
    runs = [cmd[1:] for cmd in commands if cmd[0] == program]
    assert runs == [
        ["+verbose", "+verilator+seed+2", "+seed=2"],
        ["+verbose", "+verilator+seed+7", "+seed=7"],
    ]
    assert Path(step.log["file"]).read_text() == (Path(step.report["dir"]) / "log.txt").read_text()


@pytest.mark.parametrize("manifest", [
    {}, {"cases": [{"name": "empty", "seeds": []}]},
    {"cases": [{"name": "zero", "seeds": [0]}]},
    {"cases": [{"name": "dup", "seeds": [3, 3]}]},
    {"cases": [{"name": "typo", "seed": 9}]},
    {"cases": [{"name": "missing", "cocotb": {"file": "missing.py", "test": "count"}}]},
    {"cases": [{"name": "wrong", "cocotb": {"file": "x.py", "test": "count", "waves": "false"}}]},
    {"cases": [{"name": "both", "top": "tb", "cocotb": {"file": "x.py", "test": "count"}}]},
    {"cases": [{"name": "typo", "parameters": ["MISSING=2"]}]},
    {"cases": [{"name": "conflict", "seeds": [2], "plusargs": ["+seed=1"]}]},
    {"cases": [{"name": "dup"}], "formal": [{"name": "dup", "config": "x.sby"}]},
    {"formal": [{"name": "unsafe", "config": "x.sby", "task": "-f"}]},
])
def test_invalid_suite_cannot_pass(tmp_path, sources, monkeypatch, manifest):
    workspace = _suite(tmp_path, sources, manifest)
    commands = _fake_tools(monkeypatch)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    assert not SimStep().check_result(step)
    assert _report(step)["cases"][0]["failure"]["kind"] == "settings"
    assert not commands


def test_suite_keeps_running_after_a_build_failure(tmp_path, sources, monkeypatch):
    workspace = _suite(tmp_path, sources, {"cases": [
        {"name": "build", "seeds": [2, 4]}, {"name": "next"},
    ]})
    commands = _fake_tools(monkeypatch, build=1)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    assert len(commands) == 2
    assert _report(step)["summary"]["failed_cases"] == ["build[seed=2]", "build[seed=4]", "next"]
    assert all(case["failure"]["kind"] == "compile" for case in _report(step)["cases"])


def test_formal_requires_both_pass_status_and_successful_exit(tmp_path, sources, monkeypatch):
    (tmp_path / "job.sby").write_text("[options]\nmode bmc\n")
    tasks = ["negative", "missing", "error", "timeout", "good"]
    workspace = _suite(tmp_path, sources, {"formal": [
        {"name": task, "task": task, "config": "job.sby"} for task in tasks
    ]}, testbench_top="", testbench_files=[])

    def fake_sby(command, *, cwd, log_path, **options):
        assert cwd == tmp_path and command[1] == "-d"
        task = command[-1]
        work = Path(command[2])
        work.mkdir()
        log_path.write_text(task)
        if task != "missing":
            (work / "status").write_text("FAIL 2 1" if task == "negative" else "PASS 0 1")
        if task == "negative":
            (work / "trace.vcd").write_text("trace")
            return ToolResult(0, "summary: failed assertion top.capacity")
        return ToolResult(int(task == "error"), "", task == "timeout")

    monkeypatch.setattr(formal, "run_tool", fake_sby)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    assert not SimStep().check_result(step)
    report = _report(step)
    assert report["summary"]["failed_cases"] == tasks[:-1]
    negative, missing, error, timeout, good = report["cases"]
    assert negative["returncode"] == 0 and "top.capacity" in negative["failure"]["message"]
    assert Path(negative["wave"]).is_file()
    assert missing["formal_status"] == "MISSING"
    assert error["returncode"] == 1
    assert timeout["failure"]["kind"] == "timeout"
    assert good["ok"] and good["formal_status"] == "PASS"


def test_formal_only_project_checks_sby_instead_of_build_tools(tmp_path, sources, capsys):
    project = tmp_path / "project"
    assert _init(capsys, project, sources)[0] == 0
    (project / "verify.json").write_text('{"formal":[{"name":"proof","config":"proof.sby"}]}')
    assert _call(capsys, "param", "set", "testbench.suite", "verify.json",
                 "--project", str(project))[0] == 0
    _, records = _call(capsys, "doctor", "--step", "sim", "--project", str(project))
    checks = {record.get("check") for record in records if record.get("required")}
    assert {"sby", "yosys"} <= checks
    assert not {"cxx", "make", "riscv", "verilator"} & checks
    _, (sim,) = _call(capsys, "flow", "show", "sim", "--project", str(project))
    assert sim["in_flow"] and "testbench.suite" in sim["parameters"]
    assert set(sim["environment_checks"]) == set(sim["programs"]) == {"sby", "yosys"}



@pytest.mark.parametrize("pattern,output,ok", [
    ("", "PASS\n", False),
    ("^", "unrelated\n", False),
    ("PASS", "- PASS.sv:1: Verilog $finish\n", False),
    ("^PASS", "PASS\n", True),
    ("^PASS", "PASS\nFAIL mismatch\n", False),
])
def test_strict_verdict_needs_positive_evidence(tmp_path, sources, monkeypatch, pattern, output, ok):
    workspace = _workspace(tmp_path, sources, testbench_strict=True, testbench_pass_pattern=pattern)
    _fake_tools(monkeypatch, run=(0, output))
    monkeypatch.setattr(verification, "compare_parameters", lambda *args: None)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    case = _report(step)["cases"][0]
    assert SimStep().check_result(step) is ok
    assert case["ok"] is ok
    assert output in Path(case["log"]).read_text()
    assert case["log"] != str(Path(step.report["dir"]) / "log.txt")


def test_required_seeds_are_independent_of_suite(tmp_path, sources, monkeypatch):
    workspace = _suite(tmp_path, sources, {"cases": [{"name": "fifo", "seeds": [4]}]},
                       testbench_required=["fifo[seed=4]", "fifo[seed=9]", "reset"])
    _fake_tools(monkeypatch)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    assert not SimStep().check_result(step)
    report = _report(step)
    assert report["verification"]["missing"] == ["fifo[seed=9]", "reset"]
    assert [case["status"] for case in report["cases"]] == ["passed", "not_run", "not_run"]


def test_diagnostic_seed_runs_alone_and_reports_skips(tmp_path, sources, monkeypatch):
    workspace = _suite(tmp_path, sources, {
        "cases": [{"name": "first"}, {"name": "fifo", "seeds": [4, 9]}],
        "formal": [{"name": "proof", "config": "proof.sby"}],
    }, testbench_case="fifo[seed=9]", testbench_required=["proof", "fifo[seed=4]"])
    commands = _fake_tools(monkeypatch)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    assert SimStep().check_result(step)
    assert len(commands) == 2 and "+seed=9" in commands[1]
    report = _report(step)
    assert report["verification"]["partial"]
    assert report["verification"]["skipped"] == ["first", "fifo[seed=4]", "proof"]
    workspace["testbench_case"] = "fifo[seed=1]"
    SimStep().run(step, workspace)
    assert not SimStep().check_result(step)
    assert len(commands) == 2


def test_strict_checks_actual_instance_not_just_testbench_parameters(tmp_path, monkeypatch):
    def inspect(command, **options):
        dest = Path(command[command.index("--json-only-output") + 1])
        actual = dest.stem == "simulation"
        parameter = {
            "name": "WIDTH", "isGParam": True,
            "valuep": [{"type": "CONST", "name": "32'h08" if actual else "32'h10"}],
        }
        module = {"type": "MODULE", "origName": "fifo", "level": 2 if actual else 1,
                  "stmtsp": [parameter]}
        dest.write_text(json.dumps({"modulesp": [module]}))
        return ToolResult(0, "")

    monkeypatch.setattr(verification, "run_tool", inspect)
    case = {}
    failure = verification.compare_parameters(
        {"top_module": "fifo", "design_parameters": ["WIDTH=16"]}, case, tmp_path,
        tmp_path, ["verilator"], ["fifo.sv"], ["-GWIDTH=16", "fifo.sv", "tb.sv"],
    )
    assert failure["kind"] == "parameter_mismatch"
    assert case["parameter_check"]["status"] == "mismatch"


@pytest.mark.parametrize("mode,property_type,ok", [
    ("bmc", "assume", False), ("prove", "assert", True),
    ("cover", "assert", False), ("cover", "cover", True),
])
def test_formal_checks_active_properties(tmp_path, monkeypatch, mode, property_type, ok):
    def sby(command, **options):
        work = Path(command[2])
        (work / "model").mkdir(parents=True)
        (work / "status").write_text("PASS 0 1\n")
        (work / "config.sby").write_text(f"[options]\nmode {mode}\ndepth 17\n")
        (work / "model/design_prep.il").write_text(
            'attribute \\src "tb.sv:1"\n' + f"cell ${property_type} \\check\nend\n"
        )
        return ToolResult(0, "")

    monkeypatch.setattr(formal, "run_tool", sby)
    config = tmp_path / "job.sby"
    config.touch()
    case = formal.run_formal({"name": "job", "config": str(config)}, tmp_path, tmp_path, strict=True)
    evidence = case["formal_evidence"]
    assert case["ok"] is ok
    assert evidence["depth"] == 17 and evidence["mode"] == mode
    assert evidence["counts"][property_type] == 1
    assert evidence["properties"][property_type][0]["source"] == "tb.sv:1"


def test_cocotb_suite_shares_build_and_checks_xml_even_on_exit_zero(tmp_path, sources, monkeypatch):
    script = tmp_path / "checks.py"
    script.touch()
    workspace = _suite(tmp_path, sources, {"cases": [
        {"name": "count", "cocotb": {"file": script.name, "test": "count"}, "seeds": [2, 7]},
        {"name": "reset", "cocotb": {"file": script.name, "test": "reset", "waves": True}},
    ]}, testbench_strict=True, design_parameters=["WIDTH=4"])
    jobs = []

    def run(cmd, *, cwd, **kwargs):
        if cmd == ["cocotb-config", "--python-bin"]:
            return ToolResult(0, sys.executable)
        job = json.loads(Path(cmd[-1]).read_text())
        jobs.append(job)
        if "sources" not in job:
            reason = '<failure error_msg="bad count"/>' if job["seed"] == 7 else ""
            (cwd / "results.xml").write_text(
                f'<testsuites><testsuite><property name="random_seed" value="{job["seed"] or 33}"/>'
                f'<testcase classname="checks" name="{job["test"]}" file="{script}" sim_time_ns="1">'
                f'{reason}</testcase><testcase name="other"><skipped/></testcase></testsuite></testsuites>'
            )
        return ToolResult(0, "")

    monkeypatch.setenv("ECOS_VERILATOR", sys.executable)
    monkeypatch.setattr(cocotb_sim, "rtl_files", lambda workspace: [str(sources / "counter.sv")])
    monkeypatch.setattr(cocotb_sim, "run_tool", run)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    build, first, second, reset = jobs
    assert build["waves"] and "-GWIDTH=4" in build["args"]
    assert first["plusargs"] == ["+verilator+seed+2", "+seed=2"]
    assert not second["waves"] and reset["waves"]
    cases = _report(step)["cases"]
    assert [c["status"] for c in cases] == ["passed", "failed", "passed"]
    assert [c["random_seed"] for c in cases] == [2, 7, 33]
    assert "bad count" in cases[1]["failure"]["message"]
    assert not SimStep().check_result(step)


@pytest.mark.parametrize("change", ["missing", "malformed", "wrong_file", "wrong_name", "duplicate",
                                    "skipped", "zero_time", "wrong_seed"])
def test_cocotb_needs_positive_evidence(tmp_path, change):
    script = tmp_path / "checks.py"
    case = {"cocotb": {"file": str(script), "test": "count"}, "seed": 17}
    path = tmp_path / "results.xml"
    test = f'<testcase classname="checks" name="count" file="{script}" sim_time_ns="1"/>'
    result = {
        "wrong_file": test.replace("checks.py", "other.py"),
        "wrong_name": test.replace('"count"', '"other"'),
        "duplicate": test * 2,
        "skipped": test.replace("/>", "><skipped/></testcase>"),
        "zero_time": test.replace('"1"', '"0"'),
    }.get(change, test)
    seed = 23 if change == "wrong_seed" else 17
    if change != "missing":
        path.write_text("bad" if change == "malformed" else (
            f'<testsuites><testsuite><property name="random_seed" value="{seed}"/>'
            f'{result}</testsuite></testsuites>'
        ))
    failure = cocotb_sim.check_xml(path, case, strict=True)
    assert failure["kind"] == ("not_run" if change == "skipped" else "unverified")


def test_cocotb_project_requires_external_environment_and_inputs(tmp_path, sources, capsys):
    project = tmp_path / "project"
    assert _init(capsys, project, sources)[0] == 0
    (project / "verify.json").write_text(json.dumps({"cases": [
        {"name": "count", "cocotb": {"file": "checks.py", "test": "count"}},
    ]}))
    assert _call(capsys, "param", "set", "testbench.suite", "verify.json",
                 "--project", str(project))[0] == 0
    _, records = _call(capsys, "doctor", "--step", "sim", "--project", str(project))
    checks = {record.get("check") for record in records if record.get("required")}
    assert {"verilator", "cocotb-config", "cocotb_input"} <= checks
    _, (sim,) = _call(capsys, "flow", "show", "sim", "--project", str(project))
    assert set(sim["programs"]) == {"verilator", "cocotb-config"}


def test_parallel_suite_isolates_sessions_and_keeps_manifest_order(tmp_path, sources, monkeypatch):
    workspace = _suite(tmp_path, sources, {
        "cases": [{"name": "count", "seeds": [5, 7, 9]}],
    }, testbench_case_jobs=2)
    _fake_tools(monkeypatch)
    compile_or_run = testbench.run_tool
    first_pair = threading.Barrier(2, timeout=5)
    sessions = set()
    seen = []

    def run(command, **options):
        if "--binary" in command:
            return compile_or_run(command, **options)
        seed = int(command[-1].split("=")[1])
        sessions.add(options["session_dir"])
        seen.append(seed)
        if seed != 9:
            first_pair.wait()
        (options["cwd"] / "wave.vcd").write_text(str(seed))
        return ToolResult(124 if seed == 5 else 0, "PASS", timed_out=seed == 5)

    monkeypatch.setattr(testbench, "run_tool", run)
    step = _sim_step(workspace)
    SimStep().run(step, workspace)
    report = _report(step)
    assert sorted(seen) == [5, 7, 9] and len(sessions) == 3
    assert [Path(case["wave"]).read_text() for case in report["cases"]] == ["5", "7", "9"]
    assert report["verification"]["case_jobs"] == 2
    assert report["verification"]["status_counts"] == {"timeout": 1, "passed": 2}
    assert all(case["elapsed_s"] >= 0 for case in report["cases"])
    assert not SimStep().check_result(step)


@pytest.mark.parametrize("value", ["0", "-1", "257", "1.5"])
def test_rtl_case_jobs_requires_a_bounded_integer(project, capsys, value):
    code, records = _call(capsys, "run", "--set", f"testbench.case_jobs={value}", "--project", str(project))
    assert code == 2 and records[0]["error"] == "invalid_parameter"
