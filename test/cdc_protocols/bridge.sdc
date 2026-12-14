create_clock -name SRC -period 4 [get_ports src_clk]
create_clock -name DST -period 10 [get_ports dst_clk]
set_clock_groups -asynchronous -group {SRC} -group {DST}
set_input_delay -clock SRC 1 [get_ports {data push send}]
set_input_delay -clock DST 1 [get_ports pop]
