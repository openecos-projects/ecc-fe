// Combinational work-conserving arbiter. request and grant have equal width.
// A grant is required in the same cycle. No priority or fairness assumption.
always @* begin
    exclusive: assert((grant & (grant - 1'b1)) == 0);
    requested: assert((grant & ~request) == 0);
    progress: assert(!(|request) || (|grant));
    contention: cover((request & (request - 1'b1)) != 0 && |grant);
end
