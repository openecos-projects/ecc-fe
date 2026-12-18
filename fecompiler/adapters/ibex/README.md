# Ibex CPU Adapter

Ibex is integrated as an experimental ECOS frontend CPU adapter.  The wrapper
keeps upstream Ibex RTL unmodified and adapts the native instruction/data
memory request interfaces to `ysyx-axi-cpu-socket-v1`.

Upstream repository: https://github.com/lowRISC/ibex

Current ECOS scope:

- `filelist.cpu.f` lists the minimal Ibex RTL dependencies needed by the ECOS
  adapter.
- `ecos_ibex_cpu_wrapper.sv` exposes the legacy adapter and its
  `cpu_top` bridge for the default configuration.
- CPU tests and smoke tests are declared as supported without difftest.

Known limitations:

- This is an experimental adapter.  It has not been promoted to a verified
  production profile.
- Use the optional `filelist.rvfi.f` with custom top `ecos_ibex_cpu_wrapper`
  for RV32I + Zicsr differential tests on ysyxSoC. It maps instruction fetches
  at 0x20000080–0x2000017f to the 256-byte bootloader window at 0x20000000.
  Payload addresses are unchanged. This requires the standard bootloader.
- The adapter subtracts one from the single-lane Ibex RVFI order and reports
  memory masks for uncompressed load/store instructions only. Compressed
  instructions and interrupt handling are outside the tested profile.
