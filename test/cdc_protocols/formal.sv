// One global step per time unit. Sample transfers just before a rising edge
// and observe the registered message one step after its destination edge.
module formal_top #(parameter int FAULT = 0);
    reg [6:0] tick = 0;
    // Five offsets preserve distinct rising edges for the two clocks.
    reg [3:0] phase;
    initial assume(phase < 10 && !phase[0]);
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

    // Independent reference queue. The two clocks have disjoint rising edges.
    reg [2:0] count = 0;
    reg [31:0] queue = 0;
    reg pending = 0;
    reg [2:0] age = 0;
    reg [7:0] payload;
    reg received = 0;
    reg [2:0] src_edges = 0;
    reg [2:0] dst_edges = 0;

    always @($global_clock) begin
        tick <= tick + 1;
        phase <= phase == 9 ? 0 : phase + 1;
        if (rst_n && src_rise) begin
            if (src_edges < 2) src_edges <= src_edges + 1;
            src_release: assert(src_up == (src_edges == 2));
            if (push && fifo_ready) begin
                fifo_capacity: assert(count < 4);
                queue[count * 8 +: 8] <= data;
                count <= count + 1;
            end
            if (send && msg_ready) begin
                single_request: assert(!pending);
                pending <= 1;
                payload <= data;
            end
        end
        if (rst_n && dst_rise) begin
            if (dst_edges < 2) dst_edges <= dst_edges + 1;
            dst_release: assert(dst_up == (dst_edges == 2));
            // Two sampling stages and one registered delivery after destination reset.
            if (dst_up && pending) begin
                delivery_deadline: assert(age < 3);
                age <= age + 1;
            end
            if (fifo_valid) begin
                nonempty: assert(count > 0);
                ordered_data: assert(fifo_data == queue[7:0]);
                if (pop) begin
                    queue <= queue >> 8;
                    count <= count - 1;
                end
            end
        end
        if (rst_n && phase == 6 && msg_valid) begin
            single_delivery: assert(pending);
            coherent_bus: assert(msg_data == payload);
            pending <= 0;
            age <= 0;
            received <= 1;
        end
        full_queue: cover(count == 4 && !fifo_ready);
        read_word: cover(dst_rise && pop && fifo_valid);
        next_request: cover(received && msg_ready && send && src_rise);
    end
endmodule
