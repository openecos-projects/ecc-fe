"""Line and toggle coverage of a simulation, and `report coverage`."""

from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path

import pytest

from fecompiler.allflow.profile import flow_steps
from fecompiler.cli import main as cli_main
from fecompiler.cli.handlers.coverage_history import _check_cases
from fecompiler.cli.handlers.history import _new_coverage, _source_lines
from fecompiler.cli.workspace_access import load_existing_workspace
from fecompiler.engine.flow import step_output_fingerprint
from fecompiler.engine.provenance import build_step_provenance, difftest_inputs
from fecompiler.tools.common.process import ToolResult
from fecompiler.tools.fe.builder import build_step, build_step_space
from fecompiler.tools.verilator import coverage, feedback, functional, stimulus, testbench
from fecompiler.tools.verilator.riscv import REFERENCE_ABI
from fecompiler.tools.verilator.sim import SimStep


def _key(file: str, kind: str, what: str, line: int = 1) -> str:
    return (
        f"\x01f\x02{file}\x01l\x02{line}\x01n\x021\x01t\x02{kind}"
        f"\x01page\x02v_{kind}/m\x01o\x02{what}\x01h\x02top.m"
    )


def _data(path: Path, points: dict[str, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    coverage.write_points(path, points)
    return path


# --- data files -------------------------------------------------------------


def test_points_are_read_back_as_written(tmp_path) -> None:
    points = {_key("/r/a.v", "line", "block"): 3, _key("/r/a.v", "toggle", "q:0->1"): 0}

    path = _data(tmp_path / "c.dat", points)

    assert path.read_text(encoding="utf-8").startswith("# SystemC::Coverage-3\nC '")
    assert coverage.read_points(path) == points


def test_a_missing_or_foreign_file_has_no_points(tmp_path) -> None:
    (tmp_path / "other.txt").write_text("hello\nC 'broken\n", encoding="utf-8")

    assert coverage.read_points(tmp_path / "gone.dat") == {}
    assert coverage.read_points(tmp_path / "other.txt") == {}


def test_merging_adds_the_counts_of_equal_points(tmp_path) -> None:
    line, toggle, other = _key("/r/a.v", "line", "block"), _key("/r/a.v", "toggle", "q"), _key("/r/b.v", "line", "block")
    first = _data(tmp_path / "1.dat", {line: 2, toggle: 0})
    second = _data(tmp_path / "2.dat", {line: 1, toggle: 0, other: 4})

    assert coverage.merge_points([first, second, tmp_path / "gone.dat"]) == {
        line: 3,
        toggle: 0,
        other: 4,
    }


def test_point_fields() -> None:
    assert coverage.point_fields(_key("/r/a.v", "toggle", "q[0]:0->1", line=7)) == {
        "f": "/r/a.v",
        "l": "7",
        "n": "1",
        "t": "toggle",
        "page": "v_toggle/m",
        "o": "q[0]:0->1",
        "h": "top.m",
    }


# --- the summary ------------------------------------------------------------


def test_summary_counts_covered_points_by_kind_file_and_ownership() -> None:
    points = {
        _key("/r/a.v", "line", "b1"): 2,
        _key("/r/a.v", "line", "b2"): 0,
        _key("/r/a.v", "toggle", "q:0->1"): 1,
        _key("/soc/t.v", "toggle", "x:0->1"): 0,
        _key("/soc/t.v", "toggle", "x:1->0"): 0,
        _key("/r/a.v", "branch", "if"): 5,
    }

    summary = coverage.summarise(
        points, ownership_of=lambda source: "cpu" if source.startswith("/r/") else "soc"
    )

    assert summary["kinds"] == {
        "line": {"covered": 1, "total": 2, "percent": 50.0},
        "toggle": {"covered": 1, "total": 3, "percent": 33.33},
        "branch": {"covered": 1, "total": 1, "percent": 100.0},
    }
    assert summary["by_ownership"]["soc"] == {
        "line": {"covered": 0, "total": 0, "percent": None},
        "toggle": {"covered": 0, "total": 2, "percent": 0.0},
    }
    assert summary["by_ownership"]["cpu"]["line"] == {"covered": 1, "total": 2, "percent": 50.0}
    assert [(item["file"], item["ownership"]) for item in summary["files"]] == [
        ("/r/a.v", "cpu"),
        ("/soc/t.v", "soc"),
    ]


def test_excluded_files_are_left_out_everywhere() -> None:
    points = {_key("/r/a.v", "line", "b"): 1, _key("/tb/tb.sv", "line", "b"): 0}

    summary = coverage.summarise(points, exclude=["/tb/tb.sv"])

    assert summary["kinds"]["line"] == {"covered": 1, "total": 1, "percent": 100.0}
    assert [item["file"] for item in summary["files"]] == ["/r/a.v"]
    assert summary["by_ownership"] == {}


def test_nothing_to_cover_is_not_zero_percent() -> None:
    assert coverage.summarise({})["kinds"] == {
        "line": {"covered": 0, "total": 0, "percent": None},
        "toggle": {"covered": 0, "total": 0, "percent": None},
    }


# --- the report -------------------------------------------------------------


def test_report_merges_the_cases_and_keeps_the_merged_data(tmp_path) -> None:
    line = _key("/r/a.v", "line", "b")
    first = _data(tmp_path / "c1" / "coverage.dat", {line: 0})
    second = _data(tmp_path / "c2" / "coverage.dat", {line: 1})

    report = coverage.write_report(
        [first, second, tmp_path / "c3" / "coverage.dat"],
        report_dir=tmp_path / "report",
        merged_path=tmp_path / "out" / "coverage.dat",
        cases=3,
    )

    assert (report["status"], report["cases"], report["cases_with_data"]) == ("ok", 3, 2)
    assert report["kinds"]["line"] == {"covered": 1, "total": 1, "percent": 100.0}
    assert coverage.read_points(report["data"]) == {line: 1}
    # Only the sum is kept.
    assert not first.exists() and not second.exists()
    assert json.loads((tmp_path / "report" / "coverage.json").read_text(encoding="utf-8")) == report
    assert coverage.brief(report, tmp_path / "report") == {
        "status": "ok",
        "report": str(tmp_path / "report" / "coverage.json"),
        "kinds": report["kinds"],
        "data": str(tmp_path / "out" / "coverage.dat"),
        "data_sha256": hashlib.sha256(Path(report["data"]).read_bytes()).hexdigest(),
    }


def test_empty_case_data_does_not_count_towards_complete_coverage(tmp_path):
    good = _data(tmp_path / "good.dat", {_key("m.sv", "line", "if"): 1})
    empty = _data(tmp_path / "empty.dat", {})
    report = coverage.write_report(
        [good, empty], cases=2, report_dir=tmp_path, merged_path=tmp_path / "merged.dat",
    )
    assert report["cases_with_data"] == 1


def test_a_run_that_wrote_no_data_is_reported_as_empty(tmp_path) -> None:
    report = coverage.write_report(
        [tmp_path / "gone.dat"],
        report_dir=tmp_path / "report",
        merged_path=tmp_path / "out" / "coverage.dat",
        cases=1,
    )

    assert (report["status"], report["data"]) == ("empty", "")
    assert report["reason"] == "the simulation wrote no coverage data"
    assert not (tmp_path / "out" / "coverage.dat").exists()


def test_unavailable_coverage_is_recorded_with_its_reason(tmp_path) -> None:
    report = coverage.write_unavailable(tmp_path, "the harness does not write coverage")

    assert report["status"] == "unavailable"
    assert coverage.brief(report, tmp_path)["reason"] == "the harness does not write coverage"
    assert json.loads((tmp_path / "coverage.json").read_text(encoding="utf-8"))["files"] == []


def test_a_harness_writes_coverage_when_it_names_the_interface(tmp_path) -> None:
    old = tmp_path / "old.cpp"
    new = tmp_path / "new.cpp"
    old.write_text("int main() { top->final(); }\n", encoding="utf-8")
    new.write_text("int main() { contextp->coveragep()->write(path); }\n", encoding="utf-8")

    assert coverage.harness_writes_coverage([old, tmp_path / "gone.cpp"]) is False
    assert coverage.harness_writes_coverage([old, new]) is True


# --- testbench simulation ---------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path) -> None:
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)
    monkeypatch.delenv("ECC_FE_PROGRAM", raising=False)


def _testbench_workspace(tmp_path: Path, **parameters) -> tuple[dict, Path]:
    bench = tmp_path / "tb.sv"
    bench.write_text("module tb; endmodule\n", encoding="utf-8")
    directory = tmp_path / "ws"
    (directory / "home").mkdir(parents=True, exist_ok=True)
    path = directory / "home" / "parameters.json"
    path.write_text(
        json.dumps(
            {
                "frontend_design_kind": "generic_rtl",
                "testbench_top": "tb",
                "testbench_files": [str(bench)],
                **parameters,
            }
        ),
        encoding="utf-8",
    )
    return {"directory": str(directory), "design": "demo", "parameters_path": str(path)}, bench


def _fake_tools(monkeypatch, bench: Path, *, write_data: bool = True, points=None) -> list[list[str]]:
    commands: list[list[str]] = []

    def run_tool(command, **_options):
        commands.append([str(item) for item in command])
        if "--binary" in command:
            Path(command[command.index("-o") + 1]).write_text("#!/bin/sh\n", encoding="utf-8")
            return ToolResult(0, "", False)
        for argument in command:
            if str(argument).startswith("+verilator+coverage+file+") and write_data:
                _data(
                    Path(str(argument).removeprefix("+verilator+coverage+file+")),
                    points if points is not None else {
                        _key("/design/dut.sv", "line", "b"): 1,
                        _key("/design/dut.sv", "toggle", "q"): 0,
                        _key(str(bench), "line", "b"): 0,
                    },
                )
        return ToolResult(0, "done\n", False)

    monkeypatch.setattr(testbench, "run_tool", run_tool)
    monkeypatch.setattr(testbench, "rtl_files", lambda _workspace: ["/design/dut.sv"])
    for name in ("verilator_incdir_args", "verilator_library_args", "verilator_define_args"):
        monkeypatch.setattr(testbench, name, lambda _workspace: [])
    return commands


def _run_sim(workspace: dict):
    step = build_step(workspace=workspace, step_name="sim", tool="verilator")
    build_step_space(step)
    SimStep().run(step, workspace)
    report_dir = Path(step.report["dir"])
    return step, json.loads((report_dir / "cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("limit, mode", [(0, "auto"), (33, "fifo"), (2, "off")])
def test_feedback_requires_bounded_generated_stimulus(limit, mode):
    with pytest.raises(ValueError, match="testbench.rounds"):
        feedback.round_limit({"testbench_rounds": limit}, mode)


def _feedback(tmp_path):
    design = tmp_path / "design.sv"
    vectors = tmp_path / "vectors.hex"
    info = {
        "source": str(tmp_path / "tb.sv"), "trace": "samples.tsv",
        **stimulus.write_vectors(vectors, [0, 1]),
        "strategy": "exhaustive", "budget": 2, "input_bits": 1, "expected_samples": 2,
        "samples": 2, "sampling": "complete", "activity": "varied", "seed": 2147483647,
        "edge": None, "reset": None, "fifo_depth": 0,
    }
    workspace = {"directory": str(tmp_path), "origin_verilog": str(design)}
    progress = feedback.Feedback(workspace, info, 5, {"coverage": True, "plusargs": []})
    return progress, {"stimulus": info, "ok": True, "log": "test.log"}, str(design)


def test_project_replay_preserves_absent_options_and_quoted_values(tmp_path):
    from fecompiler.cli.project.params import parse_cli_overrides

    (tmp_path / "ecc-fe.toml").touch()
    workspace = {"directory": str(tmp_path / "runs" / "original")}
    config = {"testbench.reset": "", "testbench.expected": "", "testbench.fail_pattern": "",
              "testbench.plusargs": '["+label=two words"]'}
    args = shlex.split(feedback.replay_command(workspace, config, tmp_path))
    values, errors = parse_cli_overrides(tuple(args[i + 1] for i, arg in enumerate(args) if arg == "--set"))
    assert not errors
    assert values == {**config, "testbench.plusargs": ["+label=two words"]}
    for invalid in ("testbench.edge=", "testbench.fail_pattern= ", "testbench.strict=", "testbench.pass_pattern="):
        assert parse_cli_overrides((invalid,))[1]


def test_feedback_deduplicates_hits_excludes_bench_and_stops(tmp_path):
    progress, case, rtl = _feedback(tmp_path)
    a = _key(rtl, "toggle", "a:1->0")
    b = _key(rtl, "branch", "if")
    bench = _key(case["stimulus"]["source"], "line", "test")
    for count in (1, 100, 999):
        data = _data(tmp_path / "test.dat", {a: count, b: 0, bench: 1})
        progress.record(case, data)
    rows = progress.summary["rounds"]
    assert [r["new_points"] for r in rows] == [1, 0, 0]
    assert rows[0]["total"] == 2
    assert rows[-1]["remaining"] == {"branch": 1}
    assert progress.summary["stop"] == "no_progress"


@pytest.mark.parametrize("changed", [False, True])
def test_feedback_invalid_coverage_is_not_saturation(tmp_path, changed):
    progress, case, rtl = _feedback(tmp_path)
    path = tmp_path / "test.dat"
    if changed:
        progress.record(case, _data(path, {_key(rtl, "line", "a"): 0}))
        _data(path, {_key(rtl, "line", "b"): 1})
    progress.record(case, path)
    assert not case["ok"]
    assert progress.summary["stop"] == ("point_set_changed" if changed else "no_design_points")
    assert progress.summary["rounds"][-1]["new_points"] is None
    assert progress.summary["first_failure"]["kind"] == "coverage"


def test_feedback_wraps_seed_and_drives_only_target_field(tmp_path):
    progress, _, _ = _feedback(tmp_path)
    target = {"width": 4, "offset": 2, "value": 9}
    info = feedback.next_round({**progress.base, "input_bits": 8}, 1, progress.gaps, [target])
    assert info["seed"] == 0
    words = [int(line, 16) for line in Path(info["vectors"]).read_text().splitlines()]
    assert len(words) == 2 and (words[0] >> 2) & 15 == 9
    assert info["strategy"] == "branch_inputs"


def test_suite_merges_coverage_across_seeds(tmp_path, monkeypatch):
    (tmp_path / "verify.json").write_text('{"cases":[{"name":"smoke","seeds":[3,7]}]}')
    workspace, bench = _testbench_workspace(
        tmp_path, testbench_suite="../verify.json", testbench_coverage=True
    )
    _fake_tools(monkeypatch, bench)
    step, cases = _run_sim(workspace)
    report = json.loads((Path(step.report["dir"]) / "coverage.json").read_text())
    assert report["cases"] == report["cases_with_data"] == 2
    assert cases["summary"]["passed"] == 2
    assert SimStep().check_result(step)


def test_a_testbench_simulation_collects_coverage_of_the_design(tmp_path, monkeypatch) -> None:
    workspace, bench = _testbench_workspace(tmp_path, testbench_coverage=True)
    commands = _fake_tools(monkeypatch, bench)

    step, cases = _run_sim(workspace)

    build, run = commands
    assert "--coverage-line" in build and "--coverage-toggle" in build
    data = Path(step.output["dir"]) / "tb_sim.coverage.dat"
    assert run[-1] == f"+verilator+coverage+file+{data}"
    assert not data.exists() and "coverage" not in cases["cases"][0]
    # The testbench's own points are not the design's.
    assert cases["coverage"]["kinds"] == {
        "line": {"covered": 1, "total": 1, "percent": 100.0},
        "toggle": {"covered": 0, "total": 1, "percent": 0.0},
    }
    report = json.loads((Path(step.report["dir"]) / "coverage.json").read_text(encoding="utf-8"))
    assert [item["file"] for item in report["files"]] == ["/design/dut.sv"]
    assert cases["coverage"]["data"] == str(Path(step.output["dir"]) / "coverage.dat")


def test_without_the_setting_nothing_about_coverage_is_done(tmp_path, monkeypatch) -> None:
    workspace, bench = _testbench_workspace(tmp_path)
    commands = _fake_tools(monkeypatch, bench)

    step, cases = _run_sim(workspace)

    assert not [item for command in commands for item in command if "coverage" in item]
    assert "coverage" not in cases and "coverage" not in cases["cases"][0]
    assert not (Path(step.report["dir"]) / "coverage.json").exists()


def test_a_report_of_an_earlier_run_does_not_outlive_the_setting(tmp_path, monkeypatch) -> None:
    workspace, bench = _testbench_workspace(tmp_path, testbench_coverage=True)
    _fake_tools(monkeypatch, bench)
    step, _ = _run_sim(workspace)
    assert (Path(step.report["dir"]) / "coverage.json").is_file()

    Path(workspace["parameters_path"]).write_text(
        json.dumps({"frontend_design_kind": "generic_rtl", "testbench_top": "tb", "testbench_files": [str(bench)]}),
        encoding="utf-8",
    )
    step, _ = _run_sim(workspace)

    assert not (Path(step.report["dir"]) / "coverage.json").exists()


def test_a_simulation_that_wrote_no_data_says_so(tmp_path, monkeypatch) -> None:
    workspace, bench = _testbench_workspace(tmp_path, testbench_coverage=True)
    _fake_tools(monkeypatch, bench, write_data=False)

    _, cases = _run_sim(workspace)

    assert cases["cases"][0]["ok"] is True
    assert cases["coverage"]["status"] == "empty"
    assert cases["coverage"]["reason"] == "the simulation wrote no coverage data"


def test_functional_goals_count_only_matching_instances_in_passing_cases(tmp_path, monkeypatch):
    (tmp_path / "plan.json").write_text(json.dumps([
        {"point": "tb.a.full", "min_hits": 5, "risk": "high"},
        {"point": "tb.a.empty"},
        {"point": "tb.unknown"},
        {"point": "tb.off", "waiver": {"reason": "disabled", "reviewer": "verification"}},
    ]))
    (tmp_path / "suite.json").write_text(json.dumps({"cases": [
        {"name": "fifo", "seeds": [3, 7]}, {"name": "bad", "pass_pattern": "never"},
    ]}))
    workspace, bench = _testbench_workspace(
        tmp_path, testbench_suite="../suite.json", testbench_coverage_plan="../plan.json",
    )
    commands = _fake_tools(monkeypatch, bench, points={
        _key("tb.sv", "user", "full").replace("top.m", "tb.a.full"): 2,
        _key("tb.sv", "user", "full").replace("top.m", "tb.b.full"): 10,
        _key("tb.sv", "user", "empty").replace("top.m", "tb.a.empty"): 0,
        _key("tb.sv", "line", "unknown").replace("top.m", "tb.unknown"): 1,
    })
    step, report = _run_sim(workspace)
    assert not SimStep().check_result(step)
    assert {"--assert", "--coverage-per-instance", "--coverage-user"} <= set(commands[0])
    assert "--coverage-line" not in commands[0]
    full, empty, absent, waived = report["functional"]["goals"]
    assert full["by_case"] == {"fifo[seed=3]": 2, "fifo[seed=7]": 2}
    assert full["hits"] == 4 and full["status"] == "below_target"
    assert empty["status"] == "below_target" and absent["status"] == "missing"
    assert waived["status"] == "waived" and waived["waiver"]["reason"] == "disabled"
    assert report["functional"]["required"] == 3
    workspace["testbench_case"] = "fifo[seed=7]"
    step, report = _run_sim(workspace)
    assert SimStep().check_result(step)
    assert report["functional"]["status"] == "partial"


def _bin(name: str, source="tb.sv", extra="") -> str:
    return (
        f"\x01t\x02covergroup\x01page\x02v_covergroup/cg\x01f\x02{source}\x01l\x027\x01n\x0228"
        f"\x01bin\x02{name.rsplit('.', 1)[-1]}{extra}\x01h\x02{name}"
    )


def test_covergroup_plan_keeps_user_points_separate_and_reports_seed_counts(tmp_path, monkeypatch):
    (tmp_path / "plan.json").write_text(json.dumps([
        {"point": "cg.cp.lo"},
        {"point": "covergroup:cg.cp.lo", "min_hits": 3},
        {"point": "covergroup:cg.cp.hi"},
        {"point": "covergroup:cg.cp.absent"},
        {"point": "covergroup:cg.cp.off", "waiver": {"reason": "off", "reviewer": "DV"}},
    ]))
    (tmp_path / "suite.json").write_text(json.dumps({"cases": [
        {"name": "check", "seeds": [17, 19]}, {"name": "bad", "pass_pattern": "never"},
    ]}))
    workspace, bench = _testbench_workspace(
        tmp_path, testbench_suite="../suite.json", testbench_coverage_plan="../plan.json",
    )
    _fake_tools(monkeypatch, bench, points={
        _key("tb.sv", "user", "lo").replace("top.m", "cg.cp.lo"): 5,
        _bin("cg.cp.lo"): 1, _bin("cg.cp.hi"): 0, _bin("cg.cp.off"): 2,
    })
    step, report = _run_sim(workspace)
    assert not SimStep().check_result(step)
    result = report["functional"]
    user, lo, hi, absent, waived = result["goals"]
    assert user["hits"] == 10 and user["status"] == "met"
    assert lo["hits"] == 2 and lo["status"] == "below_target"
    assert lo["by_case"] == {"check[seed=17]": 1, "check[seed=19]": 1}
    assert hi["status"] == "below_target" and hi["hits"] == 0
    assert absent["status"] == "missing" and not absent["by_case"]
    assert waived["status"] == "waived" and waived["hits"] == 4
    assert result["required"] == 4 and result["met"] == 1
    assert "check[seed=19]=0" in functional.failure_message(result)
    workspace["testbench_case"] = "check[seed=17]"
    step, report = _run_sim(workspace)
    assert SimStep().check_result(step)
    assert report["functional"]["status"] == "partial"


def test_mixed_plan_accepts_cover_and_bins_from_the_same_simulation(tmp_path, monkeypatch):
    (tmp_path / "plan.json").write_text(json.dumps([
        {"point": "tb.good"}, {"point": "covergroup:cg.cp.lo"}, {"point": "covergroup:cg.cp.hi"},
    ]))
    workspace, bench = _testbench_workspace(tmp_path, testbench_coverage_plan="../plan.json")
    _fake_tools(monkeypatch, bench, points={
        _key("tb.sv", "user", "good").replace("top.m", "tb.good"): 2,
        _bin("cg.cp.lo"): 1, _bin("cg.cp.hi"): 1,
    })
    step, report = _run_sim(workspace)
    assert SimStep().check_result(step)
    assert report["functional"]["met"] == 3


def test_bin_instance_requires_an_exact_counter(tmp_path):
    goal = {"point": "covergroup:tb.a.cg.cp.lo", "min_hits": 1}
    path = _data(tmp_path / "cov.dat", {_bin("cg.cp.lo"): 4, _bin("tb.b.cg.cp.lo"): 5})
    case = {"ok": True, "name": "check"}
    case["functional_hits"] = functional.collect(path, [goal], case=case)
    result = functional.evaluate([goal], [case], partial=False)
    assert result["goals"][0]["status"] == "ambiguous"
    assert not case["functional_hits"]
    _data(path, {_bin("tb.a.cg.cp.lo"): 1, _bin("tb.b.cg.cp.lo"): 2})
    assert functional.collect(path, [goal]) == {goal["point"]: 1}


@pytest.mark.parametrize("same_build", [False, True])
def test_conflicting_bin_definitions_cannot_satisfy_a_goal(tmp_path, same_build):
    goal = {"point": "covergroup:cg.cp.lo", "min_hits": 1}
    a = {_bin("cg.cp.lo", "a.sv"): 1}
    b = {_bin("cg.cp.lo", "b.sv"): 1}
    cases = []
    for i, points in enumerate([a | b] if same_build else [a, b]):
        case = {"ok": True, "name": f"check{i}"}
        path = _data(tmp_path / "cov.dat", points)
        case["functional_hits"] = functional.collect(path, [goal], case=case)
        cases.append(case)
    result = functional.evaluate([goal], cases, partial=False)
    assert result["status"] == "failed"
    assert result["goals"][0]["status"] == "ambiguous"
    assert result["goals"][0]["hits"] == 0


@pytest.mark.parametrize("kind", ["ignore", "illegal", "default"])
def test_special_bins_do_not_supply_positive_evidence(tmp_path, kind):
    goal = {"point": "covergroup:cg.cp.hi", "min_hits": 1}
    path = _data(tmp_path / "cov.dat", {_bin("cg.cp.hi", extra=f"\x01bin_type\x02{kind}"): 2})
    case = {"ok": True, "name": "check"}
    case["functional_hits"] = functional.collect(path, [goal], case=case)
    result = functional.evaluate([goal], [case], partial=False)
    assert result["goals"][0]["status"] == "unsupported"
    assert f"bin_type={kind}" in functional.failure_message(result)


@pytest.mark.parametrize("write_data", [True, False])
def test_coverage_plan_gates_a_passing_simulation(tmp_path, monkeypatch, write_data):
    (tmp_path / "plan.json").write_text('[{"point":"tb.full"}]')
    workspace, bench = _testbench_workspace(
        tmp_path, testbench_coverage_plan="../plan.json", testbench_coverage=True,
    )
    _fake_tools(monkeypatch, bench, write_data=write_data, points={
        _key("tb.sv", "user", "full").replace("top.m", "tb.full"): 1,
    })
    step, report = _run_sim(workspace)
    assert report["cases"][0]["ok"] is True
    assert SimStep().check_result(step) is write_data
    assert report["functional"]["percent"] == (100 if write_data else 0)
    assert json.loads(Path(step.report["step"]).read_text())["sim"] == ("pass" if write_data else "fail")


@pytest.mark.parametrize("goals", [
    [], [{"point": "tb.full", "min_hits": True}], [{"point": "tb.full", "min_hits": 0}],
    [{"point": "tb.*.full"}], [{"point": "tb.full"}, {"point": "tb.full"}],
    [{"point": "covergroup:cg.cp"}], [{"point": "covergroup:cg..lo"}],
    [{"point": "covergroup:cg.cp.*"}], [{"point": "covergroup:cg.cp.lo hi"}],
    [{"point": "tb.full", "waiver": {"reason": "disabled", "reviewer": "verification"}}],
    [{"point": "tb.a"}, {"point": "tb.b", "waiver": {"reason": "disabled"}}],
])
def test_bad_functional_plan_stops_before_compilation(tmp_path, monkeypatch, goals):
    (tmp_path / "plan.json").write_text(json.dumps(goals))
    workspace, bench = _testbench_workspace(tmp_path, testbench_coverage_plan="../plan.json")
    commands = _fake_tools(monkeypatch, bench)
    step, report = _run_sim(workspace)
    assert not commands and not SimStep().check_result(step)
    assert report["cases"][0]["name"] == "testbench.coverage_plan"


# --- the command ------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path, capsys) -> Path:
    directory = tmp_path / "cli-ws"
    assert cli_main.run(["init", "--workspace", str(directory), "--json"]) == 0
    capsys.readouterr()
    return directory


def _numbers(covered: int, total: int) -> dict[str, object]:
    return {"covered": covered, "total": total, "percent": round(100 * covered / total, 2) if total else None}


def _write_report(workspace: Path, **overrides) -> Path:
    report = {
        "schema_version": 1,
        "status": "ok",
        "cases": 3,
        "cases_with_data": 3,
        "data": "/w/out/coverage.dat",
        "kinds": {"line": _numbers(30, 60), "toggle": _numbers(10, 100)},
        "by_ownership": {
            "cpu": {"line": _numbers(25, 40), "toggle": _numbers(8, 40)},
            "soc": {"line": _numbers(5, 20), "toggle": _numbers(2, 60)},
        },
        "files": [
            {"file": "/r/alu.v", "ownership": "cpu", "line": _numbers(20, 20), "toggle": _numbers(6, 20)},
            {"file": "/r/csr.v", "ownership": "cpu", "line": _numbers(5, 20), "toggle": _numbers(2, 20)},
            {"file": "/soc/uart.v", "ownership": "soc", "line": _numbers(5, 20), "toggle": _numbers(1, 30)},
            {"file": "/soc/top.v", "ownership": "soc", "line": _numbers(0, 0), "toggle": _numbers(1, 30)},
        ],
        **overrides,
    }
    path = workspace / "sim_verilator" / "report" / "coverage.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def _coverage(capsys, workspace: Path, *args: str) -> tuple[int, list[dict[str, object]]]:
    exit_code = cli_main.run(["report", "coverage", "--workspace", str(workspace), *args, "--json"])
    return exit_code, json.loads(capsys.readouterr().out)["records"]


def test_report_functional_goals_without_code_coverage(workspace, capsys):
    path = workspace / "sim_verilator" / "report" / "cases.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"functional": {
        "met": 1, "required": 2, "waived": 0, "percent": 50, "status": "failed",
        "goals": [
            {"point": "tb.a", "status": "met", "hits": 4, "min_hits": 1},
            {"point": "tb.b", "status": "missing", "hits": 0, "min_hits": 2},
        ],
    }}))
    code, records = _coverage(capsys, workspace, "--limit", "1")
    assert code == 0
    summary, missing = records
    assert summary["kind"] == "functional_coverage" and summary["percent"] == 50
    assert missing["point"] == "tb.b"
    for with_code in (False, True):
        if with_code:
            _write_report(workspace)
        assert cli_main.run(["report", "coverage", "--workspace", str(workspace)]) == 0
        text = capsys.readouterr().out
        assert "missing  tb.b  hits=0 target=2" in text
        assert "met  tb.a  hits=4 target=1" in text
        if with_code:
            assert "Functional coverage failed  1/2 goals met" in text


def test_report_coverage_lists_the_least_covered_files_first(workspace, capsys) -> None:
    path = _write_report(workspace)

    exit_code, (summary, *files) = _coverage(capsys, workspace)

    assert exit_code == 0
    assert summary["kind"] == "coverage"
    assert (summary["status"], summary["cases"], summary["files"], summary["shown"]) == ("ok", 3, 4, 4)
    assert summary["kinds"]["line"] == _numbers(30, 60)
    assert set(summary["by_ownership"]) == {"cpu", "soc"}
    assert summary["report"] == str(path)
    assert summary["annotate_cmd"] == "verilator_coverage --annotate coverage-annotated /w/out/coverage.dat"
    # Equal line coverage is ordered by toggle coverage; no line points sorts last.
    assert [item["file"] for item in files] == ["/soc/uart.v", "/r/csr.v", "/r/alu.v", "/soc/top.v"]
    assert files[0]["kind"] == "coverage_file"


def test_report_coverage_of_one_owner(workspace, capsys) -> None:
    _write_report(workspace)

    _, (summary, *files) = _coverage(capsys, workspace, "--ownership", "cpu", "--limit", "1")

    assert summary["ownership"] == "cpu"
    assert summary["kinds"] == {"line": _numbers(25, 40), "toggle": _numbers(8, 40)}
    assert summary["by_ownership"] is None
    assert (summary["files"], summary["shown"]) == (2, 1)
    assert [item["file"] for item in files] == ["/r/csr.v"]


def test_report_coverage_that_could_not_be_collected_says_why(workspace, capsys) -> None:
    _write_report(
        workspace,
        status="unavailable",
        reason="the simulation harness of this SoC does not write coverage data",
        data="",
        files=[],
        by_ownership={},
        kinds={"line": _numbers(0, 0), "toggle": _numbers(0, 0)},
    )

    exit_code, (summary,) = _coverage(capsys, workspace)

    assert exit_code == 0
    assert summary["status"] == "unavailable"
    assert summary["reason"].startswith("the simulation harness")
    assert "annotate_cmd" not in summary


def test_report_coverage_without_a_report_is_an_error(workspace, capsys) -> None:
    exit_code, (record,) = _coverage(capsys, workspace)

    assert exit_code == 1
    assert record["error"] == "coverage_not_found"
    assert "sim.coverage" in record["reason"] and "testbench.coverage" in record["reason"]


@pytest.mark.parametrize(
    ("arguments", "error"),
    [(["--ownership", "nobody"], "unknown_ownership"), (["--limit", "-1"], "invalid_limit")],
)
def test_report_coverage_usage_errors(workspace, capsys, arguments, error) -> None:
    _write_report(workspace)

    exit_code, records = _coverage(capsys, workspace, *arguments)

    assert exit_code == 2
    assert records[0]["error"] == error


def test_report_coverage_text_is_one_line_per_file(workspace, capsys) -> None:
    _write_report(workspace)

    assert cli_main.run(["report", "coverage", "--workspace", str(workspace), "--limit", "1"]) == 0

    assert capsys.readouterr().out.splitlines()[-1] == (
        "  line 25.0% (5/20)  toggle 3.3% (1/30)  /soc/uart.v  [soc]"
    )


# --- coverage across project runs ------------------------------------------


def test_changed_line_points_exclude_shifted_code_and_ignore_stale_sources(tmp_path):
    path = tmp_path / "m.sv"
    source = str(path)

    def snapshot(data, points):
        path.write_bytes(data)
        return _source_lines({source: "design"}, points, {source: hashlib.sha256(data).hexdigest()})

    before = snapshot(b"module m;\ninitial f();\nendmodule\n", {_key(source, "line", "old", 2): 1})
    after = snapshot(b"module m;\ninitial if (c) g();\ninitial f();\nendmodule\n", {
        _key(source, "branch", "then", 2): 1, _key(source, "branch", "else", 2): 0,
        _key(source, "toggle", "c", 2): 1, _key(source, "line", "old", 3): 1,
    })
    assert _new_coverage(before, after) == {"covered": 1, "total": 2, "percent": 50.0}
    assert _new_coverage(after, after) == {"covered": 0, "total": 0, "percent": None}
    assert _new_coverage(before, {"other": after[source]}) is None
    assert _source_lines({source: "design"}, {}, {source: "different"}) is None
    path.unlink()
    assert _source_lines({source: "design"}, {}, {source: "missing"}) is None


@pytest.fixture
def history(tmp_path, capsys):
    project = tmp_path / "dut"
    assert cli_main.run(["init", str(project), "--json"]) == 0
    capsys.readouterr()

    def save(
        name, hits, *, fingerprint="same", partial=False, legacy=False, instance="top.m",
        source=None, functional_report=None,
    ):
        root = project / "runs" / name
        if not root.exists():
            assert cli_main.run(["init", "--workspace", str(root), "--json"]) == 0
            capsys.readouterr()
        flow = root / "home/flow.json"
        flow.write_text(json.dumps({"steps": [{"name": "sim", "state": "Success"}]}))
        parameters = {"Top module": "m"}
        if source:
            filelist = root / "origin/input.f"
            filelist.write_text(f"{source}\n")
            parameters.update(
                frontend_design_kind="generic_rtl", testbench_top="tb", testbench_coverage=True,
                input_filelist=str(filelist),
            )
        (root / "home/parameters.json").write_text(json.dumps(parameters))
        sim = root / "sim_verilator"
        inputs = {"input_fingerprint": fingerprint}
        (sim / "analysis").mkdir(parents=True, exist_ok=True)
        (sim / "analysis/qor_summary.json").write_text(json.dumps({
            "context": {"comparison": {"inputs": inputs}},
        }))
        keys = [
            _key("m.sv", "line", "block", 2),
            _key("m.sv", "branch", "then", 8),
            _key("m.sv", "branch", "else", 8).replace("top.m", instance),
            _key("m.sv", "toggle", "q:0->1", 3),
        ]
        if source:
            keys = [key.replace("m.sv", str(source)) for key in keys]
        raw = {key: int(i in hits) for i, key in enumerate(keys)}
        raw[_key("tb.sv", "line", "test")] = 0
        raw[_key("soc.sv", "line", "fixture")] = 0
        report = sim / "report"
        saved = coverage.write_report(
            [_data(sim / "one.dat", raw)], cases=1, report_dir=report,
            merged_path=sim / "output/coverage.dat", exclude=["tb.sv"],
            ownership_of=lambda path: "soc" if path == "soc.sv" else "design",
        )
        if legacy:
            del saved["data_sha256"]
            (report / "coverage.json").write_text(json.dumps(saved))
        cases = report / "cases.json"
        results = {
            "kind": "testbench", "verification": {"partial": partial},
            "cases": [{"ok": True, "name": "tb"}], "coverage": coverage.brief(saved, report),
        }
        if functional_report:
            results["functional"] = functional_report
        cases.write_text(json.dumps(results))
        (report / "sim.rpt").write_text(json.dumps({
            "sim": "pass", "cases_sha256": hashlib.sha256(cases.read_bytes()).hexdigest(),
        }))
        if source:
            workspace = load_existing_workspace(str(root))
            steps = []
            provenance = None
            for name, tool in flow_steps(parameters):
                step = build_step(workspace=workspace, step_name=name, tool=tool)
                provenance = build_step_provenance(workspace, name, tool, provenance)
                provenance["output_fingerprint"] = step_output_fingerprint(step)
                steps.append({"name": name, "tool": tool, "state": "Success", "provenance": provenance})
            flow.write_text(json.dumps({"steps": steps}))
        return sim

    def check(*args, code=0):
        actual = cli_main.run([
            "report", "coverage", "--project", str(project), "--run-id", "now", *args, "--json",
        ])
        result = json.loads(capsys.readouterr().out)["records"]
        assert actual == code, result
        return result

    save("now", {0, 2})
    return save, check


def test_history_keeps_single_run_deltas_and_combines_unique_points(history):
    save, check = history
    first = save("base", {0, 1, 3}, legacy=True)
    save("middle", {0, 1, 2})
    path = first / "output/coverage.dat"
    before = path.read_bytes()
    args = ["--merge-run", "base", "--merge-run", "middle", "--gaps"]
    summary, base, middle, now = check(*args, "--min-line", "100", "--min-toggle", "100")
    assert summary["combined"] == {"line": _numbers(3, 3), "toggle": _numbers(1, 1)}
    assert summary["uncovered"] == 0
    assert base["delta_pp"]["line"] is None
    assert middle["delta_pp"] == {"line": 33.33, "toggle": -100.0}
    assert now["delta_pp"]["line"] == -33.33
    failed = check(*args, "--fail-on-regression", code=1)[0]
    assert failed["failures"] == ["toggle regressed from base to now"]
    assert path.read_bytes() == before


def test_history_threshold_uses_exact_fraction_and_gaps_keep_point_identity(history):
    _, check = history
    summary, now, gap = check("--gaps", "--min-line", "66.67", "--limit", "1", code=1)
    assert summary["uncovered"] == 2 and summary["shown"] == 1
    assert now["line"] == _numbers(2, 3)
    assert gap == {
        "kind": "coverage_gap", "file": "m.sv", "line": 8, "column": 1,
        "type": "branch", "instance": "top.m", "point": "then",
    }
    assert check("--min-line", "66.66", "--gaps", "--limit", "0")[0]["shown"] == 0
    assert check("--ownership", "soc", "--gaps")[-1]["file"] == "soc.sv"
    assert check("--ownership", "soc", "--min-toggle", "0", code=1)[0]["failures"]


@pytest.mark.parametrize("change", [
    {"fingerprint": "old"}, {"instance": "other"}, {"partial": True},
])
def test_history_rejects_incompatible_or_partial_runs(history, change):
    save, check = history
    save("base", {0, 2}, **change)
    error, = check("--merge-run", "base", code=1)
    assert error["error"] == "invalid_coverage_run"


@pytest.mark.parametrize("legacy", [True, False])
def test_history_rejects_missing_or_modified_points(history, legacy):
    save, check = history
    root = save("base", {1}, legacy=legacy)
    path = root / "output/coverage.dat"
    path.write_bytes(b"" if legacy else path.read_bytes().replace(b"then", b"elsewhere"))
    error, = check("--merge-run", "base", code=1)
    assert error["error"] == "invalid_coverage_run" and error["run"] == "base"


@pytest.mark.parametrize("options", [
    ["--merge-run", "now"], ["--merge-run", "../secret"], ["--fail-on-regression"],
    ["--min-line", "nan"], ["--min-toggle", "101"], ["--min-line", "-1"],
])
def test_history_usage_errors(history, options):
    _, check = history
    assert check(*options, code=2)[0]["kind"] == "error"


@pytest.fixture
def annotated(history, tmp_path):
    save, check = history
    source = tmp_path / "m.sv"
    source.write_text('module m;\n// <script>&\n`include "m.svh"\n' + "\n" * 4 + "endmodule\n")
    (tmp_path / "m.svh").write_text("// header\n")
    save("now", {0, 2}, source=source)
    return source, save, check


def test_annotate_counts_partial_branches_and_keeps_design_scope(annotated, tmp_path):
    source, save, check = annotated
    path = tmp_path / "out/index.html"
    summary = check("--annotate", str(path), "--min-line", "100", code=1)[0]
    assert summary["annotation"] == str(path)
    html = path.read_text()
    assert "tb.sv" not in html and "soc.sv" not in html
    assert "&lt;script&gt;&amp;" in html
    assert '<tr class="hit"><th>2</th>' in html
    assert '<tr class="miss"><th>3</th>' in html
    assert '<tr class="partial"><th>8</th><td>1/2</td>' in html
    save("base", {1, 3}, source=source)
    assert check("--merge-run", "base", "--annotate", str(path), code=1)[0]["error"] == "coverage_annotation_failed"
    assert path.read_text() == html
    merged = tmp_path / "all.html"
    check("--merge-run", "base", "--annotate", str(merged))
    assert '<tr class="hit"><th>8</th><td>2/2</td>' in merged.read_text()


@pytest.mark.parametrize("file", [
    "m.sv", "m.svh", "dut/runs/now/sim_verilator/report/coverage.json",
    "dut/runs/now/sim_verilator/output/coverage.dat",
])
def test_annotation_rejects_changed_inputs_and_outputs(annotated, tmp_path, file):
    _, _, check = annotated
    data = tmp_path / file
    data.write_bytes(data.read_bytes() + b"\n")
    path = tmp_path / "changed.html"
    assert check("--annotate", str(path), code=1)[0]["error"] == "invalid_coverage_run"
    assert not path.exists()


def test_annotation_requires_source_evidence_and_design_owner(history, tmp_path):
    _, check = history
    args = ["--annotate", str(tmp_path / "old.html")]
    assert "rerun simulation" in check(*args, code=1)[0]["message"]
    assert check(*args, "--ownership", "soc", code=2)[0]["error"] == "invalid_annotation_owner"


@pytest.mark.parametrize("reason", ["prepare step missing", "complete successful flow"])
def test_handoff_rejects_incomplete_merged_run(annotated, tmp_path, capsys, reason):
    source, save, _ = annotated
    save("base", {0, 1, 2, 3}, source=source)
    project = tmp_path / "dut"
    with (project / "ecc-fe.toml").open("a") as stream:
        stream.write('\n[handoff]\nmerge_runs=["base"]\n')
    path = project / "runs/base/home/flow.json"
    flow = json.loads(path.read_text())
    if reason == "prepare step missing":
        flow["steps"] = flow["steps"][-1:]
    else:
        flow["steps"][0]["state"] = "Incomplete"
    path.write_text(json.dumps(flow))
    assert cli_main.run(["handoff", "--project", str(project), "--run-id", "now", "--json"]) == 1
    blocker = json.loads(capsys.readouterr().out)["records"][0]["blockers"][0]
    assert "base" in blocker["reason"] and reason in blocker["reason"]


def test_project_coverage_gates_current_and_explicit_history(annotated, tmp_path, capsys):
    source, save, _ = annotated
    save("base", {0, 1, 2, 3}, source=source)
    project = tmp_path / "dut"
    config = project / "ecc-fe.toml"
    original = config.read_text()

    def handoff(policy, code, *options, direct=False):
        config.write_text(original + "\n[handoff]\n" + policy + "\n")
        args = ["--workspace", str(project / "runs/now")] if direct else ["--project", str(project), "--run-id", "now"]
        actual = cli_main.run(["handoff", *args, "--no-check", *options, "--json"])
        records = json.loads(capsys.readouterr().out)["records"]
        assert actual == code, records
        return records[0]

    limits = 'min_line=100\nmin_toggle=100\nrequired_cases=["tb"]'
    for direct in (False, True):
        error = handoff(limits, 1, direct=direct)
        assert len(error["evidence"]["failures"]) == 2
    history = limits + '\nmerge_runs=["base"]'
    manifest = project / "handoff/now/handoff.json"
    handoff(history, 0)
    flow = json.loads(manifest.read_text())["flow"]
    assert flow["status"] == "complete"
    assert flow["handoff_policy"]["evidence"]["runs"] == ["base", "now"]
    error = handoff(history + "\nfail_on_regression=true", 1)
    assert "line regressed" in error["blockers"][0]["reason"]
    assert not manifest.exists()
    handoff(limits, 0, "--allow-incomplete")
    assert json.loads(manifest.read_text())["flow"]["status"] == "incomplete"
    for requirement, reason in [
        ('required_cases=["forgotten"]', "forgotten"),
        ("require_strict=true", "testbench.strict"),
        ("require_difftest=true", "CPU test suite"),
        ("require_difftest=true\nmin_line=10", "CPU test suite"),
        ('require_difftest=true\nmerge_runs=["base"]', "CPU test suite"),
        ("require_plan=true", "testbench.coverage_plan"),
    ]:
        assert reason in handoff(requirement, 1)["blockers"][0]["reason"]
    save("base", {0, 1, 2, 3}, source=source, partial=True)
    assert "full passing" in handoff(history, 1)["blockers"][0]["reason"]


@pytest.fixture
def cpu_evidence(tmp_path):
    model = tmp_path / "reference.so"
    driver = tmp_path / "dpi_mem.cpp"
    model.write_bytes(b"reference")
    reference = {"sha256": hashlib.sha256(model.read_bytes()).hexdigest(), "abi": REFERENCE_ABI,
                 "isa": "rv32im_zicsr"}
    Path(f"{model}.json").write_text(json.dumps(reference))
    driver.write_bytes(b"harness")
    workspace = {
        "sim_build_all_programs": True, "sim_cpp_sources": [str(driver)],
        "sim_run_args": ["--diff", "--ref", str(model)],
    }
    policy = {"require_difftest": True, "required_cases": ["add.soc", "bit.soc"]}
    report = {"suite": "cpu_tests", "reference": {**reference, "march": "rv32im_zicsr", "mabi": "ilp32"}, "cases": [
        {"name": name, "ok": True, "metrics": {"difftest": dict(
            enabled=True, status="passed", commits=20, compared=18, skipped={"boot": 2}, first_mismatch=None,
            register_round_trip=True,
        )}} for name in policy["required_cases"]
    ]}
    selection = {"mode": "all", "selected": list(policy["required_cases"])}
    report["program_selection"] = selection
    return report, policy, workspace, {
        "difftest_inputs": difftest_inputs(workspace), "configuration": {"program_selection": selection},
    }


@pytest.mark.parametrize("bad", [
    {"enabled": False}, {"status": "disabled"}, {"status": "mismatch"},
    {"register_round_trip": False}, {"register_round_trip": 1},
    {"first_mismatch": {"pc": "0x80000004"}}, {"compared": 0}, {"compared": True},
    {"compared": 21}, {"commits": "20"}, {"commits": None}, {"compared": -1},
    {"skipped": {}}, {"skipped": {"adapter": 2}}, {"skipped": {"boot": 1}},
    {"skipped": {"boot": True, "uart": 1}}, {"skipped": {"boot": -1, "uart": 3}},
    {"skipped": {"unknown": 2}}, {"skipped": None},
])
def test_each_cpu_case_needs_real_comparisons(cpu_evidence, bad):
    report, policy, workspace, provenance = cpu_evidence
    report["cases"][1]["metrics"]["difftest"].update(bad)
    with pytest.raises(ValueError, match="bit.soc: difftest"):
        _check_cases(report, policy, workspace, provenance)
    assert _check_cases(report, {"require_difftest": False}, workspace, provenance) == {}


@pytest.mark.parametrize("damage", ["selected", "wrong_suite", "no_plan", "missing_case", "duplicate"])
def test_cpu_suite_is_verified_even_without_difftest_policy(cpu_evidence, damage):
    report, _, workspace, provenance = cpu_evidence
    assert _check_cases(report, {}, workspace, provenance) == {}
    if damage == "selected":
        report["program_selection"]["mode"] = "selected"
        workspace.update(sim_all_tests=True, sim_build_all_programs=False)
    elif damage == "wrong_suite":
        report["suite"] = "coremark"
    elif damage == "no_plan":
        del provenance["configuration"]["program_selection"]
        del report["program_selection"]
    elif damage == "missing_case":
        report["cases"].pop()
    else:
        report["cases"].append(report["cases"][0])
    with pytest.raises(ValueError, match="CPU"):
        _check_cases(report, {}, workspace, provenance)


def test_cpu_prebuilt_suite_requires_actual_images(tmp_path):
    workspace = {"sim_all_tests": True, "sim_tests_dir": str(tmp_path)}
    report = {"suite": "cpu_tests", "cases": [{"name": "default", "image": "", "ok": True}]}
    with pytest.raises(ValueError, match="CPU"):
        _check_cases(report, {}, workspace, {})
    image = tmp_path / "sum.soc.bin"
    image.write_bytes(b"data")
    report["cases"] = [{"name": "sum.soc", "image": str(image), "ok": True}]
    assert _check_cases(report, {}, workspace, {}) == {}
    (tmp_path / "copy.soc.bin").write_bytes(b"data")
    with pytest.raises(ValueError, match="CPU"):
        _check_cases(report, {}, workspace, {})


def test_cpu_handoff_explains_unavailable_adapter(cpu_evidence):
    report, policy, workspace, provenance = cpu_evidence
    report["cases"][0]["metrics"]["difftest"].update(enabled=False, reason="CPU adapter unavailable")
    with pytest.raises(ValueError, match="add.soc: difftest disabled or missing .*CPU adapter unavailable"):
        _check_cases(report, policy, workspace, provenance)


def test_cpu_handoff_records_counts_and_rejects_missing_evidence(cpu_evidence):
    report, policy, workspace, provenance = cpu_evidence
    assert _check_cases(*cpu_evidence)["difftest"] == {
        "cases": 2, "commits": 40, "compared": 36, "skipped": {"boot": 4},
        "reference": report["reference"], **provenance["difftest_inputs"],
    }
    with pytest.raises(ValueError, match="lacks hashes"):
        _check_cases(report, policy, workspace, {"configuration": provenance["configuration"]})
    report["cases"].append(report["cases"][0])
    with pytest.raises(ValueError, match="duplicate CPU case"):
        _check_cases(*cpu_evidence)
    report["cases"].pop(1)
    with pytest.raises(ValueError, match="required cases missing: bit.soc"):
        _check_cases(*cpu_evidence)


@pytest.mark.parametrize("file", ["reference.so", "dpi_mem.cpp"])
def test_cpu_handoff_rechecks_inputs(cpu_evidence, tmp_path, file):
    path = tmp_path / file
    path.write_bytes(b"different")
    with pytest.raises(ValueError, match="changed"):
        _check_cases(*cpu_evidence)
    path.unlink()
    with pytest.raises(ValueError, match="readable"):
        _check_cases(*cpu_evidence)


def test_cpu_handoff_rejects_unverified_reference(cpu_evidence, tmp_path):
    report, policy, workspace, provenance = cpu_evidence
    report.pop("reference")
    with pytest.raises(ValueError, match="reference contract"):
        _check_cases(*cpu_evidence)
    (tmp_path / "reference.so.json").write_text("{}")
    with pytest.raises(ValueError, match="changed"):
        _check_cases(*cpu_evidence)


def test_cpu_handoff_never_counts_excluded_or_missing_programs(cpu_evidence):
    report, policy, workspace, provenance = cpu_evidence
    selection = {"mode": "all", "selected": ["add.soc", "bit.soc"],
                 "not_applicable": {"hardware.soc": "lacks m"}}
    provenance["configuration"] = {"program_selection": selection}
    report["program_selection"] = selection
    assert _check_cases(*cpu_evidence)["difftest"]["cases"] == 2
    policy["required_cases"] = ["hardware.soc"]
    with pytest.raises(ValueError, match="required cases missing: hardware.soc"):
        _check_cases(*cpu_evidence)
    policy["required_cases"] = []
    report["cases"].pop()
    with pytest.raises(ValueError, match="differs from executed"):
        _check_cases(*cpu_evidence)


def test_cpu_handoff_rejects_disabled_and_ambiguous_inputs(cpu_evidence):
    _, _, workspace, _ = cpu_evidence
    workspace["cpu_supports_difftest"] = False
    assert not difftest_inputs(workspace)
    workspace["cpu_supports_difftest"] = True
    workspace["sim_run_args"].append("--ref=/different.so")
    assert not difftest_inputs(workspace)


def test_waiver_policy_applies_even_without_a_code_threshold(annotated, tmp_path, capsys):
    source, save, _ = annotated
    save("now", {0}, source=source, functional_report={"status": "passed", "waived": 1})
    project = tmp_path / "dut"
    with (project / "ecc-fe.toml").open("a") as stream:
        stream.write("\n[handoff]\nrequire_plan=true\nallow_waivers=false\n")
    assert cli_main.run(["handoff", "--project", str(project), "--run-id", "now", "--json"]) == 1
    error = json.loads(capsys.readouterr().out)["records"][0]
    assert "disallows functional coverage waivers" in error["blockers"][0]["reason"]
