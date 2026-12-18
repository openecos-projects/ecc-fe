from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fecompiler import resources
from fecompiler.resources import (
    activate_managed_resources,
    resource_roots,
    tool_entry_health,
)


def _write_manifest(state_home: Path, entries: dict[str, dict[str, object]]) -> None:
    path = state_home / "ecos-studio" / "resources" / "manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"schema_version": 3, "installed": entries}), encoding="utf-8"
    )


def _tool_entry(
    name: str, root: Path, executable: Path | None = None
) -> dict[str, object]:
    return {
        "type": "tool",
        "name": name,
        "version": "1",
        "path": str(root),
        "sha256": "0" * 64,
        "detected_executables": [str(executable)] if executable else [],
        "executable": str(executable or ""),
        "active": True,
        "managed": True,
    }


def test_activate_managed_resources_reads_desktop_manifest(
    tmp_path, monkeypatch
) -> None:
    state_home = tmp_path / "state"
    slang_root = tmp_path / "tools" / "slang" / "1"
    slang = slang_root / "bin" / "slang"
    slang.parent.mkdir(parents=True)
    slang.write_text("#!/bin/sh\n", encoding="utf-8")
    slang.chmod(0o755)
    example_root = tmp_path / "tools" / "ecc-fe-examples" / "1"
    example_dir = example_root / "examples" / "ysyx_00000000"
    (example_dir / "rtl").mkdir(parents=True)
    (example_dir / "filelist.cpu.f").write_text("", encoding="utf-8")
    (example_dir / "rtl" / "ysyx_00000000.sv").write_text("", encoding="utf-8")
    (example_dir / "rtl" / "ysyx_00000000_difftest.sv").write_text("", encoding="utf-8")
    _write_manifest(
        state_home,
        {
            "tool:slang": _tool_entry("slang", slang_root, slang),
            "tool:ecc-fe-examples": _tool_entry("ecc-fe-examples", example_root),
        },
    )
    env = {
        "XDG_STATE_HOME": str(state_home),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "PATH": "/usr/bin",
    }

    changed = activate_managed_resources(env)

    assert env["ECOS_SLANG"] == str(slang.resolve())
    assert env["PATH"].split(os.pathsep)[0] == str(slang.parent.resolve())
    assert env["ECOS_FE_RESOURCE_ROOTS"] == str(example_root.resolve())
    assert changed["ECOS_SLANG"] == str(slang.resolve())


def test_explicit_tool_environment_has_priority(tmp_path) -> None:
    env = {
        "XDG_STATE_HOME": str(tmp_path / "missing-state"),
        "ECOS_SLANG": "/explicit/slang",
        "PATH": "/usr/bin",
    }

    activate_managed_resources(env)

    assert env["ECOS_SLANG"] == "/explicit/slang"


@pytest.mark.parametrize("layout", ["bin/slang", "slang"])
@pytest.mark.parametrize("bundle_first", [False, True])
def test_dedicated_slang_precedes_bundled_copy(tmp_path, layout, bundle_first):
    dedicated = tmp_path / "slang"
    bundle = tmp_path / "yosys"
    for executable in (dedicated / layout, bundle / "bin/yosys", bundle / "bin/slang"):
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_text("#!/bin/sh\n")
        executable.chmod(0o755)
    slang = _tool_entry("slang", dedicated, Path(layout))
    yosys = _tool_entry("yosys", bundle, bundle / "bin/yosys")
    entries = [slang, yosys] if not bundle_first else [yosys, slang]
    _write_manifest(tmp_path, {f"tool:{entry['name']}": entry for entry in entries})
    env = {"XDG_STATE_HOME": str(tmp_path)}
    assert tool_entry_health(slang)["status"] == "ok"
    activate_managed_resources(env)
    assert env["ECOS_SLANG"] == str(dedicated / layout)
    assert env["PATH"].split(os.pathsep)[0] == str((dedicated / layout).parent)

    (dedicated / layout).chmod(0o644)
    assert tool_entry_health(slang)["status"] == "invalid"
    fallback = {"XDG_STATE_HOME": str(tmp_path)}
    activate_managed_resources(fallback)
    assert fallback["ECOS_SLANG"] == str(bundle / "bin/slang")


@pytest.mark.parametrize("layout", ["bin/slang", "slang"])
@pytest.mark.parametrize("old_exists", [True, False])
def test_relocated_install_uses_the_checked_root(tmp_path, layout, old_exists):
    root = tmp_path / "new installation"
    old = tmp_path / "old" / layout
    for binary in (root / layout, old):
        if binary == old and not old_exists:
            continue
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o755)
    entry = _tool_entry("slang", root, old)
    _write_manifest(tmp_path, {"tool:slang": entry})
    env = {"XDG_STATE_HOME": str(tmp_path)}

    assert tool_entry_health(entry)["status"] == "ok"
    activate_managed_resources(env)
    assert env["ECOS_SLANG"] == str(root / layout)
    assert env["PATH"] == str((root / layout).parent)


@pytest.mark.parametrize("managed", [True, False])
def test_only_manual_entries_accept_external_tool_hints(tmp_path, managed):
    root = tmp_path / "suite"
    (root / "bin").mkdir(parents=True)
    (root / "bin/yosys").touch(mode=0o755)
    old = tmp_path / "old/bin/slang"
    old.parent.mkdir(parents=True)
    old.touch(mode=0o755)
    entry = _tool_entry("yosys", root, root / "bin/yosys")
    entry.update(managed=managed, detected_executables=["../old/bin/slang"])
    _write_manifest(tmp_path, {"tool:yosys": entry})
    env = {"XDG_STATE_HOME": str(tmp_path)}
    activate_managed_resources(env)
    assert env.get("ECOS_SLANG") == (None if managed else str(old))


@pytest.mark.parametrize("path", ["", "  ", None])
def test_empty_resource_root_does_not_search_the_working_directory(tmp_path, monkeypatch, path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/slang").touch(mode=0o755)
    entry = {**_tool_entry("slang", tmp_path), "path": path}
    _write_manifest(tmp_path, {"tool:slang": entry})
    env = {"XDG_STATE_HOME": str(tmp_path)}
    activate_managed_resources(env)
    assert tool_entry_health(entry)["status"] == "missing"
    assert "ECOS_SLANG" not in env and "PATH" not in env


def test_resource_id_supplies_missing_name_for_health_checks(tmp_path):
    root = tmp_path / "broken"
    (root / "bin").mkdir(parents=True)
    (root / "bin/verilator").touch(mode=0o755)
    entry = _tool_entry("verilator", root)
    del entry["name"]
    _write_manifest(tmp_path, {"tool:verilator": entry})
    env = {"XDG_STATE_HOME": str(tmp_path)}
    activate_managed_resources(env)
    assert "ECOS_VERILATOR" not in env and "PATH" not in env


def test_resource_roots_preserve_explicit_order(monkeypatch, tmp_path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv(
        "ECOS_FE_RESOURCE_ROOTS", os.pathsep.join((str(first), str(second)))
    )
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)

    assert resource_roots() == [first.resolve(), second.resolve()]


def test_frozen_runtime_discovers_sibling_fecompiler_directory(
    monkeypatch, tmp_path
) -> None:
    runtime = tmp_path / "ecc-fe" / "latest"
    binary = runtime / "bin" / "ecc-fe"
    binary.parent.mkdir(parents=True)
    binary.touch()
    (runtime / "fecompiler").mkdir()
    monkeypatch.setattr(resources.sys, "frozen", True, raising=False)
    monkeypatch.setattr(resources.sys, "executable", str(binary))
    monkeypatch.delenv("ECOS_FE_COMPILER_ROOT", raising=False)
    env = {
        "XDG_STATE_HOME": str(tmp_path / "missing-state"),
        "PATH": "/usr/bin",
    }

    changed = activate_managed_resources(env)

    assert resources.frontend_repo_root() == runtime.resolve()
    assert env["ECOS_FE_COMPILER_ROOT"] == str(runtime.resolve())
    assert changed["ECOS_FE_COMPILER_ROOT"] == str(runtime.resolve())


@pytest.mark.parametrize("name", ["slang", "yosys", "clockcross", "rtl-buddy-cdc"])
def test_executable_tools_require_their_named_binary(tmp_path, name: str) -> None:
    root = tmp_path / name
    root.mkdir()

    health = tool_entry_health(_tool_entry(name, root))

    assert health["status"] == "invalid"
    assert health["missing_markers"] == [f"bin/{name}"]
