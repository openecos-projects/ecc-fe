module top(input d, input clk, output q);
  wire mid;
  sky130_fd_sc_hd__dfxtp_1 ff0(.CLK(clk), .D(d), .Q(mid));
  sky130_fd_sc_hd__dfxtp_1 ff1(.CLK(clk), .D(mid), .Q(q));
endmodule
