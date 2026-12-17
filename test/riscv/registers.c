// Exercise register writeback and both outcomes of a branch without a C stack.
// The final store uses the ysyxSoC exit convention.
__attribute__((naked, section(".entry"))) void _start(void) {
    asm volatile(
        "li s0, 0\n"
        "li t1, 5\n"
        "1: add s0, s0, t1\n"
        "addi t1, t1, -1\n"
        "bnez t1, 1b\n"
        "addi a0, s0, -15\n"
        "li t0, 0x1000000c\n"
        "sw a0, 0(t0)\n"
        "2: j 2b\n"
    );
}
