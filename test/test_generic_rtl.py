"""An RTL design that is not a CPU: project creation and the commands around it."""

from __future__ import annotations

import json
import shutil
import tomllib
from pathlib import Path

import pytest

from fecompiler.cli import main as cli_main
from fecompiler.cli.project.relocate import relocate_project
from fecompiler.tools.common.process import ToolResult
from fecompiler.tools.common.rtl_ownership import classify_rtl_source, rtl_source_ownership
from fecompiler.tools.review.structural_probe import _design_wording
from fecompiler.tools.verilator.lint import build_lint_summary

_COUNTER = """`include "defs.svh"
module counter(input clk, input [`WIDTH-1:0] d, output logic [`WIDTH-1:0] q);
  always_ff @(posedge clk) q <= d;
endmodule
"""


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path) -> None:
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)


@pytest.fixture
def rtl(tmp_path) -> Path:
    root = tmp_path / "rtl"
    (root / "inc").mkdir(parents=True)
    (root / "inc" / "defs.svh").write_text("`define WIDTH 8\n", encoding="utf-8")
    (root / "counter.sv").write_text(_COUNTER, encoding="utf-8")
    (root / "extra.v").write_text("module extra; endmodule\n", encoding="utf-8")
    (root / "design.f").write_text("counter.sv extra.v\n+incdir+inc\n", encoding="utf-8")
    return root


def _call(capsys, *args: str) -> tuple[int, list[dict[str, object]]]:
    exit_code = cli_main.run([*args, "--json"])
    return exit_code, json.loads(capsys.readouterr().out)["records"]


@pytest.fixture
def project(tmp_path, rtl, capsys) -> Path:
    directory = tmp_path / "project"
    exit_code, records = _call(
        capsys, "init", str(directory), "--top", "counter", "--filelist", str(rtl / "design.f")
    )
    assert exit_code == 0, records
    return directory


def _flow_steps(workspace: Path) -> list[str]:
    flow = json.loads((workspace / "home" / "flow.json").read_text(encoding="utf-8"))
    return [step["name"] for step in flow["steps"]]


# --- init -----------------------------------------------------------------


def test_filelist_alone_creates_an_rtl_project(project, rtl) -> None:
    template = project / ".ecc-fe" / "template"
    parameters = json.loads((template / "home" / "parameters.json").read_text())
    config = tomllib.loads((project / "ecc-fe.toml").read_text(encoding="utf-8"))

    assert _flow_steps(template) == ["prepare", "review", "elab", "lint"]
    assert parameters["frontend_design_kind"] == "generic_rtl"
    assert parameters["Top module"] == "counter"
    # The filelist is used where it is, so edits are seen by the next run.
    assert parameters["input_filelist"] == str(rtl / "design.f")
    assert config["design"]["kind"] == "rtl"
    assert config["frontend"] == {}


def test_repeated_rtl_files_create_an_rtl_project(tmp_path, rtl, capsys) -> None:
    directory = tmp_path / "from-files"

    exit_code, records = _call(
        capsys,
        "init", str(directory), "--kind", "rtl", "--top", "counter",
        "--rtl", str(rtl / "counter.sv"), "--rtl", str(rtl / "extra.v"),
    )

    assert exit_code == 0
    assert records[0]["design_kind"] == "rtl"
    template = directory / ".ecc-fe" / "template"
    generated = (template / "origin" / ".rtl_sources.f").read_text(encoding="utf-8")
    assert str(rtl / "counter.sv") in generated and str(rtl / "extra.v") in generated


def test_cpu_projects_are_unchanged(tmp_path, capsys) -> None:
    directory = tmp_path / "cpu"

    exit_code, records = _call(capsys, "init", str(directory))

    assert exit_code == 0
    assert records[0]["design_kind"] == "cpu"
    assert _flow_steps(directory / ".ecc-fe" / "template")[-1] == "sim"
    config = tomllib.loads((directory / "ecc-fe.toml").read_text(encoding="utf-8"))
    assert config["design"]["kind"] == "cpu"


@pytest.mark.parametrize(
    ("options", "error"),
    [
        (["--kind", "rtl"], "init_input_required"),
        (["--kind", "rtl", "--rtl", "RTL/counter.sv", "--filelist", "RTL/design.f"], "init_input_required"),
        (["--filelist", "RTL/design.f", "--core-id", "picorv32"], "init_option_conflict"),
        (["--kind", "rtl", "--rtl", "RTL/counter.sv", "--cpu-top-module", "x"], "init_option_conflict"),
        (["--kind", "cpu", "--filelist", "RTL/design.f"], "init_option_conflict"),
        (["--kind", "cpu", "--rtl", "RTL/counter.sv", "--rtl", "RTL/extra.v"], "init_option_conflict"),
        (["--kind", "cpu", "--clock", "clk"], "init_option_conflict"),
        (["--auto", "--kind", "cpu"], "init_option_conflict"),
        (["--auto", "--core-id", "picorv32"], "init_option_conflict"),
        (["--auto"], "init_input_required"),
        (["--kind", "soc", "--rtl", "RTL/counter.sv"], "invalid_kind"),
    ],
)
def test_init_usage_errors(tmp_path, rtl, capsys, options, error) -> None:
    directory = tmp_path / "bad"
    options = [option.replace("RTL", str(rtl)) for option in options]

    exit_code, records = _call(capsys, "init", str(directory), "--top", "counter", *options)

    assert exit_code == 2
    assert records[0]["error"] == error
    assert not directory.exists()


@pytest.mark.parametrize(
    ("top", "source", "code"),
    [
        ("nosuch", "design.f", "top_module_not_found"),
        ("counter", "absent.f", "filelist_not_found"),
    ],
)
def test_init_checks_the_design_before_creating_anything(
    tmp_path, rtl, capsys, top, source, code
) -> None:
    directory = tmp_path / "bad"

    exit_code, records = _call(
        capsys, "init", str(directory), "--top", top, "--filelist", str(rtl / source)
    )

    assert exit_code == 1
    assert records[0]["error"] == "init_failed"
    assert records[1]["kind"] == "init_issue"
    assert records[1]["code"] == code
    assert not directory.exists()


def test_init_reports_a_listed_file_that_is_missing(tmp_path, rtl, capsys) -> None:
    (rtl / "design.f").write_text("counter.sv gone.sv\n", encoding="utf-8")

    exit_code, records = _call(
        capsys, "init", str(tmp_path / "bad"), "--top", "counter", "--filelist", str(rtl / "design.f")
    )

    assert exit_code == 1
    assert records[1]["code"] == "rtl_file_not_found"
    assert str(rtl / "gone.sv") in records[1]["message"]


def _init_rtl(capsys, directory: Path, ports: str, *options: str):
    source = directory.parent / "top.sv"
    source.write_text(f"module top({ports}); endmodule\n", encoding="utf-8")
    return _call(
        capsys, "init", str(directory), "--kind", "rtl", "--top", "top", "--rtl", str(source), *options
    )


def test_the_clock_is_named_at_init(tmp_path, rtl, capsys) -> None:
    directory = tmp_path / "named"

    exit_code, records = _call(
        capsys, "init", str(directory), "--top", "counter",
        "--filelist", str(rtl / "design.f"), "--clock", "clk",
    )

    assert exit_code == 0
    assert [record["kind"] for record in records] == ["project_init"]
    template = directory / ".ecc-fe" / "template"
    assert json.loads((template / "home" / "parameters.json").read_text())["Clock"] == "clk"
    config = tomllib.loads((directory / "ecc-fe.toml").read_text(encoding="utf-8"))
    assert config["design"]["clock_port"] == "clk"


def test_clock_selection_uses_the_elaboration_branch(tmp_path, capsys):
    source = tmp_path / "top.sv"
    source.write_text(
        "module top(input d,\n"
        "`ifdef SYNTHESIS\ninput phase,\n`else\ninput sim_only,\n`endif\n"
        "output q); assign q = d; endmodule\n"
    )
    options = ("--kind", "rtl", "--rtl", str(source), "--top", "top", "--clock")
    assert _call(capsys, "init", str(tmp_path / "real"), *options, "phase")[0] == 0
    code, records = _call(capsys, "init", str(tmp_path / "hidden"), *options, "sim_only")
    assert code == 1 and records[1]["code"] == "clock_port_not_found"


def test_a_design_without_a_clock_is_created_with_a_warning(tmp_path, capsys) -> None:
    exit_code, records = _init_rtl(
        capsys, tmp_path / "dec", "input [2:0] a, input en, output [7:0] y"
    )

    assert exit_code == 0
    assert (records[0]["kind"], records[0]["severity"], records[0]["code"]) == (
        "init_issue", "warning", "no_clock_port",
    )
    assert "(inputs: a, en)" in records[0]["message"]
    assert records[-1]["kind"] == "project_init"


def test_an_input_that_may_be_a_clock_leaves_the_clock_open(tmp_path, capsys) -> None:
    exit_code, records = _init_rtl(capsys, tmp_path / "open", "input wb_clk_i, input d, output q")

    assert exit_code == 0
    assert records[0]["code"] == "clock_port_unknown"
    assert "wb_clk_i" in records[0]["message"]


@pytest.mark.parametrize(
    ("ports", "options", "code"),
    [
        ("input clk, input d", ["--clock", "clk_x"], "clock_port_not_found"),
        ("input clk, input clock, input d", [], "clock_port_ambiguous"),
    ],
)
def test_init_refuses_a_clock_it_cannot_take(tmp_path, capsys, ports, options, code) -> None:
    directory = tmp_path / "bad"

    exit_code, records = _init_rtl(capsys, directory, ports, *options)

    assert exit_code == 1
    assert records[0]["error"] == "init_failed"
    assert (records[1]["code"], records[1]["field"]) == (code, "clock")
    assert not directory.exists()


def test_failed_cpu_init_from_rtl_points_at_kind_rtl(tmp_path, rtl, capsys) -> None:
    exit_code, records = _call(
        capsys, "init", str(tmp_path / "bad"), "--top", "counter", "--rtl", str(rtl / "counter.sv")
    )

    assert exit_code == 1
    assert records[0]["error"] == "init_failed"
    assert "--kind rtl" in records[0]["hint"]


# --- automatic interface discovery ----------------------------------------


def _slang_root(name, *members):
    return {"name": name, "kind": "Instance", "body": {"members": list(members)}}


def _port(name, direction="In", dtype=None):
    return {"kind": "Port", "name": name, "direction": direction,
            "type": dtype or {"kind": "ScalarType"}}


def _slang_output(monkeypatch, *roots):
    commands = []

    def run(command, *, timeout):
        commands.append(command)
        target = Path(command[command.index("--ast-json") + 1])
        target.write_text(json.dumps({"design": {"members": [
            {"kind": "CompilationUnit"}, *roots
        ]}}))
        return ToolResult(0, "")

    monkeypatch.setattr("fecompiler.tools.slang.discovery.run_tool", run)
    return commands


def test_auto_uses_elaborated_ports_and_project_inputs(tmp_path, rtl, capsys, monkeypatch):
    design = rtl / "auto.f"
    design.write_text("+define+USE_REG\n+incdir+inc\ncounter.sv\n")
    vector = {"kind": "PackedArrayType", "range": "[0:7]", "elementType": {"kind": "ScalarType"}}
    commands = _slang_output(monkeypatch, _slang_root(
        "counter", _port("clk"), _port("d", dtype=vector), _port("q", "Out", vector),
        {"kind": "Parameter", "name": "WIDTH", "value": "8", "isLocal": False},
        {"kind": "Parameter", "name": "DEPTH", "value": "2", "isLocal": True},
    ))
    project = tmp_path / "auto project"
    code, records = _call(capsys, "init", str(project), "--auto", "--filelist", str(design))
    assert code == 0, records
    interface, created = records
    assert created["design_kind"] == "rtl"
    assert interface["kind"] == "rtl_interface"
    assert interface["top_source"] == "slang"
    assert interface["parameters"] == {"WIDTH": "8"}
    assert interface["ports"][-1] == {"name": "q", "direction": "output", "width": 8}
    assert interface["clock_source"] == "inferred"
    config = tomllib.loads((project / "ecc-fe.toml").read_text())["design"]
    assert (config["top"], config["clock_port"]) == ("counter", "clk")
    assert _flow_steps(project / ".ecc-fe" / "template")[-1] == "lint"
    command, = commands
    assert "--top" not in command
    assert {"SYNTHESIS", "USE_REG", str(rtl / "inc"), str(rtl / "counter.sv")} <= set(command)
    assert not Path(command[command.index("--ast-json") + 1]).exists()


def test_auto_explicit_selection_and_reset_hints(tmp_path, rtl, capsys, monkeypatch):
    commands = _slang_output(monkeypatch, _slang_root(
        "counter", _port("clk"), _port("dst_clk"), _port("rst_n"), _port("reset", "Out")
    ))
    code, records = _call(
        capsys, "init", "--workspace", str(tmp_path / "work"), "--auto",
        "--rtl", str(rtl / "counter.sv"), "--rtl", str(rtl / "extra.v"),
        "--clock", "dst_clk", "--top", "counter",
    )
    assert code == 0, records
    interface = records[0]
    assert interface["top_source"] == interface["clock_source"] == "explicit"
    assert interface["clock"] == "dst_clk"
    assert interface["clock_candidates"] == ["clk", "dst_clk"]
    assert interface["reset_candidates"] == ["rst_n"]
    assert commands[0][commands[0].index("--top") + 1] == "counter"
    assert str(rtl / "extra.v") in commands[0]


def test_auto_no_clock_and_unknown_width(tmp_path, capsys, monkeypatch):
    source = tmp_path / "with space.sv"
    source.write_text("module mux(input a, output b); assign b=a; endmodule")
    _slang_output(monkeypatch, _slang_root(
        "mux", _port("a"), _port("b", "Out", {"kind": "TypeAlias"})
    ))
    code, records = _call(capsys, "init", str(tmp_path / "demo"), "--auto", "--rtl", str(source))
    assert code == 0, records
    assert records[0]["clock"] is None
    assert records[0]["ports"][-1]["width"] is None
    assert records[1]["code"] == "no_clock_port"


@pytest.mark.parametrize("source", ["loop", "variable", "multiple", "gated", "bus"])
def test_ambiguous_internal_edges_only_block_generated_stimulus(source):
    from fecompiler.tools.slang.discovery import DiscoveryError, _interface

    clk = {**_port("clk"), "internalSymbol": "1 clk"}
    signal = {"kind": "NamedValue", "symbol": "2 c"}
    driver = {"kind": "NamedValue", "symbol": "1 clk"}
    if source == "loop":
        driver = signal
    if source == "gated":
        driver = {"kind": "BinaryOp", "op": "BinaryAnd"}
    if source == "bus":
        driver["type"] = {"kind": "PredefinedIntegerType", "name": "int"}
    wire = {"kind": "Variable" if source == "variable" else "Net",
            "addr": 2, "name": "c", "initializer": driver}
    extra = [{"kind": "ContinuousAssign", "assignment": {"left": signal, "right": driver}}]
    event = {"kind": "ProceduralBlock", "body": {"timing": {"edge": "PosEdge", "expr": signal}}}
    root = _slang_root("top", clk, wire, event, *(extra if source == "multiple" else []))
    tree = {"design": {"members": [root]}}
    assert _interface(tree, "top", None)["clock"] == "clk"
    with pytest.raises(DiscoveryError, match="Supply a testbench"):
        _interface(tree, "top", "clk", simulation=True)


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("guard", ["direct", "negative", "comparison"])
def test_reset_role_follows_child_connections_and_wrapped_events(nested, guard):
    from fecompiler.tools.slang.discovery import DiscoveryError, _interface

    def port(name):
        return {**_port(name), "internalSymbol": name}

    def value(name):
        return {"kind": "NamedValue", "symbol": name}

    test = value("clear")
    if guard == "negative":
        test = {"kind": "UnaryOp", "op": "LogicalNot", "operand": test}
    elif guard == "comparison":
        test = {"kind": "BinaryOp", "op": "Equality", "left": test, "right": {"constant": "1'b0"}}
    events = [
        {"edge": "PosEdge" if guard == "direct" else "NegEdge", "expr": value("clear")},
        {"edge": "PosEdge", "expr": value("sample")},
    ]
    branch = {"kind": "Conditional", "conditions": [{"expr": test}]}
    body = {"kind": "Timed", "timing": {"events": events}, "stmt": {"kind": "Block", "body": branch}}
    if nested:
        body = {"kind": "Block", "body": {"kind": "List", "list": [{"kind": "Empty"}, body]}}
    child = _slang_root("child", port("sample"), port("clear"), {"kind": "ProceduralBlock", "body": body})
    child["body"]["addr"] = 123
    child["connections"] = [
        {"port": {"name": "sample"}, "expr": value("phase")},
        {"port": {"name": "clear"}, "expr": {"kind": "UnaryOp", "op": "BitwiseNot", "operand": value("wipe")}},
    ]
    root = _slang_root("top", port("phase"), port("wipe"), port("d"), child)
    tree = {"design": {"members": [root]}}
    with pytest.raises(DiscoveryError, match="clockless"):
        _interface(tree, "top", None, verify_clock=True)
    for wrong in ("wipe", "d"):
        with pytest.raises(DiscoveryError, match="does not match"):
            _interface(tree, "top", wrong, verify_clock=True)
    found = _interface(tree, "top", "phase", verify_clock=True, simulation=True)
    assert found["reset_candidates"] == ["wipe"]
    assert found["edges"]["wipe"] == ["negedge" if guard == "direct" else "posedge"]
    # A second use as an independent clock must not disappear with the reset.
    root["body"]["members"].append({"kind": "ProceduralBlock", "body": {
        "timing": {"edge": "PosEdge", "expr": value("wipe")},
    }})
    assert _interface(tree, "top", "wipe", verify_clock=True)["clock"] == "wipe"


def test_single_event_clock_takes_precedence_over_reset_name():
    from fecompiler.tools.slang.discovery import _interface

    ports = [{**_port(name), "internalSymbol": name} for name in ("clk", "reset_clk")]
    blocks = [{"kind": "ProceduralBlock", "body": {"timing": {
        "edge": "PosEdge", "expr": {"kind": "NamedValue", "symbol": p["name"]},
    }}} for p in ports]
    tree = {"design": {"members": [_slang_root("top", *ports, *blocks)]}}
    result = _interface(tree, "top", "reset_clk", verify_clock=True)
    assert result["clock_candidates"] == ["clk", "reset_clk"]
    assert result["reset_candidates"] == []


def test_auto_empty_module_has_no_members_in_slang_json(tmp_path, capsys, monkeypatch):
    source = tmp_path / "empty.sv"
    source.write_text("module empty; endmodule")
    _slang_output(monkeypatch, {"kind": "Instance", "name": "empty", "body": {"kind": "InstanceBody"}})
    code, records = _call(capsys, "init", str(tmp_path / "empty"), "--auto", "--rtl", str(source))
    assert code == 0, records
    assert records[0]["ports"] == [] and records[0]["parameters"] == {}


@pytest.mark.parametrize(("roots", "args", "expected"), [
    ([], [], "top_module_not_found"),
    ([_slang_root("top"), _slang_root("extra")], [], "top_module_ambiguous"),
    ([_slang_root("counter", _port("src_clk"), _port("dst_clk"))], [], "clock_port_ambiguous"),
    ([_slang_root("counter", _port("clk", "Out"))], ["--clock", "clk"], "clock_port_not_found"),
    ([_slang_root("counter", _port("clk", dtype={
        "kind": "PackedArrayType", "range": "[1:0]", "elementType": {"kind": "ScalarType"},
    }))], [], "clock_width_unknown"),
    ([_slang_root("counter", {**_port("tick"), "internalSymbol": "123 tick"}, {
        "kind": "ProceduralBlock", "body": {"timing": {
            "kind": "SignalEvent", "edge": "PosEdge",
            "expr": {"kind": "NamedValue", "symbol": "123 tick"},
        }},
    })], [], "clock_port_unknown"),
    ([{"kind": "Instance", "name": "top"}], [], "invalid_slang_ast"),
])
def test_auto_refuses_uncertain_inputs(tmp_path, rtl, capsys, monkeypatch, roots, args, expected):
    _slang_output(monkeypatch, *roots)
    project = tmp_path / "bad"
    code, records = _call(capsys, "init", str(project), "--auto", "--filelist", str(rtl / "design.f"), *args)
    assert code == 1 and records[1]["code"] == expected
    assert not project.exists()


@pytest.mark.parametrize(("failure", "expected"), [
    (FileNotFoundError("slang"), "slang_unavailable"),
    (ToolResult(124, "", True), "discovery_timeout"),
    (ToolResult(1, "unknown module"), "discovery_failed"),
    (ToolResult(0, ""), "invalid_slang_ast"),
])
def test_auto_tool_failure(tmp_path, rtl, capsys, monkeypatch, failure, expected):
    def fail(command, *, timeout):
        if isinstance(failure, OSError):
            raise failure
        return failure

    monkeypatch.setattr("fecompiler.tools.slang.discovery.run_tool", fail)
    project = tmp_path / "bad"
    code, records = _call(capsys, "init", str(project), "--auto", "--rtl", str(rtl / "counter.sv"))
    assert code == 1 and records[1]["code"] == expected
    assert not project.exists()


# --- commands follow the design's flow --------------------------------------


def test_check_asks_only_for_the_tools_the_flow_uses(project, capsys) -> None:
    _, records = _call(capsys, "check", "--project", str(project))

    checks = {record.get("check") for record in records}
    assert {"slang", "verilator", "yosys"} <= checks
    assert not checks & {"cxx", "make", "riscv"}


def test_cpu_project_check_still_asks_for_the_simulation_tools(tmp_path, capsys) -> None:
    directory = tmp_path / "cpu"
    assert _call(capsys, "init", str(directory))[0] == 0

    _, records = _call(capsys, "check", "--project", str(directory))

    assert {"cxx", "make", "riscv"} <= {record.get("check") for record in records}


def test_parameters_of_absent_steps_are_hidden_and_refused(project, capsys) -> None:
    _, listed = _call(capsys, "param", "list", "--all", "--project", str(project))
    names = [record["param"] for record in listed]
    assert "design.frequency_mhz" in names and "lint.profile" in names
    assert not [name for name in names if name.startswith("sim.")]

    for command in (("show", "sim.compile_preset"), ("set", "sim.compile_preset", "speed")):
        exit_code, records = _call(capsys, "param", *command, "--project", str(project))
        assert exit_code == 2
        assert records[0]["error"] == "parameter_not_applicable"
    config = tomllib.loads((project / "ecc-fe.toml").read_text(encoding="utf-8"))
    assert config["params"] == {}
    assert not [name for name in config["defaults"] if name.startswith("sim.")]


@pytest.mark.parametrize("selector", [["--only", "sim"], ["--to", "sim"], ["--from", "sim"]])
def test_selecting_a_step_the_flow_lacks_is_a_usage_error(project, capsys, selector) -> None:
    exit_code, records = _call(capsys, "run", "--project", str(project), *selector)

    assert exit_code == 2
    assert records[0]["error"] == "step_not_in_flow"
    assert records[0]["expected"] == ["prepare", "review", "elab", "lint"]
    assert not (project / "runs" / "default").exists()


# --- reports ----------------------------------------------------------------


def test_design_headers_belong_to_the_design(tmp_path, rtl) -> None:
    manifest = tmp_path / "prepared_inputs.json"
    manifest.write_text(
        json.dumps({"header_files": [], "incdirs": [str(rtl / "inc")], "rtl_files": []}),
        encoding="utf-8",
    )
    workspace = {
        "frontend_design_kind": "generic_rtl",
        "input_filelist": str(rtl / "design.f"),
        "prepared_manifest": str(manifest),
    }
    outside = tmp_path / "vendor" / "lib.svh"

    assert classify_rtl_source(rtl / "inc" / "defs.svh", workspace=workspace) == "design"
    assert classify_rtl_source(rtl / "local.vh", workspace=workspace) == "design"
    assert classify_rtl_source(outside, workspace=workspace) == "unknown"
    # A CPU workspace keeps its own rules.
    assert classify_rtl_source(rtl / "inc" / "defs.svh", workspace={}) == "unknown"


def test_lint_baseline_covers_implicit_design_dependencies(project, capsys, rtl, tmp_path) -> None:
    common = tmp_path / "common"
    library = tmp_path / "lib"
    common.mkdir()
    library.mkdir()
    (rtl / "design.f").write_text("-y ../lib +libext+.rtl\ncounter.sv\n")
    (rtl / "counter.sv").write_text('module counter; `include "../common/a.svh"\ncell1 u(); endmodule\n')
    (common / "a.svh").write_text('`include "b.svh"\n')
    (common / "b.svh").write_text("wire x;\n")
    (library / "cell1.rtl").write_text('module cell1; `include "../common/c.svh"\nendmodule\n')
    (common / "c.svh").write_text("wire y;\n")
    (common / "unrelated.svh").touch()
    code, records = _call(capsys, "run", "--project", str(project), "--to", "prepare")
    assert code == 0, records
    manifest = project / "runs/default/prepare_fe/output/prepared_inputs.json"
    files = json.loads(manifest.read_text())["rtl_files"]
    assert files == [str(rtl / "counter.sv")]
    baseline = project / "baseline.json"
    baseline.write_text(json.dumps({"schema_version": 2, "tool": "verilator", "top_module": "counter", "entries": []}))
    workspace = {
        "frontend_design_kind": "generic_rtl", "input_filelist": str(rtl / "design.f"),
        "prepared_manifest": str(manifest), "lint_baseline": str(baseline), "top_module": "counter",
    }
    assert rtl_source_ownership(workspace, common / "unrelated.svh") == "unknown"
    paths = [rtl / "../common/a.svh", common / "b.svh", library / "cell1.rtl", common / "c.svh"]
    summary = build_lint_summary(
        workspace, {"returncode": 0, "rtl_files": files},
        "\n".join(f"%Warning-WIDTHTRUNC: {path}:1:1: width mismatch" for path in paths),
        summary_path=tmp_path / "lint.json",
    )
    assert [d["ownership"] for d in summary["diagnostics"]] == ["design"] * len(paths)
    assert summary["baseline"]["new_actionable"] == len(paths)
    assert summary["baseline"]["gate"] == "failed" and summary["status"] == "fail"


@pytest.mark.parametrize("incdir", [True, False])
def test_vendor_include_cannot_capture_a_shared_design_header(project, capsys, rtl, tmp_path, incdir) -> None:
    vendor = tmp_path / "thirdparty"
    common = tmp_path / "common"
    vendor.mkdir()
    common.mkdir()
    (common / "body.svh").touch()
    name = "body.svh" if incdir else "../common/body.svh"
    directive = f'`include "{name}"\n'
    (vendor / "vendor.sv").write_text("`ifdef OFF\n" + directive + "`endif\nmodule vendor; endmodule\n")
    (rtl / "counter.sv").write_text(directive + "module counter; endmodule\n")
    (rtl / "design.f").write_text(("+incdir+../common\n" if incdir else "") + "../thirdparty/vendor.sv counter.sv\n")
    code, records = _call(capsys, "run", "--project", str(project), "--to", "prepare")
    assert code == 0, records
    manifest = project / "runs/default/prepare_fe/output/prepared_inputs.json"
    workspace = {"frontend_design_kind": "generic_rtl", "prepared_manifest": str(manifest)}
    assert rtl_source_ownership(workspace, vendor / "vendor.sv") == "third_party"
    assert rtl_source_ownership(workspace, common / "body.svh") == "design"


def test_design_scope_issues_do_not_talk_about_a_cpu() -> None:
    issue = {
        "title": "Yosys could not resolve the CPU top hierarchy",
        "message": "The CPU RTL cannot pass the Yosys Verilog frontend in its current form.",
        "recommendation": "Confirm the selected CPU wrapper/top exists in the CPU filelist.",
        "line": 3,
    }

    reworded = _design_wording(issue)

    assert "CPU" not in " ".join(str(value) for value in reworded.values())
    assert reworded["line"] == 3
    assert issue["title"].startswith("Yosys could not resolve the CPU")


# --- relocation -------------------------------------------------------------


def test_moved_project_has_its_own_paths_rewritten(tmp_path, capsys) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sources = project / "rtl"
    sources.mkdir()
    (sources / "counter.sv").write_text("module counter; endmodule\n", encoding="utf-8")
    (sources / "design.f").write_text("counter.sv\n", encoding="utf-8")
    outside = tmp_path / "shared.sv"
    outside.write_text("module shared; endmodule\n", encoding="utf-8")
    assert _call(
        capsys, "init", str(project), "--top", "counter", "--filelist", str(sources / "design.f")
    )[0] == 0
    location = json.loads((project / ".ecc-fe" / "location.json").read_text())
    assert location == {"project_dir": str(project)}

    moved = tmp_path / "elsewhere" / "renamed"
    moved.parent.mkdir()
    shutil.move(str(project), str(moved))
    assert relocate_project(str(moved)) == {
        "from": str(project),
        "to": str(moved),
        "workspaces": [str(moved / ".ecc-fe" / "template")],
    }

    parameters = json.loads(
        (moved / ".ecc-fe" / "template" / "home" / "parameters.json").read_text()
    )
    assert parameters["input_filelist"] == str(moved / "rtl" / "design.f")
    assert json.loads((moved / ".ecc-fe" / "location.json").read_text()) == {
        "project_dir": str(moved)
    }
    # Nothing left to do the second time.
    assert relocate_project(str(moved)) is None


def test_moved_project_is_repaired_by_the_next_command(tmp_path, rtl, capsys) -> None:
    project = tmp_path / "project"
    shutil.copytree(rtl, project / "rtl")
    assert _call(
        capsys, "init", str(project), "--top", "counter",
        "--filelist", str(project / "rtl" / "design.f"),
    )[0] == 0
    moved = tmp_path / "moved"
    shutil.move(str(project), str(moved))

    assert cli_main.run(["param", "list", "--project", str(moved), "--json"]) == 0

    captured = capsys.readouterr()
    assert f"project moved from {project}" in captured.err
    parameters = json.loads(
        (moved / ".ecc-fe" / "template" / "home" / "parameters.json").read_text()
    )
    assert parameters["input_filelist"] == str(moved / "rtl" / "design.f")


def test_project_without_a_location_record_gets_one_and_is_left_alone(
    project,
) -> None:
    record = project / ".ecc-fe" / "location.json"
    before = (project / ".ecc-fe" / "template" / "home" / "parameters.json").read_text()
    record.unlink()

    assert relocate_project(str(project)) is None

    assert json.loads(record.read_text()) == {"project_dir": str(project)}
    assert (project / ".ecc-fe" / "template" / "home" / "parameters.json").read_text() == before
