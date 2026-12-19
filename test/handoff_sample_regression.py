"""Run small RTL designs through strict verification and the handoff contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

from stimulus_regression import cli

DECODER = """
module decoder(input logic [2:0] a, input logic en, output logic [7:0] y);
  assign y = en ? (8'b1 << a) : 8'b0;
endmodule
"""

DECODER_TB = """
module tb;
  logic [2:0] a;
  logic en;
  logic [7:0] y;
  decoder dut(.*);
  initial begin
    for (int i = 0; i < 16; i++) begin
      {en, a} = i[3:0];
      #1;
      for (int j = 0; j < 8; j++)
        if (y[j] !== (en && (j == int'(a)))) $fatal(1, "decoder mismatch");
    end
    $display("PASS");
    $finish;
  end
endmodule
"""

COUNTER = """
module counter #(parameter WIDTH = 4)
    (input logic clk, reset, enable, output logic [WIDTH-1:0] q);
  always_ff @(posedge clk) begin
    if (reset) q <= '0;
    else if (enable) q <= q + WIDTH'(1);
  end
endmodule
"""

COUNTER_TB = """
module tb #(parameter WIDTH = 4);
  logic clk, reset, enable;
  logic [WIDTH-1:0] q;
  counter #(.WIDTH(WIDTH)) dut(.*);
  task automatic tick;
    #1; clk = 1; #1; clk = 0;
  endtask
  initial begin
    if (WIDTH != 3) $fatal(1, "testbench parameter mismatch");
    clk = 0; reset = 1; enable = 0;
    tick();
    if (q !== '0) $fatal(1, "reset mismatch");
    reset = 0; enable = 1;
    for (int i = 1; i <= 9; i++) begin
      tick();
      if (q !== WIDTH'(i % 8)) $fatal(1, "counter mismatch");
    end
    enable = 0;
    tick();
    if (q !== WIDTH'(1)) $fatal(1, "hold mismatch");
    $display("PASS");
    $finish;
  end
endmodule
"""

SAMPLES = (
    ("decoder", DECODER, DECODER_TB, ("8'b1 << a", "8'b1 >> a"), None),
    ("counter", COUNTER, COUNTER_TB, ("q + WIDTH'(1)", "q + WIDTH'(2)"), ["WIDTH=3"]),
)


def sample(root, name, rtl, bench, fault, parameters, *, bad=False):
    project = root / (name + ("-fault" if bad else ""))
    source = project.with_suffix(".sv")
    source.write_text(rtl.replace(*fault) if bad else rtl)
    testbench = root / f"tb_{name}.sv"
    testbench.write_text(bench)
    cli("init", str(project), "--kind", "rtl", "--top", name, "--rtl", str(source),
        "--testbench", str(testbench), "--testbench-top", "tb")
    with (project / "ecc-fe.toml").open("a", encoding="utf-8") as config:
        config.write("\n[handoff]\nrequire_strict = true\nrequire_standalone = true\n")
    options = ("--project", str(project), "--run-id", "check")
    run_args = ("run", *options, "--set", "testbench.strict=true",
                "--set", "testbench.pass_pattern=^PASS$")
    if parameters:
        run_args += ("--set", f"design.parameters={json.dumps(parameters)}")
    print(shlex.join(("ecc-fe", *run_args)), flush=True)
    records = cli(*run_args, fail="fault" if bad else "")
    sim = next(row for row in records if row.get("step") == "sim")
    report = Path(sim["report"]).with_name("cases.json")
    case, = json.loads(report.read_text())["cases"]
    assert case["ok"] is not bad, case
    handoff_args = ("handoff", *options, "--bundle")
    timing = None
    if parameters:
        timing = root / "counter-timing.toml"
        fixture = Path(__file__).with_name("riscv") / "ysyx-timing.toml"
        timing.write_text(fixture.read_text().replace("CLK_clock", "CLK_clk").replace("get_ports clock", "get_ports clk"))
        handoff_args += ("--sdc", str(timing))
    records = cli(*handoff_args, fail="fault" if bad else "")
    manifest = project / "handoff/check/handoff.json"
    if bad:
        assert records[0]["error"] == "handoff_not_ready" and not manifest.exists(), records
        assert any(f"{name} mismatch" in path.read_text() for path in
                   (project / "runs/check/sim_verilator").rglob("*.log")), report
        print(name, "fault blocked", flush=True)
        return None
    data = json.loads(manifest.read_text())
    assert data["flow"]["status"] == "complete" and data["standalone_check"]["status"] == "pass"
    design = data["design"]
    assert design["top"] == name and design["parameters"] == (parameters or [])
    expected_clock = ("clk", "detected") if parameters else (None, "none")
    assert (design["clock_port"], design["clock_port_source"]) == expected_clock, design
    assert case["design_parameters"] == {"applied": parameters or [], "not_applied": []}
    sdc = data["constraints"]["sdc"]
    if timing:
        assert not any(row.get("code", "").startswith("ecc_") for row in records), records
        assert (manifest.parent / sdc["path"]).read_bytes() == timing.read_bytes()
        assert sdc["sha256"] == hashlib.sha256(timing.read_bytes()).hexdigest()
    else:
        assert sdc is None
    entry, = data["rtl"]["files"]
    assert not data["rtl"]["headers"]
    content = (manifest.parent / entry["path"]).read_bytes()
    assert content == source.read_bytes()
    assert entry["sha256"] == hashlib.sha256(content).hexdigest()
    filelist = (manifest.parent / data["rtl"]["filelist"]).read_text()
    assert testbench.name not in filelist
    assert [line for line in filelist.splitlines() if line.startswith("-G")] == [
        f"-G{value}" for value in design["parameters"]
    ]
    assert "--no-check" in str(cli(*handoff_args, "--no-check", fail="strict")[0]["blockers"])
    assert not manifest.exists()
    cli(*handoff_args)
    print(name, "strict handoff accepted", manifest, flush=True)
    return manifest


def strict_inputs(root):
    project = root / "phase"
    source = root / "phase.sv"
    source.write_text(COUNTER.replace("clk", "phase"))
    bench = root / "phase_tb.sv"
    tb = COUNTER_TB.replace("clk", "phase")
    bench.write_text(tb)
    cli("init", str(project), "--kind", "rtl", "--top", "counter", "--rtl", str(source),
        "--testbench", str(bench), "--testbench-top", "tb")
    with (project / "ecc-fe.toml").open("a") as config:
        config.write("\n[handoff]\nrequire_strict = true\n")
    args = ("--project", str(project))
    settings = ("--set", "testbench.strict=true", "--set", "testbench.pass_pattern=^PASS$",
                "--set", 'design.parameters=["WIDTH=3"]')
    cli("run", *args, *settings)
    manifest = project / "handoff/default/handoff.json"
    for options, reason in [
        ((), "clock_port_unknown"), (("--clock", "enable"), "clock_port_mismatch"),
        (("--no-check",), "--no-check"),
    ]:
        result = cli("handoff", *args, *options, fail=reason)
        assert result[0]["error"] == "handoff_not_ready" and reason in str(result[0]["blockers"]), result
        assert not manifest.exists()
    cli("handoff", *args, "--allow-incomplete")
    assert json.loads(manifest.read_text())["flow"]["status"] == "incomplete"
    result = cli("handoff", *args, "--clock", "phase")[-1]
    assert result["status"] == "complete" and result["clock_port"] == "phase"

    bench.write_text(tb.replace(".WIDTH(WIDTH)", ".WIDTH(4)"))
    cli("run", *args, "--run-id", "conflict", *settings, fail="parameter_mismatch")
    report = project / "runs/conflict/sim_verilator/report/cases.json"
    case, = json.loads(report.read_text())["cases"]
    assert case["failure"]["kind"] == "parameter_mismatch", case
    blocked = cli("handoff", *args, "--run-id", "conflict", "--clock", "phase", fail="conflict")
    assert blocked[0]["error"] == "handoff_not_ready", blocked
    print("strict clock and parameter checks passed", flush=True)


def static_inputs(root, ecc):
    src, inc = root / "src", root / "inc"
    src.mkdir()
    inc.mkdir()
    (root / "design.f").write_text("+incdir+inc\n-f src/files.f\n")
    (src / "files.f").write_text("+define+MASK=1\nselect_bit.sv\n")
    (src / "select_bit.sv").write_text(
        '`define BODY "logic.svh"\n'
        "module select_bit #(parameter WIDTH=4)(input [WIDTH-1:0] a, output y); `include `BODY\n"
        "endmodule\n"
    )
    header = inc / "logic.svh"
    header.write_text("assign y = a[WIDTH-1] ^ `MASK;\n")
    (inc / "unused.svh").write_text("assign y = 0;\n")
    project = root / "static"
    cli("init", str(project), "--kind", "rtl", "--top", "select_bit", "--filelist", str(root / "design.f"))
    args = ("--project", str(project))
    cli("run", *args, "--set", 'design.parameters=["WIDTH=8"]')
    for mode, flags in (("reference", ()), ("bundle", ("--bundle",))):
        output = root / mode
        cli("handoff", *args, "--output", str(output), *flags)
        manifest = output / "handoff.json"
        data = json.loads(manifest.read_text())
        assert data["flow"]["status"] == "complete" and data["standalone_check"]["status"] == "pass"
        assert data["design"]["parameters"] == ["WIDTH=8"] and data["rtl"]["defines"] == ["MASK=1"]
        expected = "rtl/inc/logic.svh" if flags else str(header)
        assert [item["path"] for item in data["rtl"]["headers"]] == [expected], data["rtl"]
        if flags:
            assert list((output / "rtl").rglob("*.svh")) == [output / expected]
        if ecc:
            backend = root / f"backend-{mode}"
            subprocess.run([ecc, "init", backend.name, "--plain"], cwd=root, check=True)
            subprocess.run([ecc, "rtl", "import", "--project", backend, "--from-fe", manifest, "--plain"],
                           check=True)
            rtl = backend / "rtl"
            assert "-G WIDTH=8" in (rtl / "design.f").read_text().splitlines()
            subprocess.run([data["tools"]["slang"]["path"], "--top", "select_bit", "-F", "design.f",
                            "--include-deps", "deps.txt"], cwd=rtl, check=True)
            assert (rtl / "deps.txt").read_text().splitlines() == ["inc/logic.svh"]
        print(mode, "static macro include verified", manifest, flush=True)


def dual_clock_inputs(root, ecc):
    project = root / "dual_phase"
    source = project.with_suffix(".sv")
    source.write_text(
        "module dual_phase(input logic phase_a, phase_b, d, output logic qa, qb);\n"
        "  always_ff @(posedge phase_a) qa <= d;\n"
        "  always_ff @(posedge phase_b) qb <= d;\n"
        "endmodule\n"
    )
    cli("init", str(project), "--kind", "rtl", "--top", "dual_phase", "--rtl", str(source))
    args = ("--project", str(project))
    cli("run", *args)
    manifest = project / "handoff/default/handoff.json"
    for port, flags in (("phase_b", ("--bundle",)), ("absent_phase", ()), ("qb", ("--bundle",))):
        timing = root / f"dual-{port}.toml"
        clocks = ("create_clock -name A -period 10 [get_ports phase_a]\n"
                  f"create_clock -name B -period 4 [get_ports {port}]")
        timing.write_text(f"primary_clocks = {json.dumps(clocks)}\n"
                          'generated_clocks = ""\nclock_groups = ""\nio_constraints = ""\ntiming_exceptions = ""\n')
        records = cli("handoff", *args, "--clock", "phase_a", "--sdc", str(timing), *flags)
        assert records[-1]["status"] == "complete" and records[-1]["clock_port"] == "phase_a", records
        issues = [row for row in records if row.get("code", "").startswith("ecc_")]
        if port != "phase_b":
            assert [row["code"] for row in issues] == ["ecc_clock_port_invalid"], records
            assert issues[0]["severity"] == "warning" and port in str(issues[0]), issues
            continue
        assert not issues, records
        if ecc:
            backend = root / "backend-dual"
            subprocess.run([ecc, "init", backend.name, "--plain"], cwd=root, check=True)
            subprocess.run([ecc, "rtl", "import", "--project", backend, "--from-fe", manifest, "--plain"],
                           check=True)
            design = tomllib.loads((backend / "ecc.toml").read_text())["design"]
            assert design["clock_port"] == "phase_a"
            assert (backend / design["sdc"]).read_bytes() == timing.read_bytes()

    blocked = cli("handoff", *args, fail="clock_port_unknown")
    assert blocked[0]["error"] == "handoff_not_ready" and "clock_port_unknown" in str(blocked[0]["blockers"])
    assert not manifest.exists()
    print("dual clock targets and clockless handoff checked", flush=True)


def import_sample(ecc, root, manifest):
    data = json.loads(manifest.read_text())
    name = data["design"]["top"]
    backend = root / f"backend-{name}"
    subprocess.run([ecc, "init", backend.name, "--plain"], cwd=root, check=True)
    command = [ecc, "rtl", "import", "--project", backend, "--from-fe", manifest, "--plain"]
    result = subprocess.run(command, check=True, text=True, capture_output=True)
    print(result.stdout, end="", flush=True)
    design = tomllib.loads((backend / "ecc.toml").read_text())["design"]
    assert design["top"] == name and design["rtl"] == ["rtl/design.f"], design
    entry, = data["rtl"]["files"]
    original = manifest.parent / entry["path"]
    assert (backend / "rtl" / original.name).read_bytes() == original.read_bytes()
    assert design.get("clock_port") == data["design"]["clock_port"]
    filelist = (backend / "rtl/design.f").read_text().splitlines()
    assert [line for line in filelist if line.startswith("-G ")] == [
        f"-G {value}" for value in data["design"]["parameters"]
    ]
    sdc = data["constraints"]["sdc"]
    if sdc:
        assert (backend / design["sdc"]).read_bytes() == (manifest.parent / sdc["path"]).read_bytes()
        assert "frequency_mhz=100.0" in result.stdout, result
    else:
        assert "no_clock=true" in result.stdout and "sdc" not in design

    # Give the actual importer a copy with altered RTL, leaving the good export intact.
    tampered = root / f"tampered-{name}"
    shutil.copytree(manifest.parent, tampered)
    with (tampered / entry["path"]).open("ab") as stream:
        stream.write(b"\n")
    rejected = subprocess.run([*command[:-2], tampered / manifest.name, "--plain", "--force"],
                              text=True, capture_output=True)
    assert rejected.returncode != 0 and "error=fe_handoff_file_changed" in rejected.stdout, rejected
    assert (backend / "rtl" / original.name).read_bytes() == original.read_bytes()
    print(name, "ECC import accepted; changed RTL refused", backend, flush=True)

    if sdc:
        # Compare the warning with ECC's effective frequency, not the fallback
        # frequency stored in ecc.toml alongside the timing file.
        fast = root / "fast.toml"
        fast.write_text((manifest.parent / sdc["path"]).read_text().replace("-period 10 ", "-period 5 "))
        records = cli("handoff", "--project", str(root / name), "--run-id", "check",
                      "--sdc", str(fast), "--bundle", "--output", str(root / "fast"))
        issue, = (row for row in records if row.get("code") == "ecc_clock_mismatch")
        assert (issue["frequency_mhz"], issue["constrained_frequency_mhz"]) == (100, 200)
        imported = subprocess.run([*command[:-2], records[-1]["path"], "--plain", "--force"],
                                  check=True, text=True, capture_output=True)
        assert f"frequency_mhz={issue['constrained_frequency_mhz']}" in imported.stdout, imported
        print(name, "ECC effective frequency verified", imported.stdout, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("build/handoff-samples"))
    parser.add_argument("--ecc", type=Path, help="ECC executable supporting rtl import --from-fe")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without -O to keep validation enabled")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="run-", dir=output))
    os.environ["XDG_STATE_HOME"] = str(root / "state")
    print(root, flush=True)
    strict_inputs(root)
    static_inputs(root, args.ecc.resolve() if args.ecc else None)
    dual_clock_inputs(root, args.ecc.resolve() if args.ecc else None)
    for item in SAMPLES:
        manifest = sample(root, *item)
        sample(root, *item, bad=True)
        if args.ecc:
            import_sample(args.ecc.resolve(), root, manifest)


if __name__ == "__main__":
    main()
