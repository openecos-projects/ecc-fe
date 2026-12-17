module arbiter #(parameter int FAULT = 0) (
    input wire [3:0] request, output wire [3:0] grant
);
    assign grant = FAULT ? request : request & (~request + 4'd1);
endmodule
