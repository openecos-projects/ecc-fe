// ECOS Ibex adapter for the ysyx AXI CPU socket.
//
// Ibex exposes independent instruction and data memory request interfaces.
// This wrapper keeps upstream Ibex RTL unmodified, adapts those native ports to
// the stable ECOS/YSYX AXI-like CPU socket, and handles ECOS UART/HALT MMIO.

module ecos_ibex_cpu_wrapper (
  input         clock,
  input         reset,
  input         io_interrupt,
  input         io_master_awready,
  output        io_master_awvalid,
  output [31:0] io_master_awaddr,
  output [3:0]  io_master_awid,
  output [7:0]  io_master_awlen,
  output [2:0]  io_master_awsize,
  output [1:0]  io_master_awburst,
  output        io_master_awlock,
  output [3:0]  io_master_awcache,
  output [2:0]  io_master_awprot,
  output [3:0]  io_master_awqos,
  output [3:0]  io_master_awregion,
  input         io_master_wready,
  output        io_master_wvalid,
  output [31:0] io_master_wdata,
  output [3:0]  io_master_wstrb,
  output        io_master_wlast,
  output        io_master_bready,
  input         io_master_bvalid,
  input  [1:0]  io_master_bresp,
  input  [3:0]  io_master_bid,
  input         io_master_arready,
  output        io_master_arvalid,
  output [31:0] io_master_araddr,
  output [3:0]  io_master_arid,
  output [7:0]  io_master_arlen,
  output [2:0]  io_master_arsize,
  output [1:0]  io_master_arburst,
  output        io_master_arlock,
  output [3:0]  io_master_arcache,
  output [2:0]  io_master_arprot,
  output [3:0]  io_master_arqos,
  output [3:0]  io_master_arregion,
  output        io_master_rready,
  input         io_master_rvalid,
  input  [1:0]  io_master_rresp,
  input  [31:0] io_master_rdata,
  input         io_master_rlast,
  input  [3:0]  io_master_rid,
  output        io_slave_awready,
  input         io_slave_awvalid,
  input  [31:0] io_slave_awaddr,
  input  [3:0]  io_slave_awid,
  input  [7:0]  io_slave_awlen,
  input  [2:0]  io_slave_awsize,
  input  [1:0]  io_slave_awburst,
`ifndef ECOS_RVFI
  input         io_slave_awlock,
  input  [3:0]  io_slave_awcache,
  input  [2:0]  io_slave_awprot,
  input  [3:0]  io_slave_awqos,
  input  [3:0]  io_slave_awregion,
`endif
  output        io_slave_wready,
  input         io_slave_wvalid,
  input  [31:0] io_slave_wdata,
  input  [3:0]  io_slave_wstrb,
  input         io_slave_wlast,
  input         io_slave_bready,
  output        io_slave_bvalid,
  output [1:0]  io_slave_bresp,
  output [3:0]  io_slave_bid,
  output        io_slave_arready,
  input         io_slave_arvalid,
  input  [31:0] io_slave_araddr,
  input  [3:0]  io_slave_arid,
  input  [7:0]  io_slave_arlen,
  input  [2:0]  io_slave_arsize,
  input  [1:0]  io_slave_arburst,
`ifndef ECOS_RVFI
  input         io_slave_arlock,
  input  [3:0]  io_slave_arcache,
  input  [2:0]  io_slave_arprot,
  input  [3:0]  io_slave_arqos,
  input  [3:0]  io_slave_arregion,
`endif
  input         io_slave_rready,
  output        io_slave_rvalid,
  output [1:0]  io_slave_rresp,
  output [31:0] io_slave_rdata,
  output        io_slave_rlast,
  output [3:0]  io_slave_rid
);

  import ibex_pkg::*;

  localparam [31:0] RESET_PC = 32'h2000_0000;
  localparam [31:0] HALT_ADDR = 32'h1000_000c;
  localparam [31:0] UART_ADDR = 32'h1000_0000;

  localparam [2:0] ST_IDLE = 3'd0;
  localparam [2:0] ST_READ_ADDR = 3'd1;
  localparam [2:0] ST_READ_DATA = 3'd2;
  localparam [2:0] ST_WRITE_ADDR_DATA = 3'd3;
  localparam [2:0] ST_WRITE_RESP = 3'd4;

  reg [2:0]  state_q;
  reg        serving_data_q;
  reg [31:0] axi_addr_q;
  reg [31:0] axi_wdata_q;
  reg [3:0]  axi_wstrb_q;
  reg        aw_done_q;
  reg        w_done_q;

  wire        instr_req;
  wire        instr_gnt;
  reg         instr_rvalid_q;
  wire [31:0] instr_addr;
`ifdef ECOS_RVFI
  // Ibex starts at boot_addr + 0x80. Map instruction fetches in the
  // relocated boot page to the standard ysyxSoC bootloader at offset 0.
  wire [31:0] fetch_addr = (instr_addr >= RESET_PC + 32'h80 && instr_addr < RESET_PC + 32'h180)
                          ? instr_addr - 32'h80 : instr_addr;
`else
  wire [31:0] fetch_addr = instr_addr;
`endif
  reg  [31:0] instr_rdata_q;
  wire        data_req;
  wire        data_gnt;
  reg         data_rvalid_q;
  reg         local_write_resp_q;
  wire        data_we;
  wire [3:0]  data_be;
  wire [31:0] data_addr;
  wire [31:0] data_wdata;
  reg  [31:0] data_rdata_q;
  wire        irq_pending;
  wire        alert_minor;
  wire        alert_major_internal;
  wire        alert_major_bus;
  wire        double_fault_seen;
  ibex_mubi_t core_busy;
  crash_dump_t crash_dump;

  wire        dummy_instr_id;
  wire        dummy_instr_wb;
  wire [4:0]  rf_raddr_a;
  wire [4:0]  rf_raddr_b;
  wire [4:0]  rf_waddr_wb;
  wire        rf_we_wb;
  wire [31:0] rf_wdata_wb;
  wire [31:0] rf_rdata_a;
  wire [31:0] rf_rdata_b;

  wire [IC_NUM_WAYS-1:0] ic_tag_req;
  wire                   ic_tag_write;
  wire [IC_INDEX_W-1:0]  ic_tag_addr;
  wire [IC_TAG_SIZE-1:0] ic_tag_wdata;
  wire [IC_TAG_SIZE-1:0] ic_tag_rdata [IC_NUM_WAYS];
  wire [IC_NUM_WAYS-1:0] ic_data_req;
  wire                   ic_data_write;
  wire [IC_INDEX_W-1:0]  ic_data_addr;
  wire [IC_LINE_SIZE-1:0] ic_data_wdata;
  wire [IC_LINE_SIZE-1:0] ic_data_rdata [IC_NUM_WAYS];
  wire                   ic_scr_key_req;

  wire data_write_req = data_req && data_we;
  wire local_uart_write_req =
      (state_q == ST_IDLE) && data_write_req && (data_addr == UART_ADDR);
  wire local_halt_write_req =
      (state_q == ST_IDLE) && data_write_req && (data_addr == HALT_ADDR);
  wire local_write_req = local_uart_write_req || local_halt_write_req;
  wire local_uart_write = local_uart_write_req && !local_write_resp_q;
  wire local_halt_write = local_halt_write_req && !local_write_resp_q;
  wire local_write = local_uart_write || local_halt_write;
  wire aw_fire = io_master_awvalid && io_master_awready;
  wire w_fire = io_master_wvalid && io_master_wready;
  wire aw_done_next = aw_done_q || aw_fire;
  wire w_done_next = w_done_q || w_fire;

  function [7:0] wstrb_byte;
    input [31:0] data;
    input [3:0] strb;
    begin
      casez (strb)
        4'b???1: wstrb_byte = data[7:0];
        4'b??10: wstrb_byte = data[15:8];
        4'b?100: wstrb_byte = data[23:16];
        4'b1000: wstrb_byte = data[31:24];
        default: wstrb_byte = data[7:0];
      endcase
    end
  endfunction

`ifdef ECOS_RVFI
  wire rvfi_valid, rvfi_trap, rvfi_intr, rvfi_halt;
  wire [63:0] rvfi_order;
  wire [31:0] rvfi_pc_rdata, rvfi_pc_wdata, rvfi_insn, rvfi_rd_wdata;
  wire [4:0] rvfi_rd_addr;
  wire [31:0] rvfi_mem_addr, rvfi_mem_rdata, rvfi_mem_wdata;
  wire [3:0] rvfi_mem_rmask, rvfi_mem_wmask;
`ifndef SYNTHESIS
  // Ibex increments order before reporting its first retirement. Only load
  // and store instructions carry meaningful masks in the RV32I test suite.
  wire load_insn = rvfi_insn[6:0] == 7'b0000011;
  wire store_insn = rvfi_insn[6:0] == 7'b0100011;
  ecos_rvfi_difftest monitor (
    .clock(clock), .reset(reset), .valid(rvfi_valid), .order(rvfi_order - 64'd1),
    .pc(rvfi_pc_rdata), .npc(rvfi_pc_wdata), .insn(rvfi_insn),
    .rd(rvfi_rd_addr), .wdata(rvfi_rd_wdata), .trap(rvfi_trap),
    .intr(rvfi_intr), .halt(rvfi_halt), .mem_addr(rvfi_mem_addr),
    .rmask(load_insn ? rvfi_mem_rmask : 4'b0), .wmask(store_insn ? rvfi_mem_wmask : 4'b0),
    .mem_rdata(rvfi_mem_rdata), .mem_wdata(rvfi_mem_wdata)
  );
`endif
`endif

  ibex_core #(
    .PMPEnable        (1'b0),
    .RV32E            (1'b0),
    .RV32M            (RV32MFast),
    .RV32B            (RV32BNone),
    .RV32ZC           (RV32ZcaZcbZcmp),
    .RegFileECC       (1'b0),
    .MemECC           (1'b0),
    .BranchTargetALU  (1'b0),
    .WritebackStage   (1'b0),
    .ICache           (1'b0),
    .BranchPredictor  (1'b0),
    .DbgTriggerEn     (1'b0),
    .SecureIbex       (1'b0),
    .DummyInstructions(1'b0)
  ) u_ibex_core (
    .clk_i                  (clock),
    .rst_ni                 (~reset),
    .hart_id_i              (32'b0),
    .boot_addr_i            (RESET_PC),
    .instr_req_o            (instr_req),
    .instr_gnt_i            (instr_gnt),
    .instr_rvalid_i         (instr_rvalid_q),
    .instr_addr_o           (instr_addr),
    .instr_rdata_i          (instr_rdata_q),
    .instr_err_i            (1'b0),
    .data_req_o             (data_req),
    .data_gnt_i             (data_gnt),
    .data_rvalid_i          (data_rvalid_q || local_write_resp_q),
    .data_we_o              (data_we),
    .data_be_o              (data_be),
    .data_addr_o            (data_addr),
    .data_wdata_o           (data_wdata),
    .data_rdata_i           (data_rdata_q),
    .data_err_i             (1'b0),
    .dummy_instr_id_o       (dummy_instr_id),
    .dummy_instr_wb_o       (dummy_instr_wb),
    .rf_raddr_a_o           (rf_raddr_a),
    .rf_raddr_b_o           (rf_raddr_b),
    .rf_waddr_wb_o          (rf_waddr_wb),
    .rf_we_wb_o             (rf_we_wb),
    .rf_wdata_wb_ecc_o      (rf_wdata_wb),
    .rf_rdata_a_ecc_i       (rf_rdata_a),
    .rf_rdata_b_ecc_i       (rf_rdata_b),
    .ic_tag_req_o           (ic_tag_req),
    .ic_tag_write_o         (ic_tag_write),
    .ic_tag_addr_o          (ic_tag_addr),
    .ic_tag_wdata_o         (ic_tag_wdata),
    .ic_tag_rdata_i         (ic_tag_rdata),
    .ic_data_req_o          (ic_data_req),
    .ic_data_write_o        (ic_data_write),
    .ic_data_addr_o         (ic_data_addr),
    .ic_data_wdata_o        (ic_data_wdata),
    .ic_data_rdata_i        (ic_data_rdata),
    .ic_scr_key_valid_i     (1'b0),
    .ic_scr_key_req_o       (ic_scr_key_req),
    .irq_software_i         (1'b0),
    .irq_timer_i            (1'b0),
    .irq_external_i         (io_interrupt),
    .irq_fast_i             (15'b0),
    .irq_nm_i               (1'b0),
    .irq_pending_o          (irq_pending),
    .debug_req_i            (1'b0),
    .crash_dump_o           (crash_dump),
    .double_fault_seen_o    (double_fault_seen),
`ifdef ECOS_RVFI
    .rvfi_valid(rvfi_valid), .rvfi_order(rvfi_order), .rvfi_insn(rvfi_insn),
    .rvfi_trap(rvfi_trap), .rvfi_intr(rvfi_intr), .rvfi_halt(rvfi_halt),
    .rvfi_pc_rdata(rvfi_pc_rdata), .rvfi_pc_wdata(rvfi_pc_wdata),
    .rvfi_rd_addr(rvfi_rd_addr), .rvfi_rd_wdata(rvfi_rd_wdata),
    .rvfi_mem_addr(rvfi_mem_addr), .rvfi_mem_rmask(rvfi_mem_rmask),
    .rvfi_mem_wmask(rvfi_mem_wmask), .rvfi_mem_rdata(rvfi_mem_rdata),
    .rvfi_mem_wdata(rvfi_mem_wdata), .rvfi_mode(), .rvfi_ixl(),
    .rvfi_rs1_addr(), .rvfi_rs2_addr(), .rvfi_rs1_rdata(), .rvfi_rs2_rdata(),
    .rvfi_rs3_addr(), .rvfi_rs3_rdata(),
    .rvfi_ext_pre_mip(), .rvfi_ext_post_mip(), .rvfi_ext_nmi(), .rvfi_ext_nmi_int(),
    .rvfi_ext_debug_req(), .rvfi_ext_debug_mode(), .rvfi_ext_rf_wr_suppress(),
    .rvfi_ext_mcycle(), .rvfi_ext_mhpmcounters(), .rvfi_ext_mhpmcountersh(),
    .rvfi_ext_ic_scr_key_valid(), .rvfi_ext_irq_valid(), .rvfi_ext_expanded_insn_valid(),
    .rvfi_ext_expanded_insn(), .rvfi_ext_expanded_insn_last(),
`endif
    .fetch_enable_i         (IbexMuBiOn),
    .mcounteren_writable_i  (IbexMuBiOn),
    .alert_minor_o          (alert_minor),
    .alert_major_internal_o (alert_major_internal),
    .alert_major_bus_o      (alert_major_bus),
    .core_busy_o            (core_busy)
  );

  ibex_register_file_ff #(
    .RV32E            (1'b0),
    .DataWidth        (32),
    .DummyInstructions(1'b0)
  ) register_file (
    .clk_i           (clock),
    .rst_ni          (~reset),
    .test_en_i       (1'b0),
    .dummy_instr_id_i(dummy_instr_id),
    .dummy_instr_wb_i(dummy_instr_wb),
    .raddr_a_i       (rf_raddr_a),
    .rdata_a_o       (rf_rdata_a),
    .raddr_b_i       (rf_raddr_b),
    .rdata_b_o       (rf_rdata_b),
    .waddr_a_i       (rf_waddr_wb),
    .wdata_a_i       (rf_wdata_wb),
    .we_a_i          (rf_we_wb)
  );

  for (genvar way = 0; way < IC_NUM_WAYS; way++) begin : g_unused_icache_rams
    assign ic_tag_rdata[way] = '0;
    assign ic_data_rdata[way] = '0;
  end

  assign data_gnt = (state_q == ST_IDLE) && data_req && !local_write_resp_q;
  assign instr_gnt = (state_q == ST_IDLE) && !data_req && instr_req && !local_write_resp_q;

  assign io_master_awvalid = (state_q == ST_WRITE_ADDR_DATA) && !aw_done_q;
  assign io_master_awaddr = axi_addr_q;
  assign io_master_awid = 4'b0010;
  assign io_master_awlen = 8'b0000_0000;
  assign io_master_awsize = 3'b010;
  assign io_master_awburst = 2'b01;
  assign io_master_awlock = 1'b0;
  assign io_master_awcache = 4'b0000;
  assign io_master_awprot = 3'b000;
  assign io_master_awqos = 4'b0000;
  assign io_master_awregion = 4'b0000;

  assign io_master_wvalid = (state_q == ST_WRITE_ADDR_DATA) && !w_done_q;
  assign io_master_wdata = axi_wdata_q;
  assign io_master_wstrb = axi_wstrb_q;
  assign io_master_wlast = 1'b1;
  assign io_master_bready = (state_q == ST_WRITE_RESP);

  assign io_master_arvalid = (state_q == ST_READ_ADDR);
  assign io_master_araddr = axi_addr_q;
  assign io_master_arid = serving_data_q ? 4'b0010 : 4'b0000;
  assign io_master_arlen = 8'b0000_0000;
  assign io_master_arsize = 3'b010;
  assign io_master_arburst = 2'b01;
  assign io_master_arlock = 1'b0;
  assign io_master_arcache = 4'b0000;
  assign io_master_arprot = 3'b000;
  assign io_master_arqos = 4'b0000;
  assign io_master_arregion = 4'b0000;
  assign io_master_rready = (state_q == ST_READ_DATA);

  assign io_slave_awready = 1'b0;
  assign io_slave_wready = 1'b0;
  assign io_slave_bvalid = 1'b0;
  assign io_slave_bresp = 2'b00;
  assign io_slave_bid = 4'b0000;
  assign io_slave_arready = 1'b0;
  assign io_slave_rvalid = 1'b0;
  assign io_slave_rresp = 2'b00;
  assign io_slave_rdata = 32'b0;
  assign io_slave_rlast = 1'b0;
  assign io_slave_rid = 4'b0000;

  always @(posedge clock) begin
    if (reset) begin
      state_q <= ST_IDLE;
      serving_data_q <= 1'b0;
      axi_addr_q <= 32'b0;
      axi_wdata_q <= 32'b0;
      axi_wstrb_q <= 4'b0000;
      aw_done_q <= 1'b0;
      w_done_q <= 1'b0;
      instr_rvalid_q <= 1'b0;
      instr_rdata_q <= 32'b0;
      data_rvalid_q <= 1'b0;
      local_write_resp_q <= 1'b0;
      data_rdata_q <= 32'b0;
    end else begin
      instr_rvalid_q <= 1'b0;
      data_rvalid_q <= 1'b0;
      local_write_resp_q <= 1'b0;

      if (local_uart_write) begin
`ifndef SYNTHESIS
        $write("%c", wstrb_byte(data_wdata, data_be));
        $fflush();
`endif
        local_write_resp_q <= 1'b1;
      end

      if (local_halt_write) begin
        local_write_resp_q <= 1'b1;
`ifndef SYNTHESIS
        if (data_wdata == 32'b0) begin
          $display("HIT GOOD TRAP");
          $finish;
        end else begin
          $fatal(1, "HIT BAD TRAP, code=%0d", data_wdata);
        end
`endif
      end

      case (state_q)
        ST_IDLE: begin
          aw_done_q <= 1'b0;
          w_done_q <= 1'b0;
          if (!local_write_req && !local_write_resp_q) begin
            if (data_req) begin
              serving_data_q <= 1'b1;
              axi_addr_q <= {data_addr[31:2], 2'b00};
              axi_wdata_q <= data_wdata;
              axi_wstrb_q <= data_be;
              state_q <= data_we ? ST_WRITE_ADDR_DATA : ST_READ_ADDR;
            end else if (instr_req) begin
              serving_data_q <= 1'b0;
              axi_addr_q <= {fetch_addr[31:2], 2'b00};
              axi_wdata_q <= 32'b0;
              axi_wstrb_q <= 4'b0000;
              state_q <= ST_READ_ADDR;
            end
          end
        end
        ST_READ_ADDR: begin
          if (io_master_arready) begin
            state_q <= ST_READ_DATA;
          end
        end
        ST_READ_DATA: begin
          if (io_master_rvalid) begin
            if (io_master_rresp != 2'b00) begin
`ifndef SYNTHESIS
              $fatal(1, "Ibex AXI read error: resp=%0d addr=0x%08x", io_master_rresp, axi_addr_q);
`endif
            end
            if (serving_data_q) begin
              data_rdata_q <= io_master_rdata;
              data_rvalid_q <= 1'b1;
            end else begin
              instr_rdata_q <= io_master_rdata;
              instr_rvalid_q <= 1'b1;
            end
            state_q <= ST_IDLE;
          end
        end
        ST_WRITE_ADDR_DATA: begin
          aw_done_q <= aw_done_next;
          w_done_q <= w_done_next;
          if (aw_done_next && w_done_next) begin
            state_q <= ST_WRITE_RESP;
          end
        end
        ST_WRITE_RESP: begin
          if (io_master_bvalid) begin
            if (io_master_bresp != 2'b00) begin
`ifndef SYNTHESIS
              $fatal(1, "Ibex AXI write error: resp=%0d addr=0x%08x", io_master_bresp, axi_addr_q);
`endif
            end
            data_rvalid_q <= 1'b1;
            state_q <= ST_IDLE;
          end
        end
        default: begin
          state_q <= ST_IDLE;
        end
      endcase
    end
  end

  wire unused_status = ^{
    io_master_bid,
    io_master_rid,
    io_master_rlast,
    io_slave_awvalid,
    io_slave_awaddr,
    io_slave_awid,
    io_slave_awlen,
    io_slave_awsize,
    io_slave_awburst,
`ifndef ECOS_RVFI
    io_slave_awlock,
    io_slave_awcache,
    io_slave_awprot,
    io_slave_awqos,
    io_slave_awregion,
`endif
    io_slave_wvalid,
    io_slave_wdata,
    io_slave_wstrb,
    io_slave_wlast,
    io_slave_bready,
    io_slave_arvalid,
    io_slave_araddr,
    io_slave_arid,
    io_slave_arlen,
    io_slave_arsize,
    io_slave_arburst,
`ifndef ECOS_RVFI
    io_slave_arlock,
    io_slave_arcache,
    io_slave_arprot,
    io_slave_arqos,
    io_slave_arregion,
`endif
    io_slave_rready,
    irq_pending,
    alert_minor,
    alert_major_internal,
    alert_major_bus,
    double_fault_seen,
    core_busy,
    crash_dump,
    ic_tag_req,
    ic_tag_write,
    ic_tag_addr,
    ic_tag_wdata,
    ic_data_req,
    ic_data_write,
    ic_data_addr,
    ic_data_wdata,
    ic_scr_key_req
  };

endmodule

`ifndef ECOS_RVFI
module cpu_top (
  input         clock,
  input         reset,
  input         io_extIrq,
  input         io_timerIrq,
  input         io_master_aw_ready,
  output        io_master_aw_valid,
  output [31:0] io_master_aw_bits_awaddr,
  output [3:0]  io_master_aw_bits_awid,
  output [7:0]  io_master_aw_bits_awlen,
  output [2:0]  io_master_aw_bits_awsize,
  output [1:0]  io_master_aw_bits_awburst,
  output        io_master_aw_bits_awlock,
  output [3:0]  io_master_aw_bits_awcache,
  output [2:0]  io_master_aw_bits_awprot,
  input         io_master_w_ready,
  output        io_master_w_valid,
  output [31:0] io_master_w_bits_wdata,
  output [3:0]  io_master_w_bits_wstrb,
  output        io_master_w_bits_wlast,
  output        io_master_b_ready,
  input         io_master_b_valid,
  input  [1:0]  io_master_b_bits_bresp,
  input  [3:0]  io_master_b_bits_bid,
  input         io_master_ar_ready,
  output        io_master_ar_valid,
  output [31:0] io_master_ar_bits_araddr,
  output [3:0]  io_master_ar_bits_arid,
  output [7:0]  io_master_ar_bits_arlen,
  output [2:0]  io_master_ar_bits_arsize,
  output [1:0]  io_master_ar_bits_arburst,
  output        io_master_ar_bits_arlock,
  output [3:0]  io_master_ar_bits_arcache,
  output [2:0]  io_master_ar_bits_arprot,
  output        io_master_r_ready,
  input         io_master_r_valid,
  input  [1:0]  io_master_r_bits_rresp,
  input  [31:0] io_master_r_bits_rdata,
  input         io_master_r_bits_rlast,
  input  [3:0]  io_master_r_bits_rid
);

  wire combined_interrupt = io_extIrq | io_timerIrq;

  ecos_ibex_cpu_wrapper wrapper (
    .clock(clock),
    .reset(reset),
    .io_interrupt(combined_interrupt),
    .io_master_awready(io_master_aw_ready),
    .io_master_awvalid(io_master_aw_valid),
    .io_master_awaddr(io_master_aw_bits_awaddr),
    .io_master_awid(io_master_aw_bits_awid),
    .io_master_awlen(io_master_aw_bits_awlen),
    .io_master_awsize(io_master_aw_bits_awsize),
    .io_master_awburst(io_master_aw_bits_awburst),
    .io_master_awlock(io_master_aw_bits_awlock),
    .io_master_awcache(io_master_aw_bits_awcache),
    .io_master_awprot(io_master_aw_bits_awprot),
    .io_master_awqos(),
    .io_master_awregion(),
    .io_master_wready(io_master_w_ready),
    .io_master_wvalid(io_master_w_valid),
    .io_master_wdata(io_master_w_bits_wdata),
    .io_master_wstrb(io_master_w_bits_wstrb),
    .io_master_wlast(io_master_w_bits_wlast),
    .io_master_bready(io_master_b_ready),
    .io_master_bvalid(io_master_b_valid),
    .io_master_bresp(io_master_b_bits_bresp),
    .io_master_bid(io_master_b_bits_bid),
    .io_master_arready(io_master_ar_ready),
    .io_master_arvalid(io_master_ar_valid),
    .io_master_araddr(io_master_ar_bits_araddr),
    .io_master_arid(io_master_ar_bits_arid),
    .io_master_arlen(io_master_ar_bits_arlen),
    .io_master_arsize(io_master_ar_bits_arsize),
    .io_master_arburst(io_master_ar_bits_arburst),
    .io_master_arlock(io_master_ar_bits_arlock),
    .io_master_arcache(io_master_ar_bits_arcache),
    .io_master_arprot(io_master_ar_bits_arprot),
    .io_master_arqos(),
    .io_master_arregion(),
    .io_master_rready(io_master_r_ready),
    .io_master_rvalid(io_master_r_valid),
    .io_master_rresp(io_master_r_bits_rresp),
    .io_master_rdata(io_master_r_bits_rdata),
    .io_master_rlast(io_master_r_bits_rlast),
    .io_master_rid(io_master_r_bits_rid),
    .io_slave_awready(),
    .io_slave_awvalid(1'b0),
    .io_slave_awaddr(32'b0),
    .io_slave_awid(4'b0),
    .io_slave_awlen(8'b0),
    .io_slave_awsize(3'b0),
    .io_slave_awburst(2'b0),
    .io_slave_awlock(1'b0),
    .io_slave_awcache(4'b0),
    .io_slave_awprot(3'b0),
    .io_slave_awqos(4'b0),
    .io_slave_awregion(4'b0),
    .io_slave_wready(),
    .io_slave_wvalid(1'b0),
    .io_slave_wdata(32'b0),
    .io_slave_wstrb(4'b0),
    .io_slave_wlast(1'b0),
    .io_slave_bready(1'b0),
    .io_slave_bvalid(),
    .io_slave_bresp(),
    .io_slave_bid(),
    .io_slave_arready(),
    .io_slave_arvalid(1'b0),
    .io_slave_araddr(32'b0),
    .io_slave_arid(4'b0),
    .io_slave_arlen(8'b0),
    .io_slave_arsize(3'b0),
    .io_slave_arburst(2'b0),
    .io_slave_arlock(1'b0),
    .io_slave_arcache(4'b0),
    .io_slave_arprot(3'b0),
    .io_slave_arqos(4'b0),
    .io_slave_arregion(4'b0),
    .io_slave_rready(1'b0),
    .io_slave_rvalid(),
    .io_slave_rresp(),
    .io_slave_rdata(),
    .io_slave_rlast(),
    .io_slave_rid()
  );

endmodule
`endif
