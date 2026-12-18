`timescale 1ns/1ps
module axi_tb #(parameter bit LEGACY_RTC = 0);
    bit clock, reset, if_req_valid, if_resp_ready, d_req_valid, d_req_write, d_resp_ready;
    bit [31:0] if_req_addr, d_req_addr, d_req_wdata;
    bit [1:0] d_req_size;
    bit [3:0] d_req_wstrb;
    wire if_req_ready, if_resp_valid, if_resp_error, d_req_ready, d_resp_valid, d_resp_error;
    wire [31:0] if_resp_data, d_resp_rdata;
    bit io_master_awready, io_master_wready, io_master_bvalid;
    bit io_master_arready, io_master_rvalid, io_master_rlast;
    bit [3:0] io_master_bid, io_master_rid;
    bit [1:0] io_master_bresp, io_master_rresp;
    bit [31:0] io_master_rdata;
    wire io_master_awvalid, io_master_wvalid, io_master_wlast, io_master_bready;
    wire io_master_arvalid, io_master_rready;
    wire [31:0] io_master_awaddr, io_master_wdata, io_master_araddr;
    wire [3:0] io_master_wstrb;
    wire [2:0] io_master_awsize, io_master_arsize;
    ysyx_00000000_axi #(.LEGACY_RTC(LEGACY_RTC)) dut (
        .io_master_awid(), .io_master_awlen(), .io_master_awburst(),
        .io_master_arid(), .io_master_arlen(), .io_master_arburst(), .*
    );

    task automatic tick;
        #1 clock = 1;
        #1 clock = 0;
        #1;
    endtask

    task automatic read_beat(input bit data_port, input bit [1:0] response,
                             input bit [3:0] id, input bit last);
        bit error;
        error = response != 0 || id != 0 || !last;
        if_req_valid = 1;
        d_req_valid = data_port;
        d_req_write = 0;
        #1;
        if (if_req_ready !== !data_port || !d_req_ready) $fatal(1, "arbitration");
        tick();
        if_req_valid = 0;
        d_req_valid = 0;
        tick();
        if (!io_master_arvalid || io_master_araddr !== (data_port ? d_req_addr : if_req_addr)
            || io_master_arsize !== (data_port ? 3'd1 : 3'd2)) $fatal(1, "read address");
        io_master_arready = 1;
        tick();
        io_master_arready = 0;
        io_master_rvalid = 1;
        io_master_rdata = 'h12345678;
        io_master_rresp = response;
        io_master_rid = id;
        io_master_rlast = last;
        tick();
        if (io_master_rready || d_resp_valid !== data_port || if_resp_valid !== !data_port ||
            (data_port ? d_resp_error : if_resp_error) !== error ||
            (data_port ? d_resp_rdata : if_resp_data) !== io_master_rdata) $fatal(1, "read response");
        d_resp_ready = data_port;
        if_resp_ready = !data_port;
        #1;
        if (!io_master_rready) $fatal(1, "read stalled");
        tick();
        io_master_rvalid = 0;
        if_resp_ready = 0;
        d_resp_ready = 0;
        if (!d_req_ready) $fatal(1, "read did not complete");
    endtask

    task automatic write_beat(input bit addr_first, data_first, input bit [1:0] response,
                              input bit [3:0] id);
        d_req_valid = 1;
        d_req_write = 1;
        tick();
        d_req_valid = 0;
        tick();
        if (!io_master_awvalid || !io_master_wvalid || !io_master_wlast ||
            io_master_awaddr !== d_req_addr || io_master_awsize !== 1 ||
            io_master_wstrb !== 12 || io_master_wdata !== 'habcd0000) $fatal(1, "write payload");
        io_master_awready = addr_first;
        io_master_wready = data_first;
        tick();
        if (io_master_awvalid !== !addr_first || io_master_wvalid !== !data_first)
            $fatal(1, "write handshake");
        io_master_awready = 1;
        io_master_wready = 1;
        tick();
        io_master_awready = 0;
        io_master_wready = 0;
        io_master_bvalid = 1;
        io_master_bresp = response;
        io_master_bid = id;
        tick();
        if (io_master_bready || !d_resp_valid || d_resp_error !== (response != 0 || id != 0))
            $fatal(1, "write response");
        d_resp_ready = 1;
        #1;
        if (!io_master_bready) $fatal(1, "write stalled");
        tick();
        d_resp_ready = 0;
        io_master_bvalid = 0;
        if (!d_req_ready) $fatal(1, "write did not complete");
    endtask

    initial begin
        reset = 1;
        tick();
        reset = 0;
        tick();
        if (!if_req_ready || !d_req_ready) $fatal(1, "idle ready");
        if_req_addr = 'h80000000;
        d_req_addr = 'h80000082;
        d_req_size = 1;
        d_req_wstrb = 12;
        d_req_wdata = 'habcd0000;
        for (int i = 0; i < 2; i++) begin
            read_beat(i[0], 0, 0, 1);
            read_beat(i[0], 2, 0, 1);
            read_beat(i[0], 0, 1, 1);
            read_beat(i[0], 0, 0, 0);
        end
        write_beat(1, 0, 0, 0);
        write_beat(0, 1, 2, 0);
        write_beat(1, 1, 0, 1);
        d_req_write = 0;
        if (LEGACY_RTC) for (int i = 0; i < 2; i++) begin
            d_req_addr = 'ha0000048 + i * 4;
            d_req_valid = 1;
            tick();
            d_req_valid = 0;
            tick();
            if (io_master_arvalid || !d_resp_valid || d_resp_error ||
                (i == 0 ? d_resp_rdata == 0 : d_resp_rdata != 0)) $fatal(1, "local timer");
            d_resp_ready = 1;
            tick();
            d_resp_ready = 0;
        end
        $display("UNIT_PASS");
        $finish;
    end
endmodule
