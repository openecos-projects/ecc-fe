"""Exercise CPU handoff with the YSYX example and optionally import the bundle into ECC."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import tomllib
from pathlib import Path

from stimulus_regression import cli

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test/riscv"
CPU = ROOT / "examples/ysyx_00000000"
TOP = CPU.name
TIMING = FIXTURES / "ysyx-timing.toml"


def project(root, *, differential):
    path = root / ("cpu" if differential else "disabled")
    filelist = CPU / "filelist.cpu.f"
    if not differential:
        # Same RTL, omit the capability define to exercise the non-comparing harness.
        sources = [line for line in filelist.read_text().splitlines() if line.startswith("rtl/")]
        filelist = root / "disabled.f"
        filelist.write_text("".join(f"{CPU / line}\n" for line in sources))
    cli("init", str(path), "--design", TOP, "--cpu-filelist", str(filelist), "--cpu-top-module", TOP)
    with (path / "ecc-fe.toml").open("a") as stream:
        stream.write("\n" + (FIXTURES / "ysyx-handoff.toml").read_text())
    return path


def simulate(path, run):
    options = ("--project", str(path), "--run-id", run)
    cli("run", *options, "--set", f"sim.cases={run}", "--set", "sim.case_jobs=4",
        "--set", "sim.dump_waveform=false")
    report = path / "runs" / run / "sim_verilator/report/cases.json"
    cases = json.loads(report.read_text())["cases"]
    expected = tomllib.loads((path / "ecc-fe.toml").read_text())["handoff"]["required_cases"]
    if run == "all":
        assert sorted(case["name"] for case in cases) == sorted(expected)
    else:
        assert len(cases) == 1
    return options, cases


def blocked(path, run, reason):
    options, cases = simulate(path, run)
    records = cli("handoff", *options, fail=reason)
    assert records[0]["error"] == "handoff_not_ready", records
    assert any(reason in item["reason"] for item in records[0]["blockers"]), records
    assert not (path / "handoff" / run / "handoff.json").exists()
    if run == "all":
        assert all(c["metrics"]["difftest"]["status"] == "disabled" for c in cases)
    print(path.name, run, "blocked", records[0]["blockers"], flush=True)


def assert_cpu_only(directory, *, imported=False):
    # Compare the actual tree too: a clean manifest can still sit next to stray RTL.
    expected = {source.name: source.read_bytes() for source in (CPU / "rtl").glob("*.sv")}
    actual = {
        str(path.relative_to(directory)): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file() and not (imported and path == directory / "design.f")
    }
    assert actual == expected


def export(path):
    options, cases = simulate(path, "all")
    cli("handoff", *options, "--bundle", "--sdc", str(TIMING))
    manifest = path / "handoff/all/handoff.json"
    data = json.loads(manifest.read_text())
    assert data["flow"]["status"] == "complete" and data["standalone_check"]["status"] == "pass"
    assert data["design"]["top"] == TOP and data["design"]["clock_port"] == "clock"
    assert data["design"]["frequency_mhz"] == 100
    assert (manifest.parent / data["constraints"]["sdc"]["path"]).read_bytes() == TIMING.read_bytes()
    assert data["design"]["kind"] == "cpu"
    assert data["excluded"]["soc_harness"]["rtl_files"] > 0
    assert data["rtl"]["defines"] == ["ECOS_DIFFTEST"]
    assert not data["rtl"]["headers"]
    assert {f["path"] for f in data["rtl"]["files"]} == {
        f"rtl/{source.name}" for source in (CPU / "rtl").glob("*.sv")
    }
    assert_cpu_only(manifest.parent / "rtl")
    result = data["flow"]["handoff_policy"]["evidence"]["difftest"]
    assert result["cases"] == len(cases)
    for key in ("compared", "commits"):
        assert result[key] == sum(c["metrics"]["difftest"][key] for c in cases)
    print(manifest, result, flush=True)
    return manifest


def import_bundle(ecc, root, manifest):
    subprocess.run([ecc, "init", "backend", "--plain"], cwd=root, check=True)
    backend = root / "backend"
    subprocess.run([ecc, "rtl", "import", "--project", backend, "--from-fe", manifest,
                    "--plain"], check=True)
    design = tomllib.loads((backend / "ecc.toml").read_text())["design"]
    assert design["top"] == TOP and design["clock_port"] == "clock"
    assert (backend / design["sdc"]).read_bytes() == TIMING.read_bytes()
    assert design["rtl"] == ["rtl/design.f"]
    assert "+define+ECOS_DIFFTEST" in (backend / "rtl/design.f").read_text().splitlines()
    assert_cpu_only(backend / "rtl", imported=True)
    print("ECC import verified", backend, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ecc", type=Path, help="ECC executable supporting rtl import --from-fe")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Test assertions require Python without -O")
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-cpu-handoff-"))
    print(root, flush=True)
    # Keep the CLI under test. Pin the SoC and Spike to this checkout, even if
    # the host's desktop resource manifest points to a different release.
    soc = ROOT / "fecompiler/thirdparty/SoC"
    os.environ.update(XDG_STATE_HOME=str(root / "state"), ECOS_FE_RESOURCE_ROOTS=str(soc),
                      ECOS_FE_SOC_ROOT=str(soc))
    cpu = project(root, differential=True)
    blocked(cpu, "smoke", "selection of the CPU test suite")
    blocked(project(root, differential=False), "all", "difftest disabled")
    manifest = export(cpu)
    if args.ecc:
        import_bundle(args.ecc.resolve(), root, manifest)


if __name__ == "__main__":
    main()
