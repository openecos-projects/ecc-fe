// Single-issue, ordered RV32 retirement. Idle cycles never advance Spike.
`ifndef SYNTHESIS
module ecos_rvfi_difftest (
  input logic clock, reset, valid,
  input logic [63:0] order,
  input logic [31:0] pc, npc, insn,
  input logic [4:0] rd,
  input logic [31:0] wdata,
  input logic trap, intr, halt,
  input logic [31:0] mem_addr,
  input logic [3:0] rmask, wmask,
  input logic [31:0] mem_rdata, mem_wdata
);
  import "DPI-C" function int difftest_rvfi_step(
    longint unsigned seq,
    int unsigned pc, npc, insn, rd, wdata, trap, intr, halt,
    int unsigned mem_addr, rmask, wmask, mem_rdata, mem_wdata
  );
  always @(posedge clock) begin
    if (!reset && valid) begin
      if (difftest_rvfi_step(order, pc, npc, insn, {27'b0, rd}, wdata,
                             {31'b0, trap}, {31'b0, intr}, {31'b0, halt},
                             mem_addr, {28'b0, rmask}, {28'b0, wmask},
                             mem_rdata, mem_wdata) != 0)
        $fatal(1, "HIT BAD TRAP: difftest mismatch");
    end
  end
endmodule
`endif
