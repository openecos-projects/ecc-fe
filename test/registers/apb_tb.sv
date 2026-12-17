// Exercise the real ysyxSoC decoder with a test peripheral in GPIO0's slot.
module apb_tb;
    localparam logic [31:0] BASE = 32'h1010_0000;
    logic clk = 0, rst = 1;
    always #5 clk = ~clk;

    logic sel, enable, wr, ready, err;
    logic [31:0] addr, wdata, rdata;
    logic [3:0] strb;
    logic psel, penable, pwrite, pready, pslverr;
    logic [28:0] paddr;
    logic [31:0] pwdata, prdata;
    logic [3:0] pstrb;
    logic [2:0] pprot;
    demo_pkg::demo__out_t pins;

    // Only port 7 is in this fixture. No other slave is accessed.
    /* verilator lint_off PINMISSING */
    APBFanout bus (
        .auto_anon_in_psel(sel), .auto_anon_in_penable(enable),
        .auto_anon_in_pwrite(wr), .auto_anon_in_pprot(3'b0),
        .auto_anon_in_paddr(addr), .auto_anon_in_pwdata(wdata),
        .auto_anon_in_pstrb(strb), .auto_anon_in_pready(ready),
        .auto_anon_in_prdata(rdata), .auto_anon_in_pslverr(err),
        .auto_anon_out_7_psel(psel), .auto_anon_out_7_penable(penable),
        .auto_anon_out_7_pwrite(pwrite), .auto_anon_out_7_pprot(pprot),
        .auto_anon_out_7_paddr(paddr), .auto_anon_out_7_pwdata(pwdata),
        .auto_anon_out_7_pstrb(pstrb), .auto_anon_out_7_pready(pready),
        .auto_anon_out_7_prdata(prdata), .auto_anon_out_7_pslverr(pslverr)
    );
    /* verilator lint_on PINMISSING */

    demo peripheral (
        .clk(clk), .rst(rst), .hwif_out(pins),
        .s_apb_psel(psel), .s_apb_penable(penable),
        .s_apb_pwrite(pwrite), .s_apb_pprot(pprot),
        .s_apb_paddr({3'b0, paddr} - BASE), .s_apb_pwdata(pwdata),
        .s_apb_pstrb(pstrb), .s_apb_pready(pready),
        .s_apb_prdata(prdata), .s_apb_pslverr(pslverr)
    );

    task automatic access_reg(input logic [31:0] offset, input logic write,
                              input logic [31:0] data, input logic [3:0] mask,
                              input logic expect_error);
        @(negedge clk);
        sel = 1;
        addr = BASE + offset;
        wr = write;
        wdata = write ? data : 0;
        strb = mask;
        @(negedge clk);
        enable = 1;
        do @(posedge clk); while (!ready);
        if (!psel || !penable || err !== expect_error)
            $fatal(1, "APB response at %h: select=%b enable=%b error=%b", addr, psel, penable, err);
        if (!write && !expect_error && rdata !== data)
            $fatal(1, "read at %h: expected %h got %h", addr, data, rdata);
        @(negedge clk);
        sel = 0;
        enable = 0;
    endtask

    initial #2000 $fatal(1, "APB timeout");
    initial begin
        logic [31:0] active, hole;
        if (!$value$plusargs("active=%h", active) || !$value$plusargs("hole=%h", hole))
            $fatal(1, "missing test offsets");
        sel = 0;
        enable = 0;
        repeat (3) @(negedge clk);
        rst = 0;
        access_reg(0, 0, 'hcafe, 0, 0);
        access_reg(0, 1, 0, 'hf, 1);
        access_reg(0, 0, 'hcafe, 0, 0);
        access_reg(active, 0, 0, 0, 0);
        access_reg(active, 1, 'h12345678, 'hf, 0);
        access_reg(active, 0, 'h12345678, 0, 0);
        access_reg(active, 1, 'hffabffff, 'b0100, 0);
        access_reg(hole, 1, '1, 'hf, 1);
        access_reg(hole, 0, 0, 0, 1);
        access_reg(active + 'h100, 0, 0, 0, 1);
        access_reg(active, 0, 'h12ab5678, 0, 0);
        if (pins.control.value.value !== 32'h12ab5678)
            $fatal(1, "hardware output disagrees with software");
        $display("APB PASS active=%h hole=%h", active, hole);
        $finish;
    end
endmodule
