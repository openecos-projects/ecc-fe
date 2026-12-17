# Read the external OpenROAD test platform. Write only in the case directory.
set fixtures $::env(ECC_FE_FIXTURES)
set platform $::env(SKY130HD)
read_lef $platform/sky130hd.tlef
read_lef $platform/sky130_fd_sc_hd_merged.lef
read_liberty $platform/sky130_fd_sc_hd__tt_025C_1v80.lib
read_verilog [file join $fixtures $design.v]
link_design top
set block [ord::get_db_block]

proc port_net {port direction} {
  global block
  set term [$block findBTerm $port]
  if {$term == "NULL" || [$term getIoType] ne $direction || [$term getNet] == "NULL"} {
    error "Missing or disconnected $direction port $port"
  }
  return [[$term getNet] getName]
}

proc pin_net {inst pin} {
  set term [$inst findITerm $pin]
  if {$term == "NULL" || [$term getNet] == "NULL"} {
    error "Disconnected [$inst getName]/$pin"
  }
  return [[$term getNet] getName]
}
