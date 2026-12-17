// One global step per time unit. Sample transfers just before a rising edge
// and observe the registered message one step after its destination edge.
module formal_top #(parameter int FAULT = 0);
    reg [6:0] tick = 0;
    // Five offsets preserve distinct rising edges for the two clocks.
    reg [3:0] phase;
    initial begin
        distinct_edges: assume(phase < 10 && !phase[0]);
    end
    wire src_clk = tick[1];
    wire dst_clk = phase >= 5;
    wire rst_n = tick >= 3;
    wire src_rise = tick[1:0] == 1;
    wire dst_rise = phase == 4;
    (* anyseq *) reg push, pop, send;
    (* anyseq *) reg [7:0] data;
    wire src_up, dst_up, fifo_ready, fifo_valid, msg_ready, msg_valid;
    wire [7:0] fifo_data, msg_data;
    bridge #(.FAULT(FAULT)) dut (.*);

    always @($global_clock) begin
        tick <= tick + 1;
        phase <= phase == 9 ? 0 : phase + 1;
    end

    localparam FIFO_DEPTH = 4, DATA_WIDTH = 8, DELIVERY_EDGES = 3;
    wire delivery_sample = phase == 6;
    `include "protocol_checks.svh"
endmodule
