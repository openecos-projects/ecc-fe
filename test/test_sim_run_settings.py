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
    _validate_cpu_test_cases,
)
from fecompiler.engine.provenance import build_step_provenance
from fecompiler.tools.fe.builder import build_step, build_step_space
from fecompiler.tools.verilator import cases as verilator_cases
from fecompiler.tools.verilator import parallel as verilator_parallel
from fecompiler.tools.verilator import regression as verilator_regression
from fecompiler.tools.verilator.programs import program_plan
from fecompiler.tools.verilator.riscv import REFERENCE_ABI, reference_contract
from fecompiler.tools.verilator.runner import VerilatorSimStep
from fecompiler.tools.verilator.sim_settings import _sim_run_args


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
