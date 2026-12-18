from __future__ import annotations

import json
from pathlib import Path

import pytest

from fecompiler.application.workspace_service import workspace_application
from fecompiler.cli import main as cli_main
from fecompiler.data.workspace import (
    WORKSPACE_SCHEMA_VERSION,
    CreateWorkspaceData,
    UnsupportedWorkspaceSchemaError,
    create_workspace,
    load_workspace,
    workspace_schema_version,
)
from fecompiler.runtime.recovery import recover_interrupted_operations


def _workspace(tmp_path: Path) -> Path:
    directory = tmp_path / "workspace"
    create_workspace(
        CreateWorkspaceData(
            directory=str(directory),
            parameters={"Design": "demo", "Top module": "chip_top"},
        ),
    )
    return directory


def _set_schema(directory: Path, value: object) -> str:
    home_path = directory / "home" / "home.json"
    home = json.loads(home_path.read_text(encoding="utf-8"))
    if value is None:
        home.pop("schema_version", None)
    else:
        home["schema_version"] = value
    home_path.write_text(json.dumps(home), encoding="utf-8")
    return _state(directory)


def _state(directory: Path) -> str:
    return "".join(
        (directory / "home" / name).read_text(encoding="utf-8")
        for name in ("home.json", "flow.json", "parameters.json")
    )


def _isolate(monkeypatch, tmp_path: Path) -> None:
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))


def test_new_workspace_records_the_current_schema_version(tmp_path) -> None:
    directory = _workspace(tmp_path)

    home = json.loads((directory / "home" / "home.json").read_text(encoding="utf-8"))
    assert home["schema_version"] == WORKSPACE_SCHEMA_VERSION == 1
    assert workspace_schema_version(directory) == 1
    assert "schema_version" not in json.loads(
        (directory / "home" / "parameters.json").read_text(encoding="utf-8")
    )
    assert set(json.loads((directory / "home" / "flow.json").read_text())) == {"steps"}


def test_workspace_without_the_field_is_version_one_and_is_not_rewritten(tmp_path) -> None:
    directory = _workspace(tmp_path)
    before = _set_schema(directory, None)

    assert workspace_schema_version(directory) == 1
    assert load_workspace(str(directory)) is not None
    result = workspace_application.execute_payload("load", {"directory": str(directory)})

    assert result.response == "success"
    assert _state(directory) == before


def test_missing_home_json_is_treated_as_version_one(tmp_path) -> None:
    directory = _workspace(tmp_path)
    (directory / "home" / "home.json").unlink()

    assert workspace_schema_version(directory) == 1
    assert load_workspace(str(directory)) is not None


@pytest.mark.parametrize(("file", "content"), [
    ("home.json", '{"schema_version":99,"schema_version":1}'),
    ("parameters.json", '{"Top module":"a","Top module":"b"}'),
    ("flow.json", '{"steps":[{"name":"prepare","tool":"fe","state":"Incomplete","state":"Success"}]}'),
    ("flow.json", '{"steps":[{"name":"prepare","tool":"fe","state":"Ongoing","info":{"id":1,"id":2}}]}'),
    ("flow.json", '{"steps":'),
    ("home.json", '{"schema_version":'),
    ("home.json", '[]'),
    ("parameters.json", '[]'),
])
def test_damaged_workspace_files_are_reported_without_repair(
    tmp_path, monkeypatch, capsys, file, content
):
    _isolate(monkeypatch, tmp_path)
    directory = _workspace(tmp_path)
    path = directory / "home" / file
    path.write_text(content)
    before = _state(directory)
    for command in ("status", "run", "handoff"):
        assert cli_main.run([command, "--workspace", str(directory), "--json"]) == 1
        record = json.loads(capsys.readouterr().out)["records"][0]
        assert record["error"] == "workspace_unreadable"
        assert str(path) in record["message"]
    for command in ("load", "reset-flow"):
        result = workspace_application.execute_payload(command, {"directory": str(directory)})
        assert result.response == "failed"
        assert result.data == {"error": "workspace_unreadable", "path": str(path)}
    assert _state(directory) == before


def test_moving_a_workspace_cannot_silently_collapse_duplicate_fields(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    directory = _workspace(tmp_path).rename(tmp_path / "moved")
    path = directory / "home/parameters.json"
    path.write_text('{"Design":"first","Design":"second"}')
    before = _state(directory)
    assert cli_main.run(["status", "--workspace", str(directory), "--json"]) == 1
    assert "duplicate" in capsys.readouterr().out
    assert _state(directory) == before


@pytest.mark.parametrize("file", ["flow.json", "parameters.json", "home.json"])
def test_cli_names_the_missing_file_in_a_partial_workspace(tmp_path, monkeypatch, capsys, file):
    _isolate(monkeypatch, tmp_path)
    directory = _workspace(tmp_path)
    path = directory / "home" / file
    path.unlink()
    assert cli_main.run(["status", "--workspace", str(directory), "--json"]) == 1
    record, = json.loads(capsys.readouterr().out)["records"]
    assert record["error"] == "workspace_unreadable" and str(path) in record["message"]
    assert not path.exists()


def test_parameter_update_checks_flow_before_writing(tmp_path, monkeypatch, capsys):
    _isolate(monkeypatch, tmp_path)
    directory = _workspace(tmp_path)
    (directory / "home/flow.json").write_text('{"steps":null}')
    before = _state(directory)
    assert cli_main.run(["param", "set", "design.frequency_mhz", "150",
                         "--workspace", str(directory), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["records"][0]["error"] == "workspace_unreadable"
    assert _state(directory) == before
    assert not (directory / "ecc-fe.toml").exists()


@pytest.mark.parametrize("value", [2, 99, 0, -1, "2", 1.5, True, [1]])
def test_unknown_schema_versions_are_refused(tmp_path, value) -> None:
    directory = _workspace(tmp_path)
    _set_schema(directory, value)

    with pytest.raises(UnsupportedWorkspaceSchemaError) as caught:
        load_workspace(str(directory))

    assert caught.value.found == value
    assert caught.value.supported == 1
    assert "update ecc-fe" in str(caught.value)


@pytest.mark.parametrize(
    "command", ["load", "run-flow", "run-step", "reset-flow", "refresh-config", "get-home"]
)
def test_application_refuses_a_newer_workspace_without_touching_it(tmp_path, command) -> None:
    directory = _workspace(tmp_path)
    before = _set_schema(directory, 2)
    payload = {"directory": str(directory)}
    if command == "run-step":
        payload["step"] = "prepare"

    result = workspace_application.execute_payload(command, payload)

    assert result.response == "failed"
    assert result.data == {
        "directory": str(directory),
        "error": "unsupported_workspace_schema",
        "schema_version": 2,
        "supported_schema_version": 1,
    }
    assert _state(directory) == before
    assert sorted(path.name for path in directory.iterdir()) == ["home", "log", "origin"]


def test_create_does_not_downgrade_a_newer_workspace(tmp_path) -> None:
    directory = _workspace(tmp_path)
    before = _set_schema(directory, 2)

    result = workspace_application.execute_payload(
        "create",
        {
            "directory": str(directory),
            "core_id": "picorv32",
            "parameters": {"Design": "other", "Top module": "top"},
        },
    )

    assert result.response == "failed"
    assert result.data["error"] == "unsupported_workspace_schema"
    assert _state(directory) == before


def test_recovery_leaves_a_newer_workspace_alone(tmp_path) -> None:
    directory = _workspace(tmp_path)
    flow_path = directory / "home" / "flow.json"
    flow = json.loads(flow_path.read_text(encoding="utf-8"))
    flow["steps"][0]["state"] = "Ongoing"
    flow_path.write_text(json.dumps(flow), encoding="utf-8")
    before = _set_schema(directory, 2)

    assert recover_interrupted_operations(directory, active_operation_ids=set()) == {
        "recovered": []
    }
    assert _state(directory) == before


@pytest.mark.parametrize("damage", [
    "duplicate_success_last", "duplicate_failed_last", "duplicate_other_tool",
    "out_of_order", "empty", "missing", "null", "number", "entry", "name", "tool", "state",
    "padded_name", "mixed_case",
])
def test_ambiguous_flow_cannot_be_rewritten_or_resumed(tmp_path, monkeypatch, capsys, damage):
    _isolate(monkeypatch, tmp_path)
    directory = _workspace(tmp_path)
    path = directory / "home/flow.json"
    flow = json.loads(path.read_text())
    steps = flow["steps"]
    if damage.startswith("duplicate"):
        steps[0]["state"] = "Success"
        failed = dict(steps[0], state="Incomplete")
        if damage == "duplicate_other_tool":
            failed["tool"] = "other"
        steps.insert(0 if damage == "duplicate_success_last" else 1, failed)
    elif damage == "out_of_order":
        steps.reverse()
    elif damage == "empty":
        steps.clear()
    elif damage == "missing":
        del flow["steps"]
    elif damage in {"null", "number"}:
        flow["steps"] = None if damage == "null" else 7
    elif damage == "entry":
        steps[0] = None
    elif damage in {"padded_name", "mixed_case"}:
        steps[0]["name"] = "prepare " if damage == "padded_name" else "Prepare"
    else:
        steps[0][damage] = {"name": [], "tool": {}, "state": "success"}[damage]
    path.write_text(json.dumps(flow))
    before = _state(directory)
    for command in (["status"], ["run", "--resume"]):
        assert cli_main.run([*command, "--workspace", str(directory), "--json"]) == 1
        record = json.loads(capsys.readouterr().out)["records"][-1]
        assert record["error"] == "workspace_unreadable"
        assert str(path) in str(record)
    for command in ("load", "run-flow", "reset-flow"):
        result = workspace_application.execute_payload(command, {"directory": str(directory)})
        assert result.response == "failed"
        assert result.data["error"] == "workspace_unreadable"
        assert str(path) in result.message[0]
    assert _state(directory) == before
    assert sorted(p.name for p in directory.iterdir()) == ["home", "log", "origin"]


@pytest.mark.parametrize("command", [["status"], ["run"], ["log"], ["config"], ["report", "qor"]])
def test_cli_reports_a_newer_workspace(tmp_path, monkeypatch, capsys, command) -> None:
    _isolate(monkeypatch, tmp_path)
    directory = _workspace(tmp_path)
    before = _set_schema(directory, 2)

    exit_code = cli_main.run([*command, "--workspace", str(directory), "--json"])

    output = capsys.readouterr().out
    assert exit_code != 0
    assert "schema version 2 is not supported" in output
    assert "update ecc-fe" in output
    assert _state(directory) == before


def test_project_runs_inherit_the_schema_version_from_the_template(
    tmp_path, monkeypatch, capsys
) -> None:
    _isolate(monkeypatch, tmp_path)
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)
    project = tmp_path / "project"
    assert cli_main.run(["init", str(project), "--json"]) == 0
    capsys.readouterr()

    template_home = project / ".ecc-fe" / "template" / "home" / "home.json"
    assert json.loads(template_home.read_text(encoding="utf-8"))["schema_version"] == 1


def test_overwrite_does_not_replace_a_run_from_a_newer_ecc_fe(
    tmp_path, monkeypatch, capsys
) -> None:
    _isolate(monkeypatch, tmp_path)
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)
    project = tmp_path / "project"
    assert cli_main.run(["init", str(project), "--json"]) == 0
    run_dir = project / "runs" / "default"
    create_workspace(
        CreateWorkspaceData(
            directory=str(run_dir),
            parameters={"Design": "demo", "Top module": "chip_top"},
        ),
    )
    before = _set_schema(run_dir, 2)
    capsys.readouterr()

    exit_code = cli_main.run(
        ["run", "--project", str(project), "--overwrite", "--json"]
    )

    record = json.loads(capsys.readouterr().out)["records"][0]
    assert exit_code == 1
    assert record["error"] == "overwrite_refused"
    assert "schema version 2 is not supported" in record["reason"]
    assert _state(run_dir) == before
    assert [
        path.name for path in run_dir.parent.iterdir() if path.is_dir()
    ] == ["default"]
