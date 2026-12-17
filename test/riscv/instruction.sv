// One abstract memory response per cycle. Check the operation on the reported
// operands, independently of the program-level checks of register dependencies.
module instruction(input clock);
    reg reset = 1;
    always @(posedge clock) reset <= 0;
    (* anyseq *) reg [31:0] response;
    wire rvfi_valid, rvfi_trap;
    wire [31:0] rvfi_pc_rdata, rvfi_pc_wdata, rvfi_insn, rvfi_rd_wdata;
    wire [31:0] rvfi_rs1_rdata, rvfi_rs2_rdata, rvfi_mem_rdata;
    wire [31:0] rvfi_mem_addr, rvfi_mem_wdata;
    wire [4:0] rvfi_rd_addr, rvfi_rs1_addr, rvfi_rs2_addr;
    wire [3:0] rvfi_mem_rmask, rvfi_mem_wmask;
    picorv32 #(.PROGADDR_RESET(32'h80000000), .REGS_INIT_ZERO(1),
               .ENABLE_MUL(1), .ENABLE_DIV(1), .ENABLE_IRQ_TIMER(0), .ENABLE_IRQ_QREGS(0)) cpu (
        .clk(clock), .resetn(!reset), .irq(0), .mem_ready(1'b1), .mem_rdata(response),
        .pcpi_wr(1'b0), .pcpi_rd(0), .pcpi_wait(1'b0), .pcpi_ready(1'b0),
        .rvfi_valid, .rvfi_insn, .rvfi_trap, .rvfi_pc_rdata, .rvfi_pc_wdata,
        .rvfi_rs1_addr, .rvfi_rs2_addr, .rvfi_rs1_rdata, .rvfi_rs2_rdata,
        .rvfi_rd_addr, .rvfi_rd_wdata, .rvfi_mem_addr, .rvfi_mem_wdata,
        .rvfi_mem_rdata, .rvfi_mem_rmask, .rvfi_mem_wmask
    );
    wire spec_valid, spec_trap;
    wire [4:0] spec_rd_addr, spec_rs1_addr, spec_rs2_addr;
    wire [31:0] spec_pc_wdata, spec_rd_wdata, spec_mem_addr, spec_mem_wdata;
    wire [3:0] spec_mem_rmask, spec_mem_wmask;
    `MODEL spec (.*);
    always @(posedge clock) if (!reset && spec_valid) begin
        trap_check: assert(rvfi_trap == spec_trap);
        if (!spec_trap) begin
            operands: assert(rvfi_rs1_addr == spec_rs1_addr && rvfi_rs2_addr == spec_rs2_addr);
            writeback: assert(rvfi_rd_addr == spec_rd_addr && rvfi_rd_wdata == spec_rd_wdata);
            successor: assert(rvfi_pc_wdata == spec_pc_wdata);
            effects: assert(rvfi_mem_wmask == spec_mem_wmask && rvfi_mem_rmask == spec_mem_rmask);
            if (|spec_mem_wmask || |spec_mem_rmask) address: assert(rvfi_mem_addr == spec_mem_addr);
            if (|spec_mem_wmask) store: assert(rvfi_mem_wdata == spec_mem_wdata);
            retired: cover(1);
        end
    end
endmodule
