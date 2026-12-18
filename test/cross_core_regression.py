"""Run identical RV32 programs through both retirement interfaces on ysyxSoC."""

from __future__ import annotations

import json
import os
import shlex
import tempfile
import tomllib
from collections import Counter
from pathlib import Path

from fecompiler.tools.common.filelist import read_complete_filelist
from riscv_regression import rejected_handoff
from stimulus_regression import cli

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test/riscv"
CONFIGS = {
    "difftest_step": ("ysyx_00000000", ROOT / "examples/ysyx_00000000/filelist.cpu.f"),
    "rvfi": ("ecos_picorv32_cpu_wrapper", ROOT / "fecompiler/adapters/picorv32/filelist.rvfi.f"),
}
COMMON = ("seq", "pc", "insn", "next_pc", "rd", "data", "result")


def fault_inputs(directory, filelist, source):
    # Flip bit zero on the FIRST payload writeback in a private monitor copy.
    # A checker which seeds Spike after retiring this instruction misses the fault.
    filename, original, changed = {
        "difftest_step": ("ysyx_00000000_difftest.sv", "= commit_rd_data;",
                          "= commit_rd_data ^ {31'b0, commit_pc == 32'h80000000};"),
        "rvfi": ("ecos_rvfi_difftest.sv", "{27'b0, rd}, wdata,",
                 "{27'b0, rd}, wdata ^ {31'b0, pc == 32'h80000000},"),
    }[source]
    inputs = read_complete_filelist(filelist)
    files = list(inputs.files)
    monitor, = [p for p in files if p.name == filename]
    content = monitor.read_text()
    assert content.count(original) == 1
    replacement = directory / filename
    replacement.write_text(content.replace(original, changed))
    files[files.index(monitor)] = replacement
    patched = directory / f"{source}.f"
    lines = [f"+define+{d}" for d in inputs.defines] + [shlex.quote(str(p)) for p in files]
    lines[:0] = [shlex.quote(f"+incdir+{d}") for d in inputs.incdirs]
    patched.write_text("\n".join(lines) + "\n")
    return patched


def simulate(directory, source, *, fault=False, march="rv32i_zicsr", adapter=None):
    top, filelist = adapter or CONFIGS[source]
    run = "fault" if fault else "all"
    if fault:
        filelist = fault_inputs(directory, filelist, source)
    project = directory / f"{source}-{run}-{march}"
    cli("init", str(project), "--design", top, "--cpu-filelist", str(filelist),
        "--cpu-top-module", top, "--soc-harness-id", "ysyx-am-soc")
    policy = (FIXTURES / "ysyx-handoff.toml").read_text()
    if march == "rv32im_zicsr":
        policy = policy.replace("required_cases = [", 'required_cases = ["mul-div.soc",')
    with (project / "ecc-fe.toml").open("a") as stream:
        stream.write("\n" + policy)
    options = ("--project", str(project), "--run-id", run)
    cli("run", *options, "--set", "sim.cases=smoke" if fault else "sim.cases=all",
        "--set", f"sim.compile_march={march}", "--set", "sim.case_jobs=4",
        "--set", "sim.commit_trace=true", "--set", "sim.dump_waveform=false",
        fail="sim" if fault else "")
    report = project / "runs" / run / "sim_verilator/report/cases.json"
    payload = json.loads(report.read_text())
    cases = payload["cases"]
    assert payload["reference"]["march"] == march
    assert all(case["metrics"]["difftest"]["register_round_trip"] for case in cases)
    selection = payload["program_selection"]
    assert selection["selected"] == [case["name"] for case in cases]
    if march == "rv32i_zicsr" and not fault:
        assert "lacks m" in selection["not_applicable"]["mul-div.soc"]
    else:
        assert not selection["not_applicable"]
    if fault:
        case, = cases
        data = case["metrics"]["difftest"]
        assert not case["ok"] and data["status"] == "mismatch", case
        error = data["first_mismatch"]
        last = json.loads(Path(data["trace"]).read_text().splitlines()[-1])
        assert last["seq"] == error["seq"] and last["result"] == "mismatch"
        assert error["pc"] == "0x80000000" and error["field"] == "x8", error
        assert int(error["expected"], 16) == 0 and int(error["actual"], 16) == 1
        print(source, error, rejected_handoff(project, run), flush=True)
        return error
    assert sorted(c["name"] for c in cases) == sorted(tomllib.loads(policy)["handoff"]["required_cases"])
    cli("handoff", *options, "--bundle", "--sdc", str(FIXTURES / "ysyx-timing.toml"))
    manifest = json.loads((project / "handoff/all/handoff.json").read_text())
    assert manifest["flow"]["status"] == "complete" and manifest["standalone_check"]["status"] == "pass"
    assert manifest["design"]["top"] == top and manifest["design"]["clock_port"] == "clock"
    inputs = read_complete_filelist(filelist)
    assert manifest["excluded"]["soc_harness"]["rtl_files"] > 0
    assert manifest["rtl"]["defines"] == list(inputs.defines)
    bundle = project / "handoff/all"
    files = [bundle / entry["path"] for entry in manifest["rtl"]["files"]]
    for exported, original in zip(files, inputs.sources, strict=True):
        assert exported.name == original.name and exported.read_bytes() == original.read_bytes()
    headers = {bundle / entry["path"] for entry in manifest["rtl"]["headers"]}
    assert {p for p in (bundle / "rtl").rglob("*") if p.is_file()} == set(files) | headers
    evidence = manifest["flow"]["handoff_policy"]["evidence"]["difftest"]
    print(source, {k: evidence[k] for k in ("cases", "commits", "compared", "skipped")}, flush=True)
    return {c["name"]: c for c in cases}


def commit_events(case, source):
    diff = case["metrics"]["difftest"]
    assert case["ok"] and diff["source"] == source and diff["status"] == "passed"
    counts = Counter()
    with Path(diff["trace"]).open() as stream:
        for seq, line in enumerate(stream):
            event = json.loads(line)
            assert event["seq"] == seq and ("memory" in event) == (source == "rvfi")
            counts[event["result"]] += 1
            yield event
    assert sum(counts.values()) == diff["commits"]
    assert counts.pop("compared") == diff["compared"] > 0 and counts == diff["skipped"]


def records(case, source):
    for event in commit_events(case, source):
        yield tuple(event[key] for key in COMMON)


def check_ibex(directory, baseline):
    # Keep boot addresses distinct. Ibex starts 0x80 bytes into the reset page.
    folder = directory / "ibex"
    folder.mkdir()
    adapter = ("ecos_ibex_cpu_wrapper", ROOT / "fecompiler/adapters/ibex/filelist.rvfi.f")
    cases = simulate(folder, "rvfi", adapter=adapter)
    assert cases.keys() == baseline.keys()
    for name, case in cases.items():
        assert case["image_sha256"] == baseline[name]["image_sha256"], name
        for a, b in zip(records(case, "rvfi"), records(baseline[name], "rvfi"), strict=True):
            if b[-1] == "boot":
                assert a[1] == b[1] + 0x80 and a[2] == b[2] and a[-1] == "boot", (name, a, b)
            else:
                assert a == b, (name, a, b)
    print(len(cases), "Ibex matching images and ordered payloads", flush=True)
    simulate(folder, "rvfi", fault=True, adapter=adapter)


def main():
    if not __debug__:
        raise RuntimeError("Run without -O to keep validation enabled")
    directory = Path(tempfile.mkdtemp(prefix="ecc-fe-cross-core-"))
    print(directory, flush=True)
    soc = ROOT / "fecompiler/thirdparty/SoC"
    os.environ.update(XDG_STATE_HOME=str(directory / "state"), ECOS_FE_RESOURCE_ROOTS=str(soc),
                      ECOS_FE_SOC_ROOT=str(soc))
    first, second = CONFIGS
    left, right = (simulate(directory, src) for src in CONFIGS)
    assert left.keys() == right.keys()
    for name, case in left.items():
        other = right[name]
        assert case["image_sha256"] and case["image_sha256"] == other["image_sha256"], name
        for a, b in zip(records(case, first), records(other, second), strict=True):
            assert a == b, (name, a, b)
    print(len(left), "matching images and ordered traces", flush=True)
    assert simulate(directory, first, fault=True) == simulate(directory, second, fault=True)
    check_ibex(directory, right)
    extended = simulate(directory, second, march="rv32im_zicsr")
    assert extended.keys() - right.keys() == {"mul-div.soc"}
    # R-type integer instructions with funct7=1. Require actual comparisons.
    operations = {(insn >> 12) & 7 for _, _, insn, _, _, _, result in records(extended["mul-div.soc"], second)
                  if (insn & 0xfe00007f) == 0x02000033 and result == "compared"}
    assert {0, 4, 6} <= operations, operations
    print("RV32M mul, div and rem compared", flush=True)


if __name__ == "__main__":
    main()
