"""`runs list`, `runs delete`, `report compare`, and lock file hygiene."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from fecompiler.allflow.steps import step_directory
from fecompiler.cli import commands as cli_commands
from fecompiler.cli import main as cli_main
from fecompiler.data.step import StateEnum
from fecompiler.utility.workspace_lock import (
    discard_workspace_lock,
    workspace_lock,
    workspace_lock_path,
)


def _call(capsys, *args: str) -> tuple[int, list[dict[str, object]]]:
    exit_code = cli_main.run([*args, "--json"])
    return exit_code, json.loads(capsys.readouterr().out)["records"]


@pytest.fixture
def project(monkeypatch, tmp_path, capsys) -> Path:
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)
    directory = tmp_path / "project"
    assert _call(capsys, "init", str(directory))[0] == 0
    # Runs are created for real; only executing the flow is faked.
    real = cli_commands.workspace_application.execute_payload

    def execute(command, payload, *, base_dir, **kwargs):
        if command in {"run-flow", "run-step"}:
            return SimpleNamespace(response="success", data={}, message=[])
        return real(command, payload, base_dir=base_dir, **kwargs)

    monkeypatch.setattr(cli_commands.workspace_application, "execute_payload", execute)
    return directory


def _create_run(capsys, project: Path, run_id: str, *extra: str) -> Path:
    exit_code, _ = _call(
        capsys, "run", "--project", str(project), "--run-id", run_id, *extra
    )
    assert exit_code == 0
    return project / "runs" / run_id


def _set_states(run_dir: Path, **states: StateEnum) -> None:
    path = run_dir / "home" / "flow.json"
    flow = json.loads(path.read_text(encoding="utf-8"))
    for step in flow["steps"]:
        if step["name"] in states:
            step["state"] = states[step["name"]].value
    path.write_text(json.dumps(flow), encoding="utf-8")


def _write_qor(run_dir: Path, step: str, *, score: float, fingerprint: str, **metrics) -> None:
    analysis = step_directory(run_dir, step) / "analysis"
    analysis.mkdir(parents=True, exist_ok=True)
    payloads = {
        "qor_metrics.json": {
            "schema_version": 3,
            "metrics": [
                {"id": name, "value": value, "unit": "count", "direction": direction}
                for name, (value, direction) in metrics.items()
            ],
        },
        "qor_summary.json": {
            "schema_version": 4,
            "quality_status": "pass",
            "score": {"value": score, "maximum": 100},
            "context": {"comparison": {"fingerprint": fingerprint}},
        },
        "qor_hotspots.json": {"schema_version": 3},
    }
    for name, payload in payloads.items():
        (analysis / name).write_text(
            json.dumps({**payload, "generation": "g1"}), encoding="utf-8"
        )


def test_runs_list_reports_every_run_with_its_state(project, capsys) -> None:
    _create_run(capsys, project, "default")
    fast = _create_run(capsys, project, "fast", "--set", "design.frequency_mhz=200")
    _set_states(fast, prepare=StateEnum.Success, review=StateEnum.Incomplete)
    (project / "runs" / ".hidden").mkdir()

    exit_code, records = _call(capsys, "runs", "list", "--project", str(project))

    assert exit_code == 0
    assert records[0] == {
        "kind": "run_list",
        "project": str(project),
        "count": 2,
        "selected": "default",
    }
    runs = {record["run"]: record for record in records[1:]}
    assert list(runs) == ["default", "fast"]
    assert runs["default"]["selected"] is True
    assert runs["default"]["state"] == "pending"
    assert runs["fast"]["state"] == "failed"
    assert runs["fast"]["failed_step"] == "review"
    assert runs["fast"]["steps_done"] == 1
    assert runs["fast"]["overrides"] == {"design.frequency_mhz": 200.0}
    assert runs["fast"]["modified"].endswith("Z")


def test_runs_list_on_a_new_project_is_empty_and_says_what_to_do(project, capsys) -> None:
    exit_code, records = _call(capsys, "runs", "list", "--project", str(project))

    assert exit_code == 0
    assert len(records) == 1
    assert records[0]["count"] == 0
    assert records[0]["next_cmd"].startswith("ecc-fe run")


@pytest.mark.parametrize("name", ["default", "experiment"])
def test_interrupted_status_resumes_the_same_project_run(project, capsys, monkeypatch, name):
    run = _create_run(capsys, project, name)
    _set_states(run, prepare=StateEnum.Ongoing)
    flow = run / "home/flow.json"
    stored = flow.read_bytes()
    monkeypatch.chdir(project)
    selector = [] if name == "default" else ["--project", str(project), "--run-id", name]
    code, records = _call(capsys, "status", *selector)
    assert code == 0 and records[0]["state"] == "interrupted"
    command = shlex.split(records[0]["resume_cmd"])
    assert command == ["ecc-fe", "run", "--resume", "--project", str(project), "--run-id", name]
    assert flow.read_bytes() == stored
    monkeypatch.chdir(project.parent)
    code, resumed = _call(capsys, *command[1:])
    assert code == 0 and resumed[-1]["workspace"] == str(run)


def test_runs_list_marks_a_broken_run_instead_of_failing(project, capsys) -> None:
    run_dir = _create_run(capsys, project, "default")
    (run_dir / "home" / "flow.json").write_text("{", encoding="utf-8")

    exit_code, records = _call(capsys, "runs", "list", "--project", str(project))

    assert exit_code == 0
    assert records[1]["state"] == "unreadable"


@pytest.mark.parametrize("damage", ["null", "duplicate", "missing", "wrong_tool"])
def test_damaged_step_list_is_isolated_from_other_runs(project, capsys, damage):
    _create_run(capsys, project, "good")
    directory = _create_run(capsys, project, "bad")
    path = directory / "home/flow.json"
    flow = json.loads(path.read_text())
    steps = flow["steps"]
    for step in steps:
        step["state"] = "Success"
    if damage == "null":
        flow["steps"] = None
    elif damage == "duplicate":
        steps.append(steps[-1])
    elif damage == "missing":
        steps.pop()
    else:
        steps[-1]["tool"] = "other"
    path.write_text(json.dumps(flow))
    stored = path.read_bytes()
    args = ["--project", str(project)]
    code, records = _call(capsys, "runs", "list", *args)
    assert code == 0
    assert {row["run"]: row["state"] for row in records[1:]} == {"bad": "unreadable", "good": "pending"}
    for command in (["status", "--run-id", "bad"], ["report", "compare", "good", "bad"]):
        code, records = _call(capsys, *command, *args)
        assert code == 1 and records[0]["error"] == "workspace_unreadable"
        assert str(path) in records[0]["message"]
    _, records = _call(capsys, "report", "qor", "--run-id", "bad", *args)
    assert records[0]["status"] != "complete"
    assert records[0]["freshness"] == "unknown"
    assert path.read_bytes() == stored


def test_runs_commands_need_a_project(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    exit_code, records = _call(capsys, "runs", "list", "--project", str(tmp_path))

    assert exit_code == 1
    assert records[0]["error"] == "project_not_found"


def test_runs_delete_removes_the_run_and_its_lock_file(project, capsys) -> None:
    keep = _create_run(capsys, project, "default")
    gone = _create_run(capsys, project, "old")

    exit_code, records = _call(capsys, "runs", "delete", "old", "--project", str(project))

    assert exit_code == 0
    assert records == [{"kind": "run_deleted", "run": "old", "workspace": str(gone)}]
    assert sorted(path.name for path in (project / "runs").iterdir() if "old" in path.name) == []
    assert keep.is_dir()
    assert (project / ".ecc-fe" / "template").is_dir()


@pytest.mark.parametrize("action", ["overwrite", "delete"])
def test_retiring_an_interrupted_run_stops_only_its_tools(project, capsys, action):
    run = _create_run(capsys, project, "old")
    other = _create_run(capsys, project, "other")
    _set_states(run, sim=StateEnum.Ongoing)
    token = uuid.uuid4().hex
    session = step_directory(run, "sim") / "log/case-sessions/1"
    session.mkdir(parents=True, exist_ok=True)
    (session / ".tool-session").write_text(token)
    # A copied run can contain the same marker as the original.
    original = step_directory(other, "sim") / "log/case-sessions/1"
    original.mkdir(parents=True, exist_ok=True)
    (original / ".tool-session").write_text(token)

    def start(directory):
        env = dict(os.environ, ECOS_FE_TOOL_SESSION=token, ECOS_FE_TOOL_SESSION_DIR=str(directory))
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env)

    with start(session) as abandoned, start(original) as live:
        try:
            if action == "overwrite":
                code, records = _call(capsys, "run", "--project", str(project), "--run-id", "old", "--overwrite")
            else:
                code, records = _call(capsys, "runs", "delete", "old", "--project", str(project))
            assert code == 0, records
            assert abandoned.wait(timeout=3) == -signal.SIGKILL
            assert live.poll() is None
            assert (original / ".tool-session").read_text() == token
        finally:
            for process in (abandoned, live):
                if process.poll() is None:
                    process.kill()


def test_runs_delete_reports_each_run_and_fails_if_any_is_missing(project, capsys) -> None:
    _create_run(capsys, project, "a")

    exit_code, records = _call(
        capsys, "runs", "delete", "a", "ghost", "--project", str(project)
    )

    assert exit_code == 1
    assert records[0]["kind"] == "run_deleted"
    assert records[1]["error"] == "run_not_found"
    assert not (project / "runs" / "a").exists()


@pytest.mark.parametrize("run_id", ["../template", ".hidden", "a/b"])
def test_runs_delete_rejects_anything_but_a_plain_run_id(project, capsys, run_id) -> None:
    exit_code, records = _call(
        capsys, "runs", "delete", run_id, "--project", str(project)
    )

    assert exit_code == 2
    assert records[0]["error"] == "invalid_run_id"
    assert (project / ".ecc-fe" / "template").is_dir()


def test_runs_delete_refuses_a_symlinked_run(project, tmp_path, capsys) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("x", encoding="utf-8")
    (project / "runs").mkdir(exist_ok=True)
    os.symlink(outside, project / "runs" / "link")

    exit_code, records = _call(capsys, "runs", "delete", "link", "--project", str(project))

    assert exit_code == 1
    assert records[0]["error"] == "run_path_refused"
    assert (outside / "keep.txt").is_file()


def test_runs_delete_refuses_a_run_that_is_in_use(project, capsys) -> None:
    run_dir = _create_run(capsys, project, "busy")

    import threading

    result: list[tuple[int, list[dict[str, object]]]] = []
    with workspace_lock(run_dir):
        # Another thread stands in for another command.
        worker = threading.Thread(
            target=lambda: result.append(
                (cli_main.run(["runs", "delete", "busy", "--project", str(project), "--json"]), [])
            )
        )
        worker.start()
        worker.join()

    assert result[0][0] == 1
    assert json.loads(capsys.readouterr().out)["records"][0]["error"] == "workspace_busy"
    assert run_dir.is_dir()


def test_selector_on_a_missing_run_leaves_no_lock_file(project, capsys) -> None:
    exit_code, records = _call(
        capsys, "run", "--project", str(project), "--run-id", "ghost", "--resume"
    )

    assert exit_code == 1
    assert records[0]["error"] == "run_not_found"
    assert not workspace_lock_path(project / "runs" / "ghost").exists()


def test_lock_file_of_an_existing_workspace_is_kept(project, capsys) -> None:
    run_dir = _create_run(capsys, project, "default")

    assert discard_workspace_lock(run_dir) is False
    assert run_dir.is_dir()


def test_runs_delete_sweeps_orphan_lock_files(project, capsys) -> None:
    _create_run(capsys, project, "a")
    orphan = workspace_lock_path(project / "runs" / "ghost")
    orphan.write_text("", encoding="utf-8")

    assert _call(capsys, "runs", "delete", "a", "--project", str(project))[0] == 0

    assert not orphan.exists()


def _two_runs(capsys, project: Path) -> tuple[Path, Path]:
    base = _create_run(capsys, project, "base")
    cand = _create_run(capsys, project, "cand", "--set", "design.frequency_mhz=200")
    for run_dir in (base, cand):
        _set_states(run_dir, sim=StateEnum.Success)
    _write_qor(
        base, "sim", score=80, fingerprint="f1",
        total_cycles=(1000, "lower_is_better"),
        passed=(3, "higher_is_better"),
        files=(10, "trend_only"),
    )
    _write_qor(
        cand, "sim", score=85.5, fingerprint="f2",
        total_cycles=(900, "lower_is_better"),
        passed=(2, "higher_is_better"),
        files=(10, "trend_only"),
    )
    return base, cand


def test_compare_gives_no_score_delta_across_scoring_versions(project, capsys) -> None:
    _two_runs(capsys, project)
    summary_path = project / "runs" / "cand" / "sim_verilator" / "analysis" / "qor_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["score"]["scoring_version"] = 2
    summary_path.write_text(json.dumps(summary), encoding="utf-8")

    _, records = _call(capsys, "report", "compare", "base", "cand", "--project", str(project))

    sim = next(r for r in records if r["kind"] == "qor_step" and r["step"] == "sim")
    assert (sim["base_score"], sim["run_score"], sim["score_delta"]) == (80, 85.5, None)


def test_compare_reports_changed_metrics_with_a_verdict(project, capsys) -> None:
    _two_runs(capsys, project)

    exit_code, records = _call(
        capsys, "report", "compare", "base", "cand", "--project", str(project)
    )

    assert exit_code == 0
    summary = records[0]
    assert (summary["base"], summary["run"]) == ("base", "cand")
    assert summary["status"] == "regressed"
    assert (summary["regressed"], summary["improved"], summary["changed_metrics"]) == (1, 1, 2)
    assert summary["parameter_changes"]["Frequency max [MHz]"] == [100.0, 200.0] or any(
        200.0 in change for change in summary["parameter_changes"].values()
    )
    sim = next(r for r in records if r["kind"] == "qor_step" and r["step"] == "sim")
    assert (sim["base_score"], sim["run_score"], sim["score_delta"]) == (80, 85.5, 5.5)
    assert sim["same_inputs"] is False
    metrics = {r["metric"]: r for r in records if r["kind"] == "qor_metric"}
    assert set(metrics) == {"total_cycles", "passed"}
    assert metrics["total_cycles"]["verdict"] == "improved"
    assert metrics["total_cycles"]["delta"] == -100
    assert metrics["passed"]["verdict"] == "regressed"


def test_compare_all_includes_unchanged_metrics(project, capsys) -> None:
    _two_runs(capsys, project)

    _, records = _call(
        capsys, "report", "compare", "base", "cand", "--all", "--project", str(project)
    )

    metrics = {r["metric"]: r for r in records if r["kind"] == "qor_metric"}
    assert metrics["files"]["verdict"] == "same"


def test_compare_fail_on_regression_sets_the_exit_status(project, capsys) -> None:
    _two_runs(capsys, project)
    args = ("report", "compare", "--project", str(project), "--fail-on-regression")

    assert _call(capsys, *args, "base", "cand")[0] == 1
    assert _call(capsys, *args, "base", "base")[0] == 0


def test_compare_counts_a_step_that_no_longer_succeeds(project, capsys) -> None:
    base, cand = _two_runs(capsys, project)
    _set_states(base, lint=StateEnum.Success)
    _set_states(cand, lint=StateEnum.Incomplete)

    _, records = _call(
        capsys, "report", "compare", "base", "cand", "--project", str(project)
    )

    assert records[0]["regressed"] == 2


def test_compare_a_run_with_itself_is_same(project, capsys) -> None:
    _two_runs(capsys, project)

    exit_code, records = _call(
        capsys, "report", "compare", "base", "base", "--project", str(project)
    )

    assert exit_code == 0
    assert records[0]["status"] == "same"
    assert records[0]["parameter_changes"] == {}
    assert not [r for r in records if r["kind"] == "qor_metric"]


def test_compare_names_the_missing_run(project, capsys) -> None:
    _create_run(capsys, project, "base")

    exit_code, records = _call(
        capsys, "report", "compare", "base", "nope", "--project", str(project)
    )

    assert exit_code == 1
    assert records[0]["error"] == "run_not_found"
    assert records[0]["run"] == "nope"


def test_compact_text_output(project, capsys) -> None:
    _two_runs(capsys, project)

    assert cli_main.run(["runs", "list", "--project", str(project)]) == 0
    listing = capsys.readouterr().out
    assert cli_main.run(["report", "compare", "base", "cand", "--project", str(project)]) == 0
    comparison = capsys.readouterr().out

    assert "  cand:  pending  1/5 steps" in listing
    assert "design.frequency_mhz=200.0" in listing
    assert "  sim:  success  quality pass  score 80 -> 85.5  (inputs or settings differ)" in comparison
    assert "  sim.total_cycles: 1000 -> 900 (-100)  improved" in comparison


def _rtl_results(run, outcomes, *, partial=False):
    _set_states(run, sim=StateEnum.Incomplete)
    params = run / "home" / "parameters.json"
    values = json.loads(params.read_text())
    values.update(frontend_design_kind="generic_rtl", testbench_suite="checks here.json")
    params.write_text(json.dumps(values))
    report = step_directory(run, "sim") / "report"
    report.mkdir(parents=True, exist_ok=True)
    cases = [{"name": name, "ok": ok, "failure": None if ok else {"kind": "timeout"}}
             for name, ok in outcomes.items()]
    plan = {"partial": partial, "scheduled": list(outcomes)}
    payload = {"kind": "testbench", "cases": cases, "verification": plan}
    data = json.dumps(payload).encode()
    (report / "cases.json").write_bytes(data)
    (report / "sim.rpt").write_text(json.dumps({
        "cases_sha256": hashlib.sha256(data).hexdigest(),
        "verification": {"total": len(cases), "passed": sum(outcomes.values()), "partial": partial,
                         "case_jobs": 2, "elapsed_s": 0.5},
    }))
    (report / "frontend_detail.json").write_text(json.dumps({
        "cases": cases, "sim": {"suite": "testbench", "verification": plan},
    }))
    return report


def test_history_saves_failed_cases_without_confusing_partial_selection_with_deletion(project, capsys):
    args = ("report", "history", "--project", str(project))
    db = project / ".ecc-fe/history.sqlite3"
    assert _call(capsys, *args)[1][0]["runs"] == 0
    assert not db.exists()
    for index, (name, outcomes) in enumerate((
        ("base", {"a": False, "b": True}), ("next", {"a": False}), ("debug", {"b": False}),
    ), 1):
        run = _create_run(capsys, project, name)
        _rtl_results(run, outcomes, partial=name == "debug")
        _write_qor(run, "sim", score=0, fingerprint="same")
        record = (*args, "--record", name, "--commit", str(index) * 40)
        code, records = _call(capsys, *record)
        assert code == 0 and records[0]["status"] == "recorded"
        summary = _call(capsys, *record)[1][0]
        assert summary["runs"] == index and summary["status"] == "duplicate"
        assert _call(capsys, *record[:-1], "a" * 40)[0] == 1
    assert _call(capsys, "runs", "delete", "--project", str(project), "base")[0] == 0
    summary, base, changed, diagnostic = _call(capsys, *args)[1]
    assert summary["advisory_only"] and summary["runs"] == 3
    assert base["steps"]["sim"]["output_fingerprint"] is None
    assert base["steps"]["sim"]["state"] == "incomplete"
    assert changed["changes"]["removed"] == ["b"]
    assert diagnostic["partial"] and "removed" not in diagnostic["changes"]
    assert cli_main.run(list(args)) == 0
    text = capsys.readouterr().out
    assert "removed: b" in text and "(partial)" in text and "sim: incomplete" in text


def test_history_rejects_invalid_selectors_and_unsafe_or_damaged_inputs(project, capsys, tmp_path):
    args = ("report", "history", "--project", str(project))
    run = _create_run(capsys, project, "one")
    record = (*args, "--record", "one", "--commit", "e" * 40)
    for options in (("--record", "one"), ("--commit", "a" * 40),
                    ("--record", "../bad", "--commit", "b" * 40), ("--record", "one", "--commit", "abc")):
        assert _call(capsys, *args, *options)[0] == 2
    assert _call(capsys, *record)[0] == 1
    report = _rtl_results(run, {"broken": False})
    _write_qor(run, "sim", score=0, fingerprint="same")
    cases = report / "cases.json"
    cases.write_bytes(cases.read_bytes() + b" ")
    code, records = _call(capsys, *record)
    assert code == 1 and "changed" in records[0]["message"]
    db = project / ".ecc-fe/history.sqlite3"
    assert not db.exists()
    other = tmp_path / "outside"
    db.symlink_to(other)
    assert "symlinks" in _call(capsys, *record)[1][0]["message"]
    assert not other.exists()


@pytest.mark.parametrize(("mode", "complete"), [("all", True), ("selected", False)])
def test_history_does_not_treat_cpu_program_selection_as_a_suite_change(project, capsys, mode, complete):
    run = _create_run(capsys, project, "core")
    _set_states(run, sim=StateEnum.Incomplete)
    _write_qor(run, "sim", score=0, fingerprint="cpu")
    report = step_directory(run, "sim") / "report"
    report.mkdir(parents=True, exist_ok=True)
    (report / "cases.json").write_text(json.dumps({
        "suite": "cpu_tests", "cases": [{"name": "add", "ok": False}],
        "program_selection": {"mode": mode, "selected": ["add"]},
    }))
    code, records = _call(capsys, "report", "history", "--project", str(project),
                          "--record", "core", "--commit", "a" * 64)
    assert code == 0 and records[1]["complete_cases"] is complete
    assert records[1]["partial"] is not complete


def test_compare_rtl_detects_swapped_failures_and_excludes_diagnostics(project, capsys):
    base = _create_run(capsys, project, "base")
    candidate = _create_run(capsys, project, "candidate")
    _rtl_results(base, {"fifo[seed=3]": True, "fifo[seed=4]": False, "reset": False})
    outcomes = {"fifo[seed=3]": False, "fifo[seed=4]": True, "reset": False}
    _rtl_results(candidate, outcomes)
    args = ("report", "compare", "base", "candidate", "--project", str(project), "--fail-on-regression")
    code, records = _call(capsys, *args)
    assert code == 1 and records[0]["status"] == "regressed"
    assert records[0]["verification"] == {
        "comparable": True, "new_failures": ["fifo[seed=3]"], "fixed": ["fifo[seed=4]"],
        "persistent_failures": ["reset"], "added": [], "removed": [],
    }
    report = _rtl_results(candidate, {"reset": False}, partial=True)
    code, records = _call(capsys, *args)
    assert code == 0 and records[0]["verification"]["comparable"] is False
    _, listing = _call(capsys, "runs", "list", "--project", str(project))
    assert listing[1]["verification"]["passed"] == 1
    assert listing[2]["verification"]["partial"]
    (report / "cases.json").write_text(json.dumps({"kind": "testbench", "verification": {}}))
    code, records = _call(capsys, *args)
    assert code == 1 and records[-1]["error"] == "invalid_verification_report"


def test_failure_reports_all_counts_and_quotes_case_command(project, capsys):
    run = _create_run(capsys, project, "bad")
    _rtl_results(run, {"fifo[seed=3]": False, "fifo[seed=4]": False})
    (run / "home" / "cli-param-overrides.json").write_text(json.dumps({
        "testbench.suite": "checks here.json", "design.parameters": ["WIDTH=4"],
    }))
    (project / "runs" / "bad-debug-1").mkdir()
    code, (summary, item) = _call(capsys, "report", "failure", "--run-id", "bad",
                                  "--project", str(project), "--limit", "1")
    assert code == 0 and summary["failure_counts"] == {"timeout": 2}
    args = shlex.split(item["case_cmd"])
    assert args[args.index("--run-id") + 1] == "bad-debug-1-2"
    assert "testbench.suite=checks here.json" in args
    assert 'design.parameters=["WIDTH=4"]' in args
    assert "testbench.case=fifo[seed=3]" in args
