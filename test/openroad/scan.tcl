set design scan
source [file join $::env(ECC_FE_FIXTURES) common.tcl]
create_clock -name scan_clk -period 10 [get_ports clk]
set_dft_config -max_length 2 -max_chains 1
scan_replace
if {[llength [info commands preview_dft]]} {
  preview_dft -verbose
  insert_dft
} else {
  report_dft_plan -verbose
  execute_dft_plan
}
write_verilog result.v

# This fixture has one direct test clock, no clock gates or muxes.
set clk [port_net clk INPUT]
set enable [port_net scan_enable_1 INPUT]
set first [port_net scan_in_1 INPUT]
set last [port_net scan_out_1 OUTPUT]
set links [dict create]
foreach name {ff0 ff1} {
  set ff [$block findInst $name]
  set actual [pin_net $ff CLK]
  if {$actual ne $clk} {
    error "UNCONTROLLABLE_CLOCK: $name/CLK connects to $actual instead of $clk"
  }
  if {[[$ff getMaster] getName] ne "sky130_fd_sc_hd__sdfxtp_1"
      || [pin_net $ff SCE] ne $enable} {
    error "Missing scan replacement or enable on $name"
  }
  set input [pin_net $ff SCD]
  if {[dict exists $links $input]} {
    error "Scan chain branches at $input"
  }
  dict set links $input [pin_net $ff Q]
}
# Follow actual connections. Either order of the two flops is valid.
set net $first
while {[dict exists $links $net]} {
  set next [dict get $links $net]
  dict unset links $net
  set net $next
}
if {[dict size $links] || $net ne $last || $first eq $last} {
  error "Scan path does not cover both flops from input to output"
}
puts "VERIFIED scan 1 chain, 2 bits, direct clk and common enable"
