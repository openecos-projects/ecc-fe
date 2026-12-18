"""A tool's variables come from its managed installation as a group, or not at all."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fecompiler.cli import main as cli_main
from fecompiler.resources import activate_managed_resources, required_tool_health_markers
from fecompiler.tools.slang.runner import _slang_cmd
from fecompiler.tools.verilator.command import verilator_cmd

_BINARIES = {
    "clockcross": "clockcross",
    "rtl-buddy-cdc": "rtl-buddy-cdc",
    "verilator": "verilator",
    "slang": "slang",
    "yosys": "yosys",
    "riscv-toolchain": "riscv64-unknown-elf-gcc",
}


def _managed(tmp_path: Path, *names: str) -> dict[str, Path]:
    """Install fake managed tools; return the root of each."""
    entries: dict[str, dict[str, object]] = {}
    roots: dict[str, Path] = {}
    for name in names:
        root = tmp_path / "tools" / name / "1"
        executable = root / "bin" / _BINARIES[name]
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\n", encoding="utf-8")
        executable.chmod(0o755)
        for relative, kind in required_tool_health_markers(name):
            marker = root / relative
            if kind == "directory":
                marker.mkdir(parents=True, exist_ok=True)
            elif not marker.exists():
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text("#!/bin/sh\n", encoding="utf-8")
                marker.chmod(0o755)
        entries[f"tool:{name}"] = {
            "type": "tool",
            "name": name,
            "version": "1",
            "path": str(root),
            "detected_executables": [str(executable)],
            "executable": str(executable),
            "active": True,
            "managed": True,
        }
        roots[name] = root.resolve()
    manifest = tmp_path / "state" / "ecos-studio" / "resources" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"schema_version": 3, "installed": entries}), encoding="utf-8")
    return roots


def _env(tmp_path: Path, **values: str) -> dict[str, str]:
    return {
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "PATH": "/usr/bin",
        **values,
    }


@pytest.mark.parametrize(("name", "step", "command"), [
    ("slang", "elab", _slang_cmd),
    ("verilator", "lint", verilator_cmd),
])
def test_doctor_checks_the_exact_runner_selection(tmp_path, monkeypatch, capsys, name, step, command):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    primary, alias = f"ECOS_{name.upper()}", name.upper()
    monkeypatch.delenv(primary, raising=False)
    for filename in ("bin/" + name, "selected tool"):
        path = tmp_path / filename
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\necho '{name} 11.0'\n")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))

    def doctor():
        code = cli_main.run(["doctor", "--step", step, "--json"])
        records = json.loads(capsys.readouterr().out)["records"]
        return code, next(r for r in records if r.get("check") == name)

    monkeypatch.setenv(alias, "./selected tool")
    code, check = doctor()
    assert code == 0 and check["path"] == command() == str(tmp_path / "selected tool")
    monkeypatch.setenv(primary, "./missing")
    code, check = doctor()
    assert code == 1 and check["status"] == "fail" and check["path"] is None
    assert primary in check["remediation"]
    assert command() == str(tmp_path / "missing")


def test_yosys_selection_is_explicit_and_matches_doctor(tmp_path, monkeypatch, capsys):
    from fecompiler.resources import tool_executable
    from fecompiler.tools.review.yosys_env import _yosys_resolution_report

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    directory = tmp_path / "bin"
    directory.mkdir()
    for name in ("yosys", "custom"):
        tool = directory / name
        tool.write_text("#!/bin/sh\necho 'Yosys 0.68'\n")
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory))
    monkeypatch.setenv("ECOS_YOSYS", str(directory / "yosys"))
    monkeypatch.setenv("YOSYS", "custom")
    assert tool_executable("yosys") == str(directory / "custom")
    for override in ("./missing", "custom"):
        (directory / "custom").chmod(0o644)
        monkeypatch.setenv("YOSYS", override)
        assert not tool_executable("yosys")
        assert not _yosys_resolution_report()[0]["executable"]
        assert cli_main.run(["doctor", "--step", "review", "--json"]) == 0
        check = next(r for r in json.loads(capsys.readouterr().out)["records"] if r.get("check") == "yosys")
        assert check["status"] == "attention" and check["path"] is None
        assert "YOSYS" in check["remediation"]


@pytest.mark.parametrize("output,code", [("Yosys 0.68", 1), ("wrapper 1.0", 0), ("", 0)])
def test_doctor_does_not_pass_failed_yosys_probe(tmp_path, monkeypatch, capsys, output, code):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    tool = tmp_path / "broken"
    tool.write_text(f"#!/bin/sh\necho '{output}'\nexit {code}\n")
    tool.chmod(0o755)
    monkeypatch.setenv("YOSYS", str(tool))
    assert cli_main.run(["doctor", "--step", "review", "--json"]) == 0
    check = next(r for r in json.loads(capsys.readouterr().out)["records"] if r.get("check") == "yosys")
    assert check["status"] == "attention" and check["error"] == "tool_version_unavailable"
    assert check["version"] is None


@pytest.mark.parametrize("step", ["review", "elab", "lint"])
def test_static_checks_do_not_probe_the_cpu_compiler(tmp_path, monkeypatch, capsys, step):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr("fecompiler.cli.commands.compiler_name", lambda env: pytest.fail("CPU probe"))
    cli_main.run(["doctor", "--step", step, "--json"])
    checks = {r.get("check") for r in json.loads(capsys.readouterr().out)["records"]}
    assert "riscv" not in checks and checks & {"yosys", "slang", "verilator"}


def test_cpu_doctor_uses_the_build_prefix_and_requires_companion_tools(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("RISCV_PREFIX", raising=False)

    def install(prefix, *names):
        for name in names:
            tool = tmp_path / f"{prefix}{name}"
            tool.write_text("#!/bin/sh\necho 'gcc 13.0'\n")
            tool.chmod(0o755)

    def check():
        cli_main.run(["doctor", "--step", "sim", "--json"])
        records = json.loads(capsys.readouterr().out)["records"]
        return next(item for item in records if item.get("check") == "riscv")

    install("riscv32-unknown-elf-", "gcc", "ld", "objcopy", "objdump")
    selected = check()
    assert selected["status"] == "pass"
    assert selected["path"] == str(tmp_path / "riscv32-unknown-elf-gcc")
    install("riscv64-unknown-elf-", "gcc", "ld", "objcopy", "objdump")
    monkeypatch.setenv("RISCV_PREFIX", "custom-")
    missing = check()
    assert missing["status"] == "fail" and "RISCV_PREFIX" in missing["remediation"]
    install("custom-", "gcc", "ld")
    partial = check()
    assert partial["status"] == "fail"
    assert set(partial["missing_tools"]) == {"custom-objdump", "custom-objcopy"}
    install("custom-", "objdump", "objcopy")
    complete = check()
    assert complete["status"] == "pass" and complete["path"] == str(tmp_path / "custom-gcc")

    monkeypatch.setattr("fecompiler.cli.commands._doctor_settings", lambda context: {"sim_program_names": ["add"]})
    monkeypatch.setenv("HEXDUMP_BIN", "chosen-hex")
    install("", "hexdump")
    missing_hex = check()
    assert missing_hex["status"] == "fail" and missing_hex["missing_tools"] == ["chosen-hex"]
    assert "HEXDUMP_BIN" in missing_hex["remediation"] and not missing_hex["remediation_cmd"]
    install("", "chosen-hex")
    assert check()["status"] == "pass"


# --- nothing chosen: the managed tool, completely ----------------------------


@pytest.mark.parametrize("name,variable", [
    ("clockcross", "ECOS_CLOCKCROSS"), ("rtl-buddy-cdc", "ECOS_RTL_BUDDY_CDC"),
])
def test_optional_checker_respects_an_explicit_path(tmp_path, name, variable) -> None:
    roots = _managed(tmp_path, name)
    env = _env(tmp_path)
    activate_managed_resources(env)
    assert env[variable] == str(roots[name] / "bin" / name)
    env = _env(tmp_path, **{variable: f"/opt/bin/{name}"})
    activate_managed_resources(env)
    assert env[variable] == f"/opt/bin/{name}"


def test_without_a_choice_the_managed_tools_are_used(tmp_path) -> None:
    roots = _managed(tmp_path, "verilator", "slang", "yosys", "riscv-toolchain")
    env = _env(tmp_path)

    activate_managed_resources(env)

    assert env["ECOS_VERILATOR"] == str(roots["verilator"] / "bin" / "verilator")
    assert env["VERILATOR_ROOT"] == str(roots["verilator"] / "share" / "verilator")
    assert env["ECOS_SLANG"] == str(roots["slang"] / "bin" / "slang")
    assert env["CHIPCOMPILER_OSS_CAD_DIR"] == env["ECOS_ELECTRON_OSS_CAD_DIR"] == str(roots["yosys"])
    assert env["RISCV"] == env["RISCV_TOOLCHAIN"] == str(roots["riscv-toolchain"])
    assert env["RISCV_PREFIX"] == str(roots["riscv-toolchain"] / "bin" / "riscv64-unknown-elf-")


def test_activating_twice_changes_nothing_the_second_time(tmp_path) -> None:
    _managed(tmp_path, "verilator", "slang", "yosys", "riscv-toolchain")
    env = _env(tmp_path)
    activate_managed_resources(env)
    first = dict(env)

    changed = activate_managed_resources(env)

    assert env == first
    assert changed == {}


# --- Verilator ----------------------------------------------------------------


@pytest.mark.parametrize("variable", ["ECOS_VERILATOR", "VERILATOR"])
def test_a_verilator_of_the_users_own_gets_no_managed_root(tmp_path, variable) -> None:
    _managed(tmp_path, "verilator")
    env = _env(tmp_path, **{variable: "/opt/verilator-5.2/bin/verilator"})

    activate_managed_resources(env)

    # The binary and the data directory must be of one installation.
    assert "VERILATOR_ROOT" not in env
    assert env[variable] == "/opt/verilator-5.2/bin/verilator"
    assert ("ECOS_VERILATOR" in env) == (variable == "ECOS_VERILATOR")


def test_a_verilator_root_of_the_users_own_keeps_the_managed_binary_out(tmp_path) -> None:
    _managed(tmp_path, "verilator")
    env = _env(tmp_path, VERILATOR_ROOT="/opt/verilator-5.2/share/verilator")

    activate_managed_resources(env)

    assert "ECOS_VERILATOR" not in env
    assert env["VERILATOR_ROOT"] == "/opt/verilator-5.2/share/verilator"


def test_naming_the_managed_verilator_explicitly_still_gets_its_root(tmp_path) -> None:
    roots = _managed(tmp_path, "verilator")
    link = tmp_path / "my-verilator"
    link.symlink_to(roots["verilator"] / "bin" / "verilator")
    env = _env(tmp_path, ECOS_VERILATOR=str(link))

    activate_managed_resources(env)

    assert env["VERILATOR_ROOT"] == str(roots["verilator"] / "share" / "verilator")
    assert env["ECOS_VERILATOR"] == str(link)


# --- the other tools ----------------------------------------------------------


def test_a_slang_named_by_the_plain_variable_is_not_overridden(tmp_path) -> None:
    _managed(tmp_path, "slang")
    env = _env(tmp_path, SLANG="/opt/slang/bin/slang")

    activate_managed_resources(env)

    # ECOS_SLANG is looked at first; setting it would hide the user's choice.
    assert "ECOS_SLANG" not in env


@pytest.mark.parametrize("variable", ["YOSYS", "ECOS_YOSYS", "ECOS_OSS_CAD_BIN", "ECOS_OSS_CAD_DIR"])
def test_a_yosys_of_the_users_own_gets_no_managed_suite_directory(tmp_path, variable) -> None:
    _managed(tmp_path, "yosys")
    env = _env(tmp_path, **{variable: "/opt/oss-cad/bin/yosys"})

    activate_managed_resources(env)

    assert "CHIPCOMPILER_OSS_CAD_DIR" not in env and "ECOS_ELECTRON_OSS_CAD_DIR" not in env


def test_one_suite_directory_of_the_users_own_keeps_the_other_unset(tmp_path) -> None:
    _managed(tmp_path, "yosys")
    env = _env(tmp_path, CHIPCOMPILER_OSS_CAD_DIR="/opt/oss-cad")

    activate_managed_resources(env)

    assert env["CHIPCOMPILER_OSS_CAD_DIR"] == "/opt/oss-cad"
    assert "ECOS_ELECTRON_OSS_CAD_DIR" not in env


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("RISCV_PREFIX", "/opt/riscv32/bin/riscv32-unknown-elf-"),
        ("RISCV", "/opt/riscv32"),
        ("RISCV_TOOLCHAIN", "/opt/riscv32"),
    ],
)
def test_a_toolchain_of_the_users_own_is_not_mixed_with_the_managed_one(tmp_path, variable, value) -> None:
    _managed(tmp_path, "riscv-toolchain")
    env = _env(tmp_path, **{variable: value})

    activate_managed_resources(env)

    assert {name: env.get(name) for name in ("RISCV", "RISCV_TOOLCHAIN", "RISCV_PREFIX")} == {
        "RISCV": None,
        "RISCV_TOOLCHAIN": None,
        "RISCV_PREFIX": None,
        variable: value,
    }


def test_a_choice_for_one_tool_does_not_affect_the_others(tmp_path) -> None:
    roots = _managed(tmp_path, "verilator", "slang")
    env = _env(tmp_path, VERILATOR="/opt/verilator/bin/verilator")

    activate_managed_resources(env)

    assert "VERILATOR_ROOT" not in env
    assert env["ECOS_SLANG"] == str(roots["slang"] / "bin" / "slang")


def test_sim_doctor_checks_verilators_configured_compiler_and_make(tmp_path, monkeypatch, capsys):
    roots = _managed(tmp_path, "verilator")
    config = roots["verilator"] / "share/verilator/include/verilated.mk"
    config.write_text("CXX = chosen-cxx\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("ECOS_VERILATOR", str(roots["verilator"] / "bin/verilator"))
    monkeypatch.setenv("VERILATOR_ROOT", str(config.parent.parent))
    for key in ("VERILATOR", "MAKE", "MAKEFLAGS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CXX", "c++")
    for name in ("c++", "chosen-cxx", "override-cxx", "make", "override-make"):
        binary = tmp_path / name
        binary.write_text("#!/bin/sh\necho 'version 1.0'\n")
        binary.chmod(0o755)

    def check():
        cli_main.run(["doctor", "--step", "sim", "--json"])
        return {r["check"]: r for r in json.loads(capsys.readouterr().out)["records"] if "check" in r}

    assert check()["cxx"]["path"] == str(tmp_path / "chosen-cxx")
    (tmp_path / "chosen-cxx").unlink()
    missing = check()["cxx"]
    assert missing["status"] == "fail" and "chosen-cxx" in missing["remediation"]
    monkeypatch.setenv("MAKEFLAGS", "-j2 CXX=override-cxx")
    monkeypatch.setenv("MAKE", "override-make")
    selected = check()
    assert selected["cxx"]["path"] == str(tmp_path / "override-cxx")
    assert selected["make"]["path"] == str(tmp_path / "override-make")


def test_managed_tools_stay_on_path_behind_an_explicit_choice(tmp_path) -> None:
    roots = _managed(tmp_path, "verilator")
    env = _env(tmp_path, ECOS_VERILATOR="/opt/verilator/bin/verilator")

    activate_managed_resources(env)

    # PATH is only where tools are found when nothing names them.
    assert env["PATH"].split(os.pathsep) == [str(roots["verilator"] / "bin"), "/usr/bin"]
