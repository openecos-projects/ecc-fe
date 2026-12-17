"""Run OpenROAD structural experiments against the external sky130hd test library."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "openroad"


def check(root: Path, design: str, fault: str = "") -> dict:
    folder = root / (fault.lower() or design)
    folder.mkdir()
    netlist = (FIXTURES / f"{design}.v").read_text()
    if fault == "UNCONTROLLABLE_CLOCK":
        netlist = netlist.replace("wire mid;", """wire mid, stuck;
  sky130_fd_sc_hd__conb_1 tie(.LO(stuck));""").replace("ff1(.CLK(clk)", "ff1(.CLK(stuck)")
    (folder / f"{design}.v").write_text(netlist)
    if design == "power":
        upf = (FIXTURES / "power.upf").read_text()
        if fault:
            upf = upf.split("set_isolation", 1)[0]
        (folder / "power.upf").write_text(upf)
    proc = subprocess.run(
        ["openroad", "-no_init", "-no_splash", "-exit", str(FIXTURES / f"{design}.tcl")],
        env={**os.environ, "ECC_FE_FIXTURES": str(FIXTURES)},
        cwd=folder, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
    )
    (folder / "openroad.log").write_text(proc.stdout)
    marker = f"{fault}:" if fault else f"VERIFIED {design} "
    evidence = [line for line in proc.stdout.splitlines() if marker in line]
    if (not evidence or proc.returncode != int(bool(fault))
            or not (folder / "result.v").is_file()):
        raise RuntimeError(f"Unexpected result in {folder}:\n{proc.stdout}")
    return {"case": folder.name, "exit": proc.returncode, "evidence": evidence[-1]}


def main() -> None:
    if "SKY130HD" not in os.environ:
        raise SystemExit("Set SKY130HD to the OpenROAD test/sky130hd directory")
    os.environ["SKY130HD"] = str(Path(os.environ["SKY130HD"]).resolve(strict=True))
    root = Path(tempfile.mkdtemp(prefix="ecc-fe-openroad-"))
    print("artifacts", root, flush=True)
    version = subprocess.check_output(["openroad", "-version"], text=True, timeout=10).strip()
    cases = [check(root, "power"), check(root, "power", "MISSING_ISOLATION")]
    cases.extend([check(root, "scan"), check(root, "scan", "UNCONTROLLABLE_CLOCK")])
    data = json.dumps({"version": version, "platform": os.environ["SKY130HD"], "cases": cases},
                      indent=2)
    (root / "report.json").write_text(data + "\n")
    print(data)


if __name__ == "__main__":
    main()
