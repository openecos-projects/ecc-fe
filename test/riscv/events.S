#include "custom_ops.S"
.option norvc
.text
.globl _start
_start:
    rdcycle x5
    rdinstret x6
    rdcycle x7
    rdinstret x8
    rdcycleh x9
    rdinstreth x10
    ecall

/* Alternate reset vectors selected by the testbench for independent traps. */
.org 0x20
    ebreak
.org 0x30
    .word 0xffffffff
.org 0x40
    lw x11, 1(x0)

/* Interrupt test starts here. Only external interrupt 3 is enabled. */
.org 0x50
    addi x1, x0, -9
    picorv32_maskirq_insn(x2, x1)
    addi x3, x0, 42
    sw x3, 0x100(x0)
    ebreak
.org 0x80
    picorv32_getq_insn(x4, q1)
    sw x4, 0x104(x0)
    picorv32_getq_insn(x5, q0)
    sw x5, 0x108(x0)
    picorv32_retirq_insn()
