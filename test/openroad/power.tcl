set design power
source [file join $::env(ECC_FE_FIXTURES) common.tcl]
read_upf -file power.upf
set_domain_area PD_SW -area {20 20 40 40}
initialize_floorplan -die_area {0 0 100 100} -core_area {10.12 10.88 90 90} -site unithd
write_verilog result.v

set top [$block findPowerDomain PD_TOP]
set sw [$block findPowerDomain PD_SW]
if {[$top getElements] ne "." || [$sw getElements] ne "switched"} {
  error "Unexpected domain membership"
}
set src [pin_net [$block findInst switched/driver] X]
set dst [pin_net [$block findInst receiver] A]
set control [port_net iso_n INPUT]
set policies [$sw getIsolations]
puts "PD_SW -> PD_TOP: $src -> $dst, isolation policies: [llength $policies]"
if {[llength $policies] == 0 && $src eq $dst} {
  error "MISSING_ISOLATION: PD_SW output reaches PD_TOP directly"
}
set policy [lindex $policies 0]
if {[llength $policies] != 1 || [$policy getAppliesTo] ne "outputs"
    || [$policy getIsolationSignal] ne "iso_n" || [$policy getIsolationSense] ne "low"
    || [$policy getClampValue] ne "0" || [$policy getLocation] ne "parent"} {
  error "Expected an active-low clamp to zero on domain outputs"
}
# The Liberty function of this cell is SLEEP_B & A.
set matches 0
foreach inst [$block getInsts] {
  if {[[$inst getMaster] getName] eq "sky130_fd_sc_hd__lpflow_inputiso0n_1"
      && [pin_net $inst A] eq $src && [pin_net $inst X] eq $dst
      && [pin_net $inst SLEEP_B] eq $control} {
    incr matches
  }
}
if {$src eq $dst || $matches != 1} {
  error "Expected exactly one connected isolation cell"
}
puts "VERIFIED power PD_SW -> PD_TOP via active-low iso_n"
