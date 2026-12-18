"""Check a new RV32 retirement adapter on ysyxSoC before running the C suite."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

from cross_core_regression import CONFIGS, FIXTURES, ROOT, commit_events, fault_inputs
from riscv_regression import rejected_handoff
from stimulus_regression import cli

SOC = ROOT / "fecompiler/thirdparty/SoC"


def probe_soc(directory: Path) -> Path:
    """Keep the shipped simulator and bootloader, with a stack-free entry point."""
    source = SOC
    soc = directory / "SoC"
    shutil.copytree(source, soc, ignore=shutil.ignore_patterns("tests", "tools"))
    (soc / "tools").symlink_to(source / "tools", target_is_directory=True)
    for name in ("common", "programs", "out"):
        (soc / "tests" / name).mkdir(parents=True)
    for name in ("linker.ld", "soc_bootloader.S", "soc_bootloader.ld"):
        shutil.copyfile(source / "tests/common" / name, soc / "tests/common" / name)
    shutil.copyfile(FIXTURES / "registers.c", soc / "tests/programs/registers.c")
    return soc


def compared_events(case: dict):
    """Check payload instructions against the image, allowing different boot sequences."""
    entry = int(case["metrics"]["memory"]["entry"], 16)
    binary = Path(case["program"]["binary"]).read_bytes()
    started = False
    for event in commit_events(case, case["metrics"]["difftest"]["source"]):
        pc = event["pc"]
        if not started and pc < entry:
            assert event["result"] == "boot"
            continue
        assert started or pc == entry, hex(pc)
        started = True
        assert event["result"] == "compared", event
        offset = pc - entry
        assert 0 <= offset <= len(binary) - 4 and offset % 4 == 0
        assert binary[offset:offset + 4] == event["insn"].to_bytes(4, "little"), hex(pc)
        yield event


def stack_accesses(case: dict) -> tuple[int, int]:
    """Reconstruct RV32I lw/sw addresses from compared instructions and x2 writebacks."""
    low, high = (int(x, 16) for x in case["metrics"]["memory"]["stack"].split("-"))
    sp = None
    stored = set()
    loads = stores = 0
    for event in compared_events(case):
        pc, insn = event["pc"], event["insn"]
        # Match word transfers whose base register is sp (x2).
        op = insn & 0x707f
        if ((insn >> 15) & 31) == 2 and op in (0x2003, 0x2023):
            assert sp is not None, hex(pc)
            # I and S encodings place the signed 12-bit offset in different fields.
            imm = insn >> 20 if op == 0x2003 else ((insn >> 25) << 5) | ((insn >> 7) & 31)
            if imm >= 0x800:
                imm -= 0x1000
            address = (sp + imm) & 0xffffffff
            assert low <= address <= high - 3 and address % 4 == 0, (hex(pc), hex(address))
            if "memory" in event:
                mem = event["memory"]
                assert mem["address"] == address, (hex(pc), hex(address), mem)
                masks = (0, 15) if op == 0x2023 else (15, 0)
                assert (mem["reads"], mem["writes"]) == masks, (hex(pc), mem)
            if op == 0x2023:
                stored.add(address)
                stores += 1
            else:
                assert address in stored, (hex(pc), hex(address))
                loads += 1
        if event["rd"] == 2:
            sp = event["data"]
    assert loads and stores, (loads, stores)
    return loads, stores


def run_probe(project: Path, top: str, filelist: Path, soc: Path, settings: list[str], *,
              fault: bool = False, expect_conflict: bool = False):
    os.environ.update(ECOS_FE_RESOURCE_ROOTS=str(soc), ECOS_FE_SOC_ROOT=str(soc))
    cli("init", str(project), "--design", top, "--cpu-filelist", str(filelist.resolve(strict=True)),
        "--cpu-top-module", top, "--soc-harness-id", "ysyx-am-soc")
    options = ("--project", str(project), "--run-id", "probe")
    cli("run", *options, "--set", "sim.cases=smoke", "--set", "sim.compile_march=rv32i_zicsr",
        "--set", "sim.commit_trace=true", "--set", "sim.dump_waveform=false", *settings,
        fail="sim" if fault or expect_conflict else "")
    sim = project / "runs/probe/sim_verilator"
    payload = json.loads((sim / "report/cases.json").read_text())
    if expect_conflict:
        error = payload["preflight_error"]
        assert error.startswith("add.soc: stack ") and "outside sim.cpu_data_ranges " in error, error
        assert payload["cases"] == [] and not payload["run_id"]
        assert not (sim / "report/runs").exists() and not list(sim.rglob("commits.jsonl"))
        print(top, error, rejected_handoff(project, "probe"), flush=True)
        return
    case, = payload["cases"]
    assert case["name"] == ("add.soc" if soc == SOC else "registers.soc")
    assert hashlib.sha256(Path(case["image"]).read_bytes()).hexdigest() == case["image_sha256"]
    assert payload["program_selection"]["mode"] == "selected"
    memory = case["metrics"]["memory"]
    assert (memory["stack"] is not None) == (soc == SOC)
    for key in ("cpu_data", "cpu_fetch"):
        declared = any(value.startswith(f"sim.{key}_ranges=") for value in settings)
        assert (key in memory["unchecked"]) == (not declared)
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
    elif soc == SOC:
        loads, stores = stack_accesses(case)
        print(top, case["name"], diff["compared"], "compared, stack loads", loads, "stores", stores, flush=True)
    else:
        compared = list(compared_events(case))
        assert len(compared) == 20
        assert [e["data"] for e in compared if e["rd"] == 8] == [0, 5, 9, 12, 14, 15]
        assert [e["next_pc"] for e in compared if e["pc"] == 0x80000010] == [
            0x80000008, 0x80000008, 0x80000008, 0x80000008, 0x80000014,
        ]
    if not fault:
        error, = cli("handoff", *options, fail="selection")
        assert error["error"] == "handoff_not_ready"
        assert any(b["step"] == "sim" and "selection" in b["reason"] for b in error["blockers"])
        print(top, diff["source"], diff["compared"], "compared, smoke handoff blocked", flush=True)
    return case


def main():
    if not __debug__:
        raise RuntimeError("Run without -O to keep validation enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpu-filelist", type=Path)
    parser.add_argument("--cpu-top-module")
    parser.add_argument("--fault-filelist", type=Path, help="Adapter reporting x8=1 on the first payload instruction")
    parser.add_argument("--fetch-range", action="append", help="Inclusive hex instruction range, repeatable")
    parser.add_argument("--data-range", action="append", help="Inclusive hex data range, repeatable")
    stack = parser.add_mutually_exclusive_group()
    stack.add_argument("--check-stack", action="store_true", help="Also require the standard add program to pass")
    stack.add_argument("--expect-stack-conflict", action="store_true",
                       help="Require add to be rejected before simulation by the declared data ranges")
    args = parser.parse_args()
    if bool(args.cpu_filelist) != bool(args.cpu_top_module) or (args.fault_filelist and not args.cpu_filelist):
        parser.error("provide --cpu-filelist and --cpu-top-module together for an external adapter")
    if args.expect_stack_conflict and not args.data_range:
        parser.error("--expect-stack-conflict requires --data-range")
    settings = []
    for kind, ranges in (("fetch", args.fetch_range), ("data", args.data_range)):
        if ranges:
            settings.extend(["--set", f"sim.cpu_{kind}_ranges={json.dumps(ranges)}"])
    directory = Path(tempfile.mkdtemp(prefix="ecc-fe-adapter-"))
    print(directory, flush=True)
    soc = probe_soc(directory)
    os.environ["XDG_STATE_HOME"] = str(directory / "state")
    if args.cpu_filelist:
        targets = [(args.cpu_top_module, args.cpu_filelist, args.fault_filelist)]
    else:
        targets = [(top, filelist, fault_inputs(directory, filelist, source))
                   for source, (top, filelist) in CONFIGS.items()]
    for index, (top, filelist, faulty) in enumerate(targets):
        normal = run_probe(directory / f"core-{index}", top, filelist, soc, settings)
        if faulty:
            failed = run_probe(directory / f"fault-{index}", top, faulty, soc, settings, fault=True)
            assert normal["image_sha256"] == failed["image_sha256"]
        if args.check_stack or args.expect_stack_conflict:
            run_probe(directory / f"stack-{index}", top, filelist, SOC, settings,
                      expect_conflict=args.expect_stack_conflict)


if __name__ == "__main__":
    main()
