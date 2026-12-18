`timescale 1ns/1ps
module decode_tb;
    bit [31:0] inst;
    bit fetch_error;
    wire illegal, serializing, ecall, ebreak, mret, fencei, csr_imm, reg_write;
    wire [1:0] csr_op;
    wire [11:0] csr_addr;
    wire [3:0] alu_op;
    ysyx_00000000_decode dut (
        .inst, .fetch_error, .illegal, .serializing, .ecall, .ebreak, .mret, .fencei,
        .csr_op, .csr_imm, .csr_addr, .reg_write, .alu_op, .funct3(), .rs1(), .rs2(),
        .rd(), .imm(), .op1_zero(), .op1_pc(), .op2_imm(), .wb_sel(), .mem_read(),
        .mem_write(), .mem_size(), .load_unsigned(), .branch(), .jal(), .jalr(),
        .uses_rs1(), .uses_rs2()
    );

    task automatic check(input logic [31:0] word_in, input bit legal);
        inst = word_in;
        #1;
        if (illegal !== !legal || (!legal && !serializing))
            $fatal(1, "legality %h", inst);
    endtask

    task automatic system_op(input logic [31:0] word_in, input logic [3:0] expected);
        check(word_in, 1);
        if (!serializing || {ecall, ebreak, mret, fencei} !== expected)
            $fatal(1, "system decode %h", inst);
    endtask

    initial begin
        system_op('h73, 8);
        system_op('h00100073, 4);
        system_op('h30200073, 2);
        system_op('h100f, 1);
        system_op('h0f, 0);
        check('h10500073, 0);
        check('hffffffff, 0);
        fetch_error = 1;
        #1;
        if (illegal) $fatal(1, "fetch fault priority");
        fetch_error = 0;
        check('h37, 1);
        check('h17, 1);
        check('h6f, 1);
        for (int f = 0; f < 8; f++) begin
            check('h340000f3 | (f << 12), f != 0 && f != 4);
            if (f != 0 && f != 4 &&
                (!serializing || !reg_write || csr_addr !== 'h340 ||
                 csr_op !== f[1:0] || csr_imm !== f[2])) $fatal(1, "CSR decode");
            check('h67 | (f << 12), f == 0);
            check('h63 | (f << 12), f != 2 && f != 3);
            check('h03 | (f << 12), f < 3 || f == 4 || f == 5);
            check('h23 | (f << 12), f < 3);
            check('h0f | (f << 12), f < 2);
            for (int ext = 0; ext < 128; ext++) begin
                check('h33 | (f << 12) | (ext << 25),
                      ext == 0 || (ext == 32 && (f == 0 || f == 5)));
                if (f == 5 && !illegal && alu_op !== (ext == 32 ? 4'd7 : 4'd6))
                    $fatal(1, "right shift");
                check('h13 | (f << 12) | (ext << 25),
                      (f != 1 && f != 5) || ext == 0 || (f == 5 && ext == 32));
            end
        end
        $display("UNIT_PASS");
        $finish;
    end
endmodule
