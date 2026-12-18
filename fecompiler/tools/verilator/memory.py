"""Check the ysyxSoC image layout before starting any RV32 simulation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fecompiler.catalog.registry import workspace_core, workspace_soc
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.verilator.program_build import compiler_name
from fecompiler.tools.verilator.sim_settings import _option_value

# driver/dpi_mem.cpp and scripts/build_test.sh. Endpoints here are inclusive.
BOOT = (0x20000000, 0x200FFFFF)
RAM = (0x80000000, 0x87FFFFFF)
PAYLOAD_OFFSET = 0x100
Span = tuple[int, int]


def _span(region: Span) -> str:
    return f"0x{region[0]:08x}-0x{region[1]:08x}"


def parse_ranges(raw: object, field: str) -> list[Span]:
    if not isinstance(raw, list):
        raise ValueError(f"{field} requires an array of address ranges")
    regions = []
    for item in raw:
        if not isinstance(item, str) or not re.fullmatch(r"0[xX][0-9a-fA-F]{1,8}-0[xX][0-9a-fA-F]{1,8}", item):
            raise ValueError(f"{field} expects inclusive RV32 ranges like 0x80000000-0x87ffffff")
        low, high = (int(part, 16) for part in item.split("-"))
        if high < low:
            raise ValueError(f"{field} has a reversed range: {item}")
        regions.append((low, high))
    merged: list[Span] = []
    for low, high in sorted(regions):
        if merged and low <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(high, merged[-1][1]))
        else:
            merged.append((low, high))
    return merged


def _require(label: str, region: Span, owner: str, ranges: list[Span]) -> None:
    if ranges and not any(low <= region[0] <= region[1] <= high for low, high in ranges):
        allowed = ", ".join(map(_span, ranges))
        raise ValueError(f"{label} {_span(region)} outside {owner} [{allowed}]. "
                         "Check the adapter address map and program linker layout.")


def _option(args: list[str], key: str, default: int) -> int:
    count = sum(arg.partition("=")[0] == key for arg in args)
    if not count:
        return default
    raw = _option_value(args, key)
    if count != 1 or not re.fullmatch(r"0[xX][0-9a-fA-F]{1,8}|0|[1-9][0-9]{0,9}", raw) or int(raw, 0) > 0xffffffff:
        raise ValueError(f"expected one RV32 address for {key}")
    return int(raw, 0)


def _elf_layout(elf: Path, payload: bytes) -> tuple[int, list[tuple[str, Span, bool]], Span | None]:
    compiler = compiler_name(os.environ)
    if not compiler:
        raise ValueError("RISC-V toolchain unavailable for ELF memory checks")
    result = run_tool([compiler.removesuffix("gcc") + "objdump", "-wfht", str(elf)],
                      env={**os.environ, "LC_ALL": "C"}, timeout=tool_timeout("program_build"))
    text = result.output
    entry = re.search(r"^start address (0x[0-9a-f]+)$", text, re.M)
    if result.returncode or not entry or "file format elf32-littleriscv" not in text or "HAS_SYMS" not in text:
        raise ValueError(f"cannot read RV32 ELF layout from {elf}")
    start = int(entry[1], 16)
    sections = []
    symbols = {}
    for line in text.splitlines():
        fields = line.replace(",", " ").split()
        if fields and fields[0].isdigit() and "ALLOC" in fields:
            if len(fields) < 8 or not fields[6].startswith("2**"):
                raise ValueError(f"unrecognized ELF section in {elf}: {line}")
            name = fields[1]
            size, vma, lma = (int(value, 16) for value in fields[2:5])
            if not size:
                continue
            if vma != lma:
                raise ValueError(f"{name} has different load and execution addresses")
            # Sections such as .bss occupy memory without bytes in the ELF.
            if "CONTENTS" in fields[7:]:
                offset = lma - start
                if offset < 0 or offset + size > len(payload):
                    raise ValueError(f"ELF section {name} lies outside the payload")
                with elf.open("rb") as stream:
                    stream.seek(int(fields[5], 16))
                    if stream.read(size) != payload[offset:offset + size]:
                        raise ValueError(f"ELF section {name} differs from the image payload")
            sections.append((name, (vma, vma + size - 1), "CODE" in fields[7:]))
        if fields and fields[-1] in {"_stack_pointer", "_stack_top"}:
            symbols[fields[-1]] = int(fields[0], 16)
    if "_stack_top" not in symbols:
        raise ValueError("missing ysyxSoC ELF stack layout (_stack_top)")
    stack = None
    if "_stack_pointer" in symbols:
        if symbols["_stack_top"] >= symbols["_stack_pointer"]:
            raise ValueError("invalid ELF stack bounds")
        stack = (symbols["_stack_top"], symbols["_stack_pointer"] - 1)
    return start, sections, stack


@dataclass(frozen=True)
class MemoryMap:
    fetch: list[Span]
    data: list[Span]
    reference: list[Span]
    differential: bool
    offset: int
    entry: int

    def check(self, program: dict[str, str], *, built: bool) -> dict[str, Any]:
        image = Path(program["image"])
        if not image.is_file():
            raise ValueError(f"missing ysyxSoC image: {image}")
        size = image.stat().st_size
        if not self.offset < size <= BOOT[1] - BOOT[0] + 1:
            raise ValueError(f"empty or oversized image ({size} bytes, offset {self.offset:#x}) for ysyxSoC")
        memory = RAM if self.differential else BOOT
        payload = (self.entry, self.entry + size - self.offset - 1)
        _require("payload", payload, "ysyxSoC", [memory])
        _require("payload", payload, "reference memory", self.reference)
        info = {
            "payload": _span(payload), "image_offset": self.offset, "soc_memory": _span(memory),
            "cpu_fetch_ranges": list(map(_span, self.fetch)), "cpu_data_ranges": list(map(_span, self.data)),
            "reference_ranges": list(map(_span, self.reference)),
        }
        unknown = [name for name, ranges in (("cpu_fetch", self.fetch), ("cpu_data", self.data)) if not ranges]
        if self.differential and not self.reference:
            unknown.append("reference_memory")
        if not built:
            if self.data or self.fetch:
                raise ValueError("CPU address ranges require a source-built program with a matching ELF")
            return {**info, "unchecked": [*unknown, "ELF sections", "stack"]}
        if not program["elf"] or not program["binary"]:
            raise ValueError("missing ELF or flat binary for ysyxSoC memory checks")
        binary = Path(program["binary"])
        content = image.read_bytes()[self.offset:]
        if binary.stat().st_size != len(content) or content != binary.read_bytes():
            raise ValueError("program binary differs from the payload at the selected image offset")
        entry, sections, stack = _elf_layout(Path(program["elf"]), content)
        if entry != self.entry or not any(code and lo <= entry <= hi for _, (lo, hi), code in sections):
            raise ValueError(f"ELF entry {entry:#x} must start executable code at {self.entry:#x}")
        if stack:
            _require("stack", stack, "ysyxSoC", [memory])
            _require("stack", stack, "reference memory", self.reference)
            _require("stack", stack, "sim.cpu_data_ranges", self.data)
        for name, region, code in sections:
            _require(name, region, "ysyxSoC", [memory])
            _require(name, region, "reference memory", self.reference)
            if stack and region[0] <= stack[1] and region[1] >= stack[0]:
                raise ValueError(f"{name} {_span(region)} overlaps stack {_span(stack)}")
            if code:
                _require(name, region, "payload", [payload])
                _require(name, region, "sim.cpu_fetch_ranges", self.fetch)
            else:
                _require(name, region, "sim.cpu_data_ranges", self.data)
        return {**info, "unchecked": unknown, "entry": hex(entry), "stack": _span(stack) if stack else None,
                "sections": [{"name": name, "range": _span(region), "access": "fetch" if code else "data"}
                             for name, region, code in sections]}


def memory_map(settings: dict[str, Any], args: list[str], reference: dict[str, Any], *,
               built: bool) -> MemoryMap | None:
    fetch = parse_ranges(settings.get("sim_cpu_fetch_ranges", []), "sim.cpu_fetch_ranges")
    data = parse_ranges(settings.get("sim_cpu_data_ranges", []), "sim.cpu_data_ranges")
    harness = settings.get("soc_harness_id") or settings.get("soc_wrapper_id")
    if not (reference or fetch or data or (built and harness)):
        return None
    soc = workspace_soc(settings)
    if not soc or soc.id != "ysyx-am-soc":
        if fetch or data:
            raise ValueError("CPU address ranges require the ysyx-am-soc harness")
        return None
    if int(str(soc.data.get("cpu_reset_vector", "")), 0) != BOOT[0]:
        raise ValueError(f"ysyxSoC reset vector must be {BOOT[0]:#x}")
    if sum(arg.partition("=")[0] == "--image" for arg in args) > 1:
        raise ValueError("expected at most one --image for ysyxSoC memory checks")
    if reference:
        offset = _option(args, "--diff-image-offset", 0)
        reset = _option(args, "--diff-reset-vector", RAM[0]) or RAM[0]
        if reset != RAM[0] or int(str(soc.data.get("bootloader_payload_link_base", "")), 0) != RAM[0]:
            raise ValueError(f"--diff-reset-vector and ysyxSoC payload must start at {RAM[0]:#x}")
        if (built and offset != PAYLOAD_OFFSET) or offset >= BOOT[1] - BOOT[0] + 1:
            raise ValueError(f"ysyxSoC bootloader requires --diff-image-offset {PAYLOAD_OFFSET:#x}")
        if offset:
            _require("boot", (BOOT[0], BOOT[0] + offset - 1), "sim.cpu_fetch_ranges", fetch)
        ref = parse_ranges(reference.get("memory_ranges", []), "reference memory_ranges")
        return MemoryMap(fetch, data, ref, True, offset, reset)
    core = workspace_core(settings)
    offset = int(core.program_entry_offset or "0", 0) if core else 0
    return MemoryMap(fetch, data, [], False, offset, BOOT[0] + offset)
