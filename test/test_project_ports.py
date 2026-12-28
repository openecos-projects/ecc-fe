"""Opt-in SDC port inspection is independent from prepare and review artifacts."""

import json
from pathlib import Path

import pytest

from fecompiler.cli.project.inspect import inspect_project
from fecompiler.data.workspace import CreateWorkspaceData, create_workspace
from fecompiler.runtime.server import RuntimeServer
from fecompiler.runtime.workspace_api import WorkspaceRuntimeApi
from fecompiler.tools.common.process import ToolResult


def workspace(tmp_path, source, **options):
    root = tmp_path / "test workspace"
    create_workspace(CreateWorkspaceData(
        directory=str(root), frontend_design_kind="generic_rtl",
        parameters={"Top module": "dut", **options},
        **({"filelist": str(source)} if source.suffix == ".f" else {"rtl_list": [str(source)]}),
    ))
    return root


def request(root, **kwargs):
    return json.loads(RuntimeServer().dispatch(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "project.inspect",
        "params": {"directory": str(root), **kwargs},
    })))


def ast(command, *ports):
    output = Path(command[command.index("--ast-json") + 1])
    output.write_text(json.dumps({"design": {"members": [
        {"kind": "TypeAlias", "addr": 33, "target": {"kind": "PackedArrayType",
         "range": "[13:0]", "elementType": {"kind": "ScalarType"}}},
        {"kind": "Instance", "name": "dut", "body": {"members": [
            {"kind": "Port", "name": name, "direction": direction, "type": dtype}
            for name, direction, dtype in ports
        ]}},
    ]}}))
    return ToolResult(0, "")


def test_opt_in_first_run_uses_approved_inputs_and_overrides(tmp_path, monkeypatch):
    header = tmp_path / "include" / "defs.svh"
    header.parent.mkdir()
    header.write_text("`define BITS 14\n")
    src = tmp_path / "module one.sv"
    src.write_text('`include "defs.svh"\nmodule dut; endmodule\n')
    listing = tmp_path / "top.f"
    listing.write_text('+define+FLAG=1\n+incdir+include\n"module one.sv"\n')
    root = workspace(tmp_path, listing, design_parameters=["W=14"])
    snapshot = {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    seen = []

    def run(command, *, timeout, cwd):
        seen.append(cwd)
        assert 0 < timeout <= 15
        assert command[command.index("--top") + 1] == "dut"
        assert command[command.index("-G") + 1] == "W=14"
        assert [command[i+1] for i, a in enumerate(command) if a == "-D"] == ["SYNTHESIS", "FLAG=1"]
        assert command[-1] != str(src) and Path(command[-1]).read_bytes() == src.read_bytes()
        assert (Path(command[command.index("-I") + 1]) / "defs.svh").read_bytes() == header.read_bytes()
        scalar = {"kind": "ScalarType"}
        return ast(command, ("clk", "In", scalar), ("bus_clk", "In", scalar),
                   ("data", "Out", "33 bus_t"), ("enable", "InOut", scalar))

    monkeypatch.setattr("fecompiler.tools.slang.discovery.run_tool", run)
    normal = request(root, approved=[str(listing)])["result"]
    assert "ports" not in normal and "port_error" not in normal
    assert request(root, approved=[str(listing)], discover_ports=False)["result"] == normal
    approved = []
    for path in (listing, src, header):
        assert request(root, approved=approved, discover_ports=True)["result"] == {"requires_filelist": str(path)}
        assert not seen
        approved.append(str(path))
    result = request(root, approved=approved, discover_ports=True)["result"]
    assert result.pop("ports") == [
        {"name": "clk", "direction": "input", "width": 1},
        {"name": "bus_clk", "direction": "input", "width": 1},
        {"name": "data", "direction": "output", "width": 14},
        {"name": "enable", "direction": "inout", "width": 1},
    ]
    assert result == normal and len(seen) == 1 and not seen[0].exists()
    assert snapshot == {p: p.stat().st_mtime_ns for p in root.rglob("*")}


@pytest.mark.parametrize("flag", [None, 0, 1, "true"])
def test_only_boolean_is_accepted(tmp_path, flag):
    assert request(tmp_path, discover_ports=flag)["error"]["code"] == -32602


@pytest.mark.parametrize("mode", ["timeout", "error", "malformed", "unknown_width", "missing", "empty"])
def test_unavailable_ports_and_empty_distinguished(tmp_path, monkeypatch, mode):
    src = tmp_path / "dut.sv"
    src.write_text("module dut; endmodule\n")
    root = workspace(tmp_path, src)

    def run(command, **_):
        if mode == "timeout":
            return ToolResult(124, "", True)
        if mode == "error":
            return ToolResult(1, "source excerpt")
        if mode == "malformed":
            return ToolResult(0, "")
        if mode == "missing":
            raise FileNotFoundError("slang")
        if mode == "unknown_width":
            return ast(command, ("a", "In", {"kind": "ScalarType"}), ("y", "Out", {"kind": "Unknown"}))
        return ast(command)

    monkeypatch.setattr("fecompiler.tools.slang.discovery.run_tool", run)
    report = inspect_project(str(root), discover_ports=True)
    assert report["ports"] == [] and report["files"][0]["path"] == str(src)
    assert bool(report.get("port_error")) == (mode != "empty")
    assert "source excerpt" not in report.get("port_error", "")


def test_old_origin_and_links_require_canonical_approval(tmp_path, monkeypatch):
    src = tmp_path / "dut.v"
    src.write_text("module dut; endmodule\n")
    root = workspace(tmp_path, src)
    param_file = root / "home/parameters.json"
    params = json.loads(param_file.read_bytes())
    del params["input_filelist"]
    params["origin_verilog"] = "rtl/dut.v"
    param_file.write_text(json.dumps(params))
    payload = dict(directory=str(root), approved=[str(root / "rtl/dut.v")], discover_ports=True)
    rpc = WorkspaceRuntimeApi()
    assert rpc.project_inspect(payload) == {"requires_filelist": str(src)}
    payload["approved"].append(str(src))
    monkeypatch.setattr("fecompiler.tools.slang.discovery.run_tool", lambda command, **_: ast(command))
    assert rpc.project_inspect(payload)["ports"] == []
    assert "port_error" not in rpc.project_inspect(payload)


@pytest.mark.parametrize("directive", ['`include `FILENAME', '`include "/external/data.svh"'])
def test_unsafe_includes_never_reach_tool(tmp_path, monkeypatch, directive):
    src = tmp_path / "dut.sv"
    src.write_text(directive + "\nmodule dut; endmodule\n")
    root = workspace(tmp_path, src)
    monkeypatch.setattr("fecompiler.tools.slang.discovery.run_tool", lambda *a, **kw: pytest.fail("unexpected Slang"))
    report = inspect_project(str(root), approved={str(src)}, discover_ports=True)
    assert report["ports"] == [] and "relative includes" in report["port_error"]


def test_explicit_multi_clock_refuses_single_clock_constraints(tmp_path, monkeypatch):
    src = tmp_path / "dut.sv"
    src.write_text("module dut; endmodule\n")
    root = workspace(tmp_path, src)

    def run(command, **_):
        members = []
        for index, name in enumerate(("clk_a", "clk_b")):
            symbol = f"{index} {name}"
            members.append({
                "kind": "Port", "direction": "In", "type": {"kind": "ScalarType"},
                "name": name, "internalSymbol": symbol,
            })
            members.append({"kind": "ProceduralBlock", "body": {"timing": {
                "kind": "SignalEvent", "edge": "PosEdge",
                "expr": {"kind": "NamedValue", "symbol": symbol},
            }}})
        root = {"kind": "Instance", "name": "dut", "body": {"members": members}}
        Path(command[command.index("--ast-json") + 1]).write_text(json.dumps({"design": {"members": [root]}}))
        return ToolResult(0, "")

    monkeypatch.setattr("fecompiler.tools.slang.discovery.run_tool", run)
    report = inspect_project(str(root), discover_ports=True)
    assert report["ports"] == []
    assert report["port_error"] == "Multiple clocks detected: clk_a, clk_b. Use custom SDC constraints."


def test_legacy_local_origin_without_list_or_paths(tmp_path, monkeypatch):
    src = tmp_path / "old.v"
    src.write_text("module dut; endmodule\n")
    root = tmp_path / "old"
    create_workspace(CreateWorkspaceData(
        directory=str(root), frontend_design_kind="generic_rtl",
        parameters={"Top module": "dut"}, origin_verilog=str(src),
    ))
    src.unlink()
    monkeypatch.setattr("fecompiler.tools.slang.discovery.run_tool", lambda command, **_: ast(command))
    report = request(root, discover_ports=True)["result"]
    assert report["ports"] == [] and "port_error" not in report
    assert report["files"][0]["path"] == str(root / "origin/old.v")
