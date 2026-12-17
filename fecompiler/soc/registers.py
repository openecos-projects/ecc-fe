"""Export a single static register map with an optional external PeakRDL."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


class RegisterGenerationError(RuntimeError):
    """PeakRDL could not deliver a complete register map."""


def _run(tool: str, directory: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            [tool, "--peakrdl-cfg", "peakrdl.toml", *args],
            cwd=directory, capture_output=True, timeout=120,
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired as error:
        raise RegisterGenerationError(f"peakrdl {args[0]} timed out") from error
    if result.returncode:
        detail = (result.stderr.strip() or result.stdout.strip())[-4096:]
        raise RegisterGenerationError(f"peakrdl {args[0]} failed ({result.returncode}): {detail}")
    return result.stdout.strip()


def generate_registers(source: Path, top: str, output: Path) -> dict[str, object]:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", top):
        raise ValueError("--top must be a simple SystemRDL addrmap identifier")
    if source.suffix != ".rdl" or not source.is_file():
        raise ValueError(f"expected a regular .rdl file: {source}")
    if output.exists() or output.is_symlink():
        raise ValueError(f"output must be a new directory: {output}")
    data = source.read_bytes()
    # The SystemRDL preprocessor can run embedded Perl and read other files.
    # All exporters must instead operate on the exact same self-contained input.
    if b"<%" in data or b"`include" in data:
        raise ValueError("only static SystemRDL without Perl or includes is supported")
    executable = shutil.which("peakrdl")
    if not executable:
        raise RegisterGenerationError("peakrdl not found on PATH; install the optional PeakRDL tool")
    tool = str(Path(executable).absolute())
    output = output.absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".registers-") as temp:
        work = Path(temp)
        # Do not discover a project or user config that could change the exports.
        (work / "peakrdl.toml").touch()
        bundle = work / "bundle"
        bundle.mkdir()
        (bundle / "source.rdl").write_bytes(data)
        version = _run(tool, work, "--version")
        plugins = _run(tool, work, "--plugins")
        artifacts = {
            "rtl_package": f"rtl/{top}_pkg.sv", "rtl": f"rtl/{top}.sv",
            "header": f"{top}.h", "uvm": f"{top}_uvm.sv", "html": "html/index.html",
        }
        exports = [
            ("regblock", "rtl", "--cpuif", "apb4-flat", "--addr-width", "32",
             "--err-if-bad-addr", "--err-if-bad-rw"),
            ("c-header", artifacts["header"]),
            ("uvm", artifacts["uvm"]),
            ("html", "html"),
        ]
        for exporter, dest, *options in exports:
            _run(tool, work, exporter, "bundle/source.rdl", "--top", top,
                 "-o", f"bundle/{dest}", *options)
        for name in artifacts.values():
            path = bundle / name
            if not path.is_file() or not path.stat().st_size:
                raise RegisterGenerationError(f"missing or empty export: {name}")
        record = {
            "kind": "soc_registers", "top": top, "interface": "apb4-flat",
            "address_width": 32, "source_sha256": hashlib.sha256(data).hexdigest(),
            "peakrdl": version, "plugins": plugins.splitlines(), "artifacts": artifacts,
        }
        (bundle / "registers.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        bundle.rename(output)
    return {**record, "output": str(output)}
