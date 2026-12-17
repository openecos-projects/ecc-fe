`timescale 1ns/1ps
module events_tb #(parameter bit ENABLE_IRQ = 0, parameter [31:0] PROGADDR_IRQ = 128);
    localparam [31:0] BASE = 0;
    `include "events.svh"
    bit clk, resetn;
    bit [31:0] irq, offset;
    bit count_error;
    wire trap, request, fetch, valid;
    wire [31:0] addr, wdata, eoi, pc, result;
    wire [4:0] rd;
    wire [3:0] strobe;
    picorv32 #(.ENABLE_IRQ(ENABLE_IRQ), .PROGADDR_IRQ(PROGADDR_IRQ)) cpu (
        .clk(clk), .resetn(resetn), .irq(irq), .eoi(eoi), .trap(trap),
        .mem_valid(request), .mem_instr(fetch), .mem_addr(addr), .mem_ready(1'b1),
        .mem_rdata(rom(addr + (addr < 32 ? offset : 0))), .mem_wdata(wdata), .mem_wstrb(strobe),
        .pcpi_wr(1'b0), .pcpi_rd(0), .pcpi_wait(1'b0), .pcpi_ready(1'b0),
        .rvfi_valid(valid), .rvfi_pc_rdata(pc), .rvfi_rd_addr(rd), .rvfi_rd_wdata(result),
        .mem_la_read(), .mem_la_write(), .mem_la_addr(), .mem_la_wdata(), .mem_la_wstrb(),
        .pcpi_valid(), .pcpi_insn(), .pcpi_rs1(), .pcpi_rs2(), .trace_valid(), .trace_data(),
        .rvfi_order(), .rvfi_insn(), .rvfi_trap(), .rvfi_halt(), .rvfi_intr(), .rvfi_mode(), .rvfi_ixl(),
        .rvfi_rs1_addr(), .rvfi_rs2_addr(), .rvfi_rs1_rdata(), .rvfi_rs2_rdata(), .rvfi_pc_wdata(),
        .rvfi_mem_addr(), .rvfi_mem_rmask(), .rvfi_mem_wmask(), .rvfi_mem_rdata(), .rvfi_mem_wdata(),
        .rvfi_csr_mcycle_rmask(), .rvfi_csr_mcycle_wmask(), .rvfi_csr_mcycle_rdata(), .rvfi_csr_mcycle_wdata(),
        .rvfi_csr_minstret_rmask(), .rvfi_csr_minstret_wmask(), .rvfi_csr_minstret_rdata(), .rvfi_csr_minstret_wdata()
    );
    always #5 clk = !clk;

    task automatic restart(input [31:0] start);
        resetn = 0;
        offset = start;
        repeat (3) @(negedge clk);
        resetn = 1;
    endtask

    task automatic expect_trap(input [31:0] start);
        restart(start);
        begin : wait_for_trap
            repeat (80) begin
                @(negedge clk);
                if (request && |strobe) $fatal(1, "unexpected store");
                if (trap) begin
                    $display("TRAP offset=%h", start);
                    disable wait_for_trap;
                end
                if (valid && rd != 0) $fatal(1, "unexpected writeback at %h", pc);
            end
            $fatal(1, "no trap for offset %h", start);
        end
    endtask

    task automatic counters;
        integer n;
        reg [31:0] cycles, retired;
        n = 0;
        restart(0);
        begin : wait_for_ecall
            repeat (100) begin
                @(negedge clk);
                if (trap) begin
                    if (n != 6) $fatal(1, "early trap");
                    $display("ECALL_TRAP");
                    disable wait_for_ecall;
                end
                if (valid) begin
                    if (pc !== 4*n || rd !== 5'(5+n) || $isunknown(result)) $fatal(1, "wrong counter instruction");
                    case (n)
                        0: begin
                            cycles = result;
                            if (cycles == 0) $fatal(1, "cycle stuck at zero");
                        end
                        1: begin
                            retired = result;
                            if (retired != 1) begin
                                count_error = 1;
                                $display("INSTRET pc=%h expected=1 actual=%0d", pc, result);
                            end
                        end
                        2: if (result <= cycles) $fatal(1, "cycle did not advance");
                        3: begin
                            if (result != retired + 2) $fatal(1, "instret delta");
                            if (result != 3) begin
                                count_error = 1;
                                $display("INSTRET pc=%h expected=3 actual=%0d", pc, result);
                            end
                        end
                        4, 5: if (result != 0) $fatal(1, "counter high half");
                        default: $fatal(1, "unexpected retirement");
                    endcase
                    n++;
                end
            end
            $fatal(1, "ECALL did not trap");
        end
    endtask

    task automatic interrupt;
        integer stores;
        stores = 0;
        restart('h50);
        irq = 8;
        @(negedge clk);
        irq = 0;
        begin : wait_for_return
            repeat (160) begin
                @(negedge clk);
                if (trap || (eoi != 0 && eoi != 8)) $fatal(1, "unexpected IRQ or trap");
                if (request && !fetch && |strobe) begin
                    if (strobe != 15) $fatal(1, "partial write");
                    case (stores)
                        0: if (addr != 'h104 || wdata != 8 || eoi != 8) $fatal(1, "bad cause");
                        1: if (addr != 'h108 || wdata != 8 || eoi != 8) $fatal(1, "bad return address");
                        2: begin
                            if (addr != 'h100 || wdata != 42 || eoi != 0) $fatal(1, "bad IRQ return");
                            $display("IRQ_PASS");
                            disable wait_for_return;
                        end
                    endcase
                    stores++;
                end
            end
            $fatal(1, "IRQ timeout");
        end
    endtask

    initial begin
        if (ENABLE_IRQ) interrupt();
        else begin
            counters();
            expect_trap('h20);
            expect_trap('h30);
            expect_trap('h40);
            $display("TRAPS_PASS");
            if (count_error) $fatal(1, "INSTRET mismatch");
            $display("COUNTERS_PASS");
        end
        $finish;
    end
endmodule
