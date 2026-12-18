// Include inside a formal harness. src_rise and dst_rise are disjoint
// pre-edge strobes. delivery_sample observes the registered destination data.
// One outstanding message, two local release edges, no FIFO bypass.
    reg [$clog2(FIFO_DEPTH+1)-1:0] count = 0;
    reg [FIFO_DEPTH*DATA_WIDTH-1:0] queue = 0;
    reg pending = 0;
    reg [$clog2(DELIVERY_EDGES+1)-1:0] age = 0;
    reg [DATA_WIDTH-1:0] payload;
    reg received = 0;
    reg [1:0] src_edges = 0;
    reg [1:0] dst_edges = 0;

    always @($global_clock) begin
        if (!rst_n) begin
            count <= 0;
            pending <= 0;
            age <= 0;
            received <= 0;
            src_edges <= 0;
            dst_edges <= 0;
        end
        if (rst_n && src_rise) begin
            if (src_edges < 2) src_edges <= src_edges + 1;
            src_release: assert(src_up == (src_edges == 2));
            if (push && fifo_ready) begin
                fifo_capacity: assert(count < FIFO_DEPTH);
                queue[count * DATA_WIDTH +: DATA_WIDTH] <= data;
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
                delivery_deadline: assert(age < DELIVERY_EDGES);
                age <= age + 1;
            end
            if (fifo_valid) begin
                nonempty: assert(count > 0);
                ordered_data: assert(fifo_data == queue[DATA_WIDTH-1:0]);
                if (pop) begin
                    queue <= queue >> DATA_WIDTH;
                    count <= count - 1;
                end
            end
        end
        if (rst_n && delivery_sample && msg_valid) begin
            single_delivery: assert(pending);
            coherent_bus: assert(msg_data == payload);
            pending <= 0;
            age <= 0;
            received <= 1;
        end
        released: cover(src_up && dst_up);
        delivered: cover(received);
        full_queue: cover(count == FIFO_DEPTH && !fifo_ready);
        read_word: cover(dst_rise && pop && fifo_valid);
        next_request: cover(received && msg_ready && send && src_rise);
    end
