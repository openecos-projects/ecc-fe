from __future__ import annotations

import json
import tomllib
from pathlib import Path
from types import SimpleNamespace

from fecompiler.cli import commands as cli_commands
from fecompiler.cli import main as cli_main
from fecompiler.cli.handlers import param as param_handlers


def _isolate_xdg(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)


def _json_call(capsys, *args: str) -> tuple[int, dict[str, object]]:
    exit_code = cli_main.run([*args, "--json"])
    captured = capsys.readouterr()
    return exit_code, json.loads(captured.out)


def _init_workspace(monkeypatch, tmp_path: Path, capsys) -> Path:
    _isolate_xdg(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    exit_code, payload = _json_call(
        capsys,
        "init",
        "--workspace",
        str(workspace),
        "--design",
        "cli-extended",
    )
    assert exit_code == 0
    assert payload["records"][0]["status"] == "success"
    return workspace


def _read_json(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_qor_triplet(workspace: Path, step_directory: str) -> None:
    analysis = workspace / step_directory / "analysis"
    analysis.mkdir(parents=True, exist_ok=True)
    generation = "test-generation"
    payloads = {
        "qor_metrics.json": {
            "schema_version": 3,
            "generation": generation,
            "metrics": [{"id": "rtl_file_count", "value": 4}],
        },
        "qor_summary.json": {
            "schema_version": 4,
            "generation": generation,
            "analysis_status": "valid",
            "quality_status": "pass",
            "score": {"label": "Preparation readiness", "value": 100},
            "gates": [],
        },
        "qor_hotspots.json": {
            "schema_version": 3,
            "generation": generation,
            "hotspots": [],
        },
    }
    for filename, payload in payloads.items():
        (analysis / filename).write_text(json.dumps(payload), encoding="utf-8")


def test_init_creates_project_config_and_rejects_existing_workspace(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)

    with (workspace / "ecc-fe.toml").open("rb") as stream:
        config = tomllib.load(stream)
    assert config["schema_version"] == 1
    assert config["design"]["name"] == "cli-extended"
    assert config["defaults"]["design.frequency_mhz"] == 100.0
    assert config["params"] == {}

    exit_code, payload = _json_call(capsys, "init", "--workspace", str(workspace))
    assert exit_code == 1
    assert payload["records"][0]["error"] == "workspace_already_exists"


def test_review_waivers_round_trip_and_reject_invalid_scope(tmp_path, capsys, monkeypatch):
    _isolate_xdg(monkeypatch, tmp_path)
    project = tmp_path / "project"
    rtl = tmp_path / "top.sv"
    rtl.write_text("module top; endmodule\n")
    assert _json_call(capsys, "init", str(project), "--kind", "rtl", "--top", "top", "--rtl", str(rtl))[0] == 0
    row = {"fingerprint": "a" * 64, "reason": '审核过 "clk" 的连接'}
    args = ("--project", str(project))
    assert _json_call(capsys, "param", "set", "review.waivers", json.dumps([row]), *args)[0] == 0
    config = project / "ecc-fe.toml"
    saved = config.read_text()
    assert tomllib.loads(saved)["params"]["review.waivers"] == [row]
    for invalid in ([row, row], [{**row, "reason": None}], [{**row, "expires": "2020-01-01"}]):
        assert _json_call(capsys, "param", "set", "review.waivers", json.dumps(invalid), *args)[0] != 0
        assert config.read_text() == saved
    assert _json_call(capsys, "run", "--to", "prepare", *args)[0] == 0
    assert _read_json(project / "runs/default/home/parameters.json")["review_waivers"] == [row]


def test_param_set_diff_and_unset_sync_workspace_and_reset_flow(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    flow_path = workspace / "home" / "flow.json"
    flow = _read_json(flow_path)
    flow["steps"][0]["state"] = "Success"
    flow_path.write_text(json.dumps(flow), encoding="utf-8")

    exit_code, payload = _json_call(
        capsys,
        "param",
        "set",
        "design.frequency_mhz",
        "150",
        "--workspace",
        str(workspace),
    )
    assert exit_code == 0
    assert payload["records"][0]["flow_reset"] is True
    parameters = _read_json(workspace / "home" / "parameters.json")
    assert parameters["Frequency max [MHz]"] == 150.0
    assert {item["state"] for item in _read_json(flow_path)["steps"]} == {"Unstart"}
    assert payload["records"][0]["source"] == "home/parameters.json"
    # The workspace is its own source: nothing is mirrored into ecc-fe.toml.
    with (workspace / "ecc-fe.toml").open("rb") as stream:
        config = tomllib.load(stream)
    assert config["params"] == {}

    exit_code, payload = _json_call(
        capsys, "param", "diff", "--workspace", str(workspace)
    )
    assert exit_code == 0
    assert payload["records"][0] == {
        "kind": "param_diff",
        "param": "design.frequency_mhz",
        "value": 150.0,
        "default": 100.0,
        "source": "workspace",
    }

    exit_code, payload = _json_call(
        capsys,
        "param",
        "unset",
        "design.frequency_mhz",
        "--workspace",
        str(workspace),
    )
    assert exit_code == 0
    assert payload["records"][0]["status"] == "unset"
    parameters = _read_json(workspace / "home" / "parameters.json")
    assert parameters["Frequency max [MHz]"] == 100.0
    with (workspace / "ecc-fe.toml").open("rb") as stream:
        config = tomllib.load(stream)
    assert config["params"] == {}

    exit_code, payload = _json_call(
        capsys, "param", "diff", "--workspace", str(workspace)
    )
    assert exit_code == 0
    assert payload["records"] == [{"kind": "param_diff", "diff_status": "clean"}]

    exit_code, payload = _json_call(
        capsys, "config", "--resolved", "--workspace", str(workspace)
    )
    assert exit_code == 0
    frequency = next(
        item
        for item in payload["records"]
        if item.get("param") == "design.frequency_mhz"
    )
    assert frequency["value"] == 100.0
    assert frequency["source"] == "default"


def test_param_list_types_validation_and_dash_prefixed_value(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)

    exit_code, payload = _json_call(
        capsys, "param", "list", "--workspace", str(workspace)
    )
    assert exit_code == 0
    assert {item["param"] for item in payload["records"]} == {
        "design.frequency_mhz",
        "design.sdc",
        "lint.profile",
        "lint.rules_off",
        "lint.waiver_files",
        "lint.baseline",
        "sim.case_jobs",
        "sim.dump_waveform",
        "sim.commit_trace",
        "sim.coverage",
        "sim.cases",
        "sim.compile_preset",
    }

    exit_code, payload = _json_call(
        capsys, "param", "list", "--all", "--workspace", str(workspace)
    )
    assert exit_code == 0
    assert len(payload["records"]) == 39
    waivers = next(item for item in payload["records"] if item["param"] == "review.waivers")
    assert waivers["advanced"] and waivers["default"] == [] and waivers["value"] == []
    for key in ("sim.cpu_fetch_ranges", "sim.cpu_data_ranges"):
        ranges = next(item for item in payload["records"] if item["param"] == key)
        assert ranges["advanced"] and ranges["default"] == []
    trace = next(item for item in payload["records"] if item["param"] == "sim.commit_trace")
    assert trace["default"] is False and trace["value"] is False
    for key, default in (("review.power", False), ("review.power_vcd", ""), ("review.power_scope", "")):
        param = next(item for item in payload["records"] if item["param"] == key)
        assert param["advanced"] and param["default"] == default
    timing = next(item for item in payload["records"] if item["param"] == "review.timing")
    assert timing["advanced"] and timing["default"] is False
    corners = next(item for item in payload["records"] if item["param"] == "review.timing_corners")
    assert corners["advanced"] and corners["default"] == []
    proof = next(item for item in payload["records"] if item["param"] == "review.equivalence")
    assert proof["advanced"] and proof["default"] is False
    library = next(item for item in payload["records"] if item["param"] == "review.liberty")
    assert library["advanced"] and library["default"] == ""
    buddy = next(item for item in payload["records"] if item["param"] == "review.rtl_buddy_cdc")
    assert buddy["default"] is True and buddy["value"] is True
    assert any(item["param"] == "review.sdc" for item in payload["records"])
    assert any(item["param"] == "review.sync_groups" for item in payload["records"])

    original = (workspace / "ecc-fe.toml").read_text(encoding="utf-8")
    exit_code, payload = _json_call(
        capsys,
        "param",
        "set",
        "design.frequency_mhz",
        "not-a-number",
        "--workspace",
        str(workspace),
    )
    assert exit_code == 2
    assert payload["records"][0]["error"] == "invalid_value"
    assert (workspace / "ecc-fe.toml").read_text(encoding="utf-8") == original

    exit_code, payload = _json_call(
        capsys,
        "param",
        "set",
        "sim.compile_opt_level",
        "--value=-O3",
        "--workspace",
        str(workspace),
    )
    assert exit_code == 0
    assert payload["records"][0]["value"] == "-O3"
    assert (
        _read_json(workspace / "home" / "parameters.json")["sim_compile_opt_level"]
        == "-O3"
    )

    exit_code, payload = _json_call(
        capsys,
        "param",
        "list",
        "--step",
        "unknown",
        "--workspace",
        str(workspace),
    )
    assert exit_code == 2
    assert payload["records"][0]["error"] == "unknown_step"


def test_buddy_uses_current_default_and_honors_explicit_disable(monkeypatch, tmp_path, capsys):
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    path = workspace / "ecc-fe.toml"
    key = "review.rtl_buddy_cdc"
    text = path.read_text().replace(f'"{key}" = true', f'"{key}" = false')
    path.write_text(text)
    args = ("--workspace", str(workspace))
    for operation, expected in (("show", True), ("set", False), ("unset", True)):
        if operation != "show":
            value = ["false"] if operation == "set" else []
            code, _ = _json_call(capsys, "param", operation, key, *value, *args)
            assert code == 0
        code, payload = _json_call(capsys, "param", "show", key, *args)
        assert code == 0
        assert payload["records"][0]["value"] is expected
        assert payload["records"][0]["default"] is True


def test_param_set_lazily_adds_config_to_legacy_workspace(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    config_path = workspace / "ecc-fe.toml"
    config_path.unlink()

    exit_code, _ = _json_call(capsys, "param", "list", "--workspace", str(workspace))
    assert exit_code == 0
    assert not config_path.exists()

    exit_code, payload = _json_call(
        capsys,
        "param",
        "set",
        "sim.compile_preset",
        "speed",
        "--workspace",
        str(workspace),
    )
    assert exit_code == 0
    assert payload["records"][0]["status"] == "set"
    assert config_path.is_file()


def test_param_set_stores_the_value_before_resetting_the_flow(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    config_path = workspace / "ecc-fe.toml"
    parameters_path = workspace / "home" / "parameters.json"
    original_config = config_path.read_bytes()

    def fail_reset(command, payload, *, base_dir):
        assert command == "reset-flow"
        return SimpleNamespace(response="failed", data={}, message=["reset failed"])

    monkeypatch.setattr(
        param_handlers.workspace_application, "execute_payload", fail_reset
    )

    exit_code, payload = _json_call(
        capsys,
        "param",
        "set",
        "design.frequency_mhz",
        "180",
        "--workspace",
        str(workspace),
    )
    assert exit_code == 1
    assert payload["records"][0]["error"] == "flow_reset_failed"
    # The change is kept, so the next run sees it and marks old results stale.
    assert _read_json(parameters_path)["Frequency max [MHz]"] == 180.0
    assert config_path.read_bytes() == original_config


def _recorded_commands(monkeypatch) -> list[str]:
    calls: list[str] = []

    def fake_execute(command, payload, *, base_dir):
        calls.append(command)
        return SimpleNamespace(response="success", data={}, message=[])

    monkeypatch.setattr(
        cli_commands.workspace_application, "execute_payload", fake_execute
    )
    return calls


def test_invalid_baseline_file_fails_doctor_but_not_a_workspace_run(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    config_path = workspace / "ecc-fe.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n[unexpected]\nvalue = 1\n",
        encoding="utf-8",
    )

    exit_code, payload = _json_call(capsys, "doctor", "--workspace", str(workspace))
    assert exit_code == 1
    config_check = next(
        item for item in payload["records"] if item.get("check") == "project_config"
    )
    assert config_check["status"] == "fail"
    assert config_check["required"] is True

    calls = _recorded_commands(monkeypatch)
    exit_code, payload = _json_call(capsys, "run", "--workspace", str(workspace))
    assert exit_code == 0
    assert calls == ["run-flow"]
    assert payload["records"][0]["config"] is None


def test_workspace_run_does_not_apply_values_from_ecc_fe_toml(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    config_path = workspace / "ecc-fe.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            "[params]\n", '[params]\n"design.frequency_mhz" = 175\n'
        ),
        encoding="utf-8",
    )
    parameters_path = workspace / "home" / "parameters.json"
    before = parameters_path.read_bytes()
    calls = _recorded_commands(monkeypatch)

    exit_code, payload = _json_call(capsys, "run", "--workspace", str(workspace))

    assert exit_code == 0
    assert calls == ["run-flow"]
    assert payload["records"][0]["config_changes"] == []
    assert parameters_path.read_bytes() == before


def test_workspace_run_keeps_values_written_by_another_client(
    monkeypatch, tmp_path, capsys
) -> None:
    """The desktop application and JSON-RPC write home/parameters.json directly."""
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    parameters_path = workspace / "home" / "parameters.json"
    parameters = _read_json(parameters_path)
    parameters["Frequency max [MHz]"] = 222.0
    parameters["sim_compile_preset"] = "speed"
    parameters_path.write_text(json.dumps(parameters), encoding="utf-8")
    before = parameters_path.read_bytes()
    calls = _recorded_commands(monkeypatch)

    exit_code, _ = _json_call(capsys, "run", "--workspace", str(workspace))
    assert exit_code == 0
    assert calls == ["run-flow"]
    assert parameters_path.read_bytes() == before

    exit_code, payload = _json_call(
        capsys, "param", "show", "design.frequency_mhz", "--workspace", str(workspace)
    )
    assert exit_code == 0
    assert payload["records"][0]["value"] == 222.0
    assert payload["records"][0]["default"] == 100.0
    assert payload["records"][0]["source"] == "workspace"

    exit_code, payload = _json_call(capsys, "param", "diff", "--workspace", str(workspace))
    assert {item["param"] for item in payload["records"]} == {
        "design.frequency_mhz",
        "sim.compile_preset",
    }


def test_param_set_clears_a_mirrored_override_left_by_an_older_ecc_fe(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    config_path = workspace / "ecc-fe.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            "[params]\n", '[params]\n"design.frequency_mhz" = 175.0\n'
        ),
        encoding="utf-8",
    )

    exit_code, payload = _json_call(
        capsys, "param", "list", "--workspace", str(workspace)
    )
    frequency = next(
        item for item in payload["records"] if item["param"] == "design.frequency_mhz"
    )
    assert frequency["value"] == 100.0
    assert frequency["source"] == "default"

    exit_code, _ = _json_call(
        capsys, "param", "set", "design.frequency_mhz", "140", "--workspace", str(workspace)
    )
    assert exit_code == 0
    with config_path.open("rb") as stream:
        assert tomllib.load(stream)["params"] == {}
    assert (
        _read_json(workspace / "home" / "parameters.json")["Frequency max [MHz]"] == 140.0
    )


def test_parameters_of_a_project_run_cannot_be_changed_through_workspace_mode(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    project = tmp_path / "project"
    assert _json_call(capsys, "init", str(project))[0] == 0
    _recorded_commands(monkeypatch)
    assert _json_call(capsys, "run", "--project", str(project))[0] == 0
    run_dir = project / "runs" / "default"
    before = (run_dir / "home" / "parameters.json").read_bytes()

    for arguments in (
        ("param", "set", "design.frequency_mhz", "175"),
        ("param", "unset", "design.frequency_mhz"),
    ):
        exit_code, payload = _json_call(capsys, *arguments, "--workspace", str(run_dir))
        assert exit_code == 2
        assert payload["records"][0]["error"] == "run_parameters_fixed"
        assert payload["records"][0]["project"] == str(project)

    assert (run_dir / "home" / "parameters.json").read_bytes() == before
    assert not (run_dir / "ecc-fe.toml").exists()


def test_catalog_commands_expose_and_validate_existing_contracts(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)

    exit_code, payload = _json_call(
        capsys, "catalog", "list", "--kind", "core", "--status", "experimental"
    )
    assert exit_code == 0
    assert any(item["id"] == "picorv32" for item in payload["records"])
    assert {item["catalog_kind"] for item in payload["records"]} == {"core"}
    assert all("data" not in item for item in payload["records"])

    exit_code, payload = _json_call(capsys, "catalog", "show", "picorv32")
    assert exit_code == 0
    assert payload["records"][0]["data"]["id"] == "picorv32"

    exit_code, payload = _json_call(capsys, "catalog", "check")
    assert exit_code == 0
    assert payload["records"][0]["status"] == "pass"

    exit_code, payload = _json_call(capsys, "catalog", "list", "--status", "unknown")
    assert exit_code == 2
    assert payload["records"][0]["error"] == "invalid_catalog_status"

    exit_code, payload = _json_call(
        capsys,
        "catalog",
        "validate",
        "--core-id",
        "picorv32",
        "--test-suite-id",
        "smoke",
    )
    assert exit_code == 0
    assert payload["records"][0]["status"] == "pass"

    exit_code, payload = _json_call(capsys, "catalog", "show", "does-not-exist")
    assert exit_code == 1
    assert payload["records"][0]["error"] == "catalog_entry_not_found"


def test_report_qor_aggregates_frontend_details_and_lists_files(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    detail_path = workspace / "prepare_fe" / "report" / "frontend_detail.json"
    detail_path.parent.mkdir(parents=True, exist_ok=True)
    detail_path.write_text(
        json.dumps({"summary": {"status": "Success", "source_files": 4}}),
        encoding="utf-8",
    )
    _write_qor_triplet(workspace, "prepare_fe")
    flow_path = workspace / "home" / "flow.json"
    flow = _read_json(flow_path)
    flow["steps"][0]["state"] = "Success"
    flow_path.write_text(json.dumps(flow), encoding="utf-8")
    output_path = tmp_path / "qor.json"

    exit_code, payload = _json_call(
        capsys,
        "report",
        "qor",
        "--workspace",
        str(workspace),
        "--output",
        str(output_path),
    )
    assert exit_code == 0
    record = payload["records"][0]
    assert record["status"] == "partial"
    assert record["steps"]["prepare"] == "success"
    assert record["summaries"]["prepare"]["source_files"] == 4
    assert record["qor"]["prepare"]["summary"]["quality_status"] == "pass"
    assert record["qor"]["prepare"]["summary"]["score"]["value"] == 100
    assert record["qor_generated_steps"] == 1
    assert record["path"] == str(output_path)
    assert _read_json(output_path)["kind"] == "frontend_qor"

    exit_code, payload = _json_call(
        capsys,
        "report",
        "files",
        "--step",
        "prepare",
        "--workspace",
        str(workspace),
    )
    assert exit_code == 0
    assert any(
        item["relative_path"] == "prepare_fe/report/frontend_detail.json"
        for item in payload["records"]
    )
    assert any(
        item["relative_path"] == "prepare_fe/analysis/qor_summary.json"
        and item["section"] == "analysis"
        for item in payload["records"]
    )

    assert cli_main.run(["report", "qor", "--workspace", str(workspace)]) == 0
    text = capsys.readouterr().out
    assert "prepare: success quality=pass score=100/100" in text
    assert '"metrics"' not in text

    exit_code, payload = _json_call(
        capsys,
        "report",
        "files",
        "--step",
        "unknown",
        "--workspace",
        str(workspace),
    )
    assert exit_code == 2
    assert payload["records"][0]["error"] == "unknown_step"


def test_qor_reports_tool_limits_beside_full_score(monkeypatch, tmp_path, capsys):
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    flow_path = workspace / "home" / "flow.json"
    flow = _read_json(flow_path)
    next(step for step in flow["steps"] if step["name"] == "review")["state"] = "Success"
    flow_path.write_text(json.dumps(flow))
    _write_qor_triplet(workspace, "review_fe")
    path = workspace / "review_fe" / "report" / "review.rpt"
    path.parent.mkdir(parents=True, exist_ok=True)
    summary = {
        "status": "tool_limited",
        "yosys_precheck": {"status": "success"},
        "clockcross": {"status": "unavailable", "reason": "Clockcross not found"},
        "rtl_buddy_cdc": {"status": "skipped", "reason": "rtl-buddy-cdc requires review.sdc"},
    }
    path.write_text(json.dumps({"summary": summary}))
    args = ["report", "qor", "--workspace", str(workspace)]
    assert cli_main.run(args) == 0
    text = capsys.readouterr().out
    assert "review: success quality=pass score=100/100" in text
    assert "review_scope: tool_limited" in text
    assert "ClockCross (CDC/RDC): unavailable" in text and "Clockcross not found" in text
    assert "rtl-buddy-cdc (advisory): skipped" in text and "requires review.sdc" in text
    assert f"ecc-fe doctor --step review --workspace {workspace}" in text
    code, payload = _json_call(capsys, *args)
    assert code == 0
    scope = payload["records"][0]["review_scope"]
    assert scope["checks"]["clockcross"] == summary["clockcross"]
    assert scope["doctor_cmd"] in text
    assert scope["outcomes"]["power"] == "unknown"  # legacy summary, no opt-out evidence

    summary.update({
        "status": "needs_attention",
        "clockcross": {"status": "completed", "blackbox_instances": 2, "constraint_status": "needs_review"},
        "rtl_buddy_cdc": {"status": "partial", "reason": "Unresolved clocks"},
    })
    path.write_text(json.dumps({"summary": summary}))
    assert cli_main.run(args) == 0
    text = capsys.readouterr().out
    assert "blackbox_instances=2" in text and "constraint_status=needs_review" in text
    assert "partial" in text and "Unresolved clocks" in text
    assert "doctor_cmd" not in text

    summary["rtl_buddy_cdc"] = {"status": "disabled"}
    summary.pop("clockcross")
    path.write_text(json.dumps({"summary": summary}))
    assert cli_main.run(args) == 0
    text = capsys.readouterr().out
    assert "review_scope: unknown" in text
    assert "ClockCross (CDC/RDC): unknown" in text
    assert "rtl-buddy-cdc (advisory): disabled" in text

    path.write_text("invalid")
    code, payload = _json_call(capsys, *args)
    assert code == 0
    assert payload["records"][0]["review_scope"]["status"] == "unknown"
    assert set(payload["records"][0]["review_scope"]["outcomes"].values()) == {"unknown"}


def test_qor_failed_review_keeps_native_results_and_explains_missing_sta(monkeypatch, tmp_path, capsys):
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    flow_path = workspace / "home" / "flow.json"
    flow = _read_json(flow_path)
    next(step for step in flow["steps"] if step["name"] == "review")["state"] = "Incomplete"
    flow_path.write_text(json.dumps(flow))
    path = workspace / "review_fe" / "report" / "review.rpt"
    path.parent.mkdir(parents=True, exist_ok=True)
    summary = {
        "status": "needs_attention",
        "yosys_precheck": {"status": "success"},
        "clockcross": {
            "status": "completed", "constraint_status": "checked",
            "ignored_constraint_notes": ["SDC: unrelated output delays were skipped"],
        },
        "rtl_buddy_cdc": {"status": "disabled"},
        "mapping": {"status": "complete", "area": 3.5},
        "equivalence": {"status": "proven"},
        "timing": {"status": "tool_error", "missing_tool": "sta", "reason": "sta missing"},
        "power": {"status": "not_run", "reason": "missing constraint"},
    }
    path.write_text(json.dumps({"summary": summary}))
    destination = tmp_path / "failed.json"
    assert cli_main.run(["report", "qor", "--workspace", str(workspace), "--output", str(destination)]) == 1
    scope = _read_json(destination)["review_scope"]
    assert scope["checks"]["timing"] == summary["timing"]
    assert scope["outcomes"]["timing"] == "unavailable"
    assert scope["outcomes"]["power"] == "skipped"
    assert scope["outcomes"]["equivalence"] == "passed"
    text = capsys.readouterr().out
    assert "area=3.5" in text and "sta missing" in text and "missing constraint" in text
    assert "SDC: unrelated output delays were skipped" in text
    assert scope["outcomes"]["clockcross"] == "passed"
    assert "outcome=unavailable" in text and scope["doctor_cmd"] in text


def test_report_qor_rejects_malformed_frontend_detail(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    detail_path = workspace / "review_fe" / "report" / "frontend_detail.json"
    detail_path.parent.mkdir(parents=True, exist_ok=True)
    detail_path.write_text("[]", encoding="utf-8")

    exit_code, payload = _json_call(
        capsys, "report", "qor", "--workspace", str(workspace)
    )
    assert exit_code == 1
    assert payload["records"][0]["kind"] == "frontend_qor"
    assert payload["records"][1]["error"] == "invalid_report"


def test_report_qor_returns_failure_for_failed_flow(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    flow_path = workspace / "home" / "flow.json"
    flow = _read_json(flow_path)
    flow["steps"][0]["state"] = "Incomplete"
    flow_path.write_text(json.dumps(flow), encoding="utf-8")

    exit_code, payload = _json_call(
        capsys, "report", "qor", "--workspace", str(workspace)
    )
    assert exit_code == 1
    assert payload["records"][0]["status"] == "failed"


def test_report_qor_rejects_incomplete_qor_triplet(
    monkeypatch, tmp_path, capsys
) -> None:
    workspace = _init_workspace(monkeypatch, tmp_path, capsys)
    analysis = workspace / "lint_verilator" / "analysis"
    analysis.mkdir(parents=True, exist_ok=True)
    (analysis / "qor_summary.json").write_text(
        json.dumps({"schema_version": 4, "generation": "partial"}),
        encoding="utf-8",
    )

    exit_code, payload = _json_call(
        capsys, "report", "qor", "--workspace", str(workspace)
    )
    assert exit_code == 1
    assert payload["records"][1]["error"] == "incomplete_qor_artifacts"
