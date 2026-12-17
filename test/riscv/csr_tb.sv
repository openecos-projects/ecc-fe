`timescale 1ns/1ps
module csr_tb;
    bit clock, reset, interrupt, retire_valid, write_enable, mret_fire, trap_valid;
    bit [11:0] read_addr, write_addr;
    bit [31:0] write_data, trap_pc, trap_cause, trap_tval;
    wire [31:0] read_data, mtvec, mepc;
    wire read_valid, read_only;
    ysyx_00000000_csr dut (.*);

    task automatic tick;
        #1 clock = 1;
        #1 clock = 0;
    endtask

    task automatic check(input logic [11:0] addr, input logic [31:0] value,
                         input bit ro = 0, input bit valid = 1);
        read_addr = addr;
        #1;
        if (read_valid !== valid || read_only !== ro || read_data !== value)
            $fatal(1, "CSR %h expected %h got %h", addr, value, read_data);
    endtask

    task automatic put(input logic [11:0] addr, input logic [31:0] value);
        write_addr = addr;
        write_data = value;
        write_enable = 1;
        retire_valid = 1;
        tick();
        write_enable = 0;
        retire_valid = 0;
        check(addr, value);
    endtask

    initial begin
        reset = 1;
        tick();
        reset = 0;
        check('h300, 'h1800);
        check('h301, 'h40000100, 1);
        check('hfff, 0, 0, 0);
        for (int i = 0; i < 4; i++) check(12'hf11 + i[11:0], 0, 1);
        check('hc02, 0, 1);
        // An unknown write must leave the scratch register untouched.
        write_addr = 'hfff;
        write_data = 42;
        retire_valid = 1;
        write_enable = 1;
        tick();
        check('h340, 0);
        check('hfff, 0, 0, 0);
        put('h340, 'h12345678);
        check('hc02, 2, 1);
        put('h304, 'h800);
        put('h305, 'h80000100);
        if (mtvec !== 'h80000100) $fatal(1, "trap vector");
        put('h341, 'h80000200);
        put('h342, 1);
        put('h343, 2);
        put('h344, 0);
        interrupt = 1;
        tick();
        check('h344, 'h800);
        interrupt = 0;
        put('h300, 8);
        check('h344, 0);
        trap_pc = 'h80001234;
        trap_cause = 5;
        trap_tval = 'hdeadbeef;
        trap_valid = 1;
        tick();
        trap_valid = 0;
        check('h342, 5);
        check('h343, trap_tval);
        check('h341, trap_pc);
        if (mepc !== trap_pc) $fatal(1, "return address");
        check('h300, 'h1880);
        mret_fire = 1;
        tick();
        mret_fire = 0;
        check('h300, 'h88);
        put('hb80, 3);
        put('hb00, 'hffffffff);
        tick();
        check('hc80, 4, 1);
        check('hc00, 0, 1);
        put('hb82, 7);
        put('hb02, 'hffffffff);
        tick();
        check('hc02, 'hffffffff, 1);
        retire_valid = 1;
        tick();
        check('hc82, 8, 1);
        check('hc02, 0, 1);
        $display("UNIT_PASS");
        $finish;
    end
endmodule
