module island(input d, output q);
  sky130_fd_sc_hd__buf_4 driver(.A(d), .X(q));
endmodule
module top(input d, input iso_n, output q);
  wire crossing;
  island switched(.d(d), .q(crossing));
  sky130_fd_sc_hd__buf_4 receiver(.A(crossing), .X(q));
endmodule
