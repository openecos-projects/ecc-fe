"""Check RV32 trace encoding without loading a CPU simulator or a native library."""

import pytest

from riscv.spike_trace import BASE, memory_event, reference
from riscv_regression import executed_instructions


def test_reference_requires_model(tmp_path):
    with pytest.raises(FileNotFoundError, match="Missing Spike reference model"):
        reference(tmp_path / "missing.so", bytes(4))


@pytest.mark.parametrize(
    "insn,mask,data",
    [
        (0xFE208EA3, 0b0010, 0x00007800),  # sb x2, -3(x1)
        (0xFE209F23, 0b1100, 0x56780000),  # sh x2, -2(x1)
        (0xFE20AE23, 0b1111, 0x12345678),  # sw x2, -4(x1)
    ],
)
def test_negative_store_offset_and_byte_lanes(insn, mask, data):
    event = memory_event(insn, [0, BASE + 1028, 0x12345678])
    assert event == dict(address=BASE + 1024, reads=0, writes=mask, store=data)


def test_byte_load_observes_aligned_bus():
    event = memory_event(0xFFF08183, [0, BASE + 1028])  # lb x3, -1(x1)
    assert event == dict(address=BASE + 1024, reads=15, writes=0, store=0)


@pytest.mark.parametrize("offset", [1023, 1025, 1028])
def test_word_access_must_be_aligned_and_in_scratch(offset):
    with pytest.raises(ValueError, match="aligned scratch word"):
        memory_event(0x0000A183, [0, BASE + offset])  # lw x3, 0(x1)


def test_count_only_executed_instructions(tmp_path):
    dis = tmp_path / "program.dis"
    dis.write_text("80000000: 00500093 addi ra,zero,5\n80000004: 00100073 ebreak\n")
    first = dict(pc=BASE, insn=0x00500093)
    assert executed_instructions(dis, [first, first]) == ["addi"]
