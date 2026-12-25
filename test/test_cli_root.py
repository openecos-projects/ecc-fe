from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from fecompiler.catalog.registry import catalog_payload
from fecompiler.cli import commands as cli_commands
from fecompiler.cli import main as cli_main
from fecompiler.resources import empty_resource_manifest, resource_manifest_path


def _isolate_xdg(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)


def _split_runtime(monkeypatch, tmp_path):
    """A release runtime ships adapters, but no thirdparty trees."""
    _isolate_xdg(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    root = Path(__file__).resolve().parents[1] / "fecompiler"
    runtime = tmp_path / "runtime"
    shutil.copytree(root / "adapters", runtime / "fecompiler/adapters")
    monkeypatch.setenv("ECOS_FE_COMPILER_ROOT", str(runtime))
    return root / "thirdparty"


def _cli_json(capsys, *args):
    result = cli_main.run([*args, "--json"])
    return result, json.loads(capsys.readouterr().out)["records"]


def test_generic_checks_do_not_depend_on_cpu_catalog(monkeypatch, tmp_path, capsys):
    _split_runtime(monkeypatch, tmp_path)
    (tmp_path / "unit.v").write_text("module unit(input a, output y); assign y=a; endmodule\n")
    assert _cli_json(capsys, "init", "rtl", "--kind", "rtl", "--top", "unit", "--rtl", "unit.v")[0] == 0
    for args in (("doctor", "--project", "rtl"), ("check", "--project", "rtl"), ("doctor",)):
        code, records = _cli_json(capsys, *args, "--step", "prepare")
        assert code == 0, records
        assert not any(r.get("check") == "frontend_catalog" for r in records)
    code, records = _cli_json(capsys, "catalog", "check")
    assert code == 1
    assert {r["entry_type"] for r in records[1:]} == {"cpu", "soc"}


def test_custom_cpu_checks_only_its_own_rtl_and_selected_soc(monkeypatch, tmp_path, capsys):
    thirdparty = _split_runtime(monkeypatch, tmp_path)
    (tmp_path / "top.sv").write_text(_custom_cpu_source())
    (tmp_path / "cpu.f").write_text("top.sv\n")
    assert _cli_json(capsys, "init", "cpu", "--cpu-filelist", "cpu.f", "--cpu-top-module", "top")[0] == 0
    params = tmp_path / "cpu/.ecc-fe/template/home/parameters.json"
    original = params.read_bytes()

    def catalog_check(step):
        code, records = _cli_json(capsys, "check", "--project", "cpu", "--step", step)
        return code, next(r for r in records if r.get("check") == "frontend_catalog")

    assert catalog_check("prepare")[0] == 0
    unavailable = catalog_check("elab")[1]
    assert unavailable["status"] == "fail"
    assert unavailable["remediation_cmd"] == "ecc-fe resource install ecc-fe-soc-ysyx-am"
    monkeypatch.setenv("ECOS_FE_SOC_ROOT", str(thirdparty / "SoC"))
    record = catalog_check("elab")[1]
    assert record["status"] == "pass", record
    assert record["counts"]["cpu_total"] == record["counts"]["soc_total"] == 1
    assert params.read_bytes() == original
    (tmp_path / "cpu.f").write_text("lost-user-rtl.sv\n")
    code, record = catalog_check("prepare")
    assert code == 1 and "lost-user-rtl.sv" in record["error"]
    assert not record.get("missing_resources") and not record.get("remediation_cmd")


def test_builtin_cpu_checks_ignore_unselected_cores(monkeypatch, tmp_path, capsys):
    thirdparty = _split_runtime(monkeypatch, tmp_path)
    monkeypatch.setenv("ECOS_FE_SOC_ROOT", str(thirdparty / "SoC"))
    assert _cli_json(capsys, "init", "--workspace", "cpu", "--core-id", "picorv32")[0] == 0
    args = ("doctor", "--workspace", "cpu", "--step", "prepare")
    code, records = _cli_json(capsys, *args)
    record = next(r for r in records if r.get("check") == "frontend_catalog")
    assert code == 1 and "picorv32.v" in record["error"]
    assert record["remediation_cmd"] == "ecc-fe resource install ecc-fe-cpu-rtl"
    selected = tmp_path / "partial/thirdparty/picorv32"
    selected.mkdir(parents=True)
    shutil.copy(thirdparty / "picorv32/picorv32.v", selected)
    monkeypatch.setenv("ECOS_FE_RESOURCE_ROOTS", str(tmp_path / "partial"))
    code, records = _cli_json(capsys, *args)
    assert code == 0, records
    assert _cli_json(capsys, "catalog", "check")[0] == 1
    assert _cli_json(capsys, "catalog", "validate", "--core-id", "picorv32")[0] == 0


def test_cli_reports_split_resources_without_blocking_offline_creation(monkeypatch, tmp_path, capsys):
    thirdparty = _split_runtime(monkeypatch, tmp_path)
    monkeypatch.setenv("ECC_FE_PROGRAM", "ecc fe")
    cpu, soc = "ecc-fe-cpu-rtl", "ecc-fe-soc-ysyx-am"
    code, records = _cli_json(capsys, "catalog", "check")
    assert code == 1 and records[0]["missing_resources"] == [cpu, soc]
    assert records[0]["remediation_cmds"] == [f"ecc fe resource install {key}" for key in (cpu, soc)]
    for args in (("offline",), ("--workspace", "direct")):
        code, records = _cli_json(capsys, "init", *args, "--core-id", "picorv32")
        assert code == 0
        warnings = [r for r in records if r["kind"] == "init_issue" and r["severity"] == "warning"]
        assert [r["remediation_cmd"] for r in warnings] == [
            f"ecc fe resource install {key}" for key in (cpu, soc)
        ]

    args = ("catalog", "validate", "--core-id", "picorv32")
    code, records = _cli_json(capsys, *args)
    assert code == 1 and records[0]["status"] == "fail"
    assert records[0]["missing_resources"] == [cpu, soc]
    assert "can run" not in records[0]["summary"]
    monkeypatch.setenv("ECOS_FE_SOC_ROOT", str(thirdparty / "SoC"))
    code, records = _cli_json(capsys, *args)
    assert code == 1 and records[0]["missing_resources"] == [cpu]
    assert records[0]["remediation_cmd"] == "ecc fe resource install ecc-fe-cpu-rtl"
    monkeypatch.setenv("ECOS_FE_RESOURCE_ROOTS", str(thirdparty))
    code, records = _cli_json(capsys, *args)
    assert code == 0 and records[0]["status"] == "pass"
    assert not records[0].get("missing_resources")
    assert _cli_json(capsys, "check", "--project", "offline", "--step", "prepare")[0] == 0


@pytest.mark.parametrize("offline", [True, False])
def test_difftest_diagnostics_follow_late_resource_installation(monkeypatch, tmp_path, capsys, offline):
    thirdparty = _split_runtime(monkeypatch, tmp_path)
    soc = tmp_path / "soc"
    shutil.copytree(thirdparty / "SoC", soc, ignore=shutil.ignore_patterns("tools", ".git"))
    cpu = thirdparty.parents[1] / "examples/ysyx_00000000"
    if not offline:
        monkeypatch.setenv("ECOS_FE_SOC_ROOT", str(soc))
    code, records = _cli_json(
        capsys, "init", "project", "--cpu-filelist", str(cpu / "filelist.cpu.f"), "--cpu-top-module", cpu.name,
    )
    assert code == 0, records
    params = tmp_path / "project/.ecc-fe/template/home/parameters.json"
    original = params.read_bytes()
    assert ("--diff" in json.loads(original)["sim_run_args"]) == (not offline)
    monkeypatch.setenv("ECOS_FE_SOC_ROOT", str(soc))

    def reference(command):
        _, records = _cli_json(capsys, command, "--project", "project", "--step", "sim")
        return next(r for r in records if r.get("check") == "difftest.reference")

    missing = reference("check")
    assert missing["status"] == "fail"
    assert missing["remediation_cmd"] == "ecc-fe resource install ecc-fe-difftest-ref"
    ref = tmp_path / "reference/tools/riscv32-spike-so"
    ref.parent.mkdir(parents=True)
    ref.symlink_to(thirdparty / "SoC/tools/riscv32-spike-so")
    monkeypatch.setenv("ECOS_FE_RESOURCE_ROOTS", str(ref.parent.parent))
    installed = reference("doctor")
    assert installed["status"] == "pass" and Path(installed["path"]).samefile(ref)
    assert params.read_bytes() == original


def _custom_cpu_source(module_name: str = "top") -> str:
    core = next(
        item for item in catalog_payload()["cores"] if item["id"] == "custom-filelist"
    )
    ports = []
    for port in core["required_cpu_top_port_contract"]:
        width = int(port["width"])
        packed = f" [{width - 1}:0]" if width > 1 else ""
        ports.append(f"  {port['direction']}{packed} {port['name']}")
    return f"module {module_name}(\n" + ",\n".join(ports) + "\n);\nendmodule\n"


def test_root_version_json_matches_ecc_schema(monkeypatch, tmp_path, capsys) -> None:
    _isolate_xdg(monkeypatch, tmp_path)

    exit_code = cli_main.run(["version", "--json"])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert payload["runtime"] == "ECC-FE CLI"
    assert "ecc_fe" in payload
    assert "review.timing" in payload["review_targets"]
    assert Path(payload["runtime_path"]).is_absolute()


def test_init_defaults_to_runnable_catalog_core(monkeypatch, tmp_path, capsys) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"

    exit_code = cli_main.run(
        [
            "init",
            "--workspace",
            str(workspace),
            "--design",
            "smoke",
            "--json",
        ]
    )

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["records"][0]["status"] == "success"
    parameters = json.loads((workspace / "home" / "parameters.json").read_text())
    assert parameters["frontend_core_id"] == "picorv32"


def test_init_rtl_selects_custom_core_and_materializes_cpu_source(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    rtl = tmp_path / "top.sv"
    rtl.write_text(_custom_cpu_source(), encoding="utf-8")

    exit_code = cli_main.run(
        [
            "init",
            "--workspace",
            str(workspace),
            "--rtl",
            str(rtl),
            "--top",
            "top",
            "--json",
        ]
    )

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["records"][0]["status"] == "success"
    parameters = json.loads((workspace / "home" / "parameters.json").read_text())
    assert parameters["frontend_core_id"] == "custom-filelist"
    filelist = Path(parameters["cpu_filelist"])
    assert filelist.name == ".cpu_sources.f"
    assert str(rtl.resolve()) in filelist.read_text(encoding="utf-8")


def test_status_reports_stable_step_records(monkeypatch, tmp_path, capsys) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    assert cli_main.run(["init", "--workspace", str(workspace), "--json"]) == 0
    capsys.readouterr()

    exit_code = cli_main.run(["status", "--workspace", str(workspace), "--jsonl"])

    assert exit_code == 0
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records[0]["kind"] == "workspace"
    assert [record["step"] for record in records[1:]] == [
        "prepare",
        "review",
        "elab",
        "lint",
        "sim",
    ]


def test_removed_direct_form_points_to_the_project_commands(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)

    exit_code = cli_main.run(["--design", "legacy", "--top", "top", "--rtl", "a.v"])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    assert "has been removed" in captured.err
    assert "ecc-fe init <dir> --design <name>" in captured.err


def test_init_design_option_is_not_treated_as_the_removed_form(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)

    assert (
        cli_main.run(
            [
                "init",
                "--workspace",
                str(tmp_path / "workspace"),
                "--design",
                "new-cli",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["records"][0]["status"] == "success"


def test_init_passes_an_explicit_cpu_top_module_for_filelists_and_rtl() -> None:
    from fecompiler.cli.core.inputs import InitInput
    from fecompiler.cli.core.types import OutputMode

    def request(**fields: object) -> dict[str, object]:
        prepared = cli_commands._init_request(
            InitInput(workspace=None, output_mode=OutputMode.JSON, **fields),
            "/destination",
            default_design="demo",
        )
        assert isinstance(prepared, tuple), prepared
        return prepared[0]

    assert "cpu_top_module" not in request(cpu_filelist="cpu.f")
    assert request(cpu_filelist="cpu.f", cpu_top_module="my_cpu")[
        "cpu_top_module"
    ] == "my_cpu"
    assert request(rtl=("cpu.v",), top="core")["cpu_top_module"] == "core"
    assert request(rtl=("cpu.v",), top="core", cpu_top_module="my_cpu")[
        "cpu_top_module"
    ] == "my_cpu"


def test_resource_env_default_output_is_directly_evaluable(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)

    assert cli_main.run(["resource", "env", "--shell", "zsh"]) == 0

    output = capsys.readouterr().out
    assert output.startswith("export ")
    assert all(line.startswith("export ") for line in output.splitlines())
    assert "[resource.env]" not in output


def test_invalid_root_option_returns_usage_exit_without_traceback(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)

    assert cli_main.run(["status", "--does-not-exist"]) == 2

    captured = capsys.readouterr()
    assert "No such option" in captured.err
    assert "Traceback" not in captured.err


def test_required_install_rejects_specific_version_before_registry_access(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)

    assert (
        cli_main.run(
            [
                "resource",
                "install",
                "--required",
                "--version",
                "1",
                "--json",
            ]
        )
        == 2
    )

    payload = json.loads(capsys.readouterr().out)
    assert payload["records"][0]["error"] == "invalid_resource_selection"
    assert payload["records"][0]["reason"] == (
        "--version cannot be combined with --required"
    )


def test_resource_status_reports_missing_required_resource_after_partial_install(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    slang_root = tmp_path / "data" / "ecos-studio" / "tools" / "slang" / "1"
    slang = slang_root / "bin" / "slang"
    slang.parent.mkdir(parents=True)
    slang.write_text("#!/bin/sh\n", encoding="utf-8")
    slang.chmod(0o755)
    manifest = empty_resource_manifest()
    manifest["required_resources"] = ["tool:slang", "tool:riscv-toolchain"]
    manifest["installed"] = {
        "tool:slang": {
            "type": "tool",
            "name": "slang",
            "version": "1",
            "path": str(slang_root),
            "active": True,
            "managed": True,
        }
    }
    manifest_path = resource_manifest_path()
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert cli_main.run(["resource", "status", "--json"]) == 1

    records = json.loads(capsys.readouterr().out)["records"]
    installed, missing = records
    assert installed["resource_id"] == "tool:slang"
    assert installed["status"] == "ok"
    assert installed["required"] is True
    assert missing == {
        "kind": "resource_status",
        "resource_id": "tool:riscv-toolchain",
        "status": "missing",
        "required": True,
        "version": None,
        "active": False,
        "managed": True,
        "path": None,
        "missing_markers": [],
        "remediation_cmd": "ecc-fe resource install riscv-toolchain",
    }


def test_resource_status_fails_when_required_resource_is_inactive(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    slang_root = tmp_path / "data" / "ecos-studio" / "tools" / "slang" / "1"
    slang = slang_root / "bin" / "slang"
    slang.parent.mkdir(parents=True)
    slang.write_text("#!/bin/sh\n", encoding="utf-8")
    slang.chmod(0o755)
    manifest = empty_resource_manifest()
    manifest["required_resources"] = ["tool:slang"]
    manifest["installed"] = {
        "tool:slang": {
            "type": "tool",
            "name": "slang",
            "version": "1",
            "path": str(slang_root),
            "active": False,
            "managed": True,
        }
    }
    manifest_path = resource_manifest_path()
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert cli_main.run(["resource", "status", "--json"]) == 1

    record = json.loads(capsys.readouterr().out)["records"][0]
    assert record["resource_id"] == "tool:slang"
    assert record["status"] == "inactive"
    assert record["active"] is False


def test_log_reads_only_a_bounded_tail(monkeypatch, tmp_path, capsys) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    assert cli_main.run(["init", "--workspace", str(workspace), "--json"]) == 0
    capsys.readouterr()
    log_path = workspace / "log" / "log.txt"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("wb") as stream:
        stream.seek(cli_commands._LOG_TAIL_MAX_BYTES + 1024)
        stream.write(b"discarded\nlast-one\nlast-two\n")
    original_read_text = Path.read_text

    def reject_complete_log_read(path, *args, **kwargs):
        if path == log_path:
            raise AssertionError("log command loaded the complete file")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(
        Path,
        "read_text",
        reject_complete_log_read,
    )

    assert (
        cli_main.run(["log", "--workspace", str(workspace), "--lines", "2", "--json"])
        == 0
    )

    record = json.loads(capsys.readouterr().out)["records"][0]
    assert record["content"] == "last-one\nlast-two"


def test_doctor_uses_actionable_tool_specific_remediation(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    # Simulate absent tools even when an earlier CLI call discovered the host suite.
    for key in (
        "VERILATOR", "ECOS_VERILATOR", "VERILATOR_ROOT", "MAKEFLAGS", "RISCV_PREFIX",
        "YOSYS", "ECOS_YOSYS", "ECOS_OSS_CAD_BIN", "CHIPCOMPILER_OSS_CAD_DIR",
        "ECOS_ELECTRON_OSS_CAD_DIR", "ECOS_OSS_CAD_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(cli_commands, "_find_executable", lambda candidates: None)

    assert cli_main.run(["doctor", "--json"]) == 1

    records = json.loads(capsys.readouterr().out)["records"]
    checks = {record.get("check"): record for record in records}
    assert checks["yosys"]["required"] is False
    assert checks["yosys"]["remediation_cmd"] == "ecc-fe resource install yosys"
    assert checks["riscv"]["remediation_cmd"] == (
        "ecc-fe resource install riscv-toolchain"
    )
    assert checks["cxx"]["remediation"] == (
        "Install a host C++ compiler and ensure c++ is on PATH."
    )
    assert checks["cxx"]["remediation_cmd"] is None


def test_existing_non_workspace_directory_is_rejected(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)

    assert cli_main.run(["status", "--workspace", str(tmp_path), "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["records"][0]["error"] == "workspace_not_found"


def test_run_does_not_mutate_existing_non_workspace_directory(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolate_xdg(monkeypatch, tmp_path)

    assert cli_main.run(["run", "--workspace", str(tmp_path), "--json"]) == 1

    capsys.readouterr()
    assert not (tmp_path / "home").exists()
    assert not (tmp_path / "prepare_fe").exists()


def test_status_rejects_malformed_workspace_json(monkeypatch, tmp_path, capsys) -> None:
    _isolate_xdg(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    assert cli_main.run(["init", "--workspace", str(workspace), "--json"]) == 0
    capsys.readouterr()
    (workspace / "home" / "flow.json").write_text("{", encoding="utf-8")

    assert cli_main.run(["status", "--workspace", str(workspace), "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["records"][0]["error"] == "workspace_unreadable"
    assert "Expecting property name" in payload["records"][0]["message"]
