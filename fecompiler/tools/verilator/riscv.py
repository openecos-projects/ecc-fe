"""RISC-V program and reference contracts for the ysyxSoC simulator."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from fecompiler.catalog.registry import workspace_core
from fecompiler.tools.verilator.coremark import _program_compile_settings
from fecompiler.tools.verilator.memory import parse_ranges
from fecompiler.tools.verilator.sim_settings import _option_value, sim_cpp_sources
from fecompiler.utility.json import json_read_strict

REFERENCE_ABI = "ecos-rv32-gpr32-csr16-pc-v1"
REGISTER_ROUND_TRIP = "[soc-sim][difftest] register round trip passed"
# The existing Spike release predates sidecar manifests. Identify its bytes,
# never a filename or a string found in an arbitrary shared object.
SPIKE_SHA256 = "798dbb768fda639b117d9f0b8c992cc4a0d52cdb4aa5c1f0f7c41ec7abe942a3"


def extensions(march: str) -> set[str]:
    """Parse unversioned RV32I targets, keeping multi-letter extensions intact."""
    match = re.fullmatch(r"rv32i([mafdcbvh]*)(?:_([a-z0-9_]+))?", march.lower())
    if not match:
        raise ValueError(f"expected an unversioned RV32I target, got {march!r}")
    parts = list(match[1]) + (match[2].split("_") if match[2] else [])
    if len(set(parts)) != len(parts) or any(
        not re.fullmatch(r"[mafdcbvh]|[zsx][a-z][a-z0-9]*", part) for part in parts
    ):
        raise ValueError(f"invalid or duplicate RV32 extension in {march!r}")
    return set(parts)


def soc_driver_manifest(workspace: dict[str, Any]) -> Path | None:
    """Use the selected standard driver, never another installation from discovery."""
    for source in sim_cpp_sources(workspace):
        driver = Path(source)
        if driver.parts[-2:] == ("driver", "difftest.cpp"):
            return driver.parent.parent / "manifest.json"
    return None


def check_soc_driver(workspace: dict[str, Any]) -> Path | None:
    """Screen the standard harness without treating its source as runtime evidence."""
    manifest = soc_driver_manifest(workspace)
    if manifest is None:
        return None
    data = json_read_strict(manifest)
    if data.get("supports_difftest", True) is not True:
        raise ValueError(f"expected supports_difftest=true in {manifest}")
    if "difftest_abi" in data and data["difftest_abi"] != REFERENCE_ABI:
        raise ValueError(f"expected SoC difftest ABI {REFERENCE_ABI} in {manifest}")
    # Earlier releases did not declare the ABI. Check the driver's required
    # diagnostic too, including when an old driver is paired with a new manifest.
    driver = manifest.parent / "driver/difftest.cpp"
    if REGISTER_ROUND_TRIP.encode() not in driver.read_bytes():
        raise ValueError(f"{driver} lacks the reference ABI register round trip diagnostic")
    return driver


def reference_contract(workspace: dict[str, Any], args: list[str]) -> dict[str, Any]:
    if "--diff" not in args:
        return {}
    if sum(a == "--ref" or a.startswith("--ref=") for a in args) != 1:
        raise ValueError("difftest requires exactly one --ref")
    name = _option_value(args, "--ref")
    if not name or name.startswith("-"):
        raise ValueError("missing difftest --ref path")
    model = Path(name).resolve()
    if not model.is_file():
        raise ValueError(f"missing difftest reference: {model}")
    with model.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest == SPIKE_SHA256:
        isa = "rv32im_zbc_zicsr"
        memory = ["0x80000000-0x87ffffff"]
    else:
        manifest = Path(f"{model}.json")
        data = json_read_strict(manifest)
        if data.get("sha256") != digest:
            raise ValueError(f"missing or mismatched reference sha256 in {manifest}")
        if data.get("abi") != REFERENCE_ABI:
            raise ValueError(f"expected reference ABI {REFERENCE_ABI} in {manifest}")
        isa = str(data.get("isa", ""))
        memory = data.get("memory_ranges", [])
        if "memory_ranges" in data and not parse_ranges(memory, "reference memory_ranges"):
            raise ValueError("reference memory_ranges must contain at least one range")
    settings = _program_compile_settings(workspace)
    if any(flag.startswith(("-march", "-mabi")) for flag in settings["extra_cflags"]):
        raise ValueError("use sim.compile_march and sim.compile_mabi instead of extra target flags")
    march = settings["march"]
    required = extensions(march)
    missing = required - extensions(isa)
    if missing:
        raise ValueError(f"reference {isa} lacks {', '.join(sorted(missing))} required by {march}")
    if settings["mabi"] != "ilp32":
        raise ValueError(f"RV32 integer difftest requires ilp32, got {settings['mabi']}")
    core = workspace_core(workspace)
    if core and core.isa and "rv32" not in core.isa:
        # Legacy catalog entries omit Zicsr even when their compile target includes it.
        if not any(required - {"zicsr"} <= extensions(item)
                   for item in core.isa if item.startswith("rv32i")):
            raise ValueError(f"CPU adapter {core.id} does not declare support for {march}")
    return {"sha256": digest, "abi": REFERENCE_ABI, "isa": isa,
            "march": march, "mabi": settings["mabi"], **({"memory_ranges": memory} if memory else {})}
