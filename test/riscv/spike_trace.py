"""Emit ECC-FE events from a trusted RV32 Spike difftest library in a separate process."""

from __future__ import annotations

import ctypes as ct
import json
from pathlib import Path
import sys

BASE = 0x80000000


class State(ct.Structure):
    # fecompiler/thirdparty/SoC/driver/difftest.cpp: CoreContext
    _fields_ = [("gpr", ct.c_uint32 * 32), ("csr", ct.c_uint32 * 16), ("pc", ct.c_uint32)]


def memory_event(insn, regs):
    opcode = insn & 127
    event = dict(address=0, reads=0, writes=0, store=0)
    if opcode not in (3, 35):
        return event
    # PicoRV32 exposes a full aligned read bus, even on byte and halfword loads.
    imm = insn >> 20 if opcode == 3 else ((insn >> 25) << 5) | ((insn >> 7) & 31)
    addr = (regs[(insn >> 15) & 31] + (imm ^ 2048) - 2048) & 0xffffffff
    width = 1 << ((insn >> 12) & 3)
    if addr & ~3 != BASE + 1024 or addr % width or width > 4:
        raise ValueError(f"Access outside aligned scratch word: {addr:#x}")
    event["address"] = addr & ~3
    if opcode == 3:
        event["reads"] = 15
    else:
        lane = addr & 3
        value = regs[(insn >> 20) & 31]
        event["writes"] = ((1 << width) - 1) << lane
        event["store"] = (value & ((1 << (8 * width)) - 1)) << (8 * lane)
    return event


def reference(model: Path, image: bytes) -> list[dict]:
    if not model.is_file():
        raise FileNotFoundError(f"Missing Spike reference model: {model}")
    if not image or len(image) % 4 or len(image) > 1024:
        raise ValueError("Expected 1..256 uncompressed instructions")
    lib = ct.CDLL(str(model.resolve()))
    lib.difftest_init.argtypes = [ct.c_int]
    lib.difftest_regcpy.argtypes = [ct.POINTER(State), ct.c_bool]
    lib.difftest_memcpy.argtypes = [ct.c_uint32, ct.c_void_p, ct.c_size_t, ct.c_bool]
    lib.difftest_exec.argtypes = [ct.c_uint64]
    for func in (lib.difftest_init, lib.difftest_regcpy, lib.difftest_memcpy, lib.difftest_exec):
        func.restype = None
    state = State(pc=BASE)
    state.csr[3] = 0x1800
    lib.difftest_init(80)
    lib.difftest_memcpy(BASE, image.ljust(1028, b"\0"), 1028, True)
    lib.difftest_regcpy(ct.byref(state), True)
    events = []
    while state.pc != BASE + len(image):
        offset = state.pc - BASE
        if offset < 0 or offset >= len(image) or offset % 4 or len(events) >= 1024:
            raise ValueError(f"Spike left the program or exceeded its budget at {state.pc:#x}")
        insn = int.from_bytes(image[offset:offset+4], "little")
        op = insn & 127
        if op not in (3, 15, 19, 23, 35, 51, 55, 99, 103, 111):
            raise ValueError(f"Unexpected instruction {insn:#x} at {state.pc:#x}")
        rd = 0 if op in (15, 35, 99) else (insn >> 7) & 31
        event = dict(seq=len(events), pc=state.pc, insn=insn, rd=rd)
        event.update(memory_event(insn, state.gpr))
        lib.difftest_exec(1)
        lib.difftest_regcpy(ct.byref(state), False)
        event.update(next_pc=state.pc, data=state.gpr[rd], trapped=0)
        events.append(event)
    return events


if __name__ == "__main__":
    library, program, output = map(Path, sys.argv[1:])
    try:
        events = reference(library, program.read_bytes())
    except (OSError, AttributeError, ValueError) as exc:
        sys.exit(f"Spike reference unavailable: {exc}")
    with output.open("x") as stream:
        json.dump({"valid": "valid", "events": events}, stream, indent=2)
