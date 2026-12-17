#include "trap.h"

// Force M instructions even when GCC could fold the operands or use libgcc.
int main(void) {
    int a = -37, b = 5;
    int product, quotient, remainder;
    asm volatile("mul %0, %1, %2" : "=r"(product) : "r"(a), "r"(b));
    asm volatile("div %0, %1, %2" : "=r"(quotient) : "r"(a), "r"(b));
    asm volatile("rem %0, %1, %2" : "=r"(remainder) : "r"(a), "r"(b));
    check(product == -185);
    check(quotient == -7);
    check(remainder == -2);
    return 0;
}
