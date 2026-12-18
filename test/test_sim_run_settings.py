"""Settings of the CPU sim step that change how it runs."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest

from fecompiler.application.result import WorkspaceCliError
from fecompiler.application.sim_config import (
    _apply_default_sim_smoke_suite,
    _available_cpu_test_cases,
    _default_cpu_tests_run_args,
    _validate_cpu_test_cases,
    preview_cpu_test_args,
)
from fecompiler.engine.provenance import build_step_provenance
from fecompiler.tools.fe.builder import build_step, build_step_space
from fecompiler.tools.fe.subflow import update_substep_ok
from fecompiler.tools.verilator import cases as verilator_cases
from fecompiler.tools.verilator import parallel as verilator_parallel
from fecompiler.tools.verilator import regression as verilator_regression
from fecompiler.tools.verilator.programs import program_plan
from fecompiler.tools.verilator.riscv import REFERENCE_ABI, check_soc_driver, reference_contract
from fecompiler.tools.verilator.runner import VerilatorSimStep
from fecompiler.tools.verilator.sim_settings import _sim_run_args
from fecompiler.tools.verilator.subflow import init_sim_subflow


@pytest.mark.parametrize("damage", ["missing", "malformed", "string", "integer", "exit", "log", "changed"])
def test_cpu_results_require_current_cases_and_matching_verdict(tmp_path, damage):
    step = build_step(workspace={"directory": str(tmp_path), "design": "cpu"}, step_name="sim", tool="verilator")
    build_step_space(step)
    runner = VerilatorSimStep()
    init_sim_subflow(step)
    update_substep_ok(step, "compile", True)
    log = Path(step.report["dir"]) / "log.txt"
    log.write_text("HIT GOOD TRAP\n")
    case = {"name": "add", "ok": True, "log": str(log), "returncode": 0}
    cases = log.with_name("cases.json")
    cases.write_text(json.dumps({"cases": [case]}))
    runner._write_report(step)
    assert runner.check_result(step)
    if damage == "missing":
        cases.unlink()
    elif damage == "malformed":
        cases.write_text("{")
    elif damage == "changed":
        cases.write_text(json.dumps({"cases": [dict(case, name="other")]}))
    else:
        case.update({"string": {"ok": "false"}, "integer": {"ok": 1},
                     "exit": {"returncode": 1}, "log": {"log": str(tmp_path)}}[damage])
        cases.write_text(json.dumps({"cases": [case]}))
        runner._write_report(step)
        assert json.loads(Path(step.report["step"]).read_text())["simulate"] == "fail"
    assert not runner.check_result(step)


def test_cpu_report_write_error_is_not_swallowed(tmp_path, monkeypatch):
    step = build_step(workspace={"directory": str(tmp_path), "design": "cpu"}, step_name="sim", tool="verilator")
    build_step_space(step)
    init_sim_subflow(step)
    (Path(step.report["dir"]) / "cases.json").write_text('{"cases": []}')

    def full(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("fecompiler.tools.verilator.runner.atomic_write_json", full)
    with pytest.raises(OSError, match="No space left"):
        VerilatorSimStep()._write_report(step)


def _wave(tmp_path: Path, args: list[str], *, name: str = "add.soc", dump: bool = True):
    return verilator_cases._apply_case_wave_arg(
        name, f"/images/{name}.bin", args, tmp_path / "wave.vcd", dump=dump
    )


def test_a_case_dumps_a_waveform_by_default(tmp_path) -> None:
    args, wave = _wave(tmp_path, ["--max-cycles", "10"])

    assert args == ["--max-cycles", "10", "--wave", str(tmp_path / "wave.vcd")]
    assert wave == str(tmp_path / "wave.vcd")


def test_no_waveform_is_dumped_when_switched_off(tmp_path) -> None:
    assert _wave(tmp_path, ["--max-cycles", "10"], dump=False) == (["--max-cycles", "10"], "")


def test_a_waveform_named_in_the_run_arguments_is_always_kept(tmp_path) -> None:
    explicit = str(tmp_path / "mine.vcd")

    args, wave = _wave(tmp_path, ["--wave", explicit], dump=False)

    assert (args, wave) == (["--wave", explicit], explicit)


def test_coremark_dumps_no_waveform(tmp_path) -> None:
    assert _wave(tmp_path, [], name="coremark.soc") == ([], "")


def test_corrupt_archive_cannot_be_a_passing_run_or_baseline(tmp_path):
    for name, payload in {
        "1": {"suite": "cpu", "cases": [{"name": "add", "ok": True}]},
        "2": {"suite": "cpu", "cases": [{"name": "add", "ok": "false"}]},
        "3": {"suite": "cpu", "cases": [None]},
        "4": [],
    }.items():
        (tmp_path / name).mkdir()
        (tmp_path / name / "cases.json").write_text(json.dumps(payload))
    previous = verilator_regression._previous_simulation_run(tmp_path, "cpu")
    assert previous["cases"] == [{"name": "add", "ok": True}]
    history = verilator_regression._simulation_history(tmp_path, "1")
    assert [item["run_id"] for item in history["runs"]] == ["1"]


def test_only_the_newest_runs_are_kept(tmp_path) -> None:
    for name in ("20260101_000000_000001", "20260102_000000_000001", "20260103_000000_000001"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "cases.json").write_text("{}", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("not a run", encoding="utf-8")

    verilator_regression._prune_run_history(tmp_path, 2)

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "20260102_000000_000001",
        "20260103_000000_000001",
        "notes.txt",
    ]


@pytest.mark.parametrize("jobs", [1, 4])
def test_results_keep_the_order_of_the_items(jobs) -> None:
    release = threading.Event()

    def work(item: int) -> int:
        # The first item finishes last when the others are allowed to overtake.
        if item == 0 and jobs > 1:
            release.wait(timeout=5)
        elif item == 3:
            release.set()
        return item * 10

    assert verilator_parallel._map_in_order([0, 1, 2, 3], work, jobs, lambda item: Path(str(item))) == [
        0,
        10,
        20,
        30,
    ]


def test_tools_still_running_are_stopped_when_one_item_fails(monkeypatch, tmp_path) -> None:
    stopped: list[Path] = []
    monkeypatch.setattr(verilator_parallel, "stop_session", stopped.append)

    def work(item: str) -> str:
        if item == "b":
            raise RuntimeError("build failed")
        return item

    with pytest.raises(RuntimeError, match="build failed"):
        verilator_parallel._map_in_order(["a", "b", "c"], work, 2, lambda item: tmp_path / item)

    assert stopped == [tmp_path / "a", tmp_path / "b", tmp_path / "c"]


def _signature(tmp_path: Path, **parameters) -> str:
    workspace = {"directory": str(tmp_path), "design": "demo", **parameters}
    return build_step_provenance(workspace, "sim", "verilator", None)["signature"]


def test_how_the_step_runs_is_not_part_of_its_signature(tmp_path) -> None:
    baseline = _signature(tmp_path)

    # More jobs, a shorter history or reusing a program give the same result.
    assert _signature(tmp_path, sim_build_jobs=4) == baseline
    assert _signature(tmp_path, sim_case_jobs=8) == baseline
    assert _signature(tmp_path, testbench_case_jobs=4) == baseline
    assert _signature(tmp_path, sim_history_limit=3) == baseline
    assert _signature(tmp_path, sim_reuse_binary=True) == baseline
    # Whether waveforms exist is part of what the step produces.
    assert _signature(tmp_path, sim_dump_waveform=False) != baseline
    assert _signature(tmp_path, sim_commit_trace=True) != baseline


@pytest.fixture
def model(tmp_path):
    library = tmp_path / "spike.so"
    library.write_bytes(b"test metadata only")
    data = {"sha256": hashlib.sha256(library.read_bytes()).hexdigest(),
            "isa": "rv32im_zicsr", "abi": REFERENCE_ABI}
    Path(f"{library}.json").write_text(json.dumps(data))
    return library


@pytest.mark.parametrize("params,reason", [
    ({"sim_compile_march": "rv64im"}, "RV32I"),
    ({"sim_compile_march": "rv32imm"}, "duplicate"),
    ({"sim_compile_march": "rv32imc_zicsr"}, "lacks c"),
    ({"sim_compile_march": "rv32i_zbc"}, "lacks zbc"),
    ({"sim_compile_mabi": "ilp32e"}, "requires ilp32"),
    ({"sim_compile_extra_cflags": ["-march=rv64im"]}, "extra target flags"),
])
def test_reference_preflight_blocks_compilation(tmp_path, model, params, reason, monkeypatch):
    ws = {"directory": str(tmp_path), "design": "cpu", "sim_run_args": ["-d", f"-r{model}"], **params}
    step = build_step(workspace=ws, step_name="sim", tool="verilator")
    build_step_space(step)
    runner = VerilatorSimStep()
    monkeypatch.setattr(runner, "_run_compile", lambda *_: pytest.fail("compiled invalid configuration"))
    runner.run(step, ws)
    report = json.loads((Path(step.report["dir"]) / "cases.json").read_text())
    assert reason in report["preflight_error"] and not report["cases"]
    assert not runner.check_result(step)


def test_reference_requires_exactly_one_matching_library(tmp_path, model):
    args = ["--diff", f"--ref={model}"]
    ws = {"sim_compile_march": "rv32i_zicsr", "sim_run_args": args}
    assert reference_contract(ws, args)["isa"] == "rv32im_zicsr"
    assert reference_contract(ws, []) == {}
    assert _sim_run_args({**ws, "cpu_supports_difftest": False}) == []
    for invalid in (["--diff"], [*args, "--ref", str(model)]):
        with pytest.raises(ValueError, match="exactly one"):
            reference_contract(ws, invalid)
    with pytest.raises(ValueError, match="CPU adapter"):
        reference_contract({"core_id": "serv"}, args)
    before = _signature(tmp_path, **ws)
    sidecar = Path(f"{model}.json")
    sidecar.write_text(json.dumps({**json.loads(sidecar.read_text()), "abi": "other"}))
    assert _signature(tmp_path, **ws) != before
    with pytest.raises(ValueError, match="reference ABI"):
        reference_contract(ws, args)
    model.write_bytes(b"other library")
    with pytest.raises(ValueError, match="sha256"):
        reference_contract(ws, args)


@pytest.fixture
def differential_soc(tmp_path, model):
    root = tmp_path / "soc"
    driver = root / "driver/difftest.cpp"
    driver.parent.mkdir(parents=True)
    driver.write_text('puts("[soc-sim][difftest] register round trip passed");')
    (root / "manifest.json").write_text(json.dumps({"supports_difftest": True}))
    return {"frontend_design_kind": "cpu_core", "sim_soc_root": str(root),
            "sim_cpp_sources": [str(driver)], "sim_run_args": ["-d", f"-r{model}"]}


def test_soc_preflight_uses_actual_driver_and_accepts_compatible_legacy_manifest(tmp_path, differential_soc):
    driver = Path(differential_soc["sim_cpp_sources"][0])
    ws = {**differential_soc, "sim_soc_root": str(tmp_path / "another")}
    assert check_soc_driver(ws) == driver
    manifest = driver.parent.parent / "manifest.json"
    manifest.write_text(json.dumps({"difftest_abi": REFERENCE_ABI}))
    assert check_soc_driver(ws) == driver
    driver.write_text("/* outdated driver with new metadata */")
    with pytest.raises(ValueError, match="register round trip"):
        check_soc_driver(ws)
    assert check_soc_driver({**ws, "sim_cpp_sources": [str(tmp_path / "custom.cpp")]}) is None


def test_cpu_test_preview_keeps_explicit_arguments_and_excluded_modes(tmp_path, differential_soc):
    ws = {**differential_soc, "test_suite_id": "cpu-tests", "sim_program_names": ["add"]}
    default = _default_cpu_tests_run_args(ws)
    explicit = default.copy()
    explicit[explicit.index("--ref") + 1] = str(tmp_path / "chosen/riscv32-spike-so")
    for args in (explicit, [*default, "--ref", default[default.index("--ref") + 1]], ["--max-cycles", "9"]):
        assert preview_cpu_test_args({**ws, "sim_run_args": args}) == args

    stored = ["--max-cycles", "50000000"]
    ws["sim_run_args"] = stored
    for override in ({"cpu_supports_difftest": False}, {"soc_supports_difftest": False},
                     {"sim_program_names": ["coremark"]}, {"sim_images": ["manual.bin"]}):
        assert preview_cpu_test_args({**ws, **override}) == stored
    assert preview_cpu_test_args({**ws, "sim_program_names": [], "sim_build_all_programs": True}) == default


def test_doctor_checks_effective_difftest_inputs(tmp_path, differential_soc, model, monkeypatch, capsys):
    from fecompiler.cli import main as cli_main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr("fecompiler.cli.commands._doctor_settings", lambda context: differential_soc)

    def checks(step):
        cli_main.run(["doctor", "--step", step, "--json"])
        return {r["check"]: r for r in json.loads(capsys.readouterr().out)["records"]
                if r.get("check", "").startswith("difftest.")}

    good = checks("sim")
    assert good["difftest.reference"]["abi"] == REFERENCE_ABI
    assert good["difftest.reference"]["path"] == str(model)
    assert good["difftest.driver"]["status"] == "pass"
    differential_soc["sim_compile_march"] = "rv32imc_zicsr"
    invalid = checks("sim")["difftest.reference"]
    assert invalid["status"] == "fail" and "lacks c" in invalid["error"]
    model.unlink()
    driver = Path(differential_soc["sim_cpp_sources"][0])
    driver.write_text("/* legacy */")
    broken = checks("sim")
    assert all(check["status"] == "fail" and check["required"] for check in broken.values())
    assert "missing difftest reference" in broken["difftest.reference"]["error"]
    assert "ecc-fe resource update ecc-fe-soc-ysyx-am" == broken["difftest.driver"]["remediation_cmd"]
    assert not checks("review")
    differential_soc["cpu_supports_difftest"] = False
    assert not checks("sim")
    differential_soc.update(cpu_supports_difftest=True, frontend_design_kind="generic_rtl")
    assert not checks("sim")


@pytest.mark.parametrize("damage, reason", [
    ("legacy", "register round trip"), ("missing", "difftest.cpp"),
    ("abi", "ABI"), ("disabled", "supports_difftest"), ("invalid", "valid JSON"),
])
def test_incompatible_soc_stops_before_compile(tmp_path, differential_soc, damage, reason, monkeypatch):
    ws = {"directory": str(tmp_path), "design": "cpu", **differential_soc}
    driver = Path(ws["sim_cpp_sources"][0])
    manifest = Path(ws["sim_soc_root"]) / "manifest.json"
    before = _signature(tmp_path, **differential_soc)
    if damage == "legacy":
        driver.write_text('puts("[soc-sim][difftest] passed: commits=1 compared=1");')
    elif damage == "missing":
        driver.unlink()
    elif damage == "abi":
        manifest.write_text(json.dumps({"difftest_abi": "different"}))
    elif damage == "disabled":
        manifest.write_text(json.dumps({"supports_difftest": False}))
    else:
        manifest.write_text("{")
    step = build_step(workspace=ws, step_name="sim", tool="verilator")
    build_step_space(step)
    runner = VerilatorSimStep()
    monkeypatch.setattr(runner, "_run_compile", lambda *_: pytest.fail("compiled incompatible driver"))
    runner.run(step, ws)
    report = json.loads((Path(step.report["dir"]) / "cases.json").read_text())
    assert reason in report["preflight_error"] and not report["cases"]
    assert not runner.check_result(step)
    assert _signature(tmp_path, **differential_soc) != before


def test_cpu_program_selection_follows_extensions_and_invalidates_old_runs(tmp_path):
    directory = tmp_path / "programs"
    extension = directory / "isa/rv32im"
    extension.mkdir(parents=True)
    common = directory / "div.c"
    common.write_text("int main(void) { return 0; }")
    (directory / "coremark.c").touch()
    ws = {"sim_programs_dir": str(directory), "sim_compile_march": "rv32i_zicsr",
          "sim_build_all_programs": True}
    before = _signature(tmp_path, **ws)
    multiply = extension / "hardware.c"
    multiply.touch()
    assert _signature(tmp_path, **ws) != before
    sources, selection = program_plan(ws)
    assert sources == [common]
    assert selection["selected"] == ["div.soc"]
    assert "lacks m" in selection["not_applicable"]["hardware.soc"]
    assert _available_cpu_test_cases(ws) == ["div"]
    with pytest.raises(WorkspaceCliError, match="lacks m"):
        _validate_cpu_test_cases(ws, ["hardware"])
    with pytest.raises(ValueError, match="lacks m"):
        program_plan({**ws, "sim_program_names": ["hardware"]})
    ws["sim_compile_march"] = "rv32im_zicsr"
    assert _available_cpu_test_cases(ws) == ["div", "hardware"]
    assert program_plan(ws)[0] == [common, multiply]
    _validate_cpu_test_cases(ws, ["hardware"])
    assert program_plan({**ws, "sim_program_names": ["hardware"], "sim_build_all_programs": False})[0] == [multiply]
    before = _signature(tmp_path, **ws)
    multiply.write_text("int main(void) { return 1; }")
    assert _signature(tmp_path, **ws) != before


def test_extension_selection_rejects_empty_suite_duplicates_and_escaping_paths(tmp_path):
    directory = tmp_path / "programs"
    extension = directory / "isa/rv32ic"
    extension.mkdir(parents=True)
    (extension / "compressed.c").touch()
    ws = {"sim_programs_dir": str(directory), "sim_compile_march": "rv32im_zicsr",
          "sim_build_all_programs": True, "sim_images": ["stale.soc.bin"]}
    with pytest.raises(ValueError, match="no applicable"):
        program_plan(ws)
    with pytest.raises(WorkspaceCliError, match="no applicable"):
        _apply_default_sim_smoke_suite({**ws, "sim_build_all_programs": False})
    (directory / "compressed.c").touch()
    with pytest.raises(ValueError, match="duplicate"):
        program_plan(ws)
    (extension / "bad.c").symlink_to(tmp_path / "outside.c")
    with pytest.raises(ValueError, match="outside programs directory"):
        program_plan(ws)


def test_cpu_programs_reject_collisions_in_case_directory_names(tmp_path):
    (tmp_path / "a+b.c").touch()
    (tmp_path / "a_b.c").touch()
    with pytest.raises(ValueError, match="duplicate CPU program output names"):
        program_plan({"sim_programs_dir": str(tmp_path), "sim_build_all_programs": True})


@pytest.mark.parametrize("raw", [
    ["0x100-0x50"], ["0x0-0x100000000"], ["-1-0x20"], ["0x100"], [""], [42], "0x1-0x2",
])
def test_invalid_cpu_memory_ranges_are_rejected(raw):
    from fecompiler.cli.project.params import parse_cli_overrides

    values, errors = parse_cli_overrides((f"sim.cpu_data_ranges={json.dumps(raw)}",))
    assert not values and "sim.cpu_data_ranges" in errors[0]


def test_memory_settings_and_linker_changes_invalidate_cpu_results(tmp_path):
    linker = tmp_path / "tests/common/linker.ld"
    linker.parent.mkdir(parents=True)
    script = tmp_path / "scripts/build_test.sh"
    settings = {"sim_build_test_script": str(script), "sim_program_names": ["add"]}
    before = _signature(tmp_path, **settings)
    linker.write_text("_stack_pointer = 0x80008000;")
    after = _signature(tmp_path, **settings)
    assert before != after
    for key in ("sim_cpu_data_ranges", "sim_cpu_fetch_ranges"):
        assert after != _signature(tmp_path, **settings, **{key: ["0x1-0x2"]})


@pytest.mark.parametrize("args,reason", [
    (["--diff-image-offset", "0"], "offset"),
    (["--diff-image-offset=0x100", "--diff-image-offset=0x200"], "offset"),
    (["--diff-reset-vector", "0x80000004"], "reset"),
    (["--diff-reset-vector=0x100000000"], "reset"),
])
def test_invalid_boot_options_block_compilation(tmp_path, model, args, reason, monkeypatch):
    ws = {"directory": str(tmp_path), "design": "cpu", "sim_program_names": ["add"],
          "sim_run_args": ["--diff", "--ref", str(model), *args]}
    step = build_step(workspace=ws, step_name="sim", tool="verilator")
    build_step_space(step)
    runner = VerilatorSimStep()
    monkeypatch.setattr(runner, "_run_compile", lambda *_: pytest.fail("compiled invalid memory map"))
    runner.run(step, ws)
    report = json.loads((Path(step.report["dir"]) / "cases.json").read_text())
    assert reason in report["preflight_error"] and not report["cases"]


def test_reference_memory_manifest_is_optional_and_checked(model):
    args = ["--diff", "--ref", str(model)]
    manifest = Path(f"{model}.json")
    data = json.loads(manifest.read_text())
    assert "memory_ranges" not in reference_contract({}, args)
    for ranges in ([], ["0x100-0x0"], None):
        manifest.write_text(json.dumps({**data, "memory_ranges": ranges}))
        with pytest.raises(ValueError, match="memory_ranges"):
            reference_contract({}, args)
    manifest.write_text(json.dumps({**data, "memory_ranges": ["0x80000000-0x80007fff"]}))
    assert reference_contract({}, args)["memory_ranges"] == ["0x80000000-0x80007fff"]


def test_all_cases_checked_before_starting_simulation(tmp_path, model, monkeypatch):
    from fecompiler.tools.common.process import ToolResult
    from fecompiler.tools.verilator import memory, runner

    images = []
    for name in ("first", "second"):
        image = tmp_path / f"{name}.soc.bin"
        image.write_bytes(bytes(256) + b"CODE")
        images.append(str(image))
        (tmp_path / f"{name}.bin").write_bytes(b"CODE")
        (tmp_path / f"{name}.elf").write_bytes(bytes(4096) + b"CODE")

    def objdump(command, **kwargs):
        stack = "80009000 g .text 00000000 _stack_pointer" if command[-1].endswith("second.elf") else ""
        return ToolResult(0, f"""file format elf32-littleriscv
EXEC_P, HAS_SYMS
start address 0x80000000
  0 .text 00000004 80000000 80000000 00001000 2**2 CONTENTS, ALLOC, LOAD, READONLY, CODE
80001000 g .text 00000000 _stack_top
{stack}
""")

    ws = {"directory": str(tmp_path), "design": "cpu", "sim_program_names": ["first", "second"],
          "sim_run_args": ["--diff", "--ref", str(model), "--diff-image-offset=0x100"],
          "sim_cpu_data_ranges": ["0x80001000-0x80008ffb"], "sim_case_jobs": 2}
    step = build_step(workspace=ws, step_name="sim", tool="verilator")
    build_step_space(step)
    (Path(step.output["dir"]) / "cpu_sim").touch()
    handler = VerilatorSimStep()
    monkeypatch.setattr(handler, "_run_compile", lambda *_: True)
    monkeypatch.setattr(runner, "_prepare_sim_images", lambda *a, **kw: (images, True))
    monkeypatch.setattr(runner, "_run_sim_process", lambda *a, **kw: pytest.fail("started simulation"))
    monkeypatch.setattr(memory, "compiler_name", lambda _: "riscv-gcc")
    monkeypatch.setattr(memory, "run_tool", objdump)
    handler.run(step, ws)
    report = json.loads((Path(step.report["dir"]) / "cases.json").read_text())
    assert "second.soc: stack 0x80001000-0x80008fff outside sim.cpu_data_ranges" in report["preflight_error"]
    assert not report["cases"] and not handler.check_result(step)
    (tmp_path / "first.elf").write_bytes(bytes(4096) + b"FAIL")
    handler.run(step, ws)
    report = json.loads((Path(step.report["dir"]) / "cases.json").read_text())
    assert "first.soc: ELF section .text differs" in report["preflight_error"]


def test_code_data_stack_and_reference_are_checked_separately(tmp_path, monkeypatch):
    from fecompiler.tools.verilator import memory

    img, binary = tmp_path / "demo.soc.bin", tmp_path / "demo.bin"
    img.write_bytes(bytes(256) + b"CODE")
    binary.write_bytes(b"CODE")
    program = {"image": str(img), "binary": str(binary), "elf": "demo.elf"}
    sections = [(".text", (0x80000000, 0x80000003), True), (".bss", (0x80000004, 0x80000007), False)]
    stack = (0x80001000, 0x80008fff)
    monkeypatch.setattr(memory, "_elf_layout", lambda *_: (0x80000000, sections, stack))

    def check(fetch="0x80000000-0x80000003", data="0x80000004-0x80000007", **reference):
        ws = {"sim_cpu_fetch_ranges": ["0x20000000-0x200000ff", fetch],
              "sim_cpu_data_ranges": [data, "0x80001000-0x80007fff", "0x80008000-0x80008fff"]}
        mapping = memory.memory_map(ws, ["--diff-image-offset=0x100"], {"isa": "rv32i", **reference}, built=True)
        return mapping.check(program, built=True)

    assert check()["unchecked"] == ["reference_memory"]
    assert check(memory_ranges=["0x80000000-0x80008fff"])["unchecked"] == []
    with pytest.raises(ValueError, match="stack .*reference memory"):
        check(memory_ranges=["0x80000000-0x80008ffe"])
    with pytest.raises(ValueError, match="payload .*reference memory"):
        check(memory_ranges=["0x80000004-0x80008fff"])
    with pytest.raises(ValueError, match="text .*cpu_fetch_ranges"):
        check(fetch="0x80000000-0x80000002")
    with pytest.raises(ValueError, match="bss .*cpu_data_ranges"):
        check(data="0x80000005-0x80000007")
    stack = (0x80001000, 0x88000000)
    with pytest.raises(ValueError, match="stack .*ysyxSoC"):
        check()
    binary.write_bytes(b"BAD!")
    with pytest.raises(ValueError, match="binary differs"):
        check()


def test_direct_boot_entry_offset_and_raw_image_limits(tmp_path, monkeypatch):
    from fecompiler.tools.verilator import memory

    ws = {"soc_harness_id": "ysyx-am-soc", "core_id": "ibex"}
    mapping = memory.memory_map(ws, [], {}, built=True)
    assert mapping.offset == 0x80 and mapping.entry == 0x20000080
    img, binary = tmp_path / "test.soc.bin", tmp_path / "test.bin"
    program = {"image": str(img), "binary": str(binary), "elf": "test.elf"}
    img.write_bytes(bytes(128) + b"CODE")
    binary.write_bytes(b"CODE")
    monkeypatch.setattr(memory, "_elf_layout", lambda *_: (0x20000080, [(".text", (0x20000080, 0x20000083), True)], None))
    assert mapping.check(program, built=True)["stack"] is None
    raw = memory.memory_map({}, ["--diff-image-offset=0x100"], {"isa": "rv32i"}, built=False)
    with pytest.raises(ValueError, match="empty or oversized"):
        raw.check(program, built=False)
    img.write_bytes(bytes(256) + b"CODE")
    assert "stack" in raw.check(program, built=False)["unchecked"]
    for short in (["-i", str(img)], ["-i" + str(img)]):
        args = _sim_run_args({"sim_run_args": short})
        assert verilator_cases._effective_sim_cases([], args)[0]["image"] == str(img)
        with pytest.raises(ValueError, match="at most one --image"):
            memory.memory_map(ws, [*args, "--image=other"], {}, built=True)
