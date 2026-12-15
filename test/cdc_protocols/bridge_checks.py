"""Exercise the four-slot asynchronous FIFO from a Python testbench."""

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, Timer


@cocotb.test()
async def fifo_order(dut):
    dut.rst_n.value = 0
    dut.push.value = 0
    dut.pop.value = 0
    dut.send.value = 0
    dut.data.value = 0
    cocotb.start_soon(Clock(dut.src_clk, 4, unit="ns").start())
    cocotb.start_soon(Clock(dut.dst_clk, 10, unit="ns").start())
    await Timer(11, unit="ns")
    dut.rst_n.value = 1
    await Timer(35, unit="ns")
    assert dut.src_up.value and dut.dst_up.value

    # Distinct bytes make reading the wrong slot observable for every seed.
    words = random.sample(range(256), 4)
    for word in words:
        await FallingEdge(dut.src_clk)
        assert dut.fifo_ready.value
        dut.push.value = 1
        dut.data.value = word
    await FallingEdge(dut.src_clk)
    dut.push.value = 0
    assert not dut.fifo_ready.value

    # Allow the write pointer to cross into the slower read domain.
    await Timer(40, unit="ns")
    for expected in words:
        await FallingEdge(dut.dst_clk)
        assert dut.fifo_valid.value
        actual = int(dut.fifo_data.value)
        assert actual == expected, f"FIFO order error: expected {expected}, got {actual}"
        dut.pop.value = 1
    await FallingEdge(dut.dst_clk)
    dut.pop.value = 0
    assert not dut.fifo_valid.value
