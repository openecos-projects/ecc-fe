"""Compare a Studio workspace run with direct CLI replay, including failure logs."""

import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

from fecompiler.runtime.transport import ContentLengthDecoder, encode_content_length_frame


def inputs(root):
    (root / "counter.sv").write_text("""module counter #(parameter WIDTH=4)
    (input logic [WIDTH-1:0] a, output logic [WIDTH-1:0] y);
  assign y = a + 1;
endmodule
""")
    (root / "inc").mkdir()
    (root / "inc/expected.svh").write_text("`define EXPECTED 18\n")
    (root / "tb.sv").write_text("""`include "expected.svh"
module tb #(parameter WIDTH=4);
  logic [WIDTH-1:0] a,y;
  counter #(.WIDTH(WIDTH)) dut(.*);
  int seed;
  initial begin
    if (!$value$plusargs("seed=%d",seed)) $fatal(1, "no seed");
    a = 17;
    #1;
    if (WIDTH != 8 || y != `EXPECTED) $fatal(1, "wrong width or result");
    if ($test$plusargs("hang")) forever #1 a = ~a;
    if (!$test$plusargs("silent")) $display("PASS width=%0d seed=%0d",WIDTH,seed);
    $finish;
  end
endmodule
""")
    (root / "bad.sv").write_text("""module tb #(parameter WIDTH=4);
  import "DPI-C" function void missing_dependency(input int y);
  logic [WIDTH-1:0] a,y;
  counter #(.WIDTH(WIDTH)) dut(.*);
  initial begin
    a = 17;
    #1;
    missing_dependency(int'(y));
    $finish;
  end
endmodule
""")
    base = dict(top="tb", files=["tb.sv", "inc/expected.svh"], pass_pattern="^PASS")
    cases = [dict(base, name="ok", seeds=[17, 19])]
    for name in ("hang", "silent", "compile"):
        files = ["bad.sv"] if name == "compile" else base["files"]
        cases.append(dict(base, name=name, files=files, seeds=[23], plusargs=["+" + name]))
    suite = root / "suite.json"
    suite.write_text(json.dumps(dict(cases=cases)))
    return {
        "directory": str(root / "studio"), "designTool": "frontend", "frontend_design_kind": "generic_rtl",
        "rtl_list": [str(root / "counter.sv")], "filelist": "", "origin_verilog": "",
        "parameters": {
            "Design Tool": "frontend", "Design": "counter", "Top module": "counter", "Clock": "",
            "Frequency max [MHz]": 100, "frontend_design_kind": "generic_rtl", "testbench_suite": str(suite),
            "testbench_strict": True, "design_parameters": ["WIDTH=8"],
        },
    }


def studio(root):
    # A fresh stdio server assigns workspace-1 to its first session.
    session = dict(workspace_id="workspace-1")
    requests = [
        ("rpc.hello", {"version": 1}), ("workspace.create", inputs(root)), ("flow.run", session),
        ("workspace.info", dict(session, step="sim", info_id="frontend_detail")), ("rpc.shutdown", {}),
    ]
    payload = b"".join(encode_content_length_frame(json.dumps(
        dict(jsonrpc="2.0", id=i, method=m, params=p)
    )) for i, (m, p) in enumerate(requests))
    run = subprocess.run(["ecc-fe", "rpc", "serve", "--stdio"], input=payload,
                         capture_output=True, timeout=240, check=True)
    frames = [json.loads(raw) for raw in ContentLengthDecoder().feed(run.stdout)]
    responses = {f["id"]: f for f in frames if "id" in f}
    (root / "responses.json").write_text(json.dumps(responses, indent=2))
    assert responses[1]["result"]["workspaceId"] == session["workspace_id"]
    assert responses[2]["error"]["message"] == "command_failed"
    return responses[3]["result"]["info"]


def check(cases):
    expected = [
        ("ok", 17, "passed", None), ("ok", 19, "passed", None),
        ("hang", 23, "timeout", "timeout"), ("silent", 23, "unverified", "pass_pattern_missing"),
        ("compile", 23, "tool_error", "compile"),
    ]
    for case, (name, seed, status, failure) in zip(cases, expected, strict=True):
        assert case["name"] == f"{name}[seed={seed}]" and case["seed"] == seed
        assert case["status"] == status and case["ok"] == (failure is None), case
        assert (case.get("failure") or {}).get("kind") == failure, case
        assert case["design_parameters"] == {"applied": ["WIDTH=8"], "not_applied": []}
        assert case["parameter_check"]["status"] == "matched"
        log = Path(case["log"]).read_text()
        marker = {"compile": "missing_dependency", "hang": "did not finish",
                  "silent": "does not match", "ok": f"PASS width=8 seed={seed}"}[name]
        assert marker in log and Path(case["compile_log"]).is_file(), log[-500:]
        print(case["name"], status, failure or "", flush=True)


def main():
    if not __debug__:
        raise RuntimeError("Run without -O to keep validation enabled")
    os.environ["ECOS_FE_TIMEOUT_SIM_CASE"] = "1"
    root = Path(tempfile.mkdtemp(prefix="rtl suite "))
    print(root, flush=True)
    info = studio(root)
    report = root / "studio/sim_verilator/report/cases.json"
    original = json.loads(report.read_text())["cases"]
    check(info["cases"])
    for case, raw in zip(info["cases"], original, strict=True):
        assert all(case.get(k) == raw.get(k) for k in ("name", "seed", "status", "failure", "log", "compile_log"))
    command = shlex.split(info["sim"]["replay_cmd"])
    assert command == ["ecc-fe", "run", "--workspace", str(root / "studio"), "--only", "sim", "--force"]
    run = subprocess.run(command, capture_output=True, timeout=240)
    assert run.returncode != 0
    replay = json.loads(report.read_text())["cases"]
    check(replay)
    for case, raw in zip(replay, original, strict=True):
        assert case["log"] != raw["log"] and Path(raw["log"]).is_file()
    print("Studio RPC and CLI replay matched", flush=True)


if __name__ == "__main__":
    main()
