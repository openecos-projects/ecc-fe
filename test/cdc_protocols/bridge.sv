`timescale 1ns/1ns

// Two independent transports share clocks and reset. FAULT selects a negative control.
module bridge #(parameter int FAULT = 0) (
    input wire src_clk, dst_clk, rst_n,
    input wire push, pop, send,
    input wire [7:0] data,
    output wire src_up, dst_up,
    output wire fifo_ready, fifo_valid, msg_ready,
    output wire [7:0] fifo_data,
    output reg msg_valid,
    output reg [7:0] msg_data
);
    reg [1:0] src_reset, dst_reset;
    always @(posedge src_clk or negedge rst_n)
        if (!rst_n) src_reset <= 0;
        else src_reset <= {src_reset[0], 1'b1};
    always @(posedge dst_clk or negedge rst_n)
        if (!rst_n) dst_reset <= 0;
        else dst_reset <= {dst_reset[0], 1'b1};
    assign src_up = src_reset[1];
    assign dst_up = (FAULT == 4) ? dst_reset[0] : dst_reset[1];

    // Four slots, with one extra pointer bit to distinguish full from empty.
    reg [7:0] mem [0:3];
    reg [2:0] wr, rd, wr_gray, rd_gray;
    reg [2:0] wr_meta, wr_sync, rd_meta, rd_sync;
    wire full = wr_gray == {~rd_sync[2:1], rd_sync[0]};
    assign fifo_ready = src_up && (FAULT == 1 || !full);
    assign fifo_valid = dst_up && rd_gray != wr_sync;
    wire [1:0] read_slot = FAULT == 6 ? rd[1:0] + 2'd1 : rd[1:0];
    assign fifo_data = mem[read_slot];
    wire [2:0] wr_next = wr + 3'd1;
    wire [2:0] rd_next = rd + 3'd1;

    always @(posedge src_clk)
        if (push && fifo_ready) mem[wr[1:0]] <= data;

    always @(posedge src_clk or negedge src_up) begin
        if (!src_up) begin
            wr <= 0;
            wr_gray <= 0;
            rd_meta <= 0;
            rd_sync <= 0;
        end else begin
            rd_meta <= rd_gray;
            rd_sync <= rd_meta;
            if (push && fifo_ready) begin
                wr <= wr_next;
                wr_gray <= wr_next ^ (wr_next >> 1);
            end
        end
    end
    always @(posedge dst_clk or negedge dst_up) begin
        if (!dst_up) begin
            rd <= 0;
            rd_gray <= 0;
            wr_meta <= 0;
            wr_sync <= 0;
        end else begin
            wr_meta <= wr_gray;
            wr_sync <= wr_meta;
            if (pop && fifo_valid) begin
                rd <= rd_next;
                rd_gray <= rd_next ^ (rd_next >> 1);
            end
        end
    end

    // One outstanding message. Keep all payload bits stable until acknowledgment.
    reg req, req_meta, req_sync, ack, ack_meta, ack_sync;
    reg [7:0] held;
    assign msg_ready = src_up && req == ack_sync;
    // Negative controls: a narrow qualifier can be missed by the slow clock.
    // A separately pipelined high nibble can arrive one edge after the low one.
    reg pulse, pulse_meta, pulse_sync;
    reg [3:0] hi_meta, hi_sync, hi_late;
    wire capture = (FAULT == 2) ? req_sync :
                   (req_sync != ack && FAULT != 5 && (FAULT != 7 || pulse_sync));
    always @(posedge src_clk or negedge src_up) begin
        if (!src_up) begin
            req <= 0;
            ack_meta <= 0;
            ack_sync <= 0;
            held <= 0;
            pulse <= 0;
        end else begin
            pulse <= send && msg_ready;
            ack_meta <= ack;
            ack_sync <= ack_meta;
            if (send && msg_ready) req <= ~req;
            if ((send && msg_ready) || FAULT == 3) held <= data;
        end
    end
    always @(posedge dst_clk or negedge dst_up) begin
        if (!dst_up) begin
            req_meta <= 0;
            req_sync <= 0;
            ack <= 0;
            msg_valid <= 0;
            msg_data <= 0;
            {pulse_meta, pulse_sync} <= 0;
            {hi_meta, hi_sync, hi_late} <= 0;
        end else begin
            {pulse_meta, pulse_sync} <= {pulse, pulse_meta};
            {hi_meta, hi_sync, hi_late} <= {held[7:4], hi_meta, hi_sync};
            req_meta <= req;
            req_sync <= req_meta;
            msg_valid <= capture;
            if (capture) begin
                msg_data <= FAULT == 8 ? {hi_late, held[3:0]} : held;
                ack <= req_sync;
            end
        end
    end
endmodule
