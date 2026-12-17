// This wrapper uses the same reset vector as the reference, outside the SoC.
module trace_top(input clk, resetn, output valid, output [63:0] seq,
    output [31:0] pc, insn, next_pc, output [4:0] rd, output [31:0] data,
    output [31:0] address, output [3:0] reads, writes, output [31:0] store,
    output trapped);
    localparam [31:0] BASE = 32'h8000_0000;
    wire [31:0] addr, wdata, raw_addr, raw_store;
    wire [3:0] strobe;
    wire request, fetch;
    reg [31:0] word;
    `include "program.svh"
    // The final NOP allows the previous instruction to retire. Stall the next fetch.
    wire ready = fetch ? (addr >= BASE && addr <= BASE + PROGRAM_BYTES) :
                         addr == BASE + 1024;
    always @(posedge clk)
        if (!resetn) word <= 0;
        else if (request && ready && !fetch)
            for (integer i = 0; i < 4; i = i + 1)
                if (strobe[i]) word[i*8 +: 8] <= wdata[i*8 +: 8];

    assign address = |reads || |writes ? raw_addr : 0;
    for (genvar b = 0; b < 4; b = b + 1)
        assign store[b*8 +: 8] = writes[b] ? raw_store[b*8 +: 8] : 0;

    picorv32 #(.PROGADDR_RESET(BASE), .REGS_INIT_ZERO(1), .ENABLE_MUL(1), .ENABLE_DIV(1),
               .ENABLE_IRQ(0), .ENABLE_IRQ_TIMER(0), .ENABLE_IRQ_QREGS(0)) cpu (
        .clk(clk), .resetn(resetn), .irq(0), .pcpi_wr(1'b0), .pcpi_rd(0),
        .pcpi_wait(1'b0), .pcpi_ready(1'b0), .mem_addr(addr), .mem_instr(fetch),
        .mem_valid(request), .mem_ready(ready), .mem_rdata(fetch ? rom(addr) : word),
        .mem_wdata(wdata), .mem_wstrb(strobe), .rvfi_valid(valid), .rvfi_order(seq),
        .rvfi_pc_rdata(pc), .rvfi_pc_wdata(next_pc), .rvfi_insn(insn), .rvfi_trap(trapped),
        .rvfi_rd_addr(rd), .rvfi_rd_wdata(data), .rvfi_mem_addr(raw_addr),
        .rvfi_mem_wdata(raw_store), .rvfi_mem_rmask(reads), .rvfi_mem_wmask(writes),
        .trap(), .eoi(), .mem_la_read(), .mem_la_write(), .mem_la_addr(), .mem_la_wdata(), .mem_la_wstrb(),
        .pcpi_valid(), .pcpi_insn(), .pcpi_rs1(), .pcpi_rs2(), .trace_valid(), .trace_data(),
        .rvfi_halt(), .rvfi_intr(), .rvfi_mode(), .rvfi_ixl(), .rvfi_mem_rdata(),
        .rvfi_rs1_addr(), .rvfi_rs2_addr(), .rvfi_rs1_rdata(), .rvfi_rs2_rdata(),
        .rvfi_csr_mcycle_rmask(), .rvfi_csr_mcycle_wmask(), .rvfi_csr_mcycle_rdata(), .rvfi_csr_mcycle_wdata(),
        .rvfi_csr_minstret_rmask(), .rvfi_csr_minstret_wmask(), .rvfi_csr_minstret_rdata(), .rvfi_csr_minstret_wdata()
    );
endmodule
