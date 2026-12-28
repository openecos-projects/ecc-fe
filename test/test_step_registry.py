from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

import fecompiler
from fecompiler.allflow.profile import CPU_CORE, GENERIC_RTL, flow_steps_for
from fecompiler.allflow.steps import (
    find_step_definition,
    is_step,
    step_definition,
    step_definitions,
    step_directory,
    step_directory_suffixes,
    step_names,
)
from fecompiler.analysis import qor
from fecompiler.cli import commands as cli_commands
from fecompiler.cli.handlers import param as param_handler
from fecompiler.cli.handlers import report as report_handler
from fecompiler.engine import provenance
from fecompiler.tools.common import tool_identity
from fecompiler.tools.fe import BaseStep, get_step_registry

_PACKAGE_ROOT = Path(fecompiler.__file__).resolve().parent


def test_registry_lists_the_frontend_steps_in_flow_order() -> None:
    assert step_names() == ("prepare", "review", "elab", "lint", "sim")
    assert [(step.name, step.tool) for step in step_definitions()] == [
        ("prepare", "fe"),
        ("review", "fe"),
        ("elab", "slang"),
        ("lint", "verilator"),
        ("sim", "verilator"),
    ]


def test_step_directories_keep_their_on_disk_names(tmp_path) -> None:
    assert [
        step_directory(tmp_path, name).relative_to(tmp_path).as_posix()
        for name in step_names()
    ] == ["prepare_fe", "review_fe", "elab_slang", "lint_verilator", "sim_verilator"]
    assert step_directory_suffixes() == ("_fe", "_slang", "_verilator")


def test_unknown_step_is_reported_with_the_known_names() -> None:
    assert find_step_definition("place") is None
    assert find_step_definition(None) is None
    assert not is_step("place")
    with pytest.raises(KeyError, match="known steps: prepare, review, elab, lint, sim"):
        step_definition("place")


def test_profiles_are_built_from_registered_steps() -> None:
    registered = {(step.name, step.tool) for step in step_definitions()}

    assert flow_steps_for(CPU_CORE) == [
        (step.name, step.tool) for step in step_definitions()
    ]
    assert flow_steps_for(GENERIC_RTL) == flow_steps_for(CPU_CORE)[:-1]
    assert set(flow_steps_for(GENERIC_RTL)) <= registered


def test_every_step_has_a_handler_and_a_qor_builder() -> None:
    handlers = get_step_registry()

    assert tuple(handlers) == step_names()
    for definition in step_definitions():
        handler = handlers[definition.name]
        assert isinstance(handler, BaseStep)
        assert type(handler).__name__ == definition.handler.rpartition(":")[2]
    assert set(qor._STEP_BUILDERS) == set(step_names())


def test_qor_reads_the_report_the_registry_names(tmp_path) -> None:
    class _Step:
        def __init__(self, name: str) -> None:
            self.name = name
            self.report = {
                "dir": str(tmp_path / "report"),
                "step": str(tmp_path / "report" / f"{name}.rpt"),
            }

    for definition in step_definitions():
        assert qor._step_qor_source_path(_Step(definition.name)) == (
            tmp_path / "report" / definition.qor_report
        )


def test_provenance_source_files_exist() -> None:
    for definition in step_definitions():
        assert definition.source_files
        for relative in definition.source_files:
            assert (_PACKAGE_ROOT / relative).is_file(), relative


def test_provenance_tracks_the_fields_the_registry_declares() -> None:
    merged = {
        "top_module": "top",
        "lint_profile": "strict",
        "testbench": "tb.cpp",
        "sim_images": ["a.bin"],
        "sim_all_tests": False,
        "simulator": "not tracked: no sim_ prefix",
        "review_waivers": [],
        "unrelated": 1,
    }

    def tracked(step: str) -> set[str]:
        return set(provenance._step_configuration({}, merged, step))

    assert tracked("prepare") == {"top_module"}
    assert tracked("review") == {"review_waivers"}
    assert tracked("elab") == {"top_module"}
    assert tracked("lint") == {"top_module", "lint_profile"}
    assert tracked("sim") == {"testbench", "sim_images", "sim_all_tests"}
    assert tracked("place") == set()


def test_sim_tracks_reference_file_content(tmp_path) -> None:
    path = tmp_path / "[reference] data.json"
    workspace = {"directory": str(tmp_path), "testbench_expected": path.name}
    path.write_text('{"events":[{"y":1}]}')
    previous = provenance._step_configuration(workspace, {}, "sim")
    path.write_text('{"events":[{"y":2}]}')
    assert previous != provenance._step_configuration(workspace, {}, "sim")


def test_review_tracks_changes_in_the_clock_constraints(tmp_path) -> None:
    sdc = tmp_path / "clocks.sdc"
    workspace = {"review_sdc": str(sdc)}
    sdc.write_text("create_clock -period 10 clk_a\n")
    previous = provenance._step_configuration(workspace, {}, "review")
    sdc.write_text("create_clock -period 12 clk_a\n")
    current = provenance._step_configuration(workspace, {}, "review")
    assert previous["review_sdc:content"] != current["review_sdc:content"]


def test_disabled_advisory_does_not_affect_tool_identity() -> None:
    identity = provenance._tool_identity("review", "fe", {})
    assert "rtl-buddy-cdc" not in identity["executables"]
    tools = {"eqy", "make", "sby", "yosys-abc", "yosys-witness"}
    assert tools.isdisjoint(identity["executables"])
    enabled = provenance._tool_identity("review", "fe", {"review_equivalence": True})
    assert tools.issubset(enabled["executables"])
    settings = {"review_sdc": "clocks.sdc", "review_rtl_buddy_cdc": False}
    assert "rtl-buddy-cdc" not in provenance._tool_identity("review", "fe", settings)["executables"]


@pytest.mark.parametrize("step,tool", [("review", "fe"), ("sim", "verilator")])
def test_yosys_identity_follows_execution_override(tmp_path, monkeypatch, step, tool):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    for name in ("yosys", "first", "second"):
        binary = tmp_path / name
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
    for name in ("first", "second"):
        monkeypatch.setenv("YOSYS", f"./{name}")
        identity = provenance._tool_identity(step, tool, {"testbench_gate": True})
        assert identity["executables"]["yosys"]["path"] == str(tmp_path / name)


@pytest.mark.parametrize(("step", "tool", "selector", "name", "payload"), [
    ("elab", "slang", "ECOS_SLANG", "slang", "bin/slang"),
    ("lint", "verilator", "ECOS_VERILATOR", "verilator", "bin/verilator_bin"),
    ("review", "fe", "YOSYS", "yosys", "libexec/yosys"),
    ("review", "fe", "YOSYS", "yosys", "share/yosys/plugins/slang.so"),
    ("review", "fe", "YOSYS", "yosys", "libexec/yosys-abc"),
])
def test_tool_replacement_with_same_size_and_mtime_is_stale(tmp_path, monkeypatch, step, tool, selector, name, payload):
    launcher = tmp_path / "bin" / name
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    monkeypatch.setenv(selector, str(launcher))
    monkeypatch.delenv("VERILATOR_BIN", raising=False)
    target = tmp_path / payload
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("old")
    target.chmod(0o755)
    stat = target.stat()

    def identity():
        return provenance._tool_identity(step, tool, {"review_liberty": "cells.lib"})["executables"][name]

    before = identity()
    assert identity() == before
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns - 10_000_000_000))
    assert identity() == before
    target.write_text("new")
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert identity() != before


@pytest.mark.parametrize(("name", "payload"), [
    ("verilator", "verilator_bin"), ("iverilog", "iverilog"), ("iverilog", "ivl"),
    ("iverilog", "ivlpp"), ("vvp", "vvp"), ("eqy", "eqy"), ("sby", "sby"),
])
def test_suite_launcher_tracks_its_libexec_program(tmp_path, monkeypatch, name, payload):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.delenv("VERILATOR_BIN", raising=False)
    for program in (name, "verilator_bin"):
        (bindir / program).write_text("#!/bin/sh\n")
        (bindir / program).chmod(0o755)
    target = tmp_path / "libexec" / payload
    target.parent.mkdir()

    def identity():
        return tool_identity.executable_identity(name, str(bindir / name))

    absent = identity()
    target.write_bytes(b"old")
    before = identity()
    assert before != absent
    stat = target.stat()
    target.write_bytes(b"new")
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert identity() != before
    target.unlink()
    assert identity() == absent


def test_verilator_bin_override_tracks_only_the_selected_suite(tmp_path, monkeypatch):
    for root in (tmp_path / "first", tmp_path / "second"):
        (root / "bin").mkdir(parents=True)
        (root / "libexec").mkdir()
        (root / "libexec/verilator_bin").write_text("payload")
        (root / "bin/verilator_bin").touch(mode=0o755)
    launcher = tmp_path / "first/bin/verilator"
    launcher.touch(mode=0o755)
    monkeypatch.setenv("VERILATOR_BIN", str(tmp_path / "second/bin/verilator_bin"))
    before = tool_identity.executable_identity("verilator", str(launcher))
    (tmp_path / "first/libexec/verilator_bin").write_text("not selected")
    assert tool_identity.executable_identity("verilator", str(launcher)) == before
    (tmp_path / "second/libexec/verilator_bin").write_text("replacement")
    assert tool_identity.executable_identity("verilator", str(launcher)) != before


def test_tool_digest_changes_when_overwrite_preserves_all_timestamps(tmp_path, monkeypatch):
    tool = tmp_path / "tool"
    tool.write_bytes(b"old")
    original = tool.stat()
    before = tool_identity.file_identity(tool)
    tool.write_bytes(b"new")

    # Model an in-place rewrite and mtime restore within one filesystem clock tick.
    real_stat = Path.stat

    def same_tick_stat(path, **kwargs):
        return original if path == tool else real_stat(path, **kwargs)

    monkeypatch.setattr(Path, "stat", same_tick_stat)
    after = tool_identity.file_identity(tool)
    assert after != before
    assert after["sha256"] == hashlib.sha256(b"new").hexdigest()


def test_unreadable_tool_preserves_timestamp_as_fallback(tmp_path, monkeypatch):
    tool = tmp_path / "tool"
    tool.write_text("payload")
    tool.chmod(0o111)

    def unreadable(*_):
        raise PermissionError("execute-only tool")

    monkeypatch.setattr(tool_identity, "_digest", unreadable)
    before = tool_identity.file_identity(tool)
    assert before["sha256"] is None
    assert before["size"] == tool.stat().st_size
    os.utime(tool, ns=(tool.stat().st_atime_ns, before["mtime_ns"] - 10_000_000_000))
    assert tool_identity.file_identity(tool) != before


def test_tool_identity_follows_the_registry() -> None:
    for definition in step_definitions():
        settings = {"review_sdc": "clocks.sdc", "review_equivalence": True, "review_timing": True}
        identity = provenance._tool_identity(definition.name, definition.tool, settings)
        assert set(identity["executables"]) == set(definition.executables)
        assert set(identity["runner_sources"]) == {
            f"fecompiler/{relative}"
            for relative in (
                *definition.source_files,
                f"analysis/qor/{definition.name}.py",
                "analysis/qor/__init__.py",
                "analysis/qor/common.py",
                "analysis/qor/fingerprint.py",
                "analysis/qor/store.py",
                "analysis/scoring.py",
                "analysis/scoring_policy.json",
                "tools/common/rtl_inputs.py",
                "tools/common/rtl_ownership.py",
                "tools/common/sv_includes.py",
            )
        }


def test_cli_step_tables_come_from_the_registry(tmp_path) -> None:
    assert cli_commands._FLOW_STEPS == step_names()
    assert report_handler._FLOW_STEPS == step_names()
    assert param_handler._FLOW_STEPS == set(step_names())
    for name in step_names():
        expected = step_directory(tmp_path, name)
        assert cli_commands._step_directory(tmp_path, name) == expected
        assert report_handler._step_directory(tmp_path, name) == expected


def test_doctor_checks_per_step() -> None:
    def checks(step: str | None) -> list[str]:
        return [item[0] for item in cli_commands._doctor_requirements(step)]

    assert checks("prepare") == []
    assert checks("review") == ["yosys", "clockcross", "rtl-buddy-cdc"]
    assert checks("elab") == ["slang"]
    assert checks("lint") == ["verilator"]
    assert checks("sim") == ["verilator", "cxx", "make", "riscv"]
    assert checks(None) == ["slang", "verilator", "cxx", "make", "riscv", "yosys", "clockcross", "rtl-buddy-cdc"]


def test_application_step_tables_name_only_registered_steps() -> None:
    from fecompiler.allflow.steps import input_preparation_step
    from fecompiler.application import sim_config, step_detail

    assert set(step_detail._STEP_DETAILS) == set(step_names())
    assert set(step_detail._STEP_ARTIFACTS) <= set(step_names())
    assert set(sim_config._STEP_RUN_SETUP) <= set(step_names())
    assert input_preparation_step().name == "prepare"
    assert [step.name for step in step_definitions() if step.prepares_inputs] == [
        "prepare"
    ]


def test_run_setup_only_applies_to_steps_that_declare_it(monkeypatch) -> None:
    from fecompiler.application import sim_config

    calls: list[tuple[str, object]] = []
    monkeypatch.setitem(
        sim_config._STEP_RUN_SETUP,
        "sim",
        lambda workspace, args: calls.append(("sim", args)) or True,
    )

    assert sim_config._prepare_step_run({}, "lint") is False
    assert sim_config._prepare_step_run({}, "sim", "arguments") is True
    assert calls == [("sim", "arguments")]


def test_sim_run_setup_forces_a_rerun_only_for_a_named_suite(monkeypatch) -> None:
    from argparse import Namespace

    from fecompiler.application import sim_config

    applied: list[object] = []
    monkeypatch.setattr(
        sim_config, "_apply_default_sim_smoke_suite", lambda ws: applied.append("smoke")
    )
    monkeypatch.setattr(
        sim_config,
        "_apply_sim_test_suite",
        lambda ws, suite, mode, cases: applied.append((suite, mode, cases)),
    )
    monkeypatch.setattr(
        sim_config,
        "_apply_coremark_compile_options",
        lambda ws, args: applied.append("coremark-options"),
    )

    def named(suite: str) -> Namespace:
        return Namespace(
            sim_test_suite=suite, sim_cpu_test_mode="selected", sim_cpu_test_case=["add"]
        )

    assert sim_config._configure_sim_run({}, None) is False
    # The run's own setting selects the whole suite without forcing a rerun.
    assert sim_config._configure_sim_run({"sim_cases": "all"}, None) is False
    assert applied.pop() == ("cpu-tests", "all", None)
    assert sim_config._configure_sim_run({}, named("")) is False
    assert sim_config._configure_sim_run({}, named("Default")) is False
    assert sim_config._configure_sim_run({}, named("cpu_tests")) is True
    assert sim_config._configure_sim_run({}, named("CoreMark")) is True
    assert applied == [
        "smoke",
        "smoke",
        "smoke",
        ("cpu_tests", "selected", ["add"]),
        "coremark-options",
        ("CoreMark", "selected", ["add"]),
    ]


def test_every_step_has_a_qor_module_and_the_package_has_no_other() -> None:
    package = Path(provenance.__file__).parents[1] / "analysis" / "qor"
    shared = {"__init__", "common", "fingerprint", "store"}

    assert {path.stem for path in package.glob("*.py")} == shared | set(step_names())
    for name in step_names():
        assert (package.parent.parent / provenance.step_qor_source_file(name)).is_file()


def test_no_source_named_in_a_signature_is_missing() -> None:
    root = Path(provenance.__file__).parents[1]
    for definition in step_definitions():
        identity = provenance._tool_identity(definition.name, definition.tool, {"review_sdc": "clocks.sdc"})
        missing = [name for name, digest in identity["runner_sources"].items() if not digest]
        assert missing == [], f"{definition.name}: {missing}"
        assert all((root.parent / name).is_file() for name in identity["runner_sources"])


def test_gate_comparator_is_tracked_only_when_used(tmp_path, monkeypatch):
    monkeypatch.setattr(provenance, "frontend_repo_root", lambda: tmp_path)
    path = "fecompiler/tools/verilator/gate.py"
    comparator = tmp_path / path
    comparator.parent.mkdir(parents=True)
    comparator.write_text("first")
    enabled = {"testbench_stimulus": "auto", "testbench_gate": True}
    disabled = {**enabled, "testbench_gate": False}
    before = provenance._tool_identity("sim", "verilator", enabled)
    plain = provenance._tool_identity("sim", "verilator", disabled)
    comparator.write_text("second")
    after = provenance._tool_identity("sim", "verilator", enabled)
    assert before["runner_sources"].get(path) != after["runner_sources"].get(path)
    assert path not in plain["runner_sources"]
    assert plain == provenance._tool_identity("sim", "verilator", disabled)
