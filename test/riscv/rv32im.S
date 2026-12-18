/* Assemble without relaxation so the jump destinations stay explicit. */
.option norvc
.text
.globl _start
_start:
    addi x1, x0, 5
    addi x2, x1, 3
    add  x3, x1, x2
    lui  x4, 0x80000
    auipc x5, 1
    sub  x6, x1, x2
    slt  x7, x6, x1
    sltu x8, x6, x1
    slti x9, x6, -2
    sltiu x10, x6, -2
    xor  x11, x6, x3
    or   x12, x2, x3
    and  x13, x1, x3
    xori x14, x4, -1
    ori  x15, x4, 127
    andi x16, x6, 255
    sll  x17, x1, x2
    srl  x18, x4, x1
    sra  x19, x4, x1
    slli x20, x1, 31
    srli x21, x4, 31
    srai x22, x4, 31
    mul    x23, x6, x2
    mulh   x24, x6, x4
    mulhu  x25, x6, x4
    mulhsu x26, x6, x4
    div    x27, x23, x1
    divu   x28, x23, x1
    rem    x29, x23, x1
    remu   x30, x23, x1
    div    x31, x4, x22
    divu   x7, x4, x0
    rem    x8, x4, x0
    sw x6, 1024(x4)
    sb x1, 1025(x4)
    sh x4, 1026(x4)
    lw x11, 1024(x4)
    lb x12, 1024(x4)
    lbu x13, 1024(x4)
    lh x14, 1024(x4)
    lhu x15, 1024(x4)
    fence
    addi x16, x0, 2
1:  addi x16, x16, -1
    bne x16, x0, 1b
    beq x16, x0, 2f
    ebreak
2:  blt x6, x1, 3f
    ebreak
3:  bge x1, x6, 4f
    ebreak
4:  bltu x1, x6, 5f
    ebreak
5:  bgeu x6, x1, 6f
    ebreak
6:  jal x17, 7f
    jal x0, 8f
7:  jalr x0, 0(x17)
8:  addi x0, x0, 1
