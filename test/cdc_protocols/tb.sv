`timescale 1ns/1ns

module tb #(parameter int FAULT = 0);
    bit src_clk, dst_clk, rst_n, push, pop, send;
    bit [7:0] data;
    wire src_up, dst_up, fifo_ready, fifo_valid, msg_ready, msg_valid;
    wire [7:0] fifo_data, msg_data;
    bridge #(.FAULT(FAULT)) dut (.*);

    // Rising edges never coincide. Change traffic on falling source edges.
    always #2 src_clk = ~src_clk;
    always #5 dst_clk = ~dst_clk;

    byte unsigned fifo_expected[$], msg_expected[$];
    int src_edges, dst_edges, writes, reads, sent, received;
    bit saw_full, saw_empty, saw_stall;

    task automatic fail(input string reason);
        $display("FAIL %s time=%0t writes=%0d reads=%0d sent=%0d received=%0d",
                 reason, $time, writes, reads, sent, received);
        $finish;
    endtask

    always @(posedge src_clk) begin
        if (!rst_n) src_edges = 0;
        else begin
            if (src_up != (src_edges >= 2)) fail("RESET_ORDER");
            src_edges++;
            if (push && fifo_ready) begin
                if (fifo_expected.size() >= 4) fail("FIFO_OVERFLOW");
                fifo_expected.push_back(data);
                writes++;
            end
            if (src_up && push && !fifo_ready && fifo_expected.size() == 4) begin
                fifo_full: cover (1);
                saw_full = 1;
            end
            if (send && msg_ready) begin
                msg_expected.push_back(data);
                sent++;
            end
            if (src_up && send && !msg_ready) begin
                handshake_stall: cover (1);
                saw_stall = 1;
            end
        end
    end

    always @(posedge dst_clk) begin
        if (!rst_n) dst_edges = 0;
        else begin
            if (dst_up != (dst_edges >= 2)) fail("RESET_ORDER");
            dst_edges++;
            if (fifo_valid && fifo_expected.size() == 0) fail("FIFO_UNDERFLOW");
            if (pop && fifo_valid) begin
                if (fifo_data !== fifo_expected[0]) fail("FIFO_ORDER");
                void'(fifo_expected.pop_front());
                reads++;
            end
            if (dst_up && pop && !fifo_valid && fifo_expected.size() == 0) begin
                fifo_empty: cover (1);
                saw_empty = 1;
            end
        end
    end

    always @(negedge dst_clk) begin
        if (rst_n && msg_valid) begin
            if (msg_expected.size() == 0) fail("HANDSHAKE_DUPLICATE");
            if (msg_data !== msg_expected[0]) fail("BUS_COHERENCE");
            void'(msg_expected.pop_front());
            received++;
        end
    end

    initial begin
        #11 rst_n = 1;
        // Fill the FIFO and leave one request in flight before a common reset.
        repeat (9) begin
            @(negedge src_clk);
            push = 1;
            send = 1;
            data = data + 8'h35;
        end
        // Assert between clock edges. Neither side has consumed a transaction yet.
        #3;
        if (fifo_expected.size() != 4 || msg_expected.size() != 1) fail("RESET_SETUP");
        rst_n = 0;
        #1;
        if (src_up || dst_up || fifo_valid || msg_valid) fail("RESET_FLUSH");
        fifo_expected.delete();
        msg_expected.delete();
        writes = 0;
        reads = 0;
        sent = 0;
        received = 0;
        #15 rst_n = 1;
        repeat (120) begin
            @(negedge src_clk);
            data = data + 8'h35;
            // Leave a gap after the first message so a repeated delivery is visible.
            send = sent == 0 || writes >= 8;
            pop = writes >= 4 && (data[1:0] != 0);
        end
        push = 0;
        send = 0;
        pop = 1;
        repeat (16) @(negedge dst_clk);
        #1;
        if (fifo_expected.size() != 0 || writes != reads || fifo_valid) fail("FIFO_DRAIN");
        if (msg_expected.size() != 0 || sent != received || !msg_ready) fail("HANDSHAKE_DRAIN");
        if (!saw_full || !saw_empty || !saw_stall || reads < 16 || received < 4) fail("COVERAGE");
        $display("PROTOCOL_PASS writes=%0d reads=%0d sent=%0d received=%0d", writes, reads, sent, received);
        $finish;
    end
endmodule
