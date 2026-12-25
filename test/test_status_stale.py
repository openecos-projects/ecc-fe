"""`status` names the steps the next run will re-execute."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fecompiler.analysis import write_step_qor
from fecompiler.cli import main as cli_main
from fecompiler.data.workspace import CreateWorkspaceData, create_workspace, load_workspace
from fecompiler.engine.flow import EngineFlow, stale_steps, step_output_fingerprint
from fecompiler.engine.provenance import build_step_provenance
from fecompiler.tools.fe.builder import build_step


@pytest.fixture
def workspace_dir(monkeypatch, tmp_path) -> Path:
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    source = tmp_path / "chip_top.v"
    source.write_text("module chip_top; endmodule\n", encoding="utf-8")
    directory = tmp_path / "workspace"
    create_workspace(
        CreateWorkspaceData(
            directory=str(directory),
            parameters={"Design": "demo", "Top module": "chip_top"},
            origin_verilog=str(source),
        ),
    )
    return directory


def _flow_path(directory: Path) -> Path:
    return directory / "home" / "flow.json"


def _mark_succeeded(directory: Path, count: int) -> None:
    """Record the first *count* steps as succeeded with their current provenance."""
    workspace = load_workspace(str(directory))
    flow = json.loads(_flow_path(directory).read_text(encoding="utf-8"))
    upstream = None
    for step in flow["steps"][:count]:
        provenance = build_step_provenance(workspace, step["name"], step["tool"], upstream)
        built = build_step(workspace=workspace, step_name=step["name"], tool=step["tool"])
        provenance["output_fingerprint"] = step_output_fingerprint(built)
        step["state"] = "Success"
        step["provenance"] = provenance
        upstream = provenance
    _flow_path(directory).write_text(json.dumps(flow), encoding="utf-8")


def _status(capsys, directory: Path) -> tuple[int, list[dict[str, object]]]:
    exit_code = cli_main.run(["status", "--workspace", str(directory), "--json"])
    return exit_code, json.loads(capsys.readouterr().out)["records"]


def _edit_rtl(directory: Path) -> None:
    rtl = directory / "origin" / "chip_top.v"
    rtl.write_text(rtl.read_text(encoding="utf-8") + "// edited\n", encoding="utf-8")


def test_up_to_date_results_are_not_stale(workspace_dir, capsys) -> None:
    _mark_succeeded(workspace_dir, 4)

    exit_code, records = _status(capsys, workspace_dir)

    assert exit_code == 0
    assert "stale_steps" not in records[0]
    assert "resume_cmd" not in records[0]
    assert all("stale" not in record for record in records[1:])


@pytest.mark.parametrize("damage", [
    "step", "tool", "schema_version", "input_fingerprint", "config_fingerprint",
    "tool_fingerprint", "configuration", "upstream", "resources", "tools",
    "difftest_inputs", "no_input", "missing_all", "stale", "io_error",
    "runtime_operation", "bad_info",
])
def test_resume_does_not_reuse_inconsistent_success(workspace_dir, capsys, damage):
    _mark_succeeded(workspace_dir, 5)
    path = _flow_path(workspace_dir)
    flow = json.loads(path.read_text())
    step = flow["steps"][3]
    proof = step["provenance"]
    if damage == "missing_all":
        for entry in flow["steps"]:
            del entry["provenance"]
    elif damage == "no_input":
        del proof["input_fingerprint"]
    elif damage == "upstream":
        proof["inputs"]["upstream"]["signature"] = "f" * 64
    elif damage == "schema_version":
        proof[damage] = True  # compares equal to 1 in Python, but is not a version
    elif damage in ("stale", "io_error", "runtime_operation"):
        step["info"][damage] = True
    elif damage == "bad_info":
        step["info"] = ["broken"]
    else:
        proof[damage] = "f" * 64 if damage.endswith("fingerprint") else "changed"
    path.write_text(json.dumps(flow))
    before = path.read_bytes()
    first = 0 if damage == "missing_all" else 3
    code, records = _status(capsys, workspace_dir)
    assert code == 0
    assert records[0].get("stale_steps") == [s["name"] for s in flow["steps"][first:]]
    assert path.read_bytes() == before
    engine = EngineFlow(load_workspace(str(workspace_dir)))
    assert engine.refresh_stale_states()
    saved = json.loads(path.read_text())["steps"]
    assert saved[:first] == flow["steps"][:first]
    assert all(s["state"] == "Unstart" and "provenance" not in s for s in saved[first:])


def test_handoff_rejects_changed_input_hash_even_if_signature_matches(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "project"
    rtl = tmp_path / "top.v"
    rtl.write_text("module top(input clk); endmodule\n")
    assert cli_main.run(["init", str(project), "--kind", "rtl", "--top", "top",
                         "--clock", "clk", "--rtl", str(rtl), "--json"]) == 0
    args = ["--project", str(project), "--json"]
    assert cli_main.run(["run", "--to", "prepare", *args]) == 0
    directory = project / "runs/default"
    _mark_succeeded(directory, 4)
    handoff = ["handoff", "--no-check", *args]
    assert cli_main.run(handoff) == 0
    capsys.readouterr()
    path = _flow_path(directory)
    flow = json.loads(path.read_text())
    flow["steps"][-1]["provenance"]["input_fingerprint"] = "f" * 64
    path.write_text(json.dumps(flow))
    assert cli_main.run(handoff) == 1
    record, = json.loads(capsys.readouterr().out)["records"]
    assert record["error"] == "handoff_not_ready"
    assert record["blockers"][0]["step"] == "lint"
    assert not (project / "handoff/default/handoff.json").exists()


@pytest.mark.parametrize(("selector", "blocked", "restart"), [
    (["--only", "lint", "--force"], "lint_verilator/analysis/qor_metrics.json", "lint"),
    (["--only", "lint", "--force"], "lint_verilator/report/frontend_detail.json", "lint"),
    (["--from", "elab"], "lint_verilator/analysis/qor_metrics.json", "elab"),
    (["--rerun"], "prepare_fe/analysis/qor_metrics.json", "prepare"),
])
def test_cleanup_failure_cannot_hand_off_the_previous_success(
    tmp_path, monkeypatch, capsys, selector, blocked, restart
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "project"
    rtl = tmp_path / "top.v"
    rtl.write_text("module top(input clk); endmodule\n")
    run = project / "runs/default"
    target = run / blocked

    def call(*args, code=0):
        assert cli_main.run([*args, "--json"]) == code
        return json.loads(capsys.readouterr().out)["records"]

    call("init", str(project), "--kind", "rtl", "--top", "top", "--clock", "clk", "--rtl", str(rtl))
    args = ["--project", str(project)]
    call("run", *args, "--to", "prepare")
    workspace = load_workspace(str(run))
    lint = build_step(workspace=workspace, step_name="lint", tool="verilator")
    write_step_qor(lint, workspace, True)
    if target.name == "frontend_detail.json":
        target.write_text('{"state":"Success"}')
    _mark_succeeded(run, 4)
    assert call("report", "qor", *args)[0]["freshness"] == "current"
    call("handoff", *args, "--no-check")
    manifest = project / "handoff/default/handoff.json"
    assert manifest.is_file()

    unlink = Path.unlink

    def deny_cleanup(path, *args, **kwargs):
        if path == target:
            raise PermissionError("cannot remove old report")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_cleanup)
    call("run", *args, *selector, code=1)
    disk = json.loads(_flow_path(run).read_text())["steps"]
    step = next(s for s in disk if s["name"] == restart)
    reset = selector == ["--rerun"]
    assert step["state"] == ("Unstart" if reset else "Incomplete")
    if not reset:
        assert "cannot remove old report" in step["info"]["io_error"]
    assert "provenance" not in step
    report, = call("report", "qor", *args, code=0 if reset else 1)
    assert report["freshness"] != "current"
    assert call("handoff", *args, "--no-check", code=1)[0]["error"] == "handoff_not_ready"
    assert not manifest.exists()


@pytest.mark.parametrize(("variable", "expected"), [
    ("SLANG", ["elab", "lint"]),
    ("ECOS_SLANG", ["elab", "lint"]),
    ("VERILATOR", ["lint"]),
    ("ECOS_VERILATOR", ["lint"]),
])
def test_tool_override_changes_invalidate_affected_steps(
    workspace_dir, tmp_path, capsys, monkeypatch, variable, expected
):
    name = variable.removeprefix("ECOS_")
    monkeypatch.delenv(f"ECOS_{name}", raising=False)
    for label in ("first tool", "other tool"):
        script = tmp_path / label
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
    monkeypatch.setenv(variable, str(tmp_path / "first tool"))
    _mark_succeeded(workspace_dir, 4)
    monkeypatch.setenv(variable, str(tmp_path / "other tool"))
    code, records = _status(capsys, workspace_dir)
    assert code == 0 and records[0].get("stale_steps") == expected


@pytest.mark.parametrize("name,report,expected", [
    ("sim", "cases.json", ["sim"]),
    ("sim", "coverage.json", ["sim"]),
    ("lint", "lint.rpt", ["lint", "sim"]),
])
@pytest.mark.parametrize("missing", [False, True])
def test_changed_outputs_invalidate_only_affected_steps(workspace_dir, capsys, name, report, expected, missing):
    workspace = load_workspace(str(workspace_dir))
    step = build_step(workspace=workspace, step_name=name, tool="verilator")
    path = Path(step.report["dir"]) / report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    _mark_succeeded(workspace_dir, 5)
    if missing:
        path.unlink()
    else:
        path.write_text("[]")
    stored = _flow_path(workspace_dir).read_bytes()

    _, records = _status(capsys, workspace_dir)
    assert records[0]["stale_steps"] == expected
    origin = next(r for r in records if r.get("step") == name)
    assert "outputs changed" in origin["stale_reason"]
    assert _flow_path(workspace_dir).read_bytes() == stored
    engine = EngineFlow(workspace)
    assert engine.refresh_stale_states()
    assert [s["name"] for s in engine.flow["steps"] if s["state"] == "Unstart"] == expected


def test_changed_rtl_marks_every_finished_step_stale_without_touching_the_run(
    workspace_dir, capsys
) -> None:
    _mark_succeeded(workspace_dir, 4)
    _edit_rtl(workspace_dir)
    stored = _flow_path(workspace_dir).read_text(encoding="utf-8")

    exit_code, records = _status(capsys, workspace_dir)

    assert exit_code == 0
    assert records[0]["stale_steps"] == ["prepare", "review", "elab", "lint"]
    assert records[0]["resume_cmd"] == f"ecc-fe run --resume --workspace {workspace_dir}"
    steps = {record["step"]: record for record in records[1:]}
    assert steps["prepare"]["state"] == "success"
    assert steps["prepare"]["stale"] is True
    assert steps["prepare"]["stale_reason"] == "step inputs changed"
    assert steps["lint"]["stale_reason"] == "upstream step prepare is stale"
    assert "stale" not in steps["sim"]
    assert _flow_path(workspace_dir).read_text(encoding="utf-8") == stored


def test_changed_parameter_marks_the_first_affected_step(workspace_dir, capsys) -> None:
    _mark_succeeded(workspace_dir, 4)
    parameters_path = workspace_dir / "home" / "parameters.json"
    parameters = json.loads(parameters_path.read_text(encoding="utf-8"))
    parameters["lint_profile"] = "strict"
    parameters_path.write_text(json.dumps(parameters), encoding="utf-8")

    _, records = _status(capsys, workspace_dir)

    assert records[0]["stale_steps"] == ["lint"]
    lint = next(record for record in records if record.get("step") == "lint")
    assert lint["stale_reason"] == "step configuration changed"


def test_frequency_change_first_invalidates_review(workspace_dir, capsys):
    _mark_succeeded(workspace_dir, 5)
    path = workspace_dir / "home/parameters.json"
    parameters = json.loads(path.read_text())
    parameters["Frequency max [MHz]"] = 300
    path.write_text(json.dumps(parameters))
    _, records = _status(capsys, workspace_dir)
    assert records[0]["stale_steps"] == ["review", "elab", "lint", "sim"]
    review = next(record for record in records if record.get("step") == "review")
    assert review["stale_reason"] == "step configuration changed"


def test_qor_distinguishes_historical_success_from_current_inputs(workspace_dir, capsys):
    _mark_succeeded(workspace_dir, 5)
    args = ["report", "qor", "--workspace", str(workspace_dir)]
    assert cli_main.run([*args, "--json"]) == 0
    current = json.loads(capsys.readouterr().out)["records"][0]
    assert current["freshness"] == "current"
    assert "resume_cmd" not in current

    _edit_rtl(workspace_dir)
    stored = _flow_path(workspace_dir).read_bytes()
    _, status = _status(capsys, workspace_dir)
    output = workspace_dir.parent / "summary.json"
    assert cli_main.run([*args, "--output", str(output)]) == 0
    text = capsys.readouterr().out
    report = json.loads(output.read_text())
    assert report["status"] == "complete"
    assert report["freshness"] == "stale"
    assert report["stale_steps"] == status[0]["stale_steps"]
    assert report["stale_reasons"]["prepare"] == "step inputs changed"
    assert report["resume_cmd"] == status[0]["resume_cmd"]
    assert "freshness: stale" in text and report["resume_cmd"] in text
    assert "prepare: success" in text and "stale: step inputs changed" in text
    assert _flow_path(workspace_dir).read_bytes() == stored


@pytest.mark.parametrize("reason", ["busy", "legacy", "unreadable", "missing_sim"])
def test_qor_does_not_claim_unverified_results_are_current(workspace_dir, capsys, monkeypatch, reason):
    _mark_succeeded(workspace_dir, 5)
    if reason == "busy":
        monkeypatch.setattr("fecompiler.cli.handlers.report.workspace_lock_owner", lambda _: {"pid": 1})
    elif reason == "missing_sim":
        flow = json.loads(_flow_path(workspace_dir).read_text())
        flow["steps"].pop()
        _flow_path(workspace_dir).write_text(json.dumps(flow))
    elif reason == "legacy":
        flow = json.loads(_flow_path(workspace_dir).read_text())
        for step in flow["steps"]:
            del step["provenance"]
        _flow_path(workspace_dir).write_text(json.dumps(flow))
    else:
        def unreadable(*args):
            raise OSError("cannot read inputs")

        monkeypatch.setattr("fecompiler.cli.commands.stale_steps", unreadable)
    assert cli_main.run(["report", "qor", "--workspace", str(workspace_dir), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)["records"][0]
    assert report["freshness"] == "unknown"
    assert report["freshness_reason"]
    assert "resume_cmd" not in report


def test_steps_already_reset_as_stale_keep_their_reason(workspace_dir, capsys) -> None:
    _mark_succeeded(workspace_dir, 4)
    _edit_rtl(workspace_dir)
    engine = EngineFlow(workspace=load_workspace(str(workspace_dir)))
    assert engine.refresh_stale_states() is True

    _, records = _status(capsys, workspace_dir)

    steps = {record["step"]: record for record in records[1:]}
    assert steps["prepare"]["state"] == "unstart"
    assert steps["prepare"]["stale"] is True
    assert steps["prepare"]["stale_reason"] == "step inputs changed"
    assert records[0]["stale_steps"] == ["prepare", "review", "elab", "lint"]


def test_engine_and_status_agree_on_what_is_stale(workspace_dir) -> None:
    _mark_succeeded(workspace_dir, 3)
    _edit_rtl(workspace_dir)
    workspace = load_workspace(str(workspace_dir))
    flow = json.loads(_flow_path(workspace_dir).read_text(encoding="utf-8"))

    previewed = [
        (step["name"], reason, origin)
        for step, reason, origin in stale_steps(workspace, flow["steps"])
    ]

    assert previewed == [
        ("prepare", "step inputs changed", "prepare"),
        ("review", "upstream step prepare is stale", "prepare"),
        ("elab", "upstream step prepare is stale", "prepare"),
        ("lint", "upstream step prepare is stale", "prepare"),
        ("sim", "upstream step prepare is stale", "prepare"),
    ]
    engine = EngineFlow(workspace=workspace)
    engine.refresh_stale_states()
    assert [step["state"] for step in engine.flow["steps"]] == ["Unstart"] * 5


def _completed_flow(directory):
    engine = EngineFlow(load_workspace(str(directory)))
    engine.create_step_workspaces()
    assert engine.run_step("prepare").value == "Success"
    _mark_succeeded(directory, 4)
    engine.load()
    return engine


def test_identical_rerun_revalidates_unchanged_suffix(workspace_dir, monkeypatch):
    engine = _completed_flow(workspace_dir)
    path = _flow_path(workspace_dir)
    before = json.loads(path.read_text())["steps"]
    run = engine._run_single_step

    def observe(step):
        pending = json.loads(path.read_text())["steps"]
        assert pending[0]["state"] == "Ongoing"
        assert all(s["info"]["stale"] and "provenance" not in s for s in pending[1:4])
        run(step)

    monkeypatch.setattr(engine, "_run_single_step", observe)
    assert engine.run_step("prepare", rerun=True).value == "Success"
    after = json.loads(path.read_text())["steps"]
    assert after[0]["provenance"]["started_at"] != before[0]["provenance"].get("started_at")
    assert after[1:] == before[1:]
    assert not engine.refresh_stale_states()


@pytest.mark.parametrize("changed", ["prepare", "elab", "rtl"])
def test_rerun_cannot_restore_a_changed_chain(workspace_dir, monkeypatch, changed):
    engine = _completed_flow(workspace_dir)
    write_qor = engine._write_step_qor

    def modify(step, success):
        write_qor(step, success)
        if changed == "rtl":
            _edit_rtl(workspace_dir)
        else:
            path = Path(engine.get_workspace_step(changed).report["step"])
            path.write_text("changed during execution")

    monkeypatch.setattr(engine, "_write_step_qor", modify)
    assert engine.run_step("prepare", rerun=True).value == "Success"
    steps = json.loads(_flow_path(workspace_dir).read_text())["steps"]
    first = 2 if changed == "elab" else 1
    if first == 2:
        assert steps[1]["state"] == "Success"
    assert all(s["info"]["stale"] and "provenance" not in s for s in steps[first:4])


@pytest.mark.parametrize("interruption", [False, True])
def test_failed_rerun_retains_only_historical_success(workspace_dir, monkeypatch, capsys, interruption):
    engine = _completed_flow(workspace_dir)
    for step in engine.flow["steps"][:4]:
        step["provenance"]["finished_at"] = "2026-01-01T00:00:00+00:00"
    engine.save()

    def fail(step):
        if interruption:
            raise KeyboardInterrupt()
        raise RuntimeError("failed prepare")

    monkeypatch.setattr(engine, "_run_single_step", fail)
    if interruption:
        with pytest.raises(KeyboardInterrupt):
            engine.run_step("prepare", rerun=True)
    else:
        assert engine.run_step("prepare", rerun=True).value == "Incomplete"
    engine.load()
    assert engine.flow["steps"][0]["state"] == "Incomplete"
    assert all(s["info"]["stale"] for s in engine.flow["steps"][1:4])
    assert all("provenance" not in s for s in engine.flow["steps"][:4])
    _, records = _status(capsys, workspace_dir)
    assert all(s["previous_success_at"] == "2026-01-01T00:00:00+00:00" for s in records[1:5])
