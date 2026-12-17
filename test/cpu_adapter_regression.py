"""Check a new RV32 retirement adapter on ysyxSoC before running the C suite."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

from cross_core_regression import CONFIGS, FIXTURES, ROOT, fault_inputs, records
from riscv_regression import rejected_handoff
from stimulus_regression import cli


def probe_soc(directory: Path) -> Path:
    """Keep the shipped simulator and bootloader, with a stack-free entry point."""
    source = ROOT / "fecompiler/thirdparty/SoC"
    soc = directory / "SoC"
    shutil.copytree(source, soc, ignore=shutil.ignore_patterns("tests", "tools"))
    (soc / "tools").symlink_to(source / "tools", target_is_directory=True)
    for name in ("common", "programs", "out"):
        (soc / "tests" / name).mkdir(parents=True)
    for name in ("linker.ld", "soc_bootloader.S", "soc_bootloader.ld"):
        shutil.copyfile(source / "tests/common" / name, soc / "tests/common" / name)
    shutil.copyfile(FIXTURES / "registers.c", soc / "tests/programs/registers.c")
    return soc


def run_probe(project: Path, top: str, filelist: Path, *, fault: bool = False):
    cli("init", str(project), "--design", top, "--cpu-filelist", str(filelist.resolve(strict=True)),
        "--cpu-top-module", top, "--soc-harness-id", "ysyx-am-soc")
    options = ("--project", str(project), "--run-id", "probe")
    cli("run", *options, "--set", "sim.cases=smoke", "--set", "sim.compile_march=rv32i_zicsr",
        "--set", "sim.commit_trace=true", "--set", "sim.dump_waveform=false", fail="sim" if fault else "")
    report = project / "runs/probe/sim_verilator/report/cases.json"
    payload = json.loads(report.read_text())
    case, = payload["cases"]
    assert case["name"] == "registers.soc"
    assert hashlib.sha256(Path(case["image"]).read_bytes()).hexdigest() == case["image_sha256"]
    assert payload["program_selection"]["mode"] == "selected"
    assert case["metrics"]["memory"]["stack"] is None
    diff = case["metrics"]["difftest"]
    assert diff["register_round_trip"] and diff["source"] in {"rvfi", "difftest_step"}
    if fault:
        error = diff["first_mismatch"]
        assert not case["ok"] and diff["status"] == "mismatch"
        assert error["field"] == "x8" and int(error["pc"], 16) == 0x80000000, error
        assert int(error["expected"], 16) == 0 and int(error["actual"], 16) == 1, error
        last = json.loads(Path(diff["trace"]).read_text().splitlines()[-1])
        assert last["result"] == "mismatch" and last["seq"] == error["seq"]
        print(top, error["message"], rejected_handoff(project, "probe"), flush=True)
    else:
        trace = list(records(case, diff["source"]))
        # Check only the payload. Reset addresses and boot sequences can differ.
        start = next(i for i, row in enumerate(trace) if row[1] == 0x80000000)
        assert all(row[-1] == "boot" for row in trace[:start])
        assert all(row[-1] == "compared" for row in trace[start:])
        compared = [row[1:6] for row in trace[start:]]
        assert len(compared) == 20
        binary = Path(case["program"]["binary"]).read_bytes()
        for pc, insn, _, _, _ in compared:
            offset = pc - 0x80000000
            assert 0 <= offset <= len(binary) - 4 and offset % 4 == 0
            assert binary[offset:offset + 4] == insn.to_bytes(4, "little"), hex(pc)
        assert [data for _, _, _, rd, data in compared if rd == 8] == [0, 5, 9, 12, 14, 15]
        assert [npc for pc, _, npc, _, _ in compared if pc == 0x80000010] == [
            0x80000008, 0x80000008, 0x80000008, 0x80000008, 0x80000014,
        ]
        error, = cli("handoff", *options, fail="selection")
        assert error["error"] == "handoff_not_ready"
        assert any(b["step"] == "sim" and "selection" in b["reason"] for b in error["blockers"])
        print(top, diff["source"], len(compared), "compared, smoke handoff blocked", flush=True)
    return case


def main():
    if not __debug__:
        raise RuntimeError("Run without -O to keep validation enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpu-filelist", type=Path)
    parser.add_argument("--cpu-top-module")
    parser.add_argument("--fault-filelist", type=Path, help="Adapter reporting x8=1 on the first payload instruction")
    args = parser.parse_args()
    if bool(args.cpu_filelist) != bool(args.cpu_top_module) or (args.fault_filelist and not args.cpu_filelist):
        parser.error("provide --cpu-filelist and --cpu-top-module together for an external adapter")
    directory = Path(tempfile.mkdtemp(prefix="ecc-fe-adapter-"))
    print(directory, flush=True)
    soc = probe_soc(directory)
    os.environ.update(XDG_STATE_HOME=str(directory / "state"), ECOS_FE_RESOURCE_ROOTS=str(soc),
                      ECOS_FE_SOC_ROOT=str(soc))
    if args.cpu_filelist:
        targets = [(args.cpu_top_module, args.cpu_filelist, args.fault_filelist)]
    else:
        targets = [(top, filelist, fault_inputs(directory, filelist, source))
                   for source, (top, filelist) in CONFIGS.items()]
    for index, (top, filelist, faulty) in enumerate(targets):
        normal = run_probe(directory / f"core-{index}", top, filelist)
        if faulty:
            failed = run_probe(directory / f"fault-{index}", top, faulty, fault=True)
            assert normal["image_sha256"] == failed["image_sha256"]


if __name__ == "__main__":
    main()
