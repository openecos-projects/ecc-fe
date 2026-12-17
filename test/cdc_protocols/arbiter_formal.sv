module arbiter_top #(parameter int FAULT = 0);
    (* anyseq *) reg [3:0] request;
    wire [3:0] grant;
    arbiter #(.FAULT(FAULT)) dut (.*);
    `include "arbiter_checks.svh"
endmodule
