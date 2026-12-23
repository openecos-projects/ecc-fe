#!/usr/bin/env python
"""Tests for fecompiler.engine.flow — EngineFlow and _format_runtime."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from tool_fakes import as_run_tool
import pytest

from fecompiler.data.step import StateEnum
from fecompiler.data.workspace import CreateWorkspaceData, create_workspace, load_workspace
from fecompiler.cli import workspace as workspace_cli
from fecompiler.catalog import registry as catalog_registry
from fecompiler.engine.flow import EngineFlow, _format_runtime
from fecompiler.cli.workspace import _apply_default_sim_smoke_suite, _apply_sim_test_suite, run as workspace_cli_run
from fecompiler.soc.registry import soc_runtime_options
from fecompiler.allflow.builder import DEFAULT_FLOW_STEPS
from fecompiler.allflow.profile import GENERIC_RTL
from fecompiler.tools.common.process import ToolResult
from fecompiler.tools.common.rtl_inputs import (
    prepared_inputs_current,
    rtl_files,
    slang_defines,
    verilator_lint_defines,
    workspace_input_fingerprint,
)
from fecompiler.tools.common.rtl_ownership import classify_rtl_source, rtl_ownership_map
from fecompiler.tools.prepare.runner import PrepareStep
from fecompiler.tools.slang.runner import (
    SlangElabStep,
    build_elab_summary,
    compiler_unresolved_modules,
    parse_slang_diagnostics,
    scan_rtl_structure,
)
from fecompiler.tools.verilator.cases import (
    _case_output_ok, _sim_cases_from_images, _sim_case_metrics, _sim_output_ok,
)
from fecompiler.tools.verilator.programs import _prepare_sim_images
from fecompiler.tools.verilator.runner import build_lint_summary, parse_verilator_diagnostics
from fecompiler.tools.verilator.sim_settings import _sim_cflags_args, _sim_cpp_sources, _sim_difftest_supported, _sim_run_args

FIRST_STEP, FIRST_TOOL = DEFAULT_FLOW_STEPS[0]


# ── helpers ────────────────────────────────────────────────────────────────────

def _build_engine(tmp_path: Path) -> tuple[EngineFlow, dict]:
    # provide a minimal valid RTL so the verilator sim step can lint-pass
    rtl = tmp_path / "chip_top.v"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws"))
    engine = EngineFlow(workspace=ws)
    if not engine.has_init():
        engine.init_default_steps()
        engine.load()
    engine.create_step_workspaces()
    return engine, ws


def test_engine_preserves_generic_rtl_profile_without_sim(tmp_path):
    rtl = tmp_path / "generic_top.sv"
    rtl.write_text("module generic_top(); endmodule\n", encoding="utf-8")
    create_workspace(
        CreateWorkspaceData(
            directory=str(tmp_path / "generic-ws"),
            frontend_design_kind=GENERIC_RTL,
            origin_verilog=str(rtl),
            parameters={"Design": "generic", "Top module": "generic_top"},
        )
    )
    workspace = load_workspace(str(tmp_path / "generic-ws"))

    engine = EngineFlow(workspace)
    engine.load()

    assert [step.name for step in engine.workspace_steps] == [
        "prepare",
        "review",
        "elab",
        "lint",
    ]
    assert engine.get_workspace_step("sim") is None


def test_generic_simulation_requires_explicit_good_trap():
    assert _sim_output_ok(0, "HIT GOOD TRAP\n") is True
    assert _sim_output_ok(0, "finish after 10 cycles\n") is False
    assert _sim_output_ok(0, "timeout after 10 cycles\n") is False
    assert _sim_output_ok(0, "HIT GOOD TRAP\nHIT BAD TRAP\n") is False
    assert _sim_output_ok(1, "HIT GOOD TRAP\n") is False


@pytest.mark.parametrize("name,success", [
    ("add.soc", "HIT GOOD TRAP"),
    ("coremark.soc", "Correct operation validated."),
])
@pytest.mark.parametrize("failure", [
    "[DIFFTEST] GPR mismatch at pc=0x80000014",
    "[DIFFTEST] reference threw at pc=0x80000014",
    "[soc-sim][difftest] incomplete: no architectural instruction was compared",
    "[soc-sim][difftest] fatal: inconsistent retirement counts",
    "[soc-sim] HIT BAD TRAP, code=1",
    "[soc-sim] timeout after 100 cycles",
    "FAILED",
])
def test_cpu_failure_overrides_success_text(name, success, failure):
    output = f"{failure}\n[soc-sim][difftest] passed: commits=10 compared=10\n{success}\n"
    assert not _case_output_ok(name, "", 0, output)[0]


@pytest.mark.parametrize("error,expected", [
    ("", True),
    ("[DIFFTEST] GPR mismatch at pc=0x80000014", False),
    ("[soc-sim] HIT BAD TRAP, code=1", False),
    ("[soc-sim] timeout after 10 cycles", False),
])
def test_cpu_large_log_retains_middle_verdict_and_counts(tmp_path, monkeypatch, error, expected):
    from fecompiler.tools.common import process
    from fecompiler.tools.verilator.runner import _run_sim_process

    monkeypatch.setattr(process, "_CAPTURE_LIMIT_BYTES", 100)
    text = ("tick\n" * 50 + error + "\n[soc-sim][difftest] passed: commits=12 compared=9\n"
            + "tick\n" * 50 + "[soc-sim] HIT GOOD TRAP after 23 cycles\n")
    raw = tmp_path / "raw.log"
    rc, output = _run_sim_process(
        [sys.executable, "-c", f"print({text!r}, end='')"],
        log_path=tmp_path / "log.txt", session_dir=tmp_path, raw_log=raw,
    )
    ok = _case_output_ok("add.soc", "", rc, output)[0]
    assert ok is expected
    metrics = _sim_case_metrics(["--diff"], rc, output, ok)
    assert metrics["difftest"]["compared"] == 9 and metrics["cycles"] == 23
    assert raw.read_text() == text


def test_sim_metrics_capture_difftest_mismatch_and_progress():
    metrics = _sim_case_metrics(
        ["--diff", "--max-cycles", "0x1000"],
        1,
        "\n".join([
            "[soc-sim][difftest] progress: cycles=32 last_pc=0x80000010 last_npc=0x80000014",
            "[DIFFTEST] GPR mismatch at pc=0x80000014 x1 dut=0x1 ref=0x2",
        ]),
        False,
    )

    assert metrics["cycles"] is None
    assert metrics["max_cycles"] == 4096
    assert metrics["termination"] == "difftest_mismatch"
    assert metrics["difftest"] == {
        "enabled": True,
        "status": "mismatch",
        "commits": None,
        "compared": None,
        "last_pc": "0x80000010",
        "last_npc": "0x80000014",
        "first_mismatch": {
            "message": "GPR mismatch at pc=0x80000014 x1 dut=0x1 ref=0x2",
            "pc": "0x80000014",
        },
    }


@pytest.mark.parametrize("source", ["rvfi", "difftest_step"])
def test_ordered_commit_metrics(source):
    start = f"[soc-sim][difftest] compare starts at pc=0x80000000 source={source}\n"
    skip = "[soc-sim][difftest] skipped: reason=boot count=13\n"
    passed = "[soc-sim][difftest] passed: commits=15 compared=2\n"
    record = _sim_case_metrics(["--diff"], 0, start + skip + passed, True)["difftest"]
    assert record["source"] == source and record["skipped"] == {"boot": 13}
    assert record["checked"] == ["pc", "next_pc", "gpr"]
    assert {"memory", "trap", "interrupt", "csr", "insn"} <= set(record["unchecked"])
    for skips in ("", skip * 2, skip.replace("13", "12")):
        result = _sim_case_metrics(["--diff"], 0, start + skips + passed, True)
        assert result["difftest"]["status"] == "incomplete"
    mismatch = ("[DIFFTEST] x8 mismatch at pc=0x80000000 seq=13 insn=0x00000413 "
                "rd=8 expected=0x00000000 actual=0x00000001")
    result = _sim_case_metrics(["--diff"], 1, start + mismatch + "\n" + mismatch.replace("x8 ", "x9 "), False)
    assert result["difftest"]["first_mismatch"] == {
        "message": mismatch.removeprefix("[DIFFTEST] "), "field": "x8", "pc": "0x80000000",
        "seq": 13, "insn": "0x00000413", "rd": 8, "expected": "0x00000000", "actual": "0x00000001",
    }


def test_sim_metrics_require_explicit_difftest_completion() -> None:
    incomplete = _sim_case_metrics(
        ["--diff"],
        0,
        "[soc-sim][difftest] enabled\nHIT GOOD TRAP\n",
        True,
    )
    passed = _sim_case_metrics(
        ["--diff"],
        0,
        "[soc-sim][difftest] passed: commits=138 compared=120\nHIT GOOD TRAP\n",
        True,
    )
    zero_comparisons = _sim_case_metrics(
        ["--diff"],
        0,
        "[soc-sim][difftest] passed: commits=0 compared=0\nHIT GOOD TRAP\n",
        False,
    )

    assert incomplete["difftest"]["status"] == "incomplete"
    assert incomplete["termination"] == "difftest_incomplete"
    assert passed["difftest"]["status"] == "passed"
    assert passed["difftest"]["commits"] == 138
    assert passed["difftest"]["compared"] == 120
    assert zero_comparisons["difftest"]["status"] == "incomplete"
    assert zero_comparisons["difftest"]["commits"] is None
    assert zero_comparisons["difftest"]["compared"] is None
    assert zero_comparisons["termination"] == "difftest_incomplete"


def test_frontend_payload_preserves_review_and_sim_business_data(tmp_path):
    review_dir = tmp_path / "review"
    review_dir.mkdir()
    (review_dir / "rtl_review.json").write_text(json.dumps({
        "scope": "cpu",
        "summary": {"new_issues": 1},
        "issues": [{"fingerprint": "abc", "confidence": "high", "ownership": "cpu"}],
        "delta": {"baseline": "previous_run", "new": 1, "existing": 0, "resolved": 1},
        "resolved_issues": [{"fingerprint": "old"}],
        "waivers": {"configured": 1, "applied": 1, "invalid": []},
    }), encoding="utf-8")
    review = workspace_cli._build_frontend_review_payload(
        {"report": {"dir": str(review_dir)}},
    )

    assert review["delta"]["new"] == 1
    assert review["resolved_issues"][0]["fingerprint"] == "old"
    assert review["waivers"]["applied"] == 1
    assert review["issues"][0]["confidence"] == "high"

    sim_dir = tmp_path / "sim"
    sim_dir.mkdir()
    (sim_dir / "cases.json").write_text(json.dumps({
        "suite": "cpu_tests",
        "run_id": "run-2",
        "regression": {"new_failures": ["add.soc"], "fixed": []},
        "cases": [{
            "name": "add.soc",
            "ok": False,
            "returncode": 1,
            "image": "/tmp/add.soc.bin",
            "program": {
                "source": "/src/add.c",
                "elf": "/out/add.elf",
                "binary": "/out/add.bin",
                "image": "/out/add.soc.bin",
                "disassembly": "/out/add.txt",
            },
            "metrics": {"cycles": 42, "termination": "bad_trap"},
            "failure": {"kind": "bad_trap", "message": "Bad trap"},
        }, {
            "name": "bit.soc",
            "ok": True,
            "returncode": 0,
            "metrics": {"cycles": 21, "termination": "good_trap"},
        }],
    }), encoding="utf-8")
    (sim_dir / "history.json").write_text(json.dumps({
        "latest_run_id": "run-2",
        "runs": [{"run_id": "run-2", "ok": False}],
    }), encoding="utf-8")
    sim = workspace_cli._build_frontend_sim_payload(
        {"report": {"dir": str(sim_dir)}},
    )

    assert sim["run_id"] == "run-2"
    assert sim["regression"]["new_failures"] == ["add.soc"]
    assert sim["history"][0]["ok"] is False
    assert sim["cases"][0]["metrics"]["cycles"] == 42
    assert sim["cases"][0]["failure"]["kind"] == "bad_trap"
    assert sim["cases"][0]["program"]["source"] == "/src/add.c"
    assert sim["cases"][0]["program"]["elf"] == "/out/add.elf"
    assert sim["cases"][0]["program"]["disassembly"] == "/out/add.txt"
    assert sim["cases"][1]["ok"] is True
    assert "failure" not in sim["cases"][1]


def test_prepare_fingerprint_tracks_filelist_and_referenced_rtl_contents(tmp_path):
    rtl = tmp_path / "cpu_top.sv"
    filelist = tmp_path / "filelist.cpu.f"
    rtl.write_text("module cpu_top; endmodule\n", encoding="utf-8")
    filelist.write_text("cpu_top.sv\n", encoding="utf-8")
    workspace = {"cpu_filelist": str(filelist)}
    prepared = {"source_fingerprint": workspace_input_fingerprint(workspace)}

    assert prepared_inputs_current(workspace, prepared) is True

    rtl.write_text("module cpu_top; wire changed; endmodule\n", encoding="utf-8")
    assert prepared_inputs_current(workspace, prepared) is False

    prepared = {"source_fingerprint": workspace_input_fingerprint(workspace)}
    filelist.write_text("# changed filelist\ncpu_top.sv\n", encoding="utf-8")
    assert prepared_inputs_current(workspace, prepared) is False


def _make_fake_soc_root(fe_root: Path, directory_name: str) -> Path:
    soc_root = fe_root / "fecompiler" / "thirdparty" / directory_name
    driver_dir = soc_root / "driver"
    scripts_dir = soc_root / "scripts"
    programs_dir = soc_root / "tests" / "programs"
    out_dir = soc_root / "tests" / "out"
    driver_dir.mkdir(parents=True)
    scripts_dir.mkdir(parents=True)
    programs_dir.mkdir(parents=True)
    out_dir.mkdir(parents=True)
    (soc_root / "filelist.soc.f").write_text("ysyxSoCFull.v\n", encoding="utf-8")
    (driver_dir / "main.cpp").write_text("int main(){return 0;}\n", encoding="utf-8")
    (driver_dir / "dpi_mem.cpp").write_text("int dpi_mem(){return 0;}\n", encoding="utf-8")
    (driver_dir / "difftest.cpp").write_text("int difftest(){return 0;}\n", encoding="utf-8")
    (driver_dir / "difftest_stub.cpp").write_text(
        "int difftest_stub(){return 0;}\n",
        encoding="utf-8",
    )
    (scripts_dir / "build_test.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    return soc_root.resolve()


def _write_fake_soc_manifests(soc_root: Path, directory_value: str = ".") -> None:
    (soc_root / "catalog.json").write_text(
        json.dumps(
            {
                "id": "ysyx-am-soc",
                "name": "YSYX AM SoC Harness",
                "description": "External test SoC harness.",
                "variant": "soc1",
                "isa": ["rv32"],
                "bus": "ysyx-soc",
                "integration_level": "sim_ready",
                "status": "stable",
                "wrapper_contract": "ecos-sim-wrapper-v1",
                "wrapper_top": "ecos_sim_top",
                "cpu_socket_contract": "ysyx-axi-cpu-socket-v1",
                "supports_difftest": True,
                "supported_test_suites": ["smoke", "cpu-tests", "coremark"],
                "directory": directory_value,
                "tags": ["default"],
            },
        ),
        encoding="utf-8",
    )
    (soc_root / "manifest.json").write_text(
        json.dumps(
            {
                "id": "ysyx-am-soc",
                "name": "YSYX AM SoC Harness",
                "variant": "soc1",
                "top_module": "ecos_sim_top",
                "sim_ready": True,
                "contract": "ecos-sim-wrapper-v1",
                "soc_filelist": "filelist.soc.f",
                "testbench": "driver/main.cpp",
                "sim_cpp_sources": ["driver/dpi_mem.cpp", "driver/difftest.cpp"],
                "sim_cflags": ["-I{soc_root}"],
                "sim_ldflags": ["-ldl"],
                "sim_programs_dir": "tests/programs",
                "sim_tests_dir": "tests/out",
                "sim_build_test_script": "scripts/build_test.sh",
                "supports_difftest": True,
            },
        ),
        encoding="utf-8",
    )


def _is_verilator_compile_cmd(cmd: list[str]) -> bool:
    return "--cc" in cmd and "--exe" in cmd and "--build" in cmd


def _write_fake_sim_binary(cmd: list[str]) -> None:
    sim_bin = Path(cmd[cmd.index("-o") + 1])
    sim_bin.parent.mkdir(parents=True, exist_ok=True)
    sim_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    sim_bin.chmod(0o755)


def _custom_cpu_top_contract() -> list[dict]:
    cores = catalog_registry.catalog_payload()["cores"]
    custom = next(core for core in cores if core["id"] == "custom-filelist")
    return list(custom["required_cpu_top_port_contract"])


def _cpu_top_source(contract: list[dict], module_name: str = "cpu_top") -> str:
    ports: list[str] = []
    for port in contract:
        width = int(port["width"])
        packed = f" [{width - 1}:0]" if width > 1 else ""
        ports.append(f"  {port['direction']}{packed} {port['name']}")
    return f"module {module_name}(\n" + ",\n".join(ports) + "\n);\nendmodule\n"


# ── _format_runtime ────────────────────────────────────────────────────────────

def test_format_runtime_zero():      assert _format_runtime(0) == "00:00:00"
def test_format_runtime_sub_second():assert _format_runtime(0.3) == "00:00:00"
def test_format_runtime_one_minute():assert _format_runtime(60) == "00:01:00"
def test_format_runtime_one_hour():  assert _format_runtime(3600) == "01:00:00"
def test_format_runtime_complex():   assert _format_runtime(3661) == "01:01:01"
def test_format_runtime_negative():  assert _format_runtime(-5) == "00:00:00"


# ── has_init ───────────────────────────────────────────────────────────────────

def test_has_init_false_on_fresh_workspace(tmp_path):
    # create_workspace already writes a full flow.json, so has_init is True
    spec = CreateWorkspaceData(directory=str(tmp_path / "ws"), parameters={"Design": "d"})
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws"))
    engine = EngineFlow(workspace=ws)
    assert engine.has_init() is True


def test_has_init_true_after_init_default_steps(tmp_path):
    engine, _ = _build_engine(tmp_path)
    assert engine.has_init() is True


# ── init_default_steps ─────────────────────────────────────────────────────────

def test_init_default_steps_creates_all_steps(tmp_path):
    engine, _ = _build_engine(tmp_path)
    assert len(engine.flow["steps"]) == len(DEFAULT_FLOW_STEPS)


def test_init_default_steps_all_unstart(tmp_path):
    spec = CreateWorkspaceData(directory=str(tmp_path / "ws"), parameters={"Design": "d"})
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws"))
    engine = EngineFlow(workspace=ws)
    engine.init_default_steps()
    for step in engine.flow["steps"]:
        assert step["state"] == "Unstart"


# ── get_step ───────────────────────────────────────────────────────────────────

def test_get_step_returns_matching(tmp_path):
    engine, _ = _build_engine(tmp_path)
    step = engine.get_step(FIRST_STEP, FIRST_TOOL)
    assert step is not None and step["name"] == FIRST_STEP


def test_get_step_returns_none_for_unknown(tmp_path):
    engine, _ = _build_engine(tmp_path)
    assert engine.get_step("ghost", "ecc") is None


# ── set_state ──────────────────────────────────────────────────────────────────

def test_set_state_updates_step(tmp_path):
    engine, _ = _build_engine(tmp_path)
    ok = engine.set_state(name=FIRST_STEP, tool=FIRST_TOOL, state=StateEnum.Ongoing)
    assert ok and engine.get_step(FIRST_STEP, FIRST_TOOL)["state"] == "Ongoing"


def test_set_state_returns_false_for_unknown(tmp_path):
    engine, _ = _build_engine(tmp_path)
    assert engine.set_state(name="ghost", tool="ecc", state=StateEnum.Success) is False


def test_set_state_persists_to_disk(tmp_path):
    engine, ws = _build_engine(tmp_path)
    engine.set_state(name=FIRST_STEP, tool=FIRST_TOOL, state=StateEnum.Success)
    data = json.loads(Path(ws["flow_path"]).read_text())
    s = next(x for x in data["steps"] if x["name"] == FIRST_STEP)
    assert s["state"] == "Success"


# ── clear_states ───────────────────────────────────────────────────────────────

def test_clear_states_resets_all(tmp_path):
    engine, _ = _build_engine(tmp_path)
    engine.set_state(name=FIRST_STEP, tool=FIRST_TOOL, state=StateEnum.Success, runtime="00:01:00")
    engine.clear_states()
    for step in engine.flow["steps"]:
        assert step["state"] == "Unstart" and step["runtime"] == ""


# ── is_flow_success ────────────────────────────────────────────────────────────

def test_is_flow_success_false_when_unstart(tmp_path):
    engine, _ = _build_engine(tmp_path)
    assert engine.is_flow_success() is False


def test_is_flow_success_true_when_all_success(tmp_path):
    engine, _ = _build_engine(tmp_path)
    for name, tool in DEFAULT_FLOW_STEPS:
        engine.set_state(name=name, tool=tool, state=StateEnum.Success)
    assert engine.is_flow_success() is True


# ── create_step_workspaces ─────────────────────────────────────────────────────

def test_create_step_workspaces_returns_summary(tmp_path):
    engine, _ = _build_engine(tmp_path)
    result = engine.create_step_workspaces()
    assert len(result) == len(DEFAULT_FLOW_STEPS)
    for entry in result:
        assert "step" in entry and "tool" in entry and "directory" in entry


def test_create_step_workspaces_dirs_on_disk(tmp_path):
    engine, ws = _build_engine(tmp_path)
    project = Path(ws["directory"])
    for name, tool in DEFAULT_FLOW_STEPS:
        assert (project / f"{name}_{tool}").is_dir()


def test_create_step_workspaces_lint_data_dir_is_empty(tmp_path):
    engine, ws = _build_engine(tmp_path)
    lint_data_dir = Path(ws["directory"]) / "lint_verilator" / "data"
    assert lint_data_dir.is_dir()
    assert list(lint_data_dir.iterdir()) == []


# ── run_step ───────────────────────────────────────────────────────────────────

def test_run_step_returns_success_for_stub(tmp_path):
    engine, _ = _build_engine(tmp_path)
    state = engine.run_step(FIRST_STEP)
    assert state == StateEnum.Success


def test_run_step_invalid_for_unknown(tmp_path):
    engine, _ = _build_engine(tmp_path)
    assert engine.run_step("ghost_step") == StateEnum.Invalid


def test_run_step_skips_already_successful(tmp_path):
    engine, _ = _build_engine(tmp_path)
    engine.run_step(FIRST_STEP)
    state = engine.run_step(FIRST_STEP, rerun=False)
    assert state == StateEnum.Success


def test_run_step_updates_state(tmp_path):
    engine, _ = _build_engine(tmp_path)
    engine.run_step(FIRST_STEP)
    assert engine.get_step(FIRST_STEP, FIRST_TOOL)["state"] == "Success"


def test_successful_step_records_reproducible_provenance(tmp_path):
    engine, _ = _build_engine(tmp_path)

    assert engine.run_step(FIRST_STEP) == StateEnum.Success

    provenance = engine.get_step(FIRST_STEP, FIRST_TOOL)["provenance"]
    assert provenance["schema_version"] == 1
    assert provenance["step"] == FIRST_STEP
    assert len(provenance["input_fingerprint"]) == 64
    assert len(provenance["config_fingerprint"]) == 64
    assert len(provenance["tool_fingerprint"]) == 64
    assert len(provenance["output_fingerprint"]) == 64
    sources = provenance["tools"]["runner_sources"]
    assert "fecompiler/analysis/qor/store.py" in sources
    # A step is tied to its own QoR module, not to those of the other steps.
    assert f"fecompiler/analysis/qor/{FIRST_STEP}.py" in sources
    assert not [name for name in sources if name.endswith("/qor/sim.py")]
    assert provenance["started_at"]
    assert provenance["finished_at"]
    assert engine.get_step("review", "fe")["state"] == StateEnum.Unstart.value
    assert engine.get_step("review", "fe")["info"] == {}


def test_changed_rtl_marks_step_and_downstream_results_stale(tmp_path):
    engine, ws = _build_engine(tmp_path)
    assert engine.run_step(FIRST_STEP) == StateEnum.Success
    for name, tool in DEFAULT_FLOW_STEPS[1:]:
        step = engine.get_step(name, tool)
        step["state"] = StateEnum.Success.value
        step["provenance"] = dict(engine.get_step(FIRST_STEP, FIRST_TOOL)["provenance"], step=name, tool=tool)
    engine.save()

    Path(ws["origin_verilog"]).write_text("module chip_top(); wire changed; endmodule\n", encoding="utf-8")

    assert engine.refresh_stale_states() is True
    for name, tool in DEFAULT_FLOW_STEPS:
        step = engine.get_step(name, tool)
        assert step["state"] == StateEnum.Unstart.value
        assert step["info"]["stale"] is True
    assert engine.get_step(FIRST_STEP, FIRST_TOOL)["info"]["stale_reason"] == "step inputs changed"


def test_rerunning_step_invalidates_only_downstream_steps(tmp_path):
    engine, _ = _build_engine(tmp_path)
    assert engine.run_step(FIRST_STEP) == StateEnum.Success
    stale_paths: list[Path] = []
    for name, tool in DEFAULT_FLOW_STEPS[1:]:
        engine.set_state(name=name, tool=tool, state=StateEnum.Success)
        workspace_step = engine.get_workspace_step(name)
        assert workspace_step is not None
        for key in ("qor_metrics", "qor_summary", "qor_hotspots"):
            path = Path(workspace_step.analysis[key])
            path.write_text('{"generation":"stale"}', encoding="utf-8")
            stale_paths.append(path)
        detail = Path(workspace_step.report["dir"]) / "frontend_detail.json"
        detail.write_text('{"qor":{"generation":"stale"}}', encoding="utf-8")
        stale_paths.append(detail)

    assert engine.run_step(FIRST_STEP, rerun=True) == StateEnum.Success

    assert engine.get_step(FIRST_STEP, FIRST_TOOL)["state"] == StateEnum.Success.value
    for name, tool in DEFAULT_FLOW_STEPS[1:]:
        step = engine.get_step(name, tool)
        assert step["state"] == StateEnum.Unstart.value
        assert step["info"]["stale_from"] == FIRST_STEP
    assert all(not path.exists() for path in stale_paths)


def test_clear_states_removes_all_qor_and_frontend_details(tmp_path):
    engine, _ = _build_engine(tmp_path)
    stale_paths: list[Path] = []
    for workspace_step in engine.workspace_steps:
        for key in ("qor_metrics", "qor_summary", "qor_hotspots"):
            path = Path(workspace_step.analysis[key])
            path.write_text('{"generation":"stale"}', encoding="utf-8")
            stale_paths.append(path)
        detail = Path(workspace_step.report["dir"]) / "frontend_detail.json"
        detail.write_text('{"qor":{"generation":"stale"}}', encoding="utf-8")
        stale_paths.append(detail)

    engine.clear_states()

    assert all(not path.exists() for path in stale_paths)


def test_run_step_interruption_clears_ongoing_state(tmp_path, monkeypatch):
    engine, _ = _build_engine(tmp_path)
    workspace_step = engine.get_workspace_step(FIRST_STEP)
    assert workspace_step is not None
    stale_paths = [
        Path(workspace_step.analysis[key])
        for key in ("qor_metrics", "qor_summary", "qor_hotspots")
    ]
    stale_paths.append(Path(workspace_step.report["dir"]) / "frontend_detail.json")
    for path in stale_paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"generation":"stale"}', encoding="utf-8")

    def raise_interrupt(_step):
        raise KeyboardInterrupt()

    monkeypatch.setattr(engine, "_run_single_step", raise_interrupt)

    try:
        engine.run_step(FIRST_STEP)
    except KeyboardInterrupt:
        pass

    assert engine.get_step(FIRST_STEP, FIRST_TOOL)["state"] == "Incomplete"
    assert all(not path.exists() for path in stale_paths)


def test_rerun_drops_previous_measurements_and_provenance_before_tool_start(tmp_path, monkeypatch):
    engine, ws = _build_engine(tmp_path)
    assert engine.run_step(FIRST_STEP) == StateEnum.Success
    observed = {}

    def interrupt(_step):
        observed.update(json.loads(Path(ws["flow_path"]).read_text())["steps"][0])
        raise KeyboardInterrupt()

    monkeypatch.setattr(engine, "_run_single_step", interrupt)
    with pytest.raises(KeyboardInterrupt):
        engine.run_step(FIRST_STEP, rerun=True)

    assert observed["state"] == "Ongoing"
    assert observed["runtime"] == "" and observed["peak memory (mb)"] == 0
    assert "runtime_s" not in observed and "provenance" not in observed
    stored = json.loads(Path(ws["flow_path"]).read_text())["steps"][0]
    assert stored["state"] == "Incomplete" and "provenance" not in stored


def test_stale_cleanup_failure_persists_invalidation_before_touching_reports(tmp_path, monkeypatch):
    engine, ws = _build_engine(tmp_path)
    assert engine.run_step(FIRST_STEP) == StateEnum.Success
    source = Path(ws["origin_verilog"])
    original = source.read_bytes()
    source.write_bytes(original + b"// edit\n")

    def fail_cleanup(_directory):
        raise OSError("cannot clear old quality reports")

    monkeypatch.setattr("fecompiler.engine.flow.clear_step_qor", fail_cleanup)
    with pytest.raises(OSError, match="cannot clear"):
        engine.refresh_stale_states()
    source.write_bytes(original)
    stored = json.loads(Path(ws["flow_path"]).read_text())["steps"][0]
    assert stored["state"] == "Unstart" and stored["info"]["stale"] is True
    assert "provenance" not in stored


def test_run_step_interruption_after_qor_publication_clears_artifacts(
    tmp_path,
    monkeypatch,
):
    engine, _ = _build_engine(tmp_path)
    workspace_step = engine.get_workspace_step(FIRST_STEP)
    assert workspace_step is not None
    qor_paths = [
        Path(workspace_step.analysis[key])
        for key in ("qor_metrics", "qor_summary", "qor_hotspots")
    ]
    real_writer = engine._write_step_qor

    monkeypatch.setattr(engine, "_run_single_step", lambda _step: None)
    monkeypatch.setattr(engine, "_check_step_result", lambda _step: True)

    def publish_then_interrupt(step, success):
        real_writer(step, success)
        assert all(path.is_file() for path in qor_paths)
        raise KeyboardInterrupt()

    monkeypatch.setattr(engine, "_write_step_qor", publish_then_interrupt)

    try:
        engine.run_step(FIRST_STEP)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("expected QoR publication to be interrupted")

    assert engine.get_step(FIRST_STEP, FIRST_TOOL)["state"] == "Incomplete"
    assert all(not path.exists() for path in qor_paths)


def test_unexpected_failure_does_not_republish_an_unchanged_qor_report(
    tmp_path,
    monkeypatch,
):
    engine, _ = _build_engine(tmp_path)
    workspace_step = engine.get_workspace_step("elab")
    assert workspace_step is not None
    report_path = Path(workspace_step.report["dir"]) / "elab_summary.json"
    report_path.write_text(
        json.dumps(
            {
                "summary": {
                    "errors": 1,
                    "warnings": 0,
                    "modules": 1,
                    "unresolved_modules": 0,
                    "top_found": True,
                },
                "diagnostics": [],
            }
        ),
        encoding="utf-8",
    )

    def fail_before_report(_step):
        raise RuntimeError("failed before writing a new report")

    monkeypatch.setattr(engine, "_run_single_step", fail_before_report)

    assert engine.run_step("elab", rerun=True) == StateEnum.Incomplete
    assert all(
        not Path(workspace_step.analysis[key]).exists()
        for key in ("qor_metrics", "qor_summary", "qor_hotspots")
    )


def test_unexpected_failure_publishes_qor_from_a_fresh_report(
    tmp_path,
    monkeypatch,
):
    engine, _ = _build_engine(tmp_path)
    workspace_step = engine.get_workspace_step("elab")
    assert workspace_step is not None
    report_path = Path(workspace_step.report["dir"]) / "elab_summary.json"
    report_path.write_text(
        json.dumps(
            {
                "summary": {
                    "errors": 1,
                    "warnings": 0,
                    "modules": 1,
                    "unresolved_modules": 0,
                    "top_found": True,
                },
                "diagnostics": [],
            }
        ),
        encoding="utf-8",
    )

    def publish_report_then_fail(_step):
        report_path.write_text(
            json.dumps(
                {
                    "summary": {
                        "errors": 2,
                        "warnings": 0,
                        "modules": 1,
                        "unresolved_modules": 0,
                        "top_found": True,
                    },
                    "diagnostics": [],
                }
            ),
            encoding="utf-8",
        )
        raise RuntimeError("failed after writing a new report")

    monkeypatch.setattr(engine, "_run_single_step", publish_report_then_fail)

    assert engine.run_step("elab", rerun=True) == StateEnum.Incomplete
    metrics = json.loads(
        Path(workspace_step.analysis["qor_metrics"]).read_text(encoding="utf-8")
    )
    summary = json.loads(
        Path(workspace_step.analysis["qor_summary"]).read_text(encoding="utf-8")
    )
    error_metric = next(
        metric for metric in metrics["metrics"] if metric["id"] == "elaboration_error_count"
    )
    assert error_metric["value"] == 2
    assert summary["quality_status"] == "blocked"


def test_qor_publication_failure_cannot_finish_step_successfully(tmp_path, monkeypatch):
    engine, _ = _build_engine(tmp_path)

    monkeypatch.setattr(engine, "_run_single_step", lambda _step: None)
    monkeypatch.setattr(engine, "_check_step_result", lambda _step: True)

    def fail_qor(_step, _success):
        raise OSError("simulated QoR publication failure")

    monkeypatch.setattr(engine, "_write_step_qor", fail_qor)

    assert engine.run_step(FIRST_STEP) == StateEnum.Incomplete
    assert engine.get_step(FIRST_STEP, FIRST_TOOL)["state"] == StateEnum.Incomplete.value


@pytest.mark.parametrize(("name", "relative"), [
    ("prepare", "output/prepared_inputs.json"),
    ("prepare", "report/prepare.rpt"),
    ("prepare", "subflow.json"),
    ("review", "report/rtl_review.json"),
    ("review", "report/review.rpt"),
    ("elab", "report/elab_summary.json"),
    ("elab", "report/elab.rpt"),
    ("lint", "report/lint_summary.json"),
    ("lint", "report/lint.rpt"),
])
def test_failed_report_replace_cannot_reuse_previous_success(tmp_path, monkeypatch, name, relative):
    engine, ws = _build_engine(tmp_path)
    code = 0
    for runner in ("slang.runner", "verilator.lint"):
        monkeypatch.setattr(f"fecompiler.tools.{runner}.run_tool", lambda *a, **kw: ToolResult(code, ""))
    assert engine.run_step("prepare") == StateEnum.Success
    if name != "prepare":
        assert engine.run_step(name) == StateEnum.Success
    target = Path(engine.get_workspace_step(name).directory) / relative
    assert target.is_file()
    replace = os.replace

    def disk_full(source, destination):
        if Path(destination) == target:
            raise OSError(28, "No space left on device", str(target))
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", disk_full)
        # A failed compiler run must never inherit an older passing summary.
        if relative.endswith("_summary.json"):
            code = 19
        assert engine.run_step(name, rerun=True) == StateEnum.Incomplete

    step = next(s for s in json.loads(Path(ws["flow_path"]).read_text())["steps"] if s["name"] == name)
    assert step["state"] == "Incomplete" and "provenance" not in step
    assert str(target) in step["info"]["io_error"]
    code = 0
    assert engine.run_step(name) == StateEnum.Success
    assert "io_error" not in engine.get_step(name, step["tool"])["info"]


def test_prepare_does_not_replace_damaged_parameters_after_loading(tmp_path):
    engine, ws = _build_engine(tmp_path)
    parameters = Path(ws["parameters_path"])
    damaged = b'{"Design":"chip","Top module":'
    parameters.write_bytes(damaged)

    assert engine.run_step("prepare") == StateEnum.Incomplete
    assert parameters.read_bytes() == damaged


def test_run_step_persists_and_clears_runtime_operation_marker(tmp_path, monkeypatch):
    engine, ws = _build_engine(tmp_path)
    observed_marker = None

    def inspect_marker(_step):
        nonlocal observed_marker
        persisted = json.loads(Path(ws["flow_path"]).read_text(encoding="utf-8"))
        observed_marker = persisted["steps"][0]["info"]["runtime_operation"]

    monkeypatch.setattr(engine, "_run_single_step", inspect_marker)
    observer = SimpleNamespace(
        runtime_operation={
            "schema": 1,
            "operation_id": "operation-frontend",
            "runtime_instance_id": "runtime-frontend",
        },
    )

    engine.run_step(FIRST_STEP, observer=observer)

    assert observed_marker is not None
    assert observed_marker["schema"] == 1
    assert observed_marker["operation_id"] == "operation-frontend"
    assert observed_marker["runtime_instance_id"] == "runtime-frontend"
    assert isinstance(observed_marker["started_at"], float)
    assert "runtime_operation" not in engine.get_step(FIRST_STEP, FIRST_TOOL)["info"]


def test_clear_stale_ongoing_states_marks_incomplete(tmp_path):
    engine, _ = _build_engine(tmp_path)
    workspace_step = engine.get_workspace_step(FIRST_STEP)
    assert workspace_step is not None
    stale_qor = Path(workspace_step.analysis["qor_summary"])
    stale_detail = Path(workspace_step.report["dir"]) / "frontend_detail.json"
    stale_qor.write_text('{"generation":"stale"}', encoding="utf-8")
    stale_detail.write_text('{"qor":{"generation":"stale"}}', encoding="utf-8")
    engine.set_state(
        name=FIRST_STEP, tool=FIRST_TOOL, state=StateEnum.Ongoing,
        runtime="00:00:42", runtime_seconds=42.1, peak_memory=50.0,
    )
    engine.get_step(FIRST_STEP, FIRST_TOOL)["provenance"] = {"signature": "previous run"}
    engine.get_step(FIRST_STEP, FIRST_TOOL).setdefault("info", {})["runtime_operation"] = {
        "schema": 1,
    }
    engine.save()

    assert engine.clear_stale_ongoing_states() is True
    recovered = engine.get_step(FIRST_STEP, FIRST_TOOL)
    assert recovered["state"] == "Incomplete"
    assert recovered["runtime"] == "" and recovered["peak memory (mb)"] == 0
    assert "runtime_s" not in recovered and "provenance" not in recovered
    assert "runtime_operation" not in engine.get_step(FIRST_STEP, FIRST_TOOL)["info"]
    assert not stale_qor.exists()
    assert not stale_detail.exists()
    assert engine.clear_stale_ongoing_states() is False


def test_cpu_tests_selected_empty_cases_falls_back_to_smoke_defaults(tmp_path):
    programs_dir = tmp_path / "programs"
    programs_dir.mkdir()
    (programs_dir / "add.c").write_text("int main() { return 0; }\n", encoding="utf-8")
    (programs_dir / "load-store.c").write_text("int main() { return 0; }\n", encoding="utf-8")
    workspace = {"sim_programs_dir": str(programs_dir)}

    _apply_sim_test_suite(workspace, "cpu_tests", "selected", [])

    assert workspace["sim_build_all_programs"] is False
    assert workspace["sim_program_names"] == ["add"]


def test_cpu_tests_empty_mode_defaults_to_selected_smoke_case(tmp_path):
    programs_dir = tmp_path / "programs"
    programs_dir.mkdir()
    for name in ("add", "load-store", "fib"):
        (programs_dir / f"{name}.c").write_text("int main() { return 0; }\n", encoding="utf-8")
    workspace = {"sim_programs_dir": str(programs_dir)}

    _apply_sim_test_suite(workspace, "cpu_tests", "", [])

    assert workspace["sim_build_all_programs"] is False
    assert workspace["sim_program_names"] == ["add"]


def test_coremark_suite_selects_benchmark_program(tmp_path):
    programs_dir = tmp_path / "programs"
    programs_dir.mkdir()
    (programs_dir / "add.c").write_text("int main() { return 0; }\n", encoding="utf-8")
    (programs_dir / "coremark.c").write_text("int main() { return 0; }\n", encoding="utf-8")
    workspace = {
        "sim_programs_dir": str(programs_dir),
        "core_supported_test_suites": ["smoke", "cpu-tests", "coremark"],
        "soc_supported_test_suites": ["smoke", "cpu-tests", "coremark"],
    }

    _apply_sim_test_suite(workspace, "coremark")

    assert workspace["sim_build_all_programs"] is False
    assert workspace["sim_program_names"] == ["coremark"]
    assert workspace["sim_run_args"] == ["--max-cycles", "200000000"]
    assert workspace["sim_compile_preset"] == "balanced"
    assert workspace["sim_compile_opt_level"] == "-O2"
    assert workspace["sim_compile_march"] == "rv32im_zicsr"
    assert workspace["sim_compile_mabi"] == "ilp32"
    assert workspace["sim_coremark_iterations"] == 1
    assert workspace["sim_coremark_total_data_size"] == 2000


def test_coremark_suite_uses_workspace_runtime_profile(tmp_path):
    programs_dir = tmp_path / "programs"
    programs_dir.mkdir()
    (programs_dir / "coremark.c").write_text("int main() { return 0; }\n", encoding="utf-8")
    workspace = {
        "sim_programs_dir": str(programs_dir),
        "core_supported_test_suites": ["smoke", "cpu-tests", "coremark"],
        "soc_supported_test_suites": ["smoke", "cpu-tests", "coremark"],
        "sim_compile_march": "rv32i_zicsr",
        "sim_coremark_has_float": False,
        "sim_coremark_max_cycles": "12345",
        "sim_coremark_use_difftest": False,
    }

    _apply_sim_test_suite(workspace, "coremark")

    assert workspace["sim_run_args"] == ["--max-cycles", "12345"]
    assert workspace["sim_compile_march"] == "rv32i_zicsr"
    assert workspace["sim_coremark_has_float"] is False


def test_frontend_create_uses_soc_wrapper_top_even_with_legacy_top_param(tmp_path):
    request = tmp_path / "create_frontend.json"
    request.write_text(
        json.dumps(
            {
                "directory": str(tmp_path / "ws_frontend_top"),
                "core_id": "picorv32",
                "soc_harness_id": "ysyx-am-soc",
                "toolchain_id": "riscv32-unknown-elf",
                "test_suite_id": "cpu-tests",
                "parameters": {
                    "Design": "chip",
                    "Top module": "ysyxSoCTop",
                },
            }
        ),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    ws = load_workspace(str(tmp_path / "ws_frontend_top"))

    assert ws["top_module"] == "ecos_sim_top"
    assert ws["soc_wrapper_top"] == "ecos_sim_top"
    assert ws["soc_wrapper_id"] == "ysyx-am-soc"


def test_frontend_create_generic_rtl_uses_four_step_profile(tmp_path, capsys):
    rtl_root = tmp_path / "generic rtl"
    rtl_root.mkdir()
    helper = rtl_root / "helper.sv"
    top = rtl_root / "counter.sv"
    helper.write_text("module helper(); endmodule\n", encoding="utf-8")
    top.write_text(
        "module counter(input logic clk);\n"
        "  logic state;\n"
        "  always_ff @(posedge clk) state <= ~state;\n"
        "  helper u_helper();\n"
        "endmodule\n",
        encoding="utf-8",
    )
    request = tmp_path / "create_generic.json"
    request.write_text(
        json.dumps({
            "directory": str(tmp_path / "ws_generic"),
            "frontend_design_kind": "generic_rtl",
            "top_module": "counter",
            "rtl_list": [str(helper), str(top)],
            "parameters": {"Design": "counter", "Clock": "clk"},
        }),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    capsys.readouterr()
    workspace = load_workspace(str(tmp_path / "ws_generic"))
    flow = json.loads(Path(workspace["flow_path"]).read_text(encoding="utf-8"))
    parameters = json.loads(Path(workspace["parameters_path"]).read_text(encoding="utf-8"))

    assert workspace["frontend_design_kind"] == GENERIC_RTL
    assert [item["name"] for item in flow["steps"]] == ["prepare", "review", "elab", "lint"]
    assert workspace["top_module"] == "counter"
    assert "frontend_core_id" not in parameters
    assert "cpu_supports_difftest" not in parameters
    assert "+define+ECOS_DIFFTEST" not in Path(workspace["input_filelist"]).read_text(encoding="utf-8")

    engine = EngineFlow(workspace)
    engine.create_step_workspaces()
    assert engine.run_step("prepare", rerun=True) == StateEnum.Success
    prepared = json.loads(Path(workspace["prepared_manifest"]).read_text(encoding="utf-8"))
    report = json.loads(Path(engine.get_workspace_step("prepare").report["step"]).read_text(encoding="utf-8"))
    assert prepared["ownership"] == {"design": 2}
    assert prepared["design_top_contract"]["module"] == "counter"
    assert report["readiness"]["interface"]["applicable"] is False

    assert workspace_cli_run([
        "get-info",
        "--directory",
        str(tmp_path / "ws_generic"),
        "--step",
        "prepare",
        "--id",
        "frontend_detail",
        "--json",
    ]) == 0
    response = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    prepare = response["data"]["info"]["prepare"]
    assert prepare["readiness"]["status"] == "Ready"
    assert prepare["inputs"]["design_rtl_files"] == 2
    assert "cpu_rtl_files" not in prepare["inputs"]
    assert prepare["design_top_contract"]["module"] == "counter"
    assert "cpu_top_contract" not in prepare
    assert [item["label"] for item in prepare["configuration"]] == [
        "Design",
        "Top Module",
        "Clock",
        "Target Frequency",
    ]
    assert [item["label"] for item in prepare["contracts"]] == ["Custom RTL Input"]
    assert [item["label"] for item in prepare["runtime"]] == [
        "Workdir",
        "Top Module",
        "Step Logs",
    ]


def test_frontend_create_generic_rtl_rejects_cpu_configuration(tmp_path, capsys):
    rtl = tmp_path / "top.sv"
    rtl.write_text("module top(); endmodule\n", encoding="utf-8")
    request = tmp_path / "create_invalid_generic.json"
    request.write_text(
        json.dumps({
            "directory": str(tmp_path / "ws_invalid_generic"),
            "frontend_design_kind": "generic_rtl",
            "top_module": "top",
            "rtl_list": [str(rtl)],
            "core_id": "picorv32",
        }),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["response"] == "failed"
    assert result["data"]["unsupported_fields"] == ["core_id"]
    assert not (tmp_path / "ws_invalid_generic").exists()


def test_frontend_create_generic_rtl_rejects_nested_cpu_configuration(tmp_path, capsys):
    rtl = tmp_path / "top.sv"
    rtl.write_text("module top(); endmodule\n", encoding="utf-8")
    request = tmp_path / "create_invalid_nested_generic.json"
    request.write_text(
        json.dumps({
            "directory": str(tmp_path / "ws_invalid_nested_generic"),
            "frontend_design_kind": "generic_rtl",
            "top_module": "top",
            "rtl_list": [str(rtl)],
            "parameters": {
                "cpu_filelist": "untrusted-cpu.f",
                "soc_wrapper_id": "ysyx-am-soc",
            },
        }),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["response"] == "failed"
    assert result["data"]["unsupported_fields"] == [
        "cpu_filelist",
        "soc_wrapper_id",
    ]
    assert not (tmp_path / "ws_invalid_nested_generic").exists()


def test_frontend_create_generic_rtl_rejects_header_only_selection(tmp_path, capsys):
    header = tmp_path / "definitions.svh"
    header.write_text("`define WIDTH 32\n", encoding="utf-8")
    request = tmp_path / "create_header_only_generic.json"
    request.write_text(
        json.dumps({
            "directory": str(tmp_path / "ws_header_only_generic"),
            "frontend_design_kind": "generic_rtl",
            "top_module": "top",
            "rtl_list": [str(header)],
        }),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert "at least one .v or .sv source file" in result["message"][0]
    assert not (tmp_path / "ws_header_only_generic").exists()


def test_frontend_create_generic_rtl_validates_nested_filelist_compilation_units(
    tmp_path,
    capsys,
):
    header = tmp_path / "definitions.svh"
    header.write_text("`define WIDTH 32\n", encoding="utf-8")
    nested = tmp_path / "nested.f"
    nested.write_text(f"{header.name}\n", encoding="utf-8")
    filelist = tmp_path / "design.f"
    filelist.write_text(f"-f {nested.name}\n", encoding="utf-8")
    request = tmp_path / "create_header_filelist_generic.json"
    request.write_text(
        json.dumps({
            "directory": str(tmp_path / "ws_header_filelist_generic"),
            "frontend_design_kind": "generic_rtl",
            "top_module": "top",
            "filelist": str(filelist),
        }),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert "at least one .v or .sv source file" in result["message"][0]
    assert not (tmp_path / "ws_header_filelist_generic").exists()


def test_input_filelist_remains_available_before_prepare_manifest(tmp_path):
    source = tmp_path / "top.sv"
    source.write_text("module top; endmodule\n", encoding="utf-8")
    filelist = tmp_path / "design.f"
    filelist.write_text(f"{source}\n", encoding="utf-8")

    assert rtl_files({"input_filelist": str(filelist)}) == [str(source)]


def test_frontend_create_missing_design_kind_remains_cpu_profile(tmp_path):
    workspace = load_workspace(str(tmp_path / "legacy_missing"))
    assert workspace is None

    rtl = tmp_path / "legacy.v"
    rtl.write_text("module legacy(); endmodule\n", encoding="utf-8")
    create_workspace(
        CreateWorkspaceData(
            directory=str(tmp_path / "legacy"),
            parameters={"Design": "legacy", "Top module": "legacy"},
            origin_verilog=str(rtl),
        )
    )
    workspace = load_workspace(str(tmp_path / "legacy"))
    assert workspace["frontend_design_kind"] == "cpu_core"
    assert [item["name"] for item in json.loads(Path(workspace["flow_path"]).read_text())["steps"]] == [
        "prepare",
        "review",
        "elab",
        "lint",
        "sim",
    ]


def test_frontend_create_persists_default_cpu_test_smoke_case(tmp_path):
    request = tmp_path / "create_frontend_smoke.json"
    request.write_text(
        json.dumps(
            {
                "directory": str(tmp_path / "ws_frontend_smoke"),
                "core_id": "picorv32",
                "soc_harness_id": "ysyx-am-soc",
                "toolchain_id": "riscv32-unknown-elf",
                "test_suite_id": "cpu-tests",
                "parameters": {
                    "Design": "chip",
                    "Top module": "ecos_sim_top",
                },
            }
        ),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    ws = load_workspace(str(tmp_path / "ws_frontend_smoke"))

    assert ws["sim_build_all_programs"] is False
    assert ws["sim_program_names"] == ["add"]
    assert ws["sim_run_args"] == ["--max-cycles", "50000000"]


def test_frontend_create_persists_custom_cpu_top_contract(tmp_path):
    contract = _custom_cpu_top_contract()
    module_name = "ysyx_00000000"
    cpu_top = tmp_path / f"{module_name}.sv"
    filelist = tmp_path / "filelist.cpu.f"
    cpu_top.write_text(_cpu_top_source(contract, module_name), encoding="utf-8")
    filelist.write_text(f"{cpu_top.name}\n", encoding="utf-8")
    request = tmp_path / "create_custom_cpu.json"
    request.write_text(json.dumps({
        "directory": str(tmp_path / "ws_custom_cpu"),
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_filelist": str(filelist),
        "cpu_top_module": module_name,
        "parameters": {"Design": "chip", "Top module": "ecos_sim_top"},
    }), encoding="utf-8")

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    workspace = load_workspace(str(tmp_path / "ws_custom_cpu"))

    assert workspace["required_cpu_top_module"] == module_name
    assert workspace["cpu_wrapper_top"] == module_name
    assert workspace["required_cpu_top_ports"] == [port["name"] for port in contract]
    assert workspace["required_cpu_top_port_contract"] == contract

    engine = EngineFlow(workspace=workspace)
    engine.create_step_workspaces()
    assert engine.run_step("prepare", rerun=True) == StateEnum.Success
    prepared = json.loads(Path(workspace["prepared_manifest"]).read_text(encoding="utf-8"))
    assert f"ECOS_CUSTOM_CPU_TOP={module_name}" in prepared["defines"]


def test_frontend_create_accepts_selected_cpu_rtl_files(tmp_path):
    contract = _custom_cpu_top_contract()
    cpu_dir = tmp_path / "selected cpu rtl"
    cpu_dir.mkdir()
    helper = cpu_dir / "helper.v"
    cpu_top = cpu_dir / "cpu_top.sv"
    helper.write_text("module helper(); endmodule\n", encoding="utf-8")
    cpu_top.write_text(_cpu_top_source(contract), encoding="utf-8")
    request = tmp_path / "create_selected_cpu.json"
    request.write_text(json.dumps({
        "directory": str(tmp_path / "ws_selected_cpu"),
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_rtl_files": [str(helper), str(cpu_top), str(helper)],
        "parameters": {"Design": "chip", "Top module": "ecos_sim_top"},
    }), encoding="utf-8")

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    workspace = load_workspace(str(tmp_path / "ws_selected_cpu"))
    generated = Path(workspace["cpu_filelist"])

    assert generated == tmp_path / "ws_selected_cpu" / "origin" / ".cpu_sources.f"
    assert generated.is_file()
    parsed = PrepareStep._parse_sv_filelist(str(generated))
    assert parsed["rtl_files"] == [helper.resolve(), cpu_top.resolve()]
    assert workspace["required_cpu_top_port_contract"] == contract


def test_frontend_selected_cpu_rtl_detects_difftest_adapter(tmp_path):
    contract = _custom_cpu_top_contract()
    cpu_top = tmp_path / "cpu_top.sv"
    adapter = tmp_path / "cpu_difftest.sv"
    cpu_top.write_text(_cpu_top_source(contract), encoding="utf-8")
    adapter.write_text(
        'module cpu_difftest;\n'
        '  import "DPI-C" function int difftest_step();\n'
        'endmodule\n',
        encoding="utf-8",
    )
    request = tmp_path / "create_selected_cpu_difftest.json"
    request.write_text(json.dumps({
        "directory": str(tmp_path / "ws_selected_cpu_difftest"),
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_rtl_files": [str(adapter), str(cpu_top)],
        "parameters": {"Design": "chip", "Top module": "ecos_sim_top"},
    }), encoding="utf-8")

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    workspace = load_workspace(str(tmp_path / "ws_selected_cpu_difftest"))
    generated = Path(workspace["cpu_filelist"])

    assert workspace["cpu_supports_difftest"] is True
    assert workspace["sim_compile_march"] == "rv32i_zicsr"
    assert "+define+ECOS_DIFFTEST" in generated.read_text(encoding="utf-8")
    assert "ECOS_DIFFTEST" in PrepareStep._parse_sv_filelist(str(generated))["defines"]


def test_frontend_validate_accepts_selected_cpu_rtl_files_without_exposing_temp_path(
    tmp_path,
    capsys,
):
    contract = _custom_cpu_top_contract()
    cpu_top = tmp_path / "cpu_top.sv"
    cpu_top.write_text(_cpu_top_source(contract), encoding="utf-8")
    request = tmp_path / "validate_selected_cpu.json"
    request.write_text(json.dumps({
        "core_id": "custom-filelist",
        "soc_harness_id": "ysyx-am-soc",
        "toolchain_id": "riscv32-unknown-elf",
        "test_suite_id": "cpu-tests",
        "cpu_rtl_files": [str(cpu_top)],
    }), encoding="utf-8")

    assert workspace_cli_run(["validate-config", "--input-json", str(request), "--json"]) == 0
    response = json.loads(capsys.readouterr().out)

    assert response["data"]["normalized"]["cpu_filelist"] == ""
    assert response["data"]["normalized"]["cpu_rtl_files"] == [str(cpu_top.resolve())]


def test_frontend_create_rejects_user_filelist_for_builtin_cpu(tmp_path):
    user_cpu_root = tmp_path / "user_cpu"
    user_cpu_root.mkdir()
    user_cpu_rtl = user_cpu_root / "picorv32_user.v"
    user_cpu_filelist = user_cpu_root / "filelist.cpu.f"
    user_cpu_rtl.write_text(
        "module picorv32(input clk, input resetn, output trap); assign trap = 1'b0; endmodule\n",
        encoding="utf-8",
    )
    user_cpu_filelist.write_text("picorv32_user.v\n", encoding="utf-8")
    request = tmp_path / "create_frontend_user_cpu.json"
    request.write_text(
        json.dumps(
            {
                "directory": str(tmp_path / "ws_frontend_user_cpu"),
                "core_id": "picorv32",
                "soc_harness_id": "ysyx-am-soc",
                "toolchain_id": "riscv32-unknown-elf",
                "test_suite_id": "cpu-tests",
                "cpu_filelist": str(user_cpu_filelist),
                "parameters": {
                    "Design": "chip",
                    "Top module": "ecos_sim_top",
                },
            }
        ),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 1
    assert load_workspace(str(tmp_path / "ws_frontend_user_cpu")) is None


def test_frontend_create_applies_catalog_coremark_profile(tmp_path, monkeypatch):
    monkeypatch.delenv("ECOS_FE_COMPILER_ROOT", raising=False)
    catalog_registry._catalog.cache_clear()

    request = tmp_path / "create_vexriscv_coremark.json"
    request.write_text(
        json.dumps(
            {
                "directory": str(tmp_path / "ws_vexriscv_coremark"),
                "core_id": "vexriscv",
                "soc_harness_id": "ysyx-am-soc",
                "toolchain_id": "riscv32-unknown-elf",
                "test_suite_id": "coremark",
                "parameters": {
                    "Design": "chip",
                    "Top module": "ecos_sim_top",
                },
            }
        ),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    ws = load_workspace(str(tmp_path / "ws_vexriscv_coremark"))

    assert ws["sim_program_names"] == ["coremark"]
    assert ws["sim_compile_march"] == "rv32i_zicsr"
    assert ws["sim_coremark_has_float"] is False
    assert ws["sim_coremark_use_difftest"] is False
    assert ws["sim_run_args"] == ["--max-cycles", "200000000"]


def test_prepare_frontend_detail_returns_readiness_payload(tmp_path, capsys):
    request = tmp_path / "create_prepare_detail.json"
    request.write_text(
        json.dumps(
            {
                "directory": str(tmp_path / "ws_prepare_detail"),
                "core_id": "picorv32",
                "soc_harness_id": "ysyx-am-soc",
                "toolchain_id": "riscv32-unknown-elf",
                "test_suite_id": "cpu-tests",
                "parameters": {
                    "Design": "chip",
                    "Top module": "ecos_sim_top",
                },
            }
        ),
        encoding="utf-8",
    )

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    ws = load_workspace(str(tmp_path / "ws_prepare_detail"))
    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    assert engine.run_step("prepare", rerun=True) == StateEnum.Success

    assert workspace_cli_run([
        "get-info",
        "--directory",
        str(tmp_path / "ws_prepare_detail"),
        "--step",
        "prepare",
        "--id",
        "frontend_detail",
        "--json",
    ]) == 0
    response = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    prepare = response["data"]["info"]["prepare"]

    assert prepare["readiness"]["status"] in {"Ready", "Warning"}
    assert prepare["inputs"]["total_rtl_files"] > 0
    assert prepare["inputs"]["cpu_rtl_files"] > 0
    assert sum(prepare["ownership"].values()) == prepare["inputs"]["total_rtl_files"]
    assert prepare["cpu_top_contract"]["module"] == "cpu_top"
    assert prepare["cpu_top_contract"]["status"] in {"pass", "module_only"}
    assert any(item["label"] == "CPU" and item["value"] == "picorv32" for item in prepare["configuration"])
    assert any(item["label"] == "ecos_sim_top" and item["status"] == "OK" for item in prepare["contracts"])
    assert any(item["label"] == "Sim Top" and item["value"] == "ecos_sim_top" for item in prepare["runtime"])


def test_elab_frontend_detail_returns_readiness_and_hierarchy(tmp_path, capsys, rtl_check_commands):
    rtl = tmp_path / "chip_top.v"
    rtl.write_text(
        """
module leaf(input logic clk);
endmodule

module chip_top(input logic clk);
  leaf u_leaf(.clk(clk));
endmodule
""".strip() + "\n",
        encoding="utf-8",
    )
    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_elab_detail"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_elab_detail"))
    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    assert engine.run_step("prepare", rerun=True) == StateEnum.Success
    assert engine.run_step("elab", rerun=True) == StateEnum.Success

    assert workspace_cli_run([
        "get-info",
        "--directory",
        str(tmp_path / "ws_elab_detail"),
        "--step",
        "elab",
        "--id",
        "frontend_detail",
        "--json",
    ]) == 0
    response = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    elab = response["data"]["info"]["elab"]

    assert elab["readiness"]["status"] == "Ready"
    assert elab["readiness"]["top_module"] == "chip_top"
    assert elab["readiness"]["top_found"] is True
    assert elab["hierarchy"]["top_module"] == "chip_top"
    assert "leaf" in elab["hierarchy"]["top_children"]
    assert elab["next_action"]["target"] == "next"


def test_sim_cflags_auto_include_soc_root_when_missing(tmp_path):
    soc_root = tmp_path / "SoC"
    soc_root.mkdir()
    workspace = {
        "sim_cflags": [],
        "sim_soc_root": str(soc_root),
    }

    args = _sim_cflags_args(workspace)

    assert args == ["-CFLAGS", f"-std=c++20 -I{soc_root}"]


def test_sim_without_testbench_fails_instead_of_fake_success(tmp_path):
    rtl = tmp_path / "chip_top.v"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_no_tb"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_no_tb"))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("sim", rerun=True)

    assert state == StateEnum.Incomplete
    log_path = Path(ws["directory"]) / "sim_verilator" / "report" / "log.txt"
    assert "simulation testbench is not configured" in log_path.read_text(encoding="utf-8")


def test_workspace_create_fills_soc_defaults_for_empty_gui_sim_lists(tmp_path, monkeypatch):
    fe_root = tmp_path / "ecc-fe"
    soc_root = _make_fake_soc_root(fe_root, "SoC")
    cpu_filelist = tmp_path / "cpu" / "filelist.cpu.f"
    cpu_filelist.parent.mkdir()
    (cpu_filelist.parent / "cpu_top.sv").write_text(
        _cpu_top_source(_custom_cpu_top_contract()),
        encoding="utf-8",
    )
    cpu_filelist.write_text("cpu_top.sv\n", encoding="utf-8")
    request = tmp_path / "create.json"
    request.write_text(
        json.dumps(
            {
                "directory": str(tmp_path / "ws_soc_defaults"),
                "cpu_filelist": str(cpu_filelist),
                "soc_variant": "soc2",
                "sim_cflags": [],
                "sim_cpp_sources": [],
                "sim_ldflags": [],
                "parameters": {"Design": "chip", "Top module": "ysyxSoCTop"},
            },
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("ECOS_FE_COMPILER_ROOT", str(fe_root))
    catalog_registry._catalog.cache_clear()

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    ws = load_workspace(str(tmp_path / "ws_soc_defaults"))

    assert ws["soc_wrapper_id"] == "ysyx-am-soc"
    assert ws["soc_variant"] == "soc1"
    assert ws["sim_soc_root"] == str(soc_root)
    assert ws["soc_filelist"] == str(soc_root / "filelist.soc.f")
    assert ws["testbench"] == str(soc_root / "driver" / "main.cpp")
    assert ws["sim_cpp_sources"] == [
        str(soc_root / "driver" / "dpi_mem.cpp"),
        str(soc_root / "driver" / "difftest_stub.cpp"),
    ]
    assert ws["sim_cflags"] == [f"-I{soc_root}"]
    assert ws["sim_ldflags"] == ["-ldl"]
    assert ws["sim_programs_dir"] == str(soc_root / "tests" / "programs")
    assert ws["sim_build_test_script"] == str(soc_root / "scripts" / "build_test.sh")


def test_workspace_create_discovers_external_soc_resource_root(tmp_path, monkeypatch):
    fe_root = tmp_path / "ecc-fe-runtime"
    fe_root.mkdir()
    soc_root = _make_fake_soc_root(tmp_path / "resources", "ysyx-am-soc")
    _write_fake_soc_manifests(soc_root)
    cpu_filelist = tmp_path / "cpu" / "filelist.cpu.f"
    cpu_filelist.parent.mkdir()
    (cpu_filelist.parent / "cpu_top.sv").write_text(
        _cpu_top_source(_custom_cpu_top_contract()),
        encoding="utf-8",
    )
    cpu_filelist.write_text("cpu_top.sv\n", encoding="utf-8")
    request = tmp_path / "create_external_soc.json"
    request.write_text(
        json.dumps(
            {
                "directory": str(tmp_path / "ws_external_soc"),
                "cpu_filelist": str(cpu_filelist),
                "soc_harness_id": "ysyx-am-soc",
                "sim_cflags": [],
                "sim_cpp_sources": [],
                "sim_ldflags": [],
                "parameters": {"Design": "chip", "Top module": "ysyxSoCTop"},
            },
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("ECOS_FE_COMPILER_ROOT", str(fe_root))
    monkeypatch.setenv("ECOS_FE_RESOURCE_ROOTS", str(soc_root))
    catalog_registry._catalog.cache_clear()

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 0
    ws = load_workspace(str(tmp_path / "ws_external_soc"))

    assert ws["soc_wrapper_id"] == "ysyx-am-soc"
    assert ws["sim_soc_root"] == str(soc_root)
    assert ws["soc_filelist"] == str(soc_root / "filelist.soc.f")
    assert ws["testbench"] == str(soc_root / "driver" / "main.cpp")
    assert ws["sim_cpp_sources"] == [
        str(soc_root / "driver" / "dpi_mem.cpp"),
        str(soc_root / "driver" / "difftest_stub.cpp"),
    ]


def test_soc_runtime_options_discovers_external_soc_root(tmp_path, monkeypatch):
    fe_root = tmp_path / "ecc-fe-runtime"
    fe_root.mkdir()
    soc_root = _make_fake_soc_root(tmp_path / "resources", "ysyx-am-soc")
    _write_fake_soc_manifests(soc_root)

    monkeypatch.setenv("ECOS_FE_COMPILER_ROOT", str(fe_root))
    monkeypatch.setenv("ECOS_FE_RESOURCE_ROOTS", str(soc_root))

    options = soc_runtime_options("ysyx-am-soc")

    assert options["sim_soc_root"] == str(soc_root)
    assert options["soc_filelist"] == str(soc_root / "filelist.soc.f")


def test_soc_filelist_script_discovers_examples_resource_root(tmp_path):
    source_soc = Path(__file__).resolve().parent.parent / "fecompiler" / "thirdparty" / "SoC"
    soc_root = tmp_path / "ysyx-am-soc"
    shutil.copytree(source_soc, soc_root)

    examples_root = tmp_path / "ecc-fe-examples"
    cpu_root = examples_root / "examples" / "ysyx_00000000"
    (cpu_root / "rtl").mkdir(parents=True)
    (cpu_root / "rtl" / "ysyx_00000000.sv").write_text(
        "module ysyx_00000000(); endmodule\n",
        encoding="utf-8",
    )
    (cpu_root / "filelist.cpu.f").write_text(
        "rtl/ysyx_00000000.sv\n",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "ECOS_FE_RESOURCE_ROOTS": str(examples_root),
    }
    env.pop("CPU_ROOT", None)
    result = subprocess.run(
        [str(soc_root / "scripts" / "gen_filelists.sh")],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (cpu_root / "filelist.cpu.f").read_text(encoding="utf-8").splitlines() == [
        "rtl/ysyx_00000000.sv",
    ]


def test_external_soc_catalog_can_keep_legacy_builtin_directory(tmp_path, monkeypatch):
    fe_root = tmp_path / "ecc-fe-runtime"
    fe_root.mkdir()
    soc_root = _make_fake_soc_root(tmp_path / "resources", "ysyx-am-soc")
    _write_fake_soc_manifests(soc_root, "fecompiler/thirdparty/SoC")

    monkeypatch.setenv("ECOS_FE_COMPILER_ROOT", str(fe_root))
    monkeypatch.setenv("ECOS_FE_RESOURCE_ROOTS", str(soc_root))
    catalog_registry._catalog.cache_clear()

    payload = catalog_registry.catalog_payload()
    soc = next(item for item in payload["soc_harnesses"] if item["id"] == "ysyx-am-soc")

    assert soc["directory"] == str(soc_root)
    assert all(item["id"] != "ysyx-am-soc" for item in payload["cores"])


def test_workspace_create_rejects_removed_placeholder_soc_harness(tmp_path, monkeypatch):
    fe_root = tmp_path / "ecc-fe"
    old_soc_root = _make_fake_soc_root(fe_root, "SoC")
    cpu_filelist = tmp_path / "cpu" / "filelist.cpu.f"
    cpu_filelist.parent.mkdir()
    cpu_filelist.write_text("", encoding="utf-8")
    request = tmp_path / "create_catalog_soc.json"
    request.write_text(
        json.dumps(
            {
                "directory": str(tmp_path / "ws_catalog_soc"),
                "cpu_filelist": str(cpu_filelist),
                "soc_harness_id": "litex-vexriscv-soc",
                "soc_variant": "litex-vexriscv",
                "soc_filelist": str(old_soc_root / "filelist.soc.f"),
                "sim_soc_root": str(old_soc_root),
                "testbench": str(old_soc_root / "driver" / "main.cpp"),
                "sim_cpp_sources": [
                    str(old_soc_root / "driver" / "dpi_mem.cpp"),
                    str(old_soc_root / "driver" / "difftest.cpp"),
                ],
                "sim_cflags": [f"-I{old_soc_root}"],
                "parameters": {"Design": "chip", "Top module": "ecos_sim_top"},
            },
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("ECOS_FE_COMPILER_ROOT", str(fe_root))
    catalog_registry._catalog.cache_clear()

    assert workspace_cli_run(["create", "--input-json", str(request), "--json"]) == 1
    assert load_workspace(str(tmp_path / "ws_catalog_soc")) is None


@pytest.fixture
def rtl_check_commands(monkeypatch):
    """Record the real elaboration and lint commands without requiring HDL tools."""
    commands = []

    def run_check(cmd, **kwargs):
        commands.append(cmd)
        return ToolResult(0, "")

    monkeypatch.setattr("fecompiler.tools.slang.runner.run_tool", run_check)
    monkeypatch.setattr("fecompiler.tools.verilator.lint.run_tool", run_check)
    return commands


def test_run_step_refreshes_stale_prepare_manifest(tmp_path, rtl_check_commands):
    old_soc = tmp_path / "old_soc.f"
    new_soc = tmp_path / "new_soc.f"
    cpu = tmp_path / "cpu.f"
    old_rtl = tmp_path / "old_soc.v"
    new_rtl = tmp_path / "new_soc.v"
    cpu_rtl = tmp_path / "cpu.v"
    old_rtl.write_text("module old_soc(); endmodule\n", encoding="utf-8")
    new_rtl.write_text("module ecos_sim_top(); endmodule\n", encoding="utf-8")
    cpu_rtl.write_text("module cpu_top(); endmodule\n", encoding="utf-8")
    old_soc.write_text(str(old_rtl) + "\n", encoding="utf-8")
    new_soc.write_text(str(new_rtl) + "\n", encoding="utf-8")
    cpu.write_text(str(cpu_rtl) + "\n", encoding="utf-8")
    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_stale_prepare"),
        parameters={
            "Design": "chip",
            "Top module": "ecos_sim_top",
            "required_cpu_top_module": "cpu_top",
            "soc_wrapper_id": "ysyx-am-soc",
        },
        cpu_filelist=str(cpu),
        soc_filelist=str(old_soc),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_stale_prepare"))
    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()

    assert engine.run_step("prepare", rerun=True) == StateEnum.Success
    manifest = Path(ws["prepared_manifest"])
    assert str(old_rtl) in manifest.read_text(encoding="utf-8")

    params_path = Path(ws["parameters_path"])
    params = json.loads(params_path.read_text(encoding="utf-8"))
    params["soc_filelist"] = str(new_soc)
    params_path.write_text(json.dumps(params), encoding="utf-8")
    ws = load_workspace(str(tmp_path / "ws_stale_prepare"))
    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()

    assert workspace_cli_run([
        "run-step",
        "--directory",
        str(tmp_path / "ws_stale_prepare"),
        "--step",
        "lint",
        "--json",
    ]) == 0
    refreshed = json.loads(manifest.read_text(encoding="utf-8"))
    assert str(new_rtl) in refreshed["rtl_files"]
    assert str(old_rtl) not in refreshed["rtl_files"]
    lint_cmd, = rtl_check_commands
    assert "--lint-only" in lint_cmd
    assert str(new_rtl) in lint_cmd and str(old_rtl) not in lint_cmd


def test_workspace_load_repairs_old_frontend_soc_workspace_defaults(tmp_path, monkeypatch):
    fe_root = tmp_path / "ecc-fe"
    soc_root = _make_fake_soc_root(fe_root, "SoC")
    cpu_filelist = tmp_path / "cpu" / "filelist.cpu.f"
    cpu_filelist.parent.mkdir()
    cpu_filelist.write_text("", encoding="utf-8")
    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_old_soc"),
        parameters={"Design": "chip", "Top module": "ysyxSoCTop", "soc_variant": "soc3"},
        cpu_filelist=str(cpu_filelist),
    )
    create_workspace(spec)

    monkeypatch.setenv("ECOS_FE_COMPILER_ROOT", str(fe_root))

    assert workspace_cli_run(["load", "--directory", str(tmp_path / "ws_old_soc"), "--json"]) == 0
    ws = load_workspace(str(tmp_path / "ws_old_soc"))

    assert ws["soc_wrapper_id"] == "ysyx-am-soc"
    assert ws["soc_variant"] == "soc1"
    assert ws["sim_soc_root"] == str(soc_root)
    assert ws["soc_filelist"] == str(soc_root / "filelist.soc.f")
    assert ws["testbench"] == str(soc_root / "driver" / "main.cpp")
    assert ws["sim_cflags"] == [f"-I{soc_root}"]


def test_workspace_help_uses_typer_when_available(capsys):
    if not workspace_cli._typer_available():
        return

    assert workspace_cli_run(["--help"]) == 0

    output = capsys.readouterr().out
    assert "Usage: ecc-fe workspace" in output
    assert "create" in output
    assert "run-step" in output


def test_workspace_create_help_lists_gui_compatible_options(capsys):
    if not workspace_cli._typer_available():
        return

    assert workspace_cli_run(["create", "--help"]) == 0

    output = capsys.readouterr().out
    assert "Usage: ecc-fe workspace create" in output
    assert "--input-json" in output
    assert "--design-kind" in output
    assert "--cpu-filelist" in output
    assert "--cpu-rtl" in output
    assert "--cpu-top-module" in output
    assert "--soc-variant" in output
    assert "--sim-cpp" in output
    assert "--sim-program-source" in output


def test_workspace_cli_falls_back_to_argparse_when_typer_is_missing(
    tmp_path,
    monkeypatch,
    capsys,
):
    import fecompiler.cli.workspace as workspace_module

    monkeypatch.setattr(workspace_module, "click", None)
    monkeypatch.setattr(workspace_module, "typer", None)

    assert workspace_module.run(["load", "--directory", str(tmp_path / "missing"), "--json"]) == 1

    response = json.loads(capsys.readouterr().out)
    assert response["cmd"] == "load_workspace"
    assert response["response"] == "failed"
    assert response["data"]["directory"] == str(tmp_path / "missing")


def test_sim_suite_switching_resets_cpu_and_coremark_runtime_fields(tmp_path):
    programs_dir = tmp_path / "programs"
    programs_dir.mkdir()
    for name in ("add", "load-store", "fib", "coremark"):
        (programs_dir / f"{name}.c").write_text("int main() { return 0; }\n", encoding="utf-8")
    soc_root = tmp_path / "SoC"
    soc_root.mkdir()
    (soc_root / "filelist.soc.f").write_text("", encoding="utf-8")
    workspace = {
        "sim_programs_dir": str(programs_dir),
        "sim_soc_root": str(soc_root),
        "soc_filelist": str(soc_root / "filelist.soc.f"),
    }

    _apply_sim_test_suite(workspace, "coremark")
    assert workspace["sim_program_names"] == ["coremark"]
    assert workspace["sim_build_all_programs"] is False
    assert "--diff" not in workspace["sim_run_args"]
    assert workspace["sim_compile_opt_level"] == "-O2"

    _apply_sim_test_suite(workspace, "cpu_tests", "selected", ["fib"])
    assert workspace["sim_program_names"] == ["fib"]
    assert workspace["sim_build_all_programs"] is False
    assert "--diff" in workspace["sim_run_args"]
    assert "--timeout-ok" not in workspace["sim_run_args"]

    _apply_sim_test_suite(workspace, "cpu_tests", "all", [])
    assert workspace["sim_program_names"] == []
    assert workspace["sim_build_all_programs"] is True
    assert "--diff" in workspace["sim_run_args"]
    assert "--timeout-ok" not in workspace["sim_run_args"]


def test_build_all_programs_skips_coremark_benchmark(tmp_path, monkeypatch):
    soc_root = tmp_path / "SoC"
    programs_dir = soc_root / "tests" / "programs"
    build_script = soc_root / "scripts" / "build_test.sh"
    programs_dir.mkdir(parents=True)
    build_script.parent.mkdir(parents=True)
    (soc_root / "filelist.soc.f").write_text("", encoding="utf-8")
    (programs_dir / "add.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    (programs_dir / "coremark.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    build_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    build_script.chmod(0o755)

    run_calls: list[list[str]] = []
    captured_env: dict[str, str] = {}

    def _fake_run(cmd, capture_output=True, text=True, env=None):
        run_calls.append(list(cmd))
        captured_env.update(env or {})
        name = cmd[cmd.index("--name") + 1]
        out_dir = Path(cmd[cmd.index("--out_dir") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{name}.soc.bin").write_bytes(b"\x00")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    images, ok = _prepare_sim_images(
        {
            "soc_filelist": str(soc_root / "filelist.soc.f"),
            "sim_build_all_programs": True,
            "sim_programs_dir": str(programs_dir),
            "sim_compile_opt_level": "-Os",
            "sim_compile_march": "rv32i_zicsr",
            "sim_compile_mabi": "ilp32",
        },
        case_output_root=tmp_path / "cases",
    )

    assert ok is True
    assert [call[call.index("--name") + 1] for call in run_calls] == ["add"]
    assert {Path(image).name for image in images} == {"add.soc.bin"}
    assert captured_env["ECOS_SIM_OPT_LEVEL"] == "-Os"
    assert captured_env["ECOS_SIM_MARCH"] == "rv32i_zicsr"
    assert captured_env["ECOS_SIM_MABI"] == "ilp32"


def test_coremark_build_env_uses_workspace_compile_options(tmp_path, monkeypatch):
    soc_root = tmp_path / "SoC"
    programs_dir = soc_root / "tests" / "programs"
    build_script = soc_root / "scripts" / "build_test.sh"
    programs_dir.mkdir(parents=True)
    build_script.parent.mkdir(parents=True)
    (soc_root / "filelist.soc.f").write_text("", encoding="utf-8")
    (programs_dir / "coremark.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    build_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    build_script.chmod(0o755)

    captured_env: dict[str, str] = {}

    def _fake_run(cmd, capture_output=True, text=True, env=None):
        captured_env.update(env or {})
        name = cmd[cmd.index("--name") + 1]
        out_dir = Path(cmd[cmd.index("--out_dir") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{name}.soc.bin").write_bytes(b"\x00")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    build_log = tmp_path / "build.log"
    images, ok = _prepare_sim_images(
        {
            "soc_filelist": str(soc_root / "filelist.soc.f"),
            "sim_programs_dir": str(programs_dir),
            "sim_program_names": ["coremark"],
            "sim_compile_preset": "speed",
            "sim_compile_opt_level": "-O3",
            "sim_compile_march": "rv32imc_zicsr",
            "sim_compile_mabi": "ilp32",
            "sim_compile_extra_cflags": ["-funroll-loops"],
            "sim_coremark_iterations": 64,
            "sim_coremark_total_data_size": 2000,
            "sim_coremark_has_float": False,
        },
        build_log_path=build_log,
        case_output_root=tmp_path / "cases",
    )

    assert ok is True
    assert {Path(image).name for image in images} == {"coremark.soc.bin"}
    assert captured_env["ECOS_SIM_OPT_LEVEL"] == "-O3"
    assert captured_env["ECOS_SIM_MARCH"] == "rv32imc_zicsr"
    assert captured_env["ECOS_SIM_MABI"] == "ilp32"
    assert captured_env["ECOS_SIM_EXTRA_CFLAGS"] == "-funroll-loops"
    assert captured_env["ECOS_SIM_EXTRA_CFLAGS_LINES"] == "-funroll-loops"
    assert captured_env["ECOS_COREMARK_ITERATIONS"] == "64"
    assert captured_env["ECOS_COREMARK_TOTAL_DATA_SIZE"] == "2000"
    assert captured_env["ECOS_COREMARK_HAS_FLOAT"] == "0"
    assert "coremark compile preset=speed opt=-O3" in build_log.read_text(encoding="utf-8")


def test_ibex_program_build_uses_entry_offset(tmp_path, monkeypatch):
    soc_root = tmp_path / "SoC"
    programs_dir = soc_root / "tests" / "programs"
    build_script = soc_root / "scripts" / "build_test.sh"
    programs_dir.mkdir(parents=True)
    build_script.parent.mkdir(parents=True)
    (soc_root / "filelist.soc.f").write_text("", encoding="utf-8")
    (programs_dir / "string.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    build_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    build_script.chmod(0o755)

    captured_env: dict[str, str] = {}

    def _fake_run(cmd, capture_output=True, text=True, env=None):
        captured_env.update(env or {})
        name = cmd[cmd.index("--name") + 1]
        out_dir = Path(cmd[cmd.index("--out_dir") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{name}.soc.bin").write_bytes(b"\x00")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    build_log = tmp_path / "build.log"
    images, ok = _prepare_sim_images(
        {
            "cpu_wrapper_id": "ibex",
            "soc_filelist": str(soc_root / "filelist.soc.f"),
            "sim_programs_dir": str(programs_dir),
            "sim_program_names": ["string"],
        },
        build_log_path=build_log,
        case_output_root=tmp_path / "cases",
    )

    assert ok is True
    assert {Path(image).name for image in images} == {"string.soc.bin"}
    assert captured_env["SOC_PROGRAM_ENTRY_OFFSET"] == "0x80"
    assert "ibex program entry offset=0x80" in build_log.read_text(encoding="utf-8")


def test_program_build_failure_does_not_reuse_stale_images(tmp_path, monkeypatch):
    soc_root = tmp_path / "SoC"
    programs_dir = soc_root / "tests" / "programs"
    build_script = soc_root / "scripts" / "build_test.sh"
    stale_image = tmp_path / "old" / "coremark.soc.bin"
    programs_dir.mkdir(parents=True)
    build_script.parent.mkdir(parents=True)
    stale_image.parent.mkdir()
    (soc_root / "filelist.soc.f").write_text("", encoding="utf-8")
    (programs_dir / "coremark.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    build_script.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    build_script.chmod(0o755)
    stale_image.write_bytes(b"stale")

    def _fake_run(cmd, capture_output=True, text=True, env=None):
        return SimpleNamespace(returncode=1, stdout="", stderr="compile failed\n")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    build_log = tmp_path / "build.log"
    images, ok = _prepare_sim_images(
        {
            "soc_filelist": str(soc_root / "filelist.soc.f"),
            "sim_programs_dir": str(programs_dir),
            "sim_program_names": ["coremark"],
            "sim_images": [str(stale_image)],
        },
        build_log_path=build_log,
        case_output_root=tmp_path / "cases",
    )

    assert ok is False
    assert images == []
    assert str(stale_image) not in build_log.read_text(encoding="utf-8")


def test_default_sim_smoke_suite_uses_one_case_not_all(tmp_path):
    programs_dir = tmp_path / "programs"
    programs_dir.mkdir()
    for name in ("add", "load-store", "fib"):
        (programs_dir / f"{name}.c").write_text("int main() { return 0; }\n", encoding="utf-8")
    workspace = {"sim_programs_dir": str(programs_dir)}

    _apply_default_sim_smoke_suite(workspace)

    assert workspace["sim_build_all_programs"] is False
    assert workspace["sim_program_names"] == ["add"]


# ── run_all ────────────────────────────────────────────────────────────────────

def test_sim_io_failure_recorded_and_cleared_on_retry(tmp_path, monkeypatch):
    engine, _ = _build_engine(tmp_path)

    def full(step):
        raise OSError(28, "No space left on device", "cases.json")

    monkeypatch.setattr(engine, "_run_single_step", full)
    assert engine.run_step("sim", rerun=True) == StateEnum.Incomplete
    assert "cases.json" in engine.get_step("sim", "verilator")["info"]["io_error"]
    monkeypatch.setattr(engine, "_run_single_step", lambda step: None)
    monkeypatch.setattr(engine, "_check_step_result", lambda step: False)
    assert engine.run_step("sim", rerun=True) == StateEnum.Incomplete
    assert "io_error" not in engine.get_step("sim", "verilator")["info"]


def test_run_all_stops_at_sim_without_testbench(tmp_path, rtl_check_commands):
    engine, ws = _build_engine(tmp_path)
    ok, reports = engine.run_all()
    assert ok is False
    assert len(reports) == len(DEFAULT_FLOW_STEPS)
    assert [report["step"] for report in reports] == [name for name, _ in DEFAULT_FLOW_STEPS]
    assert all(report["state"] == "Success" for report in reports[:-1])
    assert reports[-1]["step"] == "sim"
    assert reports[-1]["state"] == "Incomplete"
    assert "testbench is not configured" in Path(reports[-1]["log_file"]).read_text()
    elab, lint = rtl_check_commands
    assert ws["origin_verilog"] in elab
    assert "--lint-only" in lint and ws["origin_verilog"] in lint


def test_run_all_with_rerun_stops_at_sim_without_testbench(tmp_path, rtl_check_commands):
    engine, _ = _build_engine(tmp_path)
    engine.run_all()
    first_run = rtl_check_commands.copy()
    rtl_check_commands.clear()
    ok, reports = engine.run_all(rerun=True)
    assert ok is False
    assert engine.get_step("sim", "verilator")["state"] == "Incomplete"
    assert "testbench is not configured" in Path(reports[-1]["log_file"]).read_text()
    assert len(first_run) == 2 and rtl_check_commands == first_run


# ── load ───────────────────────────────────────────────────────────────────────

def test_load_restores_state_from_disk(tmp_path):
    engine, ws = _build_engine(tmp_path)
    engine.set_state(name=FIRST_STEP, tool=FIRST_TOOL, state=StateEnum.Success)
    engine2 = EngineFlow(workspace=load_workspace(ws["directory"]))
    engine2.load()
    assert engine2.get_step(FIRST_STEP, FIRST_TOOL)["state"] == "Success"


def test_sync_flow_drops_non_default_steps(tmp_path):
    engine, ws = _build_engine(tmp_path)
    flow_path = Path(ws["flow_path"])
    flow = json.loads(flow_path.read_text(encoding="utf-8"))
    flow["steps"].append(
        {
            "name": "legacy_step",
            "tool": "ecc",
            "state": "Success",
            "runtime": "00:00:01",
            "peak memory (mb)": 0,
            "info": {},
        }
    )
    flow_path.write_text(json.dumps(flow, indent=2), encoding="utf-8")

    synced = EngineFlow(workspace=load_workspace(ws["directory"]))
    names = [s["name"] for s in synced.flow["steps"]]
    assert names == [name for name, _ in DEFAULT_FLOW_STEPS]


def test_sim_compile_failure_is_incomplete(tmp_path):
    bad_rtl = tmp_path / "bad_top.v"
    bad_rtl.write_text("module chip_top( ; endmodule\n", encoding="utf-8")
    tb = tmp_path / "tb.cpp"
    tb.write_text("int main(){return 0;}\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_bad"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(bad_rtl),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_bad"))
    ws["testbench"] = str(tb)

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("sim", rerun=True)

    assert state == StateEnum.Incomplete
    assert engine.get_step("sim", "verilator")["state"] == "Incomplete"


def test_prepare_merges_cpu_and_soc_filelists(tmp_path):
    cpu_root = tmp_path / "cpu"
    soc_root = tmp_path / "soc"
    cpu_inc = cpu_root / "include"
    soc_inc = soc_root / "include"
    cpu_root.mkdir()
    soc_root.mkdir()
    cpu_inc.mkdir()
    soc_inc.mkdir()

    (cpu_root / "cpu_top.sv").write_text("module cpu_top(); endmodule\n", encoding="utf-8")
    (soc_root / "soc_top.v").write_text("module soc_top(); endmodule\n", encoding="utf-8")
    (cpu_root / "filelist.cpu.f").write_text(
        "+incdir+include\n+define+CPU_CFG=1\ncpu_top.sv\n",
        encoding="utf-8",
    )
    (soc_root / "filelist.soc.f").write_text(
        "+incdir+include\n+define+SOC_CFG=1\nsoc_top.v\n",
        encoding="utf-8",
    )

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_prepare"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        cpu_filelist=str(cpu_root / "filelist.cpu.f"),
        soc_filelist=str(soc_root / "filelist.soc.f"),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_prepare"))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("prepare", rerun=True)

    merged = Path(ws["directory"]) / "prepare_fe" / "output" / "merged_rtl.f"
    manifest = Path(ws["directory"]) / "prepare_fe" / "output" / "prepared_inputs.json"
    lines = [l.strip() for l in merged.read_text(encoding="utf-8").splitlines() if l.strip()]
    prepared = json.loads(manifest.read_text(encoding="utf-8"))

    assert state == StateEnum.Success
    assert len(lines) == 2
    assert ws["prepared_manifest"] == str(manifest)
    assert set(prepared["rtl_files"]) == set(lines)
    assert set(prepared["incdirs"]) == {str(cpu_inc.resolve()), str(soc_inc.resolve())}
    assert prepared["defines"] == ["CPU_CFG=1", "SOC_CFG=1"]
    assert prepared["ownership"] == {"cpu": 1, "soc": 1}
    assert {item["path"]: item["ownership"] for item in prepared["rtl_sources"]} == {
        str((cpu_root / "cpu_top.sv").resolve()): "cpu",
        str((soc_root / "soc_top.v").resolve()): "soc",
    }


def test_prepare_separates_cpu_and_soc_dependencies(tmp_path):
    for directory in ("cpu", "soc", "shared", "thirdparty"):
        (tmp_path / directory).mkdir()
    (tmp_path / "cpu/list.f").write_text("cpu.sv\n-y ../missing\n")
    (tmp_path / "cpu/cpu.sv").write_text(
        '`include "../shared/core.svh"\n`include "../thirdparty/vendor.svh"\n'
        '`ifdef OFF\n`include "soc_only.svh"\n`endif\n'
        '`include "../shared/platform.svh"\nmodule cpu_top; endmodule\n'
    )
    (tmp_path / "soc/list.f").write_text("soc.sv ../shared/platform.svh\n")
    (tmp_path / "soc/soc.sv").write_text(
        '`ifdef OFF\n`include "cpu_only.svh"\n`endif\n'
        '`include "../shared/wrapper.svh"\nmodule chip; endmodule\n'
    )
    (tmp_path / "shared/platform.svh").write_text('`include "nested.svh"\n')
    for name in ("shared/core.svh", "shared/nested.svh", "shared/wrapper.svh", "thirdparty/vendor.svh",
                 "soc/soc_only.svh", "cpu/cpu_only.svh"):
        (tmp_path / name).touch()
    create_workspace(CreateWorkspaceData(
        directory=str(tmp_path / "ws"), parameters={"Design": "chip", "Top module": "chip"},
        cpu_filelist=str(tmp_path / "cpu/list.f"), soc_filelist=str(tmp_path / "soc/list.f"),
    ))
    ws = load_workspace(str(tmp_path / "ws"))
    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    assert engine.run_step("prepare", rerun=True) == StateEnum.Success
    owners = rtl_ownership_map(ws)
    assert owners[str(tmp_path / "shared/core.svh")] == "cpu"
    assert owners[str(tmp_path / "shared/platform.svh")] == "soc"
    assert owners[str(tmp_path / "shared/nested.svh")] == "soc"
    assert owners[str(tmp_path / "soc/soc_only.svh")] == "soc"
    assert owners[str(tmp_path / "cpu/cpu_only.svh")] == "cpu"
    assert owners[str(tmp_path / "shared/wrapper.svh")] == "soc"
    assert owners[str(tmp_path / "thirdparty/vendor.svh")] == "third_party"
    assert len(rtl_ownership_map(ws, include_dependencies=False)) == 2


def test_prepare_keeps_soc_entries_without_compatibility_filtering(tmp_path):
    cpu_root = tmp_path / "cpu"
    soc_root = tmp_path / "soc"
    cpu_root.mkdir()
    soc_root.mkdir()

    cpu_top = cpu_root / "cpu_top.v"
    soc_helper = soc_root / "soc_helper.sv"
    soc_top = soc_root / "ecos_sim_top.v"
    cpu_top.write_text("module cpu_top(); endmodule\n", encoding="utf-8")
    soc_helper.write_text("module soc_helper(); endmodule\n", encoding="utf-8")
    soc_top.write_text("module ecos_sim_top(); endmodule\n", encoding="utf-8")
    (cpu_root / "filelist.cpu.f").write_text("cpu_top.v\n", encoding="utf-8")
    (soc_root / "filelist.soc.f").write_text("ecos_sim_top.v\nsoc_helper.sv\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_prepare_filter"),
        parameters={
            "Design": "chip",
            "Top module": "ecos_sim_top",
            "required_cpu_top_module": "cpu_top",
        },
        cpu_filelist=str(cpu_root / "filelist.cpu.f"),
        soc_filelist=str(soc_root / "filelist.soc.f"),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_prepare_filter"))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("prepare", rerun=True)

    manifest = Path(ws["directory"]) / "prepare_fe" / "output" / "prepared_inputs.json"
    prepared = json.loads(manifest.read_text(encoding="utf-8"))

    assert state == StateEnum.Success
    assert str(cpu_top.resolve()) in prepared["rtl_files"]
    assert str(soc_top.resolve()) in prepared["rtl_files"]
    assert str(soc_helper.resolve()) in prepared["rtl_files"]


def test_prepare_does_not_generate_cpu_alias_for_cpu_top_filelist(tmp_path):
    cpu_root = tmp_path / "cpu"
    soc_root = tmp_path / "soc"
    cpu_root.mkdir()
    soc_root.mkdir()

    cpu_top = cpu_root / "cpu_top.v"
    soc_top = soc_root / "ecos_sim_top.v"
    cpu_top.write_text("module cpu_top(); endmodule\n", encoding="utf-8")
    soc_top.write_text("module ecos_sim_top(); endmodule\n", encoding="utf-8")
    (cpu_root / "filelist.cpu.f").write_text("cpu_top.v\n", encoding="utf-8")
    (soc_root / "filelist.soc.f").write_text("ecos_sim_top.v\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_prepare_generated_alias"),
        parameters={
            "Design": "chip",
            "Top module": "ecos_sim_top",
            "required_cpu_top_module": "cpu_top",
        },
        cpu_filelist=str(cpu_root / "filelist.cpu.f"),
        soc_filelist=str(soc_root / "filelist.soc.f"),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_prepare_generated_alias"))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("prepare", rerun=True)

    manifest = Path(ws["directory"]) / "prepare_fe" / "output" / "prepared_inputs.json"
    prepared = json.loads(manifest.read_text(encoding="utf-8"))

    assert state == StateEnum.Success
    assert str(cpu_top.resolve()) in prepared["rtl_files"]
    assert str(soc_top.resolve()) in prepared["rtl_files"]
    assert not (Path(ws["directory"]) / "prepare_fe" / "output" / "generated_standard_cpu_wrapper.sv").exists()


def test_prepare_fails_when_frontend_workspace_has_duplicate_cpu_top(tmp_path):
    cpu_root = tmp_path / "cpu"
    soc_root = tmp_path / "soc"
    cpu_root.mkdir()
    soc_root.mkdir()

    (cpu_root / "cpu_top_a.v").write_text("module cpu_top(); endmodule\n", encoding="utf-8")
    duplicate_cpu_top = soc_root / "cpu_top_b.v"
    duplicate_cpu_top.write_text("module cpu_top(); endmodule\n", encoding="utf-8")
    (cpu_root / "filelist.cpu.f").write_text(
        f"cpu_top_a.v\n{soc_root / 'cpu_top_b.v'}\n",
        encoding="utf-8",
    )

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_prepare_duplicate_alias"),
        parameters={
            "Design": "chip",
            "Top module": "ecos_sim_top",
            "required_cpu_top_module": "cpu_top",
            "soc_wrapper_id": "ysyx-am-soc",
        },
        cpu_filelist=str(cpu_root / "filelist.cpu.f"),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_prepare_duplicate_alias"))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("prepare", rerun=True)

    assert state == StateEnum.Incomplete
    prepare_subflow = (Path(ws["directory"]) / "prepare_fe" / "subflow.json").read_text(encoding="utf-8")
    assert "requires exactly one cpu_top module" in prepare_subflow
    prepare_report = json.loads(
        (Path(ws["directory"]) / "prepare_fe" / "report" / "prepare.rpt").read_text(
            encoding="utf-8"
        )
    )
    assert prepare_report["contracts"][0]["status"] == "failed"
    qor_summary = json.loads(
        (
            Path(ws["directory"])
            / "prepare_fe"
            / "analysis"
            / "qor_summary.json"
        ).read_text(encoding="utf-8")
    )
    assert qor_summary["quality_status"] == "blocked"
    assert qor_summary["gates"][0]["state"] == "failed"
    first_fingerprint = qor_summary["context"]["comparison"]["fingerprint"]

    duplicate_cpu_top.write_text(
        "module cpu_top(input logic changed); endmodule\n",
        encoding="utf-8",
    )
    assert engine.run_step("prepare", rerun=True) == StateEnum.Incomplete
    rerun_summary = json.loads(
        (
            Path(ws["directory"])
            / "prepare_fe"
            / "analysis"
            / "qor_summary.json"
        ).read_text(encoding="utf-8")
    )
    assert rerun_summary["context"]["comparison"]["fingerprint"] != first_fingerprint


def test_prepare_revalidates_persisted_cpu_top_port_contract(tmp_path):
    contract = [
        {"name": "clock", "direction": "input", "width": 1},
        {"name": "address", "direction": "output", "width": 32},
    ]
    cpu_top = tmp_path / "cpu_top.sv"
    cpu_filelist = tmp_path / "filelist.cpu.f"
    soc_top = tmp_path / "ecos_sim_top.sv"
    soc_filelist = tmp_path / "filelist.soc.f"
    cpu_top.write_text(_cpu_top_source(contract), encoding="utf-8")
    cpu_filelist.write_text("cpu_top.sv\n", encoding="utf-8")
    soc_top.write_text("module ecos_sim_top(); endmodule\n", encoding="utf-8")
    soc_filelist.write_text("ecos_sim_top.sv\n", encoding="utf-8")
    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_prepare_contract"),
        parameters={
            "Design": "chip",
            "Top module": "ecos_sim_top",
            "required_cpu_top_module": "cpu_top",
            "required_cpu_top_ports": [port["name"] for port in contract],
            "required_cpu_top_port_contract": contract,
        },
        cpu_filelist=str(cpu_filelist),
        soc_filelist=str(soc_filelist),
    )
    create_workspace(spec)
    workspace = load_workspace(str(tmp_path / "ws_prepare_contract"))
    engine = EngineFlow(workspace=workspace)
    engine.create_step_workspaces()

    assert engine.run_step("prepare", rerun=True) == StateEnum.Success
    manifest = json.loads(Path(workspace["prepared_manifest"]).read_text(encoding="utf-8"))
    assert manifest["cpu_top_contract"]["status"] == "pass"
    assert manifest["cpu_top_contract"]["expected_ports"] == 2
    prepare_report_path = (
        Path(workspace["directory"]) / "prepare_fe" / "report" / "prepare.rpt"
    )
    prepare_report = json.loads(prepare_report_path.read_text(encoding="utf-8"))
    assert prepare_report["readiness"]["interface"] == {
        "applicable": True,
        "verified": True,
        "expected_ports": 2,
        "matched_ports": 2,
        "missing_ports": 0,
        "extra_ports": 0,
        "mismatched_ports": 0,
    }
    prepare_qor = json.loads(
        (
            Path(workspace["directory"])
            / "prepare_fe"
            / "analysis"
            / "qor_summary.json"
        ).read_text(encoding="utf-8")
    )
    assert prepare_qor["score"]["value"] == 100

    cpu_top.write_text(_cpu_top_source([
        contract[0],
        {"name": "address", "direction": "output", "width": 16},
    ]), encoding="utf-8")

    assert engine.run_step("prepare", rerun=True) == StateEnum.Incomplete
    subflow = json.loads((Path(workspace["directory"]) / "prepare_fe" / "subflow.json").read_text())
    collect = next(step for step in subflow["steps"] if step["name"] == "collect inputs")
    assert "address: expected output[32], found output[16]" in collect["info"]["error"]
    prepare_report = json.loads(
        (
            Path(workspace["directory"])
            / "prepare_fe"
            / "report"
            / "prepare.rpt"
        ).read_text(encoding="utf-8")
    )
    assert prepare_report["contracts"][0]["status"] == "failed"
    qor_summary = json.loads(
        (
            Path(workspace["directory"])
            / "prepare_fe"
            / "analysis"
            / "qor_summary.json"
        ).read_text(encoding="utf-8")
    )
    assert qor_summary["quality_status"] == "blocked"
    assert qor_summary["gates"][0]["state"] == "failed"
    assert qor_summary["score"]["value"] == 77.5


def test_prepare_supports_nested_filelist_and_multi_tokens(tmp_path):
    cpu_root = tmp_path / "cpu"
    sub_root = cpu_root / "sub"
    inc_a = cpu_root / "inc_a"
    inc_b = cpu_root / "inc_b"
    cpu_root.mkdir()
    sub_root.mkdir()
    inc_a.mkdir()
    inc_b.mkdir()

    (cpu_root / "cpu_top.sv").write_text("module cpu_top(); endmodule\n", encoding="utf-8")
    (sub_root / "sub_top.v").write_text("module sub_top(); endmodule\n", encoding="utf-8")
    (cpu_root / "nested.f").write_text(
        "+incdir+inc_b\n+define+SUB_CFG=1\nsub/sub_top.v\n",
        encoding="utf-8",
    )
    (cpu_root / "filelist.cpu.f").write_text(
        "+incdir+inc_a+inc_b\n+define+CPU_CFG=1+SUB_CFG=1\n-f nested.f\ncpu_top.sv\n",
        encoding="utf-8",
    )

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_prepare_nested"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        cpu_filelist=str(cpu_root / "filelist.cpu.f"),
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_prepare_nested"))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("prepare", rerun=True)

    manifest = Path(ws["directory"]) / "prepare_fe" / "output" / "prepared_inputs.json"
    prepared = json.loads(manifest.read_text(encoding="utf-8"))

    assert state == StateEnum.Success
    assert len(prepared["rtl_files"]) == 2
    assert set(prepared["incdirs"]) == {str(inc_a.resolve()), str(inc_b.resolve())}
    assert prepared["defines"] == ["CPU_CFG=1", "SUB_CFG=1"]


def test_sim_supports_extra_cpp_flags_and_runtime_args(tmp_path, monkeypatch):
    rtl = tmp_path / "chip_top.v"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    tb = tmp_path / "tb_main.cpp"
    helper = tmp_path / "tb_helper.cpp"
    inc = tmp_path / "include"
    img = tmp_path / "tests" / "out" / "min2.soc.bin"
    inc.mkdir()
    img.parent.mkdir(parents=True)
    img.write_bytes(b"\x00")
    tb.write_text("int main(int argc, char** argv){ return 0; }\n", encoding="utf-8")
    helper.write_text("int helper(){return 0;}\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_sim_opts"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
        testbench=str(tb),
        sim_cpp_sources=[str(helper)],
        sim_cflags=[f"-I{inc}", "-O2"],
        sim_ldflags=["-lm"],
        sim_run_args=["--image", str(img), "--max-cycles", "100"],
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_sim_opts"))

    run_calls: list[list[str]] = []

    def _fake_run(cmd, capture_output=True, text=True):
        run_calls.append(list(cmd))
        if _is_verilator_compile_cmd(cmd):
            _write_fake_sim_binary(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="HIT GOOD TRAP\n", stderr="")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("sim", rerun=True)

    compile_cmd = next(c for c in run_calls if _is_verilator_compile_cmd(c))
    simulate_cmd = next(c for c in run_calls if not _is_verilator_compile_cmd(c))

    assert state == StateEnum.Success
    assert str(tb.resolve()) in compile_cmd
    assert str(helper.resolve()) in compile_cmd
    assert "--timing" in compile_cmd
    assert "-CFLAGS" in compile_cmd
    assert f"-I{inc}" in compile_cmd[compile_cmd.index("-CFLAGS") + 1]
    assert "-LDFLAGS" in compile_cmd
    assert "-lm" in compile_cmd[compile_cmd.index("-LDFLAGS") + 1]
    assert "--image" in simulate_cmd
    assert simulate_cmd[simulate_cmd.index("--image") + 1] == str(img)
    assert "--max-cycles" in simulate_cmd
    assert simulate_cmd[simulate_cmd.index("--max-cycles") + 1] == "100"
    assert "--wave" in simulate_cmd
    expected_wave = (
        Path(ws["directory"]) / "sim_verilator" / "output" / "cases" / "min2.soc" / "wave.vcd"
    ).resolve()
    assert Path(simulate_cmd[simulate_cmd.index("--wave") + 1]) == expected_wave


def test_sim_resolves_relative_include_flag_from_workspace_root(tmp_path, monkeypatch):
    rtl = tmp_path / "chip_top.v"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    tb = tmp_path / "tb_main.cpp"
    helper = tmp_path / "tb_helper.cpp"
    inc = tmp_path / "fecompiler" / "thirdparty" / "SoC"
    inc.mkdir(parents=True)
    tb.write_text("int main(int argc, char** argv){ return 0; }\n", encoding="utf-8")
    helper.write_text("int helper(){return 0;}\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_sim_rel_inc"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
        testbench=str(tb),
        sim_cpp_sources=[str(helper)],
        sim_cflags=["-Ifecompiler/thirdparty/SoC"],
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_sim_rel_inc"))

    run_calls: list[list[str]] = []

    def _fake_run(cmd, capture_output=True, text=True):
        run_calls.append(list(cmd))
        if _is_verilator_compile_cmd(cmd):
            _write_fake_sim_binary(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="HIT GOOD TRAP\n", stderr="")

    monkeypatch.setenv("BUILD_WORKSPACE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))
    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("sim", rerun=True)

    compile_cmd = next(c for c in run_calls if _is_verilator_compile_cmd(c))
    cflags = compile_cmd[compile_cmd.index("-CFLAGS") + 1]

    assert state == StateEnum.Success
    assert f"-I{inc.resolve()}" in cflags


def test_sim_runs_multiple_images_with_separate_logs(tmp_path, monkeypatch):
    rtl = tmp_path / "chip_top.v"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    tb = tmp_path / "tb_main.cpp"
    helper = tmp_path / "tb_helper.cpp"
    img1 = tmp_path / "tests" / "out" / "a.soc.bin"
    img2 = tmp_path / "tests" / "out" / "b.soc.bin"
    img1.parent.mkdir(parents=True, exist_ok=True)
    img1.write_bytes(b"\x01")
    img2.write_bytes(b"\x02")
    tb.write_text("int main(int argc, char** argv){ return 0; }\n", encoding="utf-8")
    helper.write_text("int helper(){return 0;}\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_sim_multi"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
        testbench=str(tb),
        sim_cpp_sources=[str(helper)],
        sim_run_args=["--max-cycles", "100"],
        sim_images=[str(img1), str(img2)],
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_sim_multi"))

    run_calls: list[list[str]] = []

    def _fake_run(cmd, capture_output=True, text=True):
        run_calls.append(list(cmd))
        if _is_verilator_compile_cmd(cmd):
            _write_fake_sim_binary(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        image = ""
        if "--image" in cmd:
            image = cmd[cmd.index("--image") + 1]
        return SimpleNamespace(returncode=0, stdout=f"ok:{image}\nHIT GOOD TRAP\n", stderr="")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("sim", rerun=True)

    assert state == StateEnum.Success
    sim_calls = [c for c in run_calls if not _is_verilator_compile_cmd(c)]
    assert len(sim_calls) == 2
    out_cases_dir = Path(ws["directory"]) / "sim_verilator" / "output" / "cases"
    for call in sim_calls:
        assert "--wave" in call
        wave_path = Path(call[call.index("--wave") + 1]).resolve()
        assert str(wave_path).startswith(str(out_cases_dir.resolve()))

    report_dir = Path(ws["directory"]) / "sim_verilator" / "report"
    cases_json = json.loads((report_dir / "cases.json").read_text(encoding="utf-8"))
    assert len(cases_json["cases"]) == 2
    assert (report_dir / "cases" / "a.soc" / "log.txt").exists()
    assert (report_dir / "cases" / "b.soc" / "log.txt").exists()


def test_sim_single_image_args_still_writes_cases_structure(tmp_path, monkeypatch):
    rtl = tmp_path / "chip_top.v"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    tb = tmp_path / "tb_main.cpp"
    img = tmp_path / "tests" / "out" / "single.soc.bin"
    source = tmp_path / "tests" / "programs" / "single.c"
    img.parent.mkdir(parents=True, exist_ok=True)
    source.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(b"\x01")
    source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    elf = img.with_name("single.elf")
    binary = img.with_name("single.bin")
    disassembly = img.with_name("single.txt")
    elf.write_bytes(b"ELF")
    binary.write_bytes(b"BIN")
    disassembly.write_text("80000000 <_start>:\n", encoding="utf-8")
    tb.write_text("int main(int argc, char** argv){ return 0; }\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_sim_single_case"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
        testbench=str(tb),
        sim_run_args=["--image", str(img), "--max-cycles", "100"],
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_sim_single_case"))
    ws["sim_programs_dir"] = str(source.parent)
    run_calls: list[list[str]] = []

    def _fake_run(cmd, capture_output=True, text=True):
        run_calls.append(list(cmd))
        if _is_verilator_compile_cmd(cmd):
            _write_fake_sim_binary(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout="ok-single\nHIT GOOD TRAP\n[soc-sim] finish after 42 cycles\n",
            stderr="",
        )

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("sim", rerun=True)
    assert state == StateEnum.Success

    report_dir = Path(ws["directory"]) / "sim_verilator" / "report"
    assert (report_dir / "cases" / "single.soc" / "log.txt").exists()
    runs_root = report_dir / "runs"
    run_dirs = sorted([p for p in runs_root.iterdir() if p.is_dir()])
    assert run_dirs
    latest_run = run_dirs[-1]
    assert (latest_run / "cases" / "single.soc" / "log.txt").exists()
    simulate_cmd = next(c for c in run_calls if not _is_verilator_compile_cmd(c))
    assert "--wave" in simulate_cmd
    expected_wave = (
        Path(ws["directory"]) / "sim_verilator" / "output" / "cases" / "single.soc" / "wave.vcd"
    ).resolve()
    assert Path(simulate_cmd[simulate_cmd.index("--wave") + 1]) == expected_wave
    payload = json.loads((report_dir / "cases.json").read_text(encoding="utf-8"))
    assert payload["cases"][0]["program"] == {
        "source": str(source.resolve()),
        "elf": str(elf.resolve()),
        "binary": str(binary.resolve()),
        "image": str(img.resolve()),
        "disassembly": str(disassembly.resolve()),
    }
    metrics = payload["cases"][0]["metrics"]
    assert metrics["cycles"] == 42
    assert metrics["max_cycles"] == 100
    assert metrics["termination"] == "good_trap"
    assert metrics["trap_code"] == 0
    assert metrics["timeout_accepted"] is False
    assert metrics["difftest"]["status"] == "disabled"
    assert metrics["difftest"]["reason"] == "Difftest was not requested"
    assert "Reference comparison not performed" in Path(payload["cases"][0]["log"]).read_text()
    ws["sim_commit_trace"] = True
    assert engine.run_step("sim", rerun=True) == StateEnum.Incomplete
    assert "sim.commit_trace requires difftest" in Path(payload["cases"][0]["log"]).read_text()


def test_sim_history_tracks_failures_fixes_and_cycle_changes(tmp_path, monkeypatch):
    rtl = tmp_path / "chip_top.v"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    tb = tmp_path / "tb_main.cpp"
    img = tmp_path / "tests" / "out" / "single.soc.bin"
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(b"\x01")
    tb.write_text("int main(int argc, char** argv){ return 0; }\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_sim_history"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
        testbench=str(tb),
        sim_run_args=["--image", str(img), "--max-cycles", "100"],
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_sim_history"))
    outputs = iter([
        (0, "HIT GOOD TRAP\n[soc-sim] finish after 40 cycles\n"),
        (1, "[DIFFTEST] PC mismatch at DUT pc=0x80000010\n[soc-sim] finish after 43 cycles\n"),
        (0, "HIT GOOD TRAP\n[soc-sim] finish after 44 cycles\n"),
    ])

    def _fake_run(cmd, capture_output=True, text=True):
        if _is_verilator_compile_cmd(cmd):
            _write_fake_sim_binary(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        returncode, stdout = next(outputs)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))
    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    report_dir = Path(ws["directory"]) / "sim_verilator" / "report"

    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    first = json.loads((report_dir / "cases.json").read_text(encoding="utf-8"))
    assert first["schema_version"] == 1
    assert first["regression"]["has_baseline"] is False

    img.write_bytes(b"\x02")
    assert engine.run_step("sim", rerun=True) == StateEnum.Incomplete
    second = json.loads((report_dir / "cases.json").read_text(encoding="utf-8"))
    assert second["regression"]["new_failures"] == ["single.soc"]
    assert second["regression"]["cycle_changes"] == []
    assert second["cases"][0]["failure"]["kind"] == "difftest_mismatch"

    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    third = json.loads((report_dir / "cases.json").read_text(encoding="utf-8"))
    assert third["regression"]["fixed"] == ["single.soc"]
    assert third["regression"]["cycle_changes"] == [{
        "name": "single.soc",
        "image_sha256": third["cases"][0]["image_sha256"],
        "previous": 43,
        "current": 44,
        "delta": 1,
        "delta_percent": 1 / 43 * 100,
    }]

    history = json.loads((report_dir / "history.json").read_text(encoding="utf-8"))
    assert history["latest_run_id"] == third["run_id"]
    assert [run["ok"] for run in history["runs"][:3]] == [True, False, True]


def _reusable_sim_workspace(tmp_path, monkeypatch):
    """A sim workspace whose "Verilator" writes the program and its dependency file."""
    rtl = tmp_path / "chip_top.v"
    header = tmp_path / "defs.vh"
    tb = tmp_path / "tb_main.cpp"
    rtl.write_text('`include "defs.vh"\nmodule chip_top(); endmodule\n', encoding="utf-8")
    header.write_text("`define WIDTH 8\n", encoding="utf-8")
    tb.write_text("int main(int argc, char** argv){ return 0; }\n", encoding="utf-8")
    img = tmp_path / "tests" / "out" / "min2.soc.bin"
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(b"\x00")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_sim_reuse"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
        testbench=str(tb),
        sim_run_args=["--image", str(img), "--max-cycles", "100"],
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_sim_reuse"))
    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    ws["sim_reuse_binary"] = True

    run_calls: list[list[str]] = []

    def _fake_run(cmd, capture_output=True, text=True):
        run_calls.append(list(cmd))
        if _is_verilator_compile_cmd(cmd):
            program = Path(cmd[cmd.index("-o") + 1])
            build_dir = Path(cmd[cmd.index("--Mdir") + 1])
            program.parent.mkdir(parents=True, exist_ok=True)
            program.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            program.chmod(0o755)
            build_dir.mkdir(parents=True, exist_ok=True)
            # Verilator names every file it read, the included header among them.
            (build_dir / "Vchip_top__ver.d").write_text(
                f"{build_dir}/Vchip_top.cpp : {rtl} {header}\n", encoding="utf-8"
            )
        return SimpleNamespace(returncode=0, stdout="HIT GOOD TRAP\n", stderr="")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    def compiles() -> int:
        count = sum(_is_verilator_compile_cmd(call) for call in run_calls)
        run_calls.clear()
        return count

    return engine, ws, rtl, header, tb, compiles


def test_sim_reuses_a_binary_that_matches_its_inputs(tmp_path, monkeypatch):
    engine, _ws, _rtl, _header, _tb, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)

    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 0


@pytest.mark.parametrize("kind", ["include", "library"])
@pytest.mark.parametrize("reuse", [False, True])
def test_sim_rebuilds_objects_when_a_new_search_hit_shadows_an_old_one(tmp_path, monkeypatch, kind, reuse):
    engine, ws, rtl, _, _, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    ws["sim_reuse_binary"] = reuse
    first = tmp_path / "first"
    first.mkdir()
    filelist = tmp_path / "sources.f"
    filelist.write_text("+incdir+first\n-y first -y lib +libext+.rtl\nchip_top.v\n")
    ws["input_filelist"] = str(filelist)
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib/helper.rtl").write_text("module helper; endmodule\n")
    rtl.write_text('`include "defs.vh"\nmodule chip_top(); helper u(); endmodule\n')
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    leftover = Path(ws["directory"]) / "sim_verilator/obj_dir/old.o"
    leftover.write_text("object using the previous search hit")

    if kind == "include":
        (first / "defs.vh").write_text("`define WIDTH 1\n")
    else:
        (first / "helper.rtl").write_text("module helper; wire a; endmodule\n")

    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    assert not leftover.exists()
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == (0 if reuse else 1)


@pytest.mark.parametrize("edited", ["rtl", "included_header", "testbench"])
def test_sim_rebuilds_a_reused_binary_when_an_input_changed(tmp_path, monkeypatch, edited):
    engine, ws, rtl, header, tb, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    compiles()

    target = {"rtl": rtl, "included_header": header, "testbench": tb}[edited]
    target.write_text(target.read_text(encoding="utf-8") + "// edited\n", encoding="utf-8")

    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    log = (Path(ws["directory"]) / "sim_verilator" / "log" / "log.txt").read_text(encoding="utf-8")
    assert f"{target} changed since it was built; rebuilding" in log


@pytest.mark.parametrize("reuse", [False, True])
@pytest.mark.parametrize("edited", ["rtl", "included_header", "testbench"])
def test_sim_rebuilds_objects_when_a_restored_input_is_older(tmp_path, monkeypatch, reuse, edited):
    engine, ws, rtl, header, tb, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    ws["sim_reuse_binary"] = reuse
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    sim = Path(ws["directory"]) / "sim_verilator"
    leftover = sim / "obj_dir/old.o"
    leftover.write_text("object compiled from the original source")
    target = {"rtl": rtl, "included_header": header, "testbench": tb}[edited]
    stat = target.stat()
    target.write_text(target.read_text() + "// restored from an archive\n")
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    assert not leftover.exists()


def test_sim_rebuilds_legacy_stamp_even_with_matching_input_hashes(tmp_path, monkeypatch):
    engine, ws, _, _, _, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    sim = Path(ws["directory"]) / "sim_verilator"
    stamp = sim / "output/chip_sim.build.json"
    stamp.write_text(json.dumps({**json.loads(stamp.read_text()), "schema_version": 2}))
    leftover = sim / "obj_dir/old.o"
    leftover.write_text("object of uncertain origin")
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    assert not leftover.exists()
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 0


@pytest.mark.parametrize("replace", ["launcher", "payload", "libexec", "program"])
def test_sim_does_not_reuse_a_changed_tool_or_binary(tmp_path, monkeypatch, replace):
    launcher = tmp_path / "bin/verilator"
    payload = tmp_path / "bin/verilator_bin"
    libexec = tmp_path / "libexec/verilator_bin"
    for path in (launcher, payload, libexec):
        path.parent.mkdir(exist_ok=True)
        path.write_text("old")
        path.chmod(0o755)
    monkeypatch.setenv("ECOS_VERILATOR", str(launcher))
    monkeypatch.delenv("VERILATOR_BIN", raising=False)
    engine, ws, _, _, _, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    sim = Path(ws["directory"]) / "sim_verilator"
    leftover = sim / "obj_dir/old.o"
    leftover.write_text("old")
    target = {"launcher": launcher, "payload": payload, "libexec": libexec, "program": sim / "output/chip_sim"}[replace]
    stat = target.stat()
    target.write_bytes(b"x" * stat.st_size)
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    assert not leftover.exists()


@pytest.mark.parametrize("replace", ["cxx", "make", "config"])
def test_sim_host_build_changes_invalidate_only_sim_and_its_objects(tmp_path, monkeypatch, replace):
    from fecompiler.engine.provenance import build_step_provenance

    root = tmp_path / "tool"
    (root / "bin").mkdir(parents=True)
    config = root / "share/verilator/include/verilated.mk"
    config.parent.mkdir(parents=True)
    config.write_text("CXX = selected-cxx\n# old\n")
    for name in ("verilator", "make", "selected-cxx"):
        path = root / "bin" / name
        path.write_text("old")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(root / "bin"))
    monkeypatch.setenv("ECOS_VERILATOR", str(root / "bin/verilator"))
    for key in ("VERILATOR_ROOT", "MAKE", "MAKEFLAGS"):
        monkeypatch.delenv(key, raising=False)
    engine, ws, _, _, _, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)

    def fingerprint(step):
        return build_step_provenance(ws, step, "verilator", None)["tool_fingerprint"]

    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    lint, sim = fingerprint("lint"), fingerprint("sim")
    leftover = Path(ws["directory"]) / "sim_verilator/obj_dir/old.o"
    leftover.write_text("built with previous toolchain")
    target = {"cxx": root / "bin/selected-cxx", "make": root / "bin/make", "config": config}[replace]
    stat = target.stat()
    target.write_text(target.read_text().replace("old", "new"))
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert fingerprint("lint") == lint
    assert fingerprint("sim") != sim
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1 and not leftover.exists()
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 0


def test_sim_rebuilds_when_the_build_options_changed(tmp_path, monkeypatch):
    engine, ws, _rtl, _header, _tb, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    compiles()

    ws["sim_cflags"] = [*(ws.get("sim_cflags") or []), "-DEXTRA=1"]

    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1


def test_sim_builds_on_the_previous_build_while_the_command_is_the_same(tmp_path, monkeypatch):
    engine, ws, rtl, _header, _tb, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    ws["sim_reuse_binary"] = False
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    leftover = Path(ws["directory"]) / "sim_verilator" / "obj_dir" / "kept_object.o"
    leftover.write_text("object", encoding="utf-8")

    # An edited source is make's business: the build directory stays.
    rtl.write_text(rtl.read_text(encoding="utf-8") + "// edited\n", encoding="utf-8")
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert leftover.exists()

    # Other options mean other objects: start from nothing.
    ws["sim_cflags"] = [*(ws.get("sim_cflags") or []), "-DEXTRA=1"]
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert not leftover.exists()
    assert compiles() == 3


def test_sim_build_jobs_do_not_start_a_clean_build(tmp_path, monkeypatch):
    engine, ws, _rtl, _header, _tb, _compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    ws["sim_reuse_binary"] = False
    calls: list[list[str]] = []
    real = __import__("fecompiler.tools.verilator.runner", fromlist=["run_tool"]).run_tool

    def recording(cmd, **options):
        calls.append([str(item) for item in cmd])
        return real(cmd, **options)

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", recording)

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", recording)
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    leftover = Path(ws["directory"]) / "sim_verilator" / "obj_dir" / "kept_object.o"
    leftover.write_text("object", encoding="utf-8")

    ws["sim_build_jobs"] = 3
    assert engine.run_step("sim", rerun=True) == StateEnum.Success

    builds = [call for call in calls if _is_verilator_compile_cmd(call)]
    assert [call[call.index("-j") + 1] for call in builds] == ["0", "3"]
    assert leftover.exists()


def test_sim_does_not_trust_a_binary_without_a_build_record(tmp_path, monkeypatch):
    engine, ws, _rtl, _header, _tb, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    sim_bin = Path(ws["directory"]) / "sim_verilator" / "output" / "chip_sim"
    sim_bin.parent.mkdir(parents=True, exist_ok=True)
    sim_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1


def test_coremark_sim_log_includes_readable_result_summary(tmp_path, monkeypatch):
    rtl = tmp_path / "chip_top.v"
    tb = tmp_path / "tb_main.cpp"
    soc_root = tmp_path / "SoC"
    programs_dir = soc_root / "tests" / "programs"
    build_script = soc_root / "scripts" / "build_test.sh"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    tb.write_text("int main(int argc, char** argv){ return 0; }\n", encoding="utf-8")
    programs_dir.mkdir(parents=True)
    build_script.parent.mkdir(parents=True)
    (soc_root / "filelist.soc.f").write_text("", encoding="utf-8")
    (programs_dir / "coremark.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    build_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_coremark_summary"),
        parameters={"Design": "chip", "Top module": "chip_top", "Frequency max [MHz]": 100},
        origin_verilog=str(rtl),
        soc_filelist=str(soc_root / "filelist.soc.f"),
        testbench=str(tb),
        sim_programs_dir=str(programs_dir),
        sim_build_test_script=str(build_script),
        sim_program_names=["coremark"],
        sim_run_args=["--max-cycles", "200000000"],
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_coremark_summary"))
    run_calls: list[list[str]] = []

    def _fake_run(cmd, capture_output=True, text=True, env=None):
        run_calls.append(list(cmd))
        if _is_verilator_compile_cmd(cmd):
            _write_fake_sim_binary(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "--name" in cmd:
            name = cmd[cmd.index("--name") + 1]
            out_dir = Path(cmd[cmd.index("--out_dir") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{name}.soc.bin").write_bytes(b"\x00")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout="\n".join([
                "2K performance run parameters for coremark.",
                "Iterations       : 1",
                "Correct operation validated. See README.md for run and reporting rules.",
                "CoreMark 1.0 : 1234.5 / GCC -O3",
                "CoreMark/MHz: 12.345",
                "",
            ]),
            stderr="[soc-sim] finish after 64000 cycles\n",
        )

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("sim", rerun=True)

    report_dir = Path(ws["directory"]) / "sim_verilator" / "report"
    payload = json.loads((report_dir / "cases.json").read_text(encoding="utf-8"))
    case = payload["cases"][0]
    log_text = Path(case["log"]).read_text(encoding="utf-8")
    summary_text = (report_dir / "log.txt").read_text(encoding="utf-8")

    assert state == StateEnum.Success
    simulate_cmd = next(c for c in run_calls if not _is_verilator_compile_cmd(c) and "--name" not in c)
    assert "--wave" not in simulate_cmd
    assert payload["suite"] == "coremark"
    assert case["name"] == "coremark.soc"
    assert case["wave"] == ""
    assert case["metrics"]["cycles_per_iteration"] == 64000
    assert case["metrics"]["coremark_per_mhz"] == 12.345
    assert case["metrics"]["coremark_per_second"] == 1234.5
    assert "ECOS Simulation Result" in log_text
    assert "Suite       : CoreMark" in log_text
    assert "Status      : PASS" in log_text
    assert "Benchmark   : EEMBC CoreMark" in log_text
    assert "Iterations  : 1" in log_text
    assert "Cycles      : 64000" in log_text
    assert "Clock       : 100 MHz" in log_text
    assert "Cycles/iter : 64000" in log_text
    assert "CoreMark/MHz: 12.345" in log_text
    assert "CoreMark/s  : 1234.5" in log_text
    assert "Correct operation validated" in log_text
    assert case["validation"]["validated"] is True
    assert case["validation"]["errors_detected"] is False
    assert "[coremark.soc] status=PASS rc=0 suite=coremark" in summary_text


def test_coremark_sim_log_explains_missing_score_when_cycles_absent(tmp_path, monkeypatch):
    rtl = tmp_path / "chip_top.v"
    tb = tmp_path / "tb_main.cpp"
    soc_root = tmp_path / "SoC"
    programs_dir = soc_root / "tests" / "programs"
    build_script = soc_root / "scripts" / "build_test.sh"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    tb.write_text("int main(int argc, char** argv){ return 0; }\n", encoding="utf-8")
    programs_dir.mkdir(parents=True)
    build_script.parent.mkdir(parents=True)
    (soc_root / "filelist.soc.f").write_text("", encoding="utf-8")
    (programs_dir / "coremark.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    build_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_coremark_no_cycles"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
        soc_filelist=str(soc_root / "filelist.soc.f"),
        testbench=str(tb),
        sim_programs_dir=str(programs_dir),
        sim_build_test_script=str(build_script),
        sim_program_names=["coremark"],
        sim_run_args=["--max-cycles", "200000000"],
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_coremark_no_cycles"))

    def _fake_run(cmd, capture_output=True, text=True, env=None):
        if _is_verilator_compile_cmd(cmd):
            _write_fake_sim_binary(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "--name" in cmd:
            name = cmd[cmd.index("--name") + 1]
            out_dir = Path(cmd[cmd.index("--out_dir") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{name}.soc.bin").write_bytes(b"\x00")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout="coremark done\nCorrect operation validated. See README.md for run and reporting rules.\n",
            stderr="",
        )

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("sim", rerun=True)

    report_dir = Path(ws["directory"]) / "sim_verilator" / "report"
    payload = json.loads((report_dir / "cases.json").read_text(encoding="utf-8"))
    case = payload["cases"][0]
    log_text = Path(case["log"]).read_text(encoding="utf-8")

    assert state == StateEnum.Success
    assert case["metrics"]["score_available"] is False
    assert case["metrics"]["score_unavailable_reason"] == "simulation cycle count not found"
    assert "Score       : unavailable (simulation cycle count not found)" in log_text


def test_coremark_validation_errors_fail_sim_case(tmp_path, monkeypatch):
    rtl = tmp_path / "chip_top.v"
    tb = tmp_path / "tb_main.cpp"
    soc_root = tmp_path / "SoC"
    programs_dir = soc_root / "tests" / "programs"
    build_script = soc_root / "scripts" / "build_test.sh"
    rtl.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    tb.write_text("int main(int argc, char** argv){ return 0; }\n", encoding="utf-8")
    programs_dir.mkdir(parents=True)
    build_script.parent.mkdir(parents=True)
    (soc_root / "filelist.soc.f").write_text("", encoding="utf-8")
    (programs_dir / "coremark.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    build_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_coremark_validation_error"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(rtl),
        soc_filelist=str(soc_root / "filelist.soc.f"),
        testbench=str(tb),
        sim_programs_dir=str(programs_dir),
        sim_build_test_script=str(build_script),
        sim_program_names=["coremark"],
        sim_run_args=["--max-cycles", "200000000"],
    )
    create_workspace(spec)
    ws = load_workspace(str(tmp_path / "ws_coremark_validation_error"))

    def _fake_run(cmd, capture_output=True, text=True, env=None):
        if _is_verilator_compile_cmd(cmd):
            _write_fake_sim_binary(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "--name" in cmd:
            name = cmd[cmd.index("--name") + 1]
            out_dir = Path(cmd[cmd.index("--out_dir") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{name}.soc.bin").write_bytes(b"\x00")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout="[0]ERROR! list crc 0x0000 - should be 0xe714\nErrors detected\nHIT GOOD TRAP\n",
            stderr="[soc-sim] finish after 64000 cycles\n",
        )

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    engine = EngineFlow(workspace=ws)
    engine.create_step_workspaces()
    state = engine.run_step("sim", rerun=True)

    report_dir = Path(ws["directory"]) / "sim_verilator" / "report"
    payload = json.loads((report_dir / "cases.json").read_text(encoding="utf-8"))
    case = payload["cases"][0]
    log_text = Path(case["log"]).read_text(encoding="utf-8")

    assert state == StateEnum.Incomplete
    assert case["ok"] is False
    assert case["validation"] == {
        "type": "coremark_validation",
        "validated": False,
        "errors_detected": True,
    }
    assert "Errors detected: yes" in log_text


def test_explicit_custom_cpu_difftest_capability_uses_real_driver(tmp_path):
    soc_root = tmp_path / "SoC"
    driver = soc_root / "driver"
    driver.mkdir(parents=True)
    main_cpp = driver / "main.cpp"
    dpi_cpp = driver / "dpi_mem.cpp"
    difftest_cpp = driver / "difftest.cpp"
    stub_cpp = driver / "difftest_stub.cpp"
    for path in (main_cpp, dpi_cpp, difftest_cpp, stub_cpp):
        path.write_text("int placeholder() { return 0; }\n", encoding="utf-8")

    workspace = {
        "testbench": str(main_cpp),
        "sim_cpp_sources": [str(dpi_cpp), str(difftest_cpp)],
        "sim_run_args": [
            "--max-cycles",
            "50000000",
            "--diff",
            "--ref",
            "/tmp/ref.so",
            "--diff-image-offset",
            "0x100",
            "--diff-reset-vector",
            "0x80000000",
        ],
        "cpu_wrapper_id": "custom-filelist",
        "frontend_core_id": "custom-filelist",
        "cpu_supports_difftest": True,
        "soc_supports_difftest": True,
    }

    assert _sim_cpp_sources(workspace) == [str(main_cpp), str(dpi_cpp), str(difftest_cpp)]
    assert _sim_run_args(workspace) == workspace["sim_run_args"]
    contracts = workspace_cli._build_prepare_contracts(workspace, {"inputs": {}})
    assert any(
        item["label"] == "Difftest"
        and item["status"] == "OK"
        and item["detail"] == "Enabled"
        for item in contracts
    )


def test_builtin_cpu_cannot_override_difftest_capability() -> None:
    workspace = {
        "cpu_wrapper_id": "picorv32",
        "frontend_core_id": "picorv32",
        "cpu_supports_difftest": True,
        "soc_supports_difftest": True,
    }

    assert workspace_cli._cpu_supports_difftest(workspace) is False
    assert _sim_difftest_supported(workspace) is False


def test_custom_cpu_without_explicit_difftest_capability_uses_stub(tmp_path):
    soc_root = tmp_path / "SoC"
    driver = soc_root / "driver"
    driver.mkdir(parents=True)
    main_cpp = driver / "main.cpp"
    difftest_cpp = driver / "difftest.cpp"
    stub_cpp = driver / "difftest_stub.cpp"
    for path in (main_cpp, difftest_cpp, stub_cpp):
        path.write_text("int placeholder() { return 0; }\n", encoding="utf-8")

    workspace = {
        "testbench": str(main_cpp),
        "sim_cpp_sources": [str(difftest_cpp)],
        "sim_run_args": ["--diff", "--ref", "/tmp/ref.so"],
        "cpu_wrapper_id": "custom-filelist",
        "frontend_core_id": "custom-filelist",
        "soc_supports_difftest": True,
    }

    assert _sim_cpp_sources(workspace) == [str(main_cpp), str(stub_cpp)]
    assert _sim_run_args(workspace) == []


def test_build_all_programs_emit_separate_case_images(tmp_path, monkeypatch):
    soc_root = tmp_path / "SoC"
    programs_dir = soc_root / "tests" / "programs"
    build_script = soc_root / "scripts" / "build_test.sh"
    programs_dir.mkdir(parents=True)
    build_script.parent.mkdir(parents=True)
    (soc_root / "filelist.soc.f").write_text("", encoding="utf-8")
    (programs_dir / "add.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    (programs_dir / "bit.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    build_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    build_script.chmod(0o755)

    run_calls: list[list[str]] = []

    def _fake_run(cmd, capture_output=True, text=True, env=None):
        run_calls.append(list(cmd))
        name = cmd[cmd.index("--name") + 1]
        out_dir = Path(cmd[cmd.index("--out_dir") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{name}.soc.bin").write_bytes(b"\x00")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", as_run_tool(_fake_run))

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", as_run_tool(_fake_run))

    case_root = tmp_path / "ws" / "sim_verilator" / "output" / "cases"
    images, ok = _prepare_sim_images(
        {
            "soc_filelist": str(soc_root / "filelist.soc.f"),
            "sim_build_all_programs": True,
            "sim_program_names": [],
            "sim_programs_dir": str(programs_dir),
            "sim_run_args": ["--diff"],
        },
        case_output_root=case_root,
    )

    assert ok is True
    # The programs are built side by side: the order of the calls is not fixed.
    assert sorted(Path(call[call.index("--name") + 1]).name for call in run_calls) == ["add", "bit"]
    assert all("--src" in call for call in run_calls)
    expected = {
        case_root / "add.soc" / "add.soc.bin",
        case_root / "bit.soc" / "bit.soc.bin",
    }
    assert {Path(image) for image in images} == expected

    cases = _sim_cases_from_images(images, ["--diff"])
    assert [case["name"] for case in cases] == ["add.soc", "bit.soc"]
    assert all("--timeout-ok" not in case["args"] for case in cases)


@pytest.mark.parametrize(("step", "runner", "success_text"), [
    ("elab", "fecompiler.tools.slang.runner", "Build succeeded"),
    ("lint", "fecompiler.tools.verilator.lint", "lint OK"),
])
@pytest.mark.parametrize(("code", "reason"), [(19, "code 19"), (-15, "signal 15"), (0, "")])
def test_quiet_tool_exit_reports_its_actual_outcome(
    tmp_path, monkeypatch, step, runner, success_text, code, reason
):
    engine, _ = _build_engine(tmp_path)
    monkeypatch.setattr(f"{runner}.run_tool", lambda *a, **kw: ToolResult(code, "  \n"))
    state = engine.run_step(step)
    report = Path(engine.get_workspace_step(step).report["dir"])
    output = (report / "log.txt").read_text()
    summary = json.loads((report / f"{step}_summary.json").read_text())
    if code == 0:
        assert state == StateEnum.Success and success_text in output
    else:
        assert state == StateEnum.Incomplete
        assert success_text not in output and reason in output
        assert summary["summary"]["errors"] > 0
        assert reason in summary["diagnostics"][0]["message"]


def test_elab_check_result_rejects_20_errors_log(tmp_path):
    step = SimpleNamespace(report={"dir": str(tmp_path)})
    (tmp_path / "log.txt").write_text(
        "Build failed: 20 errors, 0 warnings\nerror: something bad\n",
        encoding="utf-8",
    )
    (tmp_path / "elab_summary.json").write_text(
        json.dumps({"status": "fail", "returncode": 1}),
        encoding="utf-8",
    )
    assert SlangElabStep().check_result(step) is False


def test_elab_check_result_accepts_zero_errors_log(tmp_path):
    step = SimpleNamespace(report={"dir": str(tmp_path)})
    (tmp_path / "log.txt").write_text(
        "Build succeeded: 0 errors, 0 warnings\n",
        encoding="utf-8",
    )
    (tmp_path / "elab_summary.json").write_text(
        json.dumps({"status": "pass", "returncode": 0}),
        encoding="utf-8",
    )
    assert SlangElabStep().check_result(step) is True


def test_elab_check_result_rejects_nonzero_returncode_without_error_text(tmp_path):
    step = SimpleNamespace(report={"dir": str(tmp_path)})
    (tmp_path / "log.txt").write_text("slang terminated unexpectedly\n", encoding="utf-8")
    (tmp_path / "elab_summary.json").write_text(
        json.dumps({"status": "fail", "returncode": 2}),
        encoding="utf-8",
    )

    assert SlangElabStep().check_result(step) is False


def test_elab_runs_full_slang_hierarchy_instead_of_lint_only(tmp_path, monkeypatch):
    source = tmp_path / "chip_top.v"
    source.write_text("module chip_top(); endmodule\n", encoding="utf-8")
    spec = CreateWorkspaceData(
        directory=str(tmp_path / "ws_full_elab"),
        parameters={"Design": "chip", "Top module": "chip_top"},
        origin_verilog=str(source),
    )
    create_workspace(spec)
    workspace = load_workspace(str(tmp_path / "ws_full_elab"))
    engine = EngineFlow(workspace=workspace)
    engine.create_step_workspaces()
    captured: dict[str, list[str]] = {}

    def fake_run(cmd, capture_output, text):
        captured["command"] = cmd
        return SimpleNamespace(returncode=0, stdout="Build succeeded: 0 errors, 0 warnings", stderr="")

    monkeypatch.setattr("fecompiler.tools.slang.runner.run_tool", as_run_tool(fake_run))

    assert engine.run_step("prepare", rerun=True) == StateEnum.Success
    assert engine.run_step("elab", rerun=True) == StateEnum.Success
    assert "--lint-only" not in captured["command"]
    assert captured["command"][captured["command"].index("--top") + 1] == "chip_top"

    summary_path = Path(workspace["directory"]) / "elab_slang" / "report" / "elab_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["compiler"]["authoritative"] is True
    assert summary["summary"]["elaboration_mode"] == "full"


def test_elab_parses_clickable_slang_diagnostics(tmp_path):
    source = tmp_path / "cpu.sv"
    log = f"{source}:12:7: error: unknown module 'foo'\nBuild failed: 1 error, 0 warnings\n"

    diagnostics = parse_slang_diagnostics(log)

    assert diagnostics == [
        {
            "severity": "error",
            "message": "unknown module 'foo'",
            "source": str(source),
            "line": 12,
            "column": 7,
        }
    ]


def test_lint_parses_clickable_verilator_diagnostics(tmp_path):
    source = tmp_path / "cpu.sv"
    log = f"%Warning-WIDTH: {source}:12:7: Operator ASSIGN expects 32 bits\n"

    diagnostics = parse_verilator_diagnostics(log)

    assert diagnostics == [
        {
            "severity": "warning",
            "code": "WIDTH",
            "message": "Operator ASSIGN expects 32 bits",
            "source": str(source),
            "line": 12,
            "column": 7,
            "raw": log.strip(),
            "category": "width",
        }
    ]


def test_lint_summary_groups_rules_and_files(tmp_path):
    source = tmp_path / "cpu.sv"
    log = "\n".join([
        f"%Warning-WIDTH: {source}:12:7: Operator ASSIGN expects 32 bits",
        f"%Error-UNSUPPORTED: {source}:20:1: Unsupported construct",
    ])
    summary = build_lint_summary(
        {"top_module": "cpu_top", "prepared_manifest": ""},
        {
            "returncode": 1,
            "rtl_files": [str(source)],
            "top_module": "cpu_top",
            "command": ["verilator", "--lint-only"],
            "log_path": str(tmp_path / "log.txt"),
        },
        log,
        summary_path=tmp_path / "lint_summary.json",
    )

    assert summary["status"] == "fail"
    assert summary["summary"]["errors"] == 1
    assert summary["summary"]["warnings"] == 1
    assert [rule["code"] for rule in summary["rules"]] == ["UNSUPPORTED", "WIDTH"]
    assert summary["files"][0]["path"] == str(source)
    assert summary["files"][0]["total"] == 2


def test_lint_summary_separates_actionable_cpu_and_soc_diagnostics(tmp_path):
    cpu_source = tmp_path / "cpu" / "cpu_top.sv"
    soc_source = tmp_path / "soc" / "ecos_sim_top.sv"
    cpu_source.parent.mkdir()
    soc_source.parent.mkdir()
    cpu_source.write_text("module cpu_top(); endmodule\n", encoding="utf-8")
    soc_source.write_text("module ecos_sim_top(); endmodule\n", encoding="utf-8")
    manifest = tmp_path / "prepared_inputs.json"
    manifest.write_text(json.dumps({
        "rtl_files": [str(cpu_source), str(soc_source)],
        "rtl_sources": [
            {"path": str(cpu_source), "ownership": "cpu", "source": "cpu_filelist"},
            {"path": str(soc_source), "ownership": "soc", "source": "soc_filelist"},
        ],
    }), encoding="utf-8")
    log = "\n".join([
        f"%Warning-WIDTH: {cpu_source}:12:7: Operator ASSIGN expects 32 bits",
        f"%Warning-UNUSEDSIGNAL: {soc_source}:20:1: Signal is not used",
    ])

    summary = build_lint_summary(
        {"top_module": "ecos_sim_top", "prepared_manifest": str(manifest)},
        {
            "returncode": 0,
            "rtl_files": [str(cpu_source), str(soc_source)],
            "top_module": "ecos_sim_top",
            "command": ["verilator", "--lint-only"],
            "log_path": str(tmp_path / "log.txt"),
        },
        log,
        summary_path=tmp_path / "lint_summary.json",
    )

    assert summary["summary"]["warnings"] == 2
    assert summary["summary"]["cpu_warnings"] == 1
    assert summary["summary"]["actionable_diagnostics"] == 1
    assert {item["ownership"]: item["total"] for item in summary["ownership"]} == {
        "cpu": 1,
        "soc": 1,
    }
    diagnostics = {item["source"]: item for item in summary["diagnostics"]}
    assert diagnostics[str(cpu_source)]["actionable"] is True
    assert diagnostics[str(soc_source)]["actionable"] is False
    files = {item["path"]: item for item in summary["files"]}
    assert files[str(cpu_source)]["ownership"] == "cpu"
    assert files[str(soc_source)]["ownership"] == "soc"


def test_lint_summary_marks_generic_design_diagnostics_actionable(tmp_path):
    source = tmp_path / "peripheral.sv"
    source.write_text("module peripheral(); endmodule\n", encoding="utf-8")
    manifest = tmp_path / "prepared_inputs.json"
    manifest.write_text(json.dumps({
        "rtl_files": [str(source)],
        "rtl_sources": [
            {"path": str(source), "ownership": "design", "source": "input_filelist"},
        ],
    }), encoding="utf-8")
    log = f"%Warning-WIDTH: {source}:3:2: Width mismatch"

    summary = build_lint_summary(
        {
            "frontend_design_kind": GENERIC_RTL,
            "top_module": "peripheral",
            "prepared_manifest": str(manifest),
        },
        {
            "returncode": 0,
            "rtl_files": [str(source)],
            "top_module": "peripheral",
            "command": ["verilator", "--lint-only"],
            "log_path": str(tmp_path / "log.txt"),
        },
        log,
        summary_path=tmp_path / "lint_summary.json",
    )

    # An RTL design has no CPU sources: the CPU counts are not written.
    assert "cpu_warnings" not in summary["summary"]
    assert "cpu_errors" not in summary["summary"]
    assert summary["summary"]["design_warnings"] == 1
    assert summary["summary"]["actionable_ownership"] == "design"
    assert summary["summary"]["actionable_diagnostics"] == 1
    assert summary["diagnostics"][0]["actionable"] is True


def test_rtl_ownership_recognizes_bundled_adapters_and_third_party_sources():
    root = Path(__file__).resolve().parents[1]

    assert classify_rtl_source(root / "fecompiler/adapters/picorv32/ecos_picorv32_cpu_wrapper.v") == "adapter"
    assert classify_rtl_source(root / "fecompiler/thirdparty/picorv32/picorv32.v") == "third_party"


def test_elab_scans_module_inventory_and_unresolved_modules(tmp_path):
    source = tmp_path / "top.sv"
    source.write_text(
        """
module child(input logic clk);
endmodule

module top(input logic clk, output logic done);
  child u_child(.clk(clk));
  missing u_missing(.clk(clk));
endmodule
""",
        encoding="utf-8",
    )

    structure = scan_rtl_structure([str(source)])

    assert [item["module"] for item in structure["modules"]] == ["top", "child"]
    top = structure["modules"][0]
    assert top["instances"] == 2
    assert top["instantiates"] == ["child", "missing"]
    assert structure["unresolved_modules"] == ["missing"]


def test_elab_summary_locates_library_source_and_ignores_echoed_text(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "lib dir" / "child.rtl"
    source.parent.mkdir()
    source.write_text("module child; endmodule\n")
    summary = build_elab_summary(
        {"top_module": "child"}, {"returncode": 1, "rtl_files": [str(source)]},
        "lib dir/child.rtl:2:4: error: expected expression\n"
        '  $display("error: failed");\nBuild failed: 1 error, 0 warnings',
        summary_path=tmp_path / "elab_summary.json",
    )
    diagnostic, = summary["diagnostics"]
    assert (diagnostic["source"], diagnostic["line"], diagnostic["column"]) == (str(source), 2, 4)


def test_elab_summary_does_not_promote_source_scan_candidates(tmp_path):
    source = tmp_path / "top.sv"
    source.write_text(
        "module top(input logic clk); missing u_missing(.clk(clk)); endmodule\n",
        encoding="utf-8",
    )

    summary = build_elab_summary(
        {"top_module": "top", "prepared_manifest": ""},
        {
            "returncode": 0,
            "rtl_files": [str(source)],
            "top_module": "top",
            "command": ["slang", "--top", "top"],
            "log_path": str(tmp_path / "log.txt"),
        },
        "Build succeeded: 0 errors, 0 warnings",
        summary_path=tmp_path / "elab_summary.json",
    )

    assert summary["status"] == "pass"
    assert summary["summary"]["top_found"] is True
    assert summary["unresolved_modules"] == []
    assert summary["heuristic_unresolved_candidates"] == ["missing"]
    assert summary["inventory"]["authoritative"] is False


def test_elab_extracts_unresolved_modules_only_from_slang_errors(tmp_path):
    diagnostics = parse_slang_diagnostics(
        f"{tmp_path / 'top.sv'}:12:7: error: unknown module 'missing'\n"
        "error: could not resolve module `other`\n"
        "warning: unknown module 'warning_only'\n"
    )

    assert compiler_unresolved_modules(diagnostics) == ["missing", "other"]


def test_elab_scans_module_ports_params_and_refs(tmp_path):
    source = tmp_path / "inventory.sv"
    source.write_text(
        """
module child #(
  parameter WIDTH = 32,
  parameter DEPTH = 4
) (
  input logic clk,
  input logic [WIDTH-1:0] data_i,
  output logic done_o
);
endmodule

module legacy(a, b, y);
  input a;
  input b;
  output y;
  localparam LEGACY_CFG = 1;
endmodule

module top(input logic clk, output logic done);
  child #(.WIDTH(8)) u_child(.clk(clk), .data_i('0), .done_o(done));
  legacy u_legacy(.a(clk), .b(done), .y());
endmodule
""",
        encoding="utf-8",
    )

    structure = scan_rtl_structure([str(source)])
    modules = {item["module"]: item for item in structure["modules"]}

    assert modules["child"]["ports"] == 3
    assert modules["child"]["parameters"] == 2
    assert modules["legacy"]["ports"] == 3
    assert modules["legacy"]["parameters"] == 1
    assert modules["top"]["ports"] == 2
    assert modules["top"]["instances"] == 2
    assert modules["top"]["instantiates"] == ["child", "legacy"]


def test_slang_defines_include_synthesis_default_and_preserve_manifest_order(tmp_path):
    assert slang_defines({"prepared_manifest": ""}) == ["SYNTHESIS"]

    manifest = tmp_path / "prepared_manifest.json"
    manifest.write_text(json.dumps({
        "rtl_files": ["/tmp/demo.sv"],
        "defines": ["FOO=1", "SYNTHESIS", "BAR"],
    }), encoding="utf-8")
    assert slang_defines({"prepared_manifest": str(manifest)}) == ["SYNTHESIS", "FOO=1", "BAR"]


def test_verilator_lint_defines_include_synthesis_without_changing_manifest_order(tmp_path):
    assert verilator_lint_defines({"prepared_manifest": ""}) == ["SYNTHESIS"]

    manifest = tmp_path / "prepared_manifest.json"
    manifest.write_text(json.dumps({
        "rtl_files": ["/tmp/demo.sv"],
        "defines": ["FOO=1", "SYNTHESIS", "BAR"],
    }), encoding="utf-8")
    assert verilator_lint_defines({"prepared_manifest": str(manifest)}) == [
        "SYNTHESIS",
        "FOO=1",
        "BAR",
    ]


def test_a_clean_build_does_not_reuse_the_sim_program_or_its_objects(tmp_path, monkeypatch):
    from fecompiler.tools.common.build_policy import clean_build

    engine, ws, _rtl, _header, _tb, compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 1
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 0
    leftover = Path(ws["directory"]) / "sim_verilator" / "obj_dir" / "kept_object.o"
    leftover.write_text("object", encoding="utf-8")

    with clean_build():
        assert engine.run_step("sim", rerun=True) == StateEnum.Success

    assert compiles() == 1
    assert not leftover.exists()
    log = (Path(ws["directory"]) / "sim_verilator" / "log" / "log.txt").read_text(encoding="utf-8")
    assert "clean build requested" in log
    # Afterwards the fresh program is reused as before.
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    assert compiles() == 0


def _coverage_sim(tmp_path, monkeypatch, *, harness_writes: bool):
    """A sim workspace asked for coverage, whose "simulator" writes it when told to."""
    from fecompiler.tools.verilator import coverage

    engine, ws, rtl, _header, tb, _compiles = _reusable_sim_workspace(tmp_path, monkeypatch)
    ws["sim_reuse_binary"] = False
    ws["sim_coverage"] = True
    if harness_writes:
        tb.write_text("int main() { contextp->coveragep()->write(path); }\n", encoding="utf-8")
    calls: list[list[str]] = []
    real = __import__("fecompiler.tools.verilator.runner", fromlist=["run_tool"]).run_tool

    def recording(cmd, **options):
        command = [str(item) for item in cmd]
        calls.append(command)
        if "--coverage" in command:
            target = Path(command[command.index("--coverage") + 1])
            target.parent.mkdir(parents=True, exist_ok=True)
            key = f"\x01f\x02{rtl}\x01l\x021\x01t\x02line\x01o\x02block\x01h\x02chip_top"
            coverage.write_points(target, {key: 1})
        return real(cmd, **options)

    monkeypatch.setattr("fecompiler.tools.verilator.runner.run_tool", recording)

    monkeypatch.setattr("fecompiler.tools.verilator.programs.run_tool", recording)
    assert engine.run_step("sim", rerun=True) == StateEnum.Success
    report_dir = Path(ws["directory"]) / "sim_verilator" / "report"
    return calls, json.loads((report_dir / "cases.json").read_text(encoding="utf-8")), report_dir


def test_cpu_sim_builds_and_runs_with_coverage_when_the_harness_writes_it(tmp_path, monkeypatch):
    calls, cases, report_dir = _coverage_sim(tmp_path, monkeypatch, harness_writes=True)

    build = next(call for call in calls if _is_verilator_compile_cmd(call))
    assert "--coverage-line" in build and "--coverage-toggle" in build
    run = next(call for call in calls if "--coverage" in call)
    data = run[run.index("--coverage") + 1]
    assert data.endswith("coverage.dat")
    assert not Path(data).exists()
    assert "coverage_data" not in cases["cases"][0]
    assert cases["coverage"]["status"] == "ok"
    assert cases["coverage"]["kinds"]["line"] == {"covered": 1, "total": 1, "percent": 100.0}
    report = json.loads((report_dir / "coverage.json").read_text(encoding="utf-8"))
    assert (report["cases"], report["cases_with_data"]) == (1, 1)


def test_cpu_sim_says_when_its_harness_cannot_write_coverage(tmp_path, monkeypatch):
    calls, cases, report_dir = _coverage_sim(tmp_path, monkeypatch, harness_writes=False)

    assert not [call for call in calls if "--coverage" in call]
    assert cases["coverage"]["status"] == "unavailable"
    assert "does not write coverage data" in cases["coverage"]["reason"]
    assert "coverage" not in cases["cases"][0]
    assert "coverage not collected" in (report_dir / "log.txt").read_text(encoding="utf-8")
