"""`ecc-fe handoff`: the manifest a consumer takes a design from."""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
from pathlib import Path

import pytest

from fecompiler.cli import commands as cli_commands
from fecompiler.cli import main as cli_main
from fecompiler.cli.handlers import handoff as handoff_handler
from fecompiler.cli.handlers.handoff_timing import timing_notes
from fecompiler.cli.handlers.handoff import (
    HANDOFF_KIND,
    HANDOFF_SCHEMA_VERSION,
    _design_inputs,
    _include_closure,
    clock_port_of,
)
from fecompiler.cli.project.config import ProjectConfigError, load_project_config
from fecompiler.cli.workspace_access import load_existing_workspace
from fecompiler.data.step import StateEnum
from fecompiler.engine.flow import step_output_fingerprint
from fecompiler.engine.provenance import build_step_provenance
from fecompiler.tools.fe.builder import build_step
from fecompiler.tools.verilator import coverage


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path) -> None:
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.delenv("ECOS_FE_RESOURCE_ROOTS", raising=False)
    monkeypatch.delenv("ECOS_FE_SOC_ROOT", raising=False)
    monkeypatch.delenv("ECOS_SLANG", raising=False)
    # No tool is run in these tests; staleness is controlled explicitly.
    monkeypatch.setattr(cli_commands, "_inspect_staleness", lambda workspace, steps: ({}, True))
    monkeypatch.setattr(cli_commands, "_tool_version", lambda path, name: "tool 1.0")
    monkeypatch.setattr(handoff_handler.shutil, "which", lambda name: None)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_handoff_records_host_tools_only_for_verilator_simulation(tmp_path, monkeypatch):
    monkeypatch.setenv("VERILATOR_ROOT", str(tmp_path))
    _write(tmp_path / "include/verilated.mk", "  CXX := host-cxx # compiler\nLINK = other-linker\n")
    monkeypatch.setenv("MAKE", "host-make")
    monkeypatch.delenv("MAKEFLAGS", raising=False)
    monkeypatch.setattr(handoff_handler, "tool_executable", lambda name: str(tmp_path / name))
    monkeypatch.setattr(handoff_handler.shutil, "which", lambda name: str(tmp_path / name))
    steps = [{"step": "lint"}]
    assert "build_tools" not in handoff_handler._tools(steps, {}, {})["verilator"]

    steps.append({"step": "sim"})
    tools = handoff_handler._tools(steps, {}, {})
    assert tools["verilator"]["build_tools"] == {
        key: {"path": str(tmp_path / f"host-{key}"), "version": "tool 1.0"} for key in ("cxx", "make")
    }
    config = {"testbench_suite:tools": ["iverilog", "vvp"]}
    flow = {"steps": [{"name": "sim", "provenance": {"configuration": config}}]}
    tools = handoff_handler._tools(steps, {}, flow)
    assert "iverilog" in tools and "vvp" in tools
    assert "build_tools" not in tools["verilator"]


@pytest.fixture
def rtl(tmp_path) -> Path:
    root = tmp_path / "src" / "rtl"
    _write(root / "inc" / "defs.svh", "`define WIDTH 8\n")
    _write(root / "a" / "local.vh", "`define LOCAL 1\n")
    _write(
        root / "a" / "util.sv",
        '`include "defs.svh"\n`include "local.vh"\n// `include "commented.vh"\n'
        "module util_a(input d, output q); assign q = d; endmodule\n",
    )
    _write(root / "b" / "util.sv", "module util_b(input d, output q); assign q = ~d; endmodule\n")
    _write(tmp_path / "src" / "lib" / "helper.v", "module helper(input a, output b); assign b = a; endmodule\n")
    _write(
        root / "top.sv",
        "module counter(input clk, input rst_n, input d, output q);\n"
        "  util_a ua(.d(d), .q(q));\nendmodule\n",
    )
    _write(
        root / "design.f",
        "top.sv a/util.sv b/util.sv\n+incdir+inc\n+define+WITH_FEATURE\n-y ../lib\n+libext+.v\n-Wno-fatal\n",
    )
    return root


def _call(capsys, *args: str) -> tuple[int, list[dict]]:
    exit_code = cli_main.run([*args, "--json"])
    return exit_code, json.loads(capsys.readouterr().out)["records"]


def _finish(run_dir: Path, **overrides: StateEnum) -> None:
    path = run_dir / "home" / "flow.json"
    flow = json.loads(path.read_text(encoding="utf-8"))
    for step in flow["steps"]:
        step["state"] = overrides.get(step["name"], StateEnum.Success).value
        step["provenance"] = {
            "signature": f"sig-{step['name']}", "input_fingerprint": "in", "output_fingerprint": "out",
        }
    path.write_text(json.dumps(flow), encoding="utf-8")


@pytest.fixture
def project(tmp_path, rtl, capsys) -> Path:
    directory = tmp_path / "project"
    assert _call(
        capsys, "init", str(directory), "--top", "counter", "--filelist", str(rtl / "design.f")
    )[0] == 0
    assert _call(capsys, "run", "--project", str(directory), "--to", "prepare")[0] in (0, 1)
    _finish(directory / "runs" / "default")
    return directory


def _manifest(project: Path, *parts: str) -> dict:
    return json.loads(project.joinpath(*parts, "handoff.json").read_text(encoding="utf-8"))


# --- the manifest -----------------------------------------------------------


def test_manifest_describes_the_design_by_reference(project, rtl, capsys) -> None:
    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 0
    record = records[0]
    assert (record["status"], record["bundled"], record["top"]) == ("complete", False, "counter")
    manifest = _manifest(project, "handoff", "default")
    assert manifest["schema_version"] == HANDOFF_SCHEMA_VERSION
    assert manifest["kind"] == HANDOFF_KIND
    assert manifest["generator"]["name"] == "ecc-fe"
    assert manifest["source"] == {
        "project": str(project), "run": "default", "workspace": str(project / "runs" / "default"),
    }
    assert manifest["design"] == {
        "name": "project", "kind": "rtl", "top": "counter",
        "clock_port": "clk", "clock_port_source": "detected",
        "frequency_mhz": 100.0, "parameters": [], "sdc": None,
    }
    design = manifest["rtl"]
    assert [entry["path"] for entry in design["files"]] == [
        str(rtl / "top.sv"), str(rtl / "a" / "util.sv"), str(rtl / "b" / "util.sv"),
    ]
    assert all(len(entry["sha256"]) == 64 for entry in design["files"])
    # Headers reached through `include are found although the filelist names none.
    assert sorted(entry["path"] for entry in design["headers"]) == [
        str(rtl / "a" / "local.vh"), str(rtl / "inc" / "defs.svh"),
    ]
    # The directories the frontend searches implicitly are written out.
    assert design["incdirs"] == [str(rtl / "inc"), str(rtl), str(rtl / "a"), str(rtl / "b")]
    assert design["defines"] == ["WITH_FEATURE"]
    assert design["libdirs"] == [str(rtl.parent / "lib")]
    assert design["libexts"] == [".v"]
    assert design["not_passed_on"] == ["-Wno-fatal"]
    assert design["unresolved_includes"] == []
    assert manifest["conventions"] == {
        "frontend_defines": ["SYNTHESIS"], "default_timescale": "1ns/1ps",
    }
    assert manifest["standalone_check"]["status"] == "skipped"
    assert manifest["constraints"] == {"sdc": None}


def test_manifest_records_what_the_flow_concluded(project, capsys) -> None:
    assert _call(capsys, "handoff", "--project", str(project))[0] == 0

    flow = _manifest(project, "handoff", "default")["flow"]

    assert (flow["status"], flow["state"], flow["blockers"]) == ("complete", "success", [])
    assert [step["step"] for step in flow["steps"]] == ["prepare", "review", "elab", "lint"]
    assert flow["steps"][2]["signature"] == "sig-elab"
    assert all(step["state"] == "success" and step["stale"] is False for step in flow["steps"])


def test_generated_filelist_carries_incdirs_and_defines(project, rtl, capsys) -> None:
    assert _call(capsys, "handoff", "--project", str(project))[0] == 0

    lines = (project / "handoff" / "default" / "design.f").read_text().splitlines()

    assert f"+incdir+{rtl / 'inc'}" in lines
    assert "+define+WITH_FEATURE" in lines
    assert f"-y {rtl.parent / 'lib'}" in lines
    assert "+libext+.v" in lines
    assert lines[-3:] == [str(rtl / "top.sv"), str(rtl / "a" / "util.sv"), str(rtl / "b" / "util.sv")]


@pytest.mark.parametrize("options", [(), ("--bundle",)])
def test_filelist_keeps_run_parameters_as_single_arguments(project, capsys, options):
    path = project / "runs/default/home/parameters.json"
    values = json.loads(path.read_text())
    overrides = ["WIDTH=3", "MASK=8'hFF", 'LABEL="a b"']
    values["design_parameters"] = overrides
    path.write_text(json.dumps(values))

    code, records = _call(capsys, "handoff", "--project", str(project), *options)
    assert code == 0, records
    assert _manifest(project, "handoff/default")["design"]["parameters"] == overrides
    lines = Path(records[-1]["filelist"]).read_text().splitlines()
    arguments = [shlex.split(line) for line in lines if line.startswith(("-G", '"-G'))]
    assert arguments == [[f"-G{value}"] for value in overrides]


def test_handoff_rejects_duplicate_parameters_in_a_legacy_run(project, capsys):
    path = project / "runs/default/home/parameters.json"
    values = json.loads(path.read_text())
    values["design_parameters"] = ["WIDTH=4", "WIDTH=6"]
    path.write_text(json.dumps(values))
    code, records = _call(capsys, "handoff", "--project", str(project))
    assert code != 0 and "duplicate parameter name: WIDTH" in str(records)
    assert not (project / "handoff/default/handoff.json").exists()


# --- bundle -----------------------------------------------------------------


def test_bundle_is_self_contained_and_keeps_the_layout(project, rtl, tmp_path, capsys) -> None:
    out = tmp_path / "out"

    exit_code, records = _call(capsys, "handoff", "--project", str(project), "--bundle", "-o", str(out))

    assert exit_code == 0 and records[0]["bundled"] is True
    design = json.loads((out / "handoff.json").read_text())["rtl"]
    assert design["root"] == "rtl"
    # Two files named util.sv stay apart; the library module travels along.
    assert [entry["path"] for entry in design["files"]] == [
        "rtl/rtl/top.sv", "rtl/rtl/a/util.sv", "rtl/rtl/b/util.sv",
    ]
    assert sorted(str(path.relative_to(out)) for path in (out / "rtl").rglob("*") if path.is_file()) == [
        "rtl/lib/helper.v", "rtl/rtl/a/local.vh", "rtl/rtl/a/util.sv",
        "rtl/rtl/b/util.sv", "rtl/rtl/inc/defs.svh", "rtl/rtl/top.sv",
    ]
    assert design["incdirs"] == ["rtl/rtl/inc", "rtl/rtl", "rtl/rtl/a", "rtl/rtl/b"]
    assert design["libdirs"] == ["rtl/lib"]
    assert (out / "rtl" / "rtl" / "a" / "util.sv").read_text() == (rtl / "a" / "util.sv").read_text()
    # Nothing in the bundle points back at where the sources came from.
    shutil.rmtree(rtl.parent)
    text = (out / "design.f").read_text()
    assert str(rtl.parent) not in text
    assert all(not entry["path"].startswith("/") for entry in design["files"] + design["headers"])


def test_bundle_includes_custom_library_extensions_and_nested_headers(project, rtl, capsys):
    library = rtl.parent / "lib"
    _write(library / "cell.rtl", '`include "cell.svh"\nmodule cell_impl; endmodule\n')
    _write(rtl / "inc/cell.svh", '`include "sub/width.svh"\n')
    _write(rtl / "inc/sub/width.svh", "`define WIDTH_CELL 1\n")
    _write(library / "ignored.txt", "unrelated")
    with (rtl / "design.f").open("a") as stream:
        stream.write("+libext+.rtl\n")

    assert _call(capsys, "handoff", "--project", str(project), "--bundle")[0] == 0
    out = project / "handoff/default"
    design = _manifest(out)["rtl"]
    assert "rtl/lib/cell.rtl" not in {file["path"] for file in design["files"]}
    assert "rtl/lib" in design["libdirs"] and ".rtl" in design["libexts"]
    assert (out / "rtl/lib/cell.rtl").read_bytes() == (library / "cell.rtl").read_bytes()
    assert not (out / "rtl/lib/ignored.txt").exists()
    for name in ("cell.svh", "sub/width.svh"):
        assert f"rtl/rtl/inc/{name}" in {header["path"] for header in design["headers"]}
        assert (out / "rtl/rtl/inc" / name).read_bytes() == (rtl / "inc" / name).read_bytes()


def test_bundle_replaces_a_previous_bundle(project, rtl, tmp_path, capsys) -> None:
    out = tmp_path / "out"
    assert _call(capsys, "handoff", "--project", str(project), "--bundle", "-o", str(out))[0] == 0
    _write(out / "rtl" / "stale.sv", "module stale; endmodule\n")

    assert _call(capsys, "handoff", "--project", str(project), "--bundle", "-o", str(out))[0] == 0

    assert not (out / "rtl" / "stale.sv").exists()


# --- readiness --------------------------------------------------------------


@pytest.mark.parametrize("settings,reason", [
    ({"testbench_case": "fifo[seed=17]"}, "diagnostic"),
    ({"testbench_strict": True}, "unavailable"),
    ({"testbench_required": ["fifo"]}, "unavailable"),
    ({"testbench_coverage_plan": "plan.json"}, "unavailable"),
    ({"testbench_reference": "adder"}, "unavailable"),
    ({"testbench_expected": "trace.json"}, "unavailable"),
    ({"testbench_gate": True}, "unavailable"),
    ({"testbench_stimulus": "auto"}, "unavailable"),
    ({"testbench_stimulus": "fifo"}, "unavailable"),
    ({"testbench_top": "tb"}, "unavailable"),
    ({"testbench_suite": "suite.json"}, "unavailable"),
])
def test_incomplete_rtl_evidence_blocks_handoff(project, capsys, settings, reason):
    path = project / "runs" / "default" / "home" / "parameters.json"
    parameters = json.loads(path.read_text())
    path.write_text(json.dumps({**parameters, **settings}))

    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 1
    assert records[0]["error"] == "handoff_not_ready"
    assert reason in records[0]["blockers"][0]["reason"]


def test_handoff_checks_automatic_simulation_evidence(project, capsys):
    run = project / "runs/default"
    params = run / "home/parameters.json"
    params.write_text(json.dumps({**json.loads(params.read_text()), "testbench_stimulus": "auto"}))
    report = run / "sim_verilator/report"
    args = ("handoff", "--project", str(project))
    case = {"ok": True, "stimulus": {"samples": 32, "expected_samples": 32, "sampling": "complete",
                                    "input_check": "passed", "vectors_sha256": "a" * 64}}

    def save(cases, **extra):
        data = _write(report / "cases.json", json.dumps({
            "kind": "testbench", "cases": cases, **extra,
        })).read_bytes()
        _write(report / "sim.rpt", json.dumps({
            "sim": "pass", "cases_sha256": hashlib.sha256(data).hexdigest(),
        }))

    save([case])
    assert "step missing" in _call(capsys, *args)[1][0]["blockers"][0]["reason"]
    flow = run / "home/flow.json"
    records = json.loads(flow.read_text())
    records["steps"].append({"name": "sim", "tool": "verilator"})
    flow.write_text(json.dumps(records))
    _finish(run)
    assert _call(capsys, *args)[0] == 0
    manifest = project / "handoff/default/handoff.json"
    assert manifest.is_file()
    _write(report / "cases.json", json.dumps({"kind": "testbench", "cases": [case, case]}))
    assert "changed" in _call(capsys, *args)[1][0]["blockers"][0]["reason"]
    assert not manifest.exists()
    for bad in ([], [dict(case, ok=False)], [{"ok": True}],
                [dict(case, stimulus=dict(case["stimulus"], input_check="incomplete"))],
                [dict(case, stimulus=dict(case["stimulus"], vectors_sha256=""))],
                [case, {"ok": True, "stimulus": {"samples": 31, "expected_samples": 32}}]):
        save(bad)
        code, records = _call(capsys, *args)
        assert code == 1 and records[0]["error"] == "handoff_not_ready"
        assert records[0]["blockers"][0]["step"] == "sim"
    save([case], verification={"partial": True})
    assert _call(capsys, *args)[0] == 1
    save([case], kind="cpu")
    assert _call(capsys, *args)[0] == 1


def test_reference_evidence_requires_matched_nonempty_comparison():
    result = {"compared": 1, "mismatches": 0}
    info = {"reference": "trace", "reference_check": "passed", "scoreboard": result}
    case = {"ok": True, "stimulus": info}
    assert handoff_handler._reference_passed(case, "trace")
    assert not handoff_handler._reference_passed(case, "fifo")
    for bad in (None, {}, {"compared": 0, "mismatches": 0}, {"compared": 1, "mismatches": 1},
                {"compared": 1, "mismatches": False}):
        info["scoreboard"] = bad
        assert not handoff_handler._reference_passed(case, "trace")


def test_unfinished_or_failed_run_is_refused(project, capsys) -> None:
    _finish(project / "runs" / "default", lint=StateEnum.Incomplete, elab=StateEnum.Unstart)

    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 1
    assert records[0]["error"] == "handoff_not_ready"
    assert records[0]["blockers"] == [
        {"step": "elab", "reason": "not finished (unstart)"},
        {"step": "lint", "reason": "failed"},
    ]
    assert not (project / "handoff").exists()


@pytest.mark.parametrize("state", [StateEnum.Incomplete, StateEnum.Unstart, StateEnum.Ongoing])
def test_blocked_rerun_retires_its_previous_manifest_without_policy(project, capsys, state):
    args = ["handoff", "--project", str(project)]
    assert _call(capsys, *args)[0] == 0
    manifest = project / "handoff/default/handoff.json"
    assert manifest.is_file()
    _finish(project / "runs/default", lint=state)
    code, records = _call(capsys, *args)
    assert code == 1 and records[0]["error"] == "handoff_not_ready"
    assert not manifest.exists()
    _finish(project / "runs/default")
    assert _call(capsys, *args)[0] == 0
    assert _manifest(project, "handoff", "default")["flow"]["status"] == "complete"


def test_failed_rerun_does_not_retire_linked_or_foreign_manifest(project, tmp_path, capsys):
    args = ["handoff", "--project", str(project)]
    assert _call(capsys, *args)[0] == 0
    _finish(project / "runs/default", lint=StateEnum.Incomplete)
    path = project / "handoff/default/handoff.json"
    outside = path.rename(tmp_path / "previous.json")
    path.symlink_to(outside)
    assert _call(capsys, *args)[0] == 1
    assert path.is_symlink() and outside.exists()
    other = tmp_path / "other"
    previous = {"kind": HANDOFF_KIND, "source": {"workspace": str(tmp_path / "elsewhere")}}
    foreign = _write(other / "handoff.json", json.dumps(previous))
    assert _call(capsys, *args, "--output", str(other))[0] == 1
    assert json.loads(foreign.read_text()) == previous


@pytest.mark.parametrize("damage", [
    "missing_lint", "empty", "malformed", "duplicate", "wrong_tool", "reordered",
    "wrong_state", "legacy", "no_input_hash", "unreadable",
])
def test_incomplete_flow_evidence_cannot_certify_handoff(project, capsys, damage):
    args = ["handoff", "--project", str(project)]
    assert _call(capsys, *args)[0] == 0
    manifest = project / "handoff/default/handoff.json"
    path = project / "runs/default/home/flow.json"
    flow = json.loads(path.read_text())
    steps = flow["steps"]
    if damage == "missing_lint":
        steps.pop()
    elif damage == "empty":
        steps.clear()
    elif damage == "malformed":
        flow["steps"] = None
    elif damage == "duplicate":
        steps.append(steps[-1])
    elif damage == "wrong_tool":
        steps[-1]["tool"] = "unknown"
    elif damage == "reordered":
        steps.reverse()
    elif damage == "wrong_state":
        steps[-1]["state"] = "success"
    elif damage == "legacy":
        for step in steps:
            del step["provenance"]
    elif damage == "no_input_hash":
        del steps[-1]["provenance"]["input_fingerprint"]
    path.write_text("{" if damage == "unreadable" else json.dumps(flow))
    code, records = _call(capsys, *args)
    assert code == 1 and not manifest.exists()
    if damage == "unreadable":
        assert records[0]["error"] == "workspace_unreadable"
        return
    assert records[0]["error"] == "handoff_not_ready"
    assert records[0]["blockers"]
    if damage in {"empty", "malformed", "duplicate", "reordered", "wrong_state"}:
        assert records[0]["path"] == str(path)
        assert "remediation_cmd" not in records[0]
    else:
        assert "--resume" in records[0]["remediation_cmd"]
    assert _call(capsys, *args, "--allow-incomplete")[0] == 0
    saved = json.loads(manifest.read_text())["flow"]
    assert saved["status"] == "incomplete" and saved["blockers"] == records[0]["blockers"]


def test_failed_freshness_inspection_blocks_handoff(project, monkeypatch, capsys):
    monkeypatch.setattr(cli_commands, "_inspect_staleness", lambda *args: ({}, False))
    code, records = _call(capsys, "handoff", "--project", str(project))
    assert code == 1 and "could not verify" in records[0]["blockers"][0]["reason"]


def test_stale_run_is_refused(project, monkeypatch, capsys) -> None:
    assert _call(capsys, "handoff", "--project", str(project))[0] == 0
    manifest = project / "handoff/default/handoff.json"
    assert manifest.is_file()
    monkeypatch.setattr(
        cli_commands, "_inspect_staleness", lambda workspace, steps: ({"lint": "step inputs changed"}, True)
    )

    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 1
    assert records[0]["blockers"] == [{"step": "lint", "reason": "stale: step inputs changed"}]
    assert not manifest.exists()


def test_doctor_and_handoff_use_selected_yosys(project, tmp_path, monkeypatch, capsys):
    binary = _write(tmp_path / "custom-yosys", "#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    monkeypatch.setenv("YOSYS", str(binary))
    _, records = _call(capsys, "doctor", "--project", str(project), "--step", "review")
    check = next(r for r in records if r.get("check") == "yosys")
    assert check["path"] == str(binary) and check["required"] is False
    assert _call(capsys, "handoff", "--project", str(project))[0] == 0
    assert _manifest(project, "handoff", "default")["tools"]["yosys"]["path"] == str(binary)


def test_allow_incomplete_writes_a_manifest_that_says_so(project, capsys) -> None:
    _finish(project / "runs" / "default", lint=StateEnum.Incomplete)

    exit_code, records = _call(capsys, "handoff", "--project", str(project), "--allow-incomplete")

    assert exit_code == 0
    assert records[0]["status"] == "incomplete"
    flow = _manifest(project, "handoff", "default")["flow"]
    assert (flow["status"], flow["state"]) == ("incomplete", "failed")
    assert flow["blockers"] == [{"step": "lint", "reason": "failed"}]


def test_missing_run_is_reported(tmp_path, capsys) -> None:
    exit_code, records = _call(capsys, "handoff", "--workspace", str(tmp_path / "nowhere"))

    assert exit_code == 1
    assert records[0]["error"] == "workspace_not_found"


# --- standalone check -------------------------------------------------------


def _fake_slang(tmp_path: Path, monkeypatch, *, returncode: int) -> Path:
    log = tmp_path / "slang-args.txt"
    script = _write(
        tmp_path / "bin" / "slang",
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > {log}\n'
        + ('echo "top.sv:1:1: error: boom"\n' if returncode else 'echo "Build succeeded"\n')
        + f"exit {returncode}\n",
    )
    script.chmod(0o755)
    monkeypatch.setenv("ECOS_SLANG", str(script))
    return log


@pytest.mark.parametrize("variable", ["ECOS_SLANG", "SLANG"])
def test_design_is_elaborated_from_the_manifest_alone(
    project, rtl, tmp_path, monkeypatch, capsys, variable
) -> None:
    arguments = _fake_slang(tmp_path, monkeypatch, returncode=0)
    script = tmp_path / "bin/slang"
    monkeypatch.delenv("ECOS_SLANG")
    monkeypatch.setenv(variable, str(script))

    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 0
    assert records[0]["standalone_check"] == "pass"
    passed = arguments.read_text().splitlines()
    assert passed[:2] == ["--top", "counter"]
    for expected in ("SYNTHESIS", "WITH_FEATURE", "1ns/1ps", str(rtl / "inc"), str(rtl / "top.sv")):
        assert expected in passed
    manifest = _manifest(project, "handoff", "default")
    assert manifest["tools"]["slang"]["path"] == str(script)
    check = manifest["standalone_check"]
    assert (check["status"], check["tool"], check["errors"]) == ("pass", "slang", 0)


def test_design_that_does_not_stand_alone_is_refused(project, tmp_path, monkeypatch, capsys) -> None:
    _fake_slang(tmp_path, monkeypatch, returncode=1)

    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 1
    assert records[0]["error"] == "handoff_design_incomplete"
    assert records[0]["errors"] == 1
    assert not (project / "handoff" / "default" / "handoff.json").exists()
    assert "error: boom" in (project / "handoff" / "default" / "standalone_check.log").read_text()


def test_no_check_skips_the_elaboration(project, tmp_path, monkeypatch, capsys) -> None:
    arguments = _fake_slang(tmp_path, monkeypatch, returncode=1)

    exit_code, records = _call(capsys, "handoff", "--project", str(project), "--no-check")

    assert exit_code == 0
    assert records[0]["standalone_check"] == "skipped"
    assert not arguments.exists()


@pytest.mark.parametrize("setting", [
    "min_line=101", "min_toggle=nan", "min_line=true", "required_cases=['tb','tb']",
    "require_standalone=1", "require_difftest='yes'", "merge_runs=['../other']",
    "fail_on_regression=true", "min_lines=95",
])
def test_invalid_policy_cannot_silently_disable_handoff_checks(project, capsys, setting):
    with (project / "ecc-fe.toml").open("a") as stream:
        stream.write(f"\n[handoff]\n{setting}\n")
    code, records = _call(capsys, "handoff", "--project", str(project), "--allow-incomplete")
    assert code == 1 and records[0]["error"] == "invalid_project_config"


@pytest.mark.parametrize(("setting", "keep"), [
    ('run_id = "fast"', True),
    ('run = "default"\n[handoff]\nmin_lines=95', False),
])
def test_invalid_config_retires_only_a_known_handoff_target(project, capsys, setting, keep):
    args = ["handoff", "--project", str(project)]
    assert _call(capsys, *args)[0] == 0
    path = project / "ecc-fe.toml"
    manifest = project / "handoff/default/handoff.json"
    before = manifest.read_bytes()
    path.write_text(path.read_text().replace('run = "default"', setting))
    assert _call(capsys, *args)[1][0]["error"] == "invalid_project_config"
    if keep:
        assert manifest.read_bytes() == before
    else:
        assert not manifest.exists()


@pytest.mark.parametrize("options", [[], ["--no-check"]])
def test_project_requires_standalone_check_even_when_skipped(project, capsys, options):
    with (project / "ecc-fe.toml").open("a") as stream:
        stream.write("\n[handoff]\nrequire_standalone=true\n")
    args = ["handoff", "--project", str(project), *options]
    code, records = _call(capsys, *args)
    assert code == 1 and records[0]["error"] == "handoff_not_ready"
    code, records = _call(capsys, *args, "--allow-incomplete")
    assert code == 0 and records[0]["status"] == "incomplete"
    flow = _manifest(project, "handoff", "default")["flow"]
    assert "standalone elaboration required" in flow["blockers"][0]["reason"]


def test_blocked_policy_preserves_other_runs_export(project, tmp_path, capsys):
    other = tmp_path / "other"
    previous = {"kind": HANDOFF_KIND, "source": {"workspace": str(tmp_path / "elsewhere")}}
    path = _write(other / "handoff.json", json.dumps(previous))
    with (project / "ecc-fe.toml").open("a") as stream:
        stream.write("\n[handoff]\nmin_line=90\n")
    code, records = _call(capsys, "handoff", "--project", str(project), "--output", str(other))
    assert code == 1 and records[0]["error"] == "handoff_not_ready"
    assert json.loads(path.read_text()) == previous


# --- what is handed off -----------------------------------------------------


def _described(parameters: dict) -> dict:
    inputs = _design_inputs(parameters)
    top = handoff_handler._top_module(parameters, inputs)
    clock = handoff_handler._design_clock(parameters, inputs, top)
    return handoff_handler._design(parameters, {}, inputs, top, clock)


def test_cpu_project_hands_off_the_cpu_and_counts_the_harness(tmp_path) -> None:
    cpu = _write(tmp_path / "cpu" / "core.v", "module cpu_top(input clock, input reset); endmodule\n")
    _write(tmp_path / "cpu" / "cpu.f", "core.v\n")
    _write(tmp_path / "soc" / "top.v", "module ecos_sim_top; endmodule\n")
    _write(tmp_path / "soc" / "soc.f", "top.v\n")
    parameters = {
        "frontend_design_kind": "cpu_core",
        "cpu_filelist": str(tmp_path / "cpu" / "cpu.f"),
        "soc_filelist": str(tmp_path / "soc" / "soc.f"),
        "input_filelist": str(tmp_path / "merged_rtl.f"),
        "cpu_wrapper_top": "cpu_top",
        "Clock": "clk",
    }

    inputs = _design_inputs(parameters)
    design = _described(parameters)

    assert inputs["sources"] == [cpu]
    assert inputs["excluded"]["soc_harness"]["rtl_files"] == 1
    # The project's clock names the harness port; the CPU's own is detected.
    assert (design["kind"], design["top"], design["clock_port"], design["clock_port_source"]) == (
        "cpu", "cpu_top", "clock", "detected",
    )


@pytest.mark.parametrize("route", [
    "nested", "include", "library", "library_include", "alias", "soc_include", "soc_library_include",
])
def test_cpu_handoff_rejects_harness_files_even_indirectly(tmp_path, route):
    sim = _write(tmp_path / "bench" / "model.sv", "module model; endmodule\n")
    soc = _write(tmp_path / "bench" / "soc.f", "model.sv\n")
    cpu = _write(tmp_path / "core.sv", "module core; endmodule\n")
    extra = ""
    if route == "nested":
        extra = "-f bench/soc.f"
    elif route == "include":
        cpu.write_text('`include "bench/model.sv"\n' + cpu.read_text())
    elif route == "library":
        extra = "-y bench"
    elif route == "library_include":
        _write(tmp_path / "lib" / "sub.sv", '`include "../bench/model.sv"\n')
        extra = "-y lib"
    elif route in ("soc_include", "soc_library_include"):
        soc.write_text("+incdir+defs\n" + ("model.sv\n" if route == "soc_include" else "shell.sv\n-y .\n"))
        _write(soc.parent / "shell.sv", "module shell; endmodule\n")
        sim.write_text('`include "model.svh"\n' + sim.read_text())
        _write(soc.parent / "defs" / "model.svh", "`define SIM_ONLY 1\n")
        extra = "bench/defs/model.svh"
    else:
        (tmp_path / "alias.sv").symlink_to(sim)
        extra = "alias.sv"
    inputs = _write(tmp_path / "cpu.f", f"core.sv\n{extra}\n")
    with pytest.raises(ValueError, match="SoC.*model.sv"):
        _design_inputs({"frontend_design_kind": "cpu_core", "cpu_filelist": str(inputs),
                        "soc_filelist": str(soc), "required_cpu_top_module": "core"})


def test_cpu_handoff_rejects_harness_top_and_unverifiable_scope(tmp_path):
    _write(tmp_path / "core.sv", "module core; endmodule\n")
    cpu = _write(tmp_path / "cpu.f", "core.sv\n")
    _write(tmp_path / "shell.sv", "module shell; endmodule\n")
    soc = _write(tmp_path / "soc.f", "shell.sv\n")
    params = {"frontend_design_kind": "cpu_core", "cpu_filelist": str(cpu),
              "soc_filelist": str(soc), "soc_wrapper_top": "shell",
              "required_cpu_top_module": "shell"}
    with pytest.raises(ValueError, match="SoC.*shell"):
        _design_inputs(params)
    params["required_cpu_top_module"] = "core"
    assert _design_inputs(params)["sources"] == [tmp_path / "core.sv"]
    with pytest.raises(ValueError, match="no CPU filelist"):
        _design_inputs({**params, "cpu_filelist": "", "origin_verilog": str(tmp_path / "shell.sv")})
    soc.write_text("-f missing.f\n")
    with pytest.raises(ValueError, match="SoC.*missing.f"):
        _design_inputs(params)


@pytest.mark.parametrize("bundle", [False, True])
def test_cpu_scope_failure_cannot_be_overridden_or_leave_a_manifest(project, tmp_path, capsys, bundle):
    args = ["handoff", "--project", str(project), "--no-check", "--allow-incomplete"]
    if bundle:
        args.append("--bundle")
    params_path = project / "runs/default/home/parameters.json"
    params = json.loads(params_path.read_text())
    cpu = _write(tmp_path / "cpu.f", "core.sv\n")
    _write(tmp_path / "core.sv", "module core(input clk); endmodule\n")
    _write(tmp_path / "shell.sv", "module shell; endmodule\n")
    soc = _write(tmp_path / "soc.f", "shell.sv\n")
    params.update(frontend_design_kind="cpu_core", cpu_filelist=str(cpu),
                  required_cpu_top_module="core", soc_filelist=str(soc), soc_wrapper_top="shell")
    params_path.write_text(json.dumps(params))
    assert _call(capsys, *args)[0] == 0
    dest = project / "handoff/default"
    assert (dest / "handoff.json").is_file()
    cpu.write_text("core.sv shell.sv\n")
    code, records = _call(capsys, *args)
    assert code == 1 and records[0]["error"] == "handoff_inputs_unavailable"
    assert "shell.sv" in records[0]["message"]
    assert not (dest / "handoff.json").exists()
    assert not list(dest.rglob("shell.sv"))


def test_a_cpu_is_handed_off_only_on_its_whole_test_suite() -> None:
    blocker = handoff_handler._partial_suite_blocker
    steps = [{"step": "lint"}, {"step": "sim"}]
    cpu = {"frontend_design_kind": "cpu_core", "sim_program_names": ["add"]}

    assert blocker(cpu, steps) == {
        "step": "sim",
        "reason": "ran a selection of the CPU test suite, not all of it",
    }
    assert blocker({**cpu, "sim_build_all_programs": True}, steps) is None
    for key in ("sim_build_all_programs", "sim_all_tests"):
        assert blocker({**cpu, key: "false"}, steps) is not None
    invalid = {**cpu, "sim_build_all_programs": True, "testbench_stimulus": "auto"}
    assert "SoC harness" in blocker(invalid, steps)["reason"]
    # Only RTL designs may omit simulation.
    assert blocker({"frontend_design_kind": "generic_rtl"}, steps) is None
    assert blocker(cpu, [{"step": "lint"}])["step"] == "sim"


def test_cpu_workspace_without_a_cpu_filelist_cannot_be_handed_off(tmp_path) -> None:
    with pytest.raises(ValueError, match="no CPU filelist"):
        _design_inputs({"frontend_design_kind": "cpu_core", "input_filelist": str(tmp_path / "m.f")})


def test_clock_port_is_left_open_when_it_cannot_be_told(tmp_path) -> None:
    source = _write(tmp_path / "top.sv", "module top(input clk_a, input clk_b, input d); endmodule\n")
    _write(tmp_path / "design.f", "top.sv\n")
    parameters = {"frontend_design_kind": "generic_rtl", "input_filelist": str(tmp_path / "design.f"), "Top module": "top"}

    design = _described(parameters)

    assert (design["clock_port"], design["clock_port_source"]) == (None, None)
    parameters["Clock"] = "clk_b"
    design = _described(parameters)
    assert (design["clock_port"], design["clock_port_source"]) == ("clk_b", "parameter")
    assert source.is_file()


@pytest.mark.parametrize(
    ("ports", "named", "is_cpu", "expected"),
    [
        # The only clock-named input is taken.
        ("input clk, input d", "", False, ("clk", "detected", None)),
        # A named input is taken whatever its name.
        ("input clk, input sample, input d", "sample", False, ("sample", "parameter", None)),
        # Nothing named and no input named like a clock: no clock.
        ("input [2:0] a, input en, output [7:0] y", "", False, (None, "none", None)),
        # An input with clk in its name may still be a clock: left open.
        ("input wb_clk_i, input d", "", False, (None, None, None)),
        # Several clock-named inputs: one must be named.
        ("input clk, input clock, input d", "", False, (None, None, "clock_port_ambiguous")),
        # A named port must be an input of the top.
        ("input a, output y", "clk", False, (None, None, "clock_port_not_an_input")),
        # A CPU always has a clock: what cannot be told stays open.
        ("input clk, input clock", "", True, (None, None, None)),
        ("input a", "", True, (None, None, None)),
    ],
)
def test_one_rule_decides_the_clock(tmp_path, ports, named, is_cpu, expected) -> None:
    source = _write(tmp_path / "top.sv", f"module top({ports}); endmodule\n")

    clock = clock_port_of([source], "top", named=named, is_cpu=is_cpu)

    assert (clock.port, clock.source, clock.problem) == expected


def test_the_clock_is_not_decided_when_the_ports_cannot_be_read(tmp_path) -> None:
    source = _write(tmp_path / "other.sv", "module other(input a); endmodule\n")

    clock = clock_port_of([source], "top")

    assert (clock.port, clock.source) == (None, None)
    # A named clock is taken as it is.
    assert clock_port_of([source], "top", named="clk").port == "clk"


def _rtl_project(tmp_path: Path, capsys, source: str, top: str) -> Path:
    rtl = _write(tmp_path / "design" / f"{top}.sv", source)
    directory = tmp_path / f"{top}-project"
    exit_code, records = _call(
        capsys, "init", str(directory), "--kind", "rtl", "--top", top, "--rtl", str(rtl)
    )
    assert exit_code == 0, records
    assert _call(capsys, "run", "--project", str(directory), "--to", "prepare")[0] in (0, 1)
    _finish(directory / "runs" / "default")
    return directory


def test_a_design_without_a_clock_is_handed_off_as_such(tmp_path, capsys) -> None:
    project = _rtl_project(
        tmp_path,
        capsys,
        "module dec(input [2:0] a, input en, output [7:0] y);\n"
        "  assign y = en ? (8'b1 << a) : 8'b0;\nendmodule\n",
        "dec",
    )

    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 0
    assert (records[0]["kind"], records[0]["code"]) == ("handoff_issue", "no_clock_port")
    assert records[0]["inputs"] == ["a", "en"]
    assert (records[1]["clock_port"], records[1]["clock_port_source"]) == (None, "none")
    design = _manifest(project, "handoff", "default")["design"]
    assert (design["clock_port"], design["clock_port_source"]) == (None, "none")


def test_default_elaboration_prevents_exporting_an_edge_as_clockless(tmp_path, capsys, monkeypatch):
    project = _rtl_project(
        tmp_path, capsys,
        "module ff(input phase, d, output reg q);\n"
        "  always @(posedge phase) q <= d;\nendmodule\n",
        "ff",
    )

    def elaborate(rtl, design, destination, *, ast=None):
        if ast is not None:
            members = [
                {"kind": "Port", "direction": "In", "type": {"kind": "ScalarType"},
                 "name": "phase", "internalSymbol": "1 phase"},
                {"kind": "ProceduralBlock", "body": {"timing": {
                    "edge": "PosEdge", "expr": {"kind": "NamedValue", "symbol": "1 phase"},
                }}},
            ]
            top = {"kind": "Instance", "name": "ff", "body": {"members": members}}
            ast.write_text(json.dumps({"design": {"members": [top]}}))
        return {"status": "pass"}

    monkeypatch.setattr(handoff_handler, "_standalone_check", elaborate)
    args = ("handoff", "--project", str(project))
    assert _call(capsys, *args, "--clock", "phase")[0] == 0
    code, records = _call(capsys, *args)
    assert code == 1 and records[0]["error"] == "handoff_not_ready"
    assert "clock_port_unknown" in records[0]["reason"]
    assert not (project / "handoff/default/handoff.json").exists()
    assert _call(capsys, *args, "--allow-incomplete")[1][-1]["status"] == "incomplete"
    assert _call(capsys, *args, "--no-check")[1][-1]["standalone_check"] == "skipped"


def test_the_clock_can_be_named_at_handoff(project, capsys) -> None:
    exit_code, records = _call(capsys, "handoff", "--project", str(project), "--clock", "rst_n")

    assert exit_code == 0
    assert records[0]["kind"] == "handoff"
    design = _manifest(project, "handoff", "default")["design"]
    assert (design["clock_port"], design["clock_port_source"]) == ("rst_n", "parameter")


def test_a_clock_that_is_not_an_input_is_refused(project, capsys) -> None:
    exit_code, records = _call(capsys, "handoff", "--project", str(project), "--clock", "nosuch")

    assert exit_code == 1
    assert records[0]["error"] == "handoff_clock_port_not_found"
    assert (records[0]["clock_port"], records[0]["inputs"]) == ("nosuch", ["clk", "rst_n", "d"])
    assert "handoff --clock" in records[0]["remediation_cmd"]
    assert not (project / "handoff").exists()


def test_several_clock_named_inputs_must_be_told_apart(project, rtl, capsys) -> None:
    _write(
        rtl / "top.sv",
        "module counter(input clk, input clock, input d, output q);\n"
        "  util_a ua(.d(d), .q(q));\nendmodule\n",
    )

    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 1
    assert records[0]["error"] == "handoff_clock_port_ambiguous"
    assert records[0]["candidates"] == ["clk", "clock"]
    assert _call(capsys, "handoff", "--project", str(project), "--clock", "clock")[0] == 0


def test_unresolved_includes_are_listed(tmp_path) -> None:
    source = _write(tmp_path / "top.sv", '`include "missing.vh"\nmodule top; endmodule\n')

    headers, unresolved = _include_closure([source], [tmp_path])

    assert headers == []
    assert unresolved == [{"include": "missing.vh", "from": str(source)}]


def test_includes_are_followed_through_headers(tmp_path) -> None:
    source = _write(tmp_path / "top.sv", '`include "a.vh"\nmodule top; endmodule\n')
    first = _write(tmp_path / "inc" / "a.vh", '`include "b.vh"\n')
    second = _write(tmp_path / "inc" / "b.vh", '`include "a.vh"\n')  # a cycle

    headers, unresolved = _include_closure([source], [tmp_path / "inc"])

    assert sorted(headers) == [first, second]
    assert unresolved == []


@pytest.mark.parametrize("bundle", [False, True])
def test_inline_includes_travel_with_the_design(project, rtl, capsys, bundle):
    source = rtl / "top.sv"
    source.write_text(source.read_text() + '/* end */ `include "extra.svh" `include "second.svh"\n')
    _write(rtl / "inc/extra.svh", 'localparam int W = 8; `include /* note */ "nested.svh"\n')
    _write(rtl / "inc/second.svh", '// `include "unused.svh"\n')
    _write(rtl / "inc/nested.svh", 'localparam string S = "`include";\n')
    options = ["--bundle"] if bundle else []
    assert _call(capsys, "handoff", "--project", str(project), *options)[0] == 0
    dest = project / "handoff/default"
    inputs = _manifest(dest)["rtl"]
    assert not inputs["unresolved_includes"]
    assert {Path(h["path"]).name for h in inputs["headers"]} == {
        "defs.svh", "local.vh", "extra.svh", "second.svh", "nested.svh",
    }
    assert all((dest / h["path"]).is_file() for h in inputs["headers"])


def test_inline_include_rejects_ambiguous_lookup(tmp_path):
    source = _write(tmp_path / "top.sv", 'module top; `include "body.svh"\nendmodule\n')
    _write(tmp_path / "body.svh", "assign y = a;\n")
    _write(tmp_path / "inc/body.svh", "assign y = ~a;\n")
    with pytest.raises(ValueError, match="ambiguous include.*body.svh"):
        _include_closure([source], [tmp_path / "inc"])


@pytest.mark.parametrize("route", ["absolute", "alias", "dir_alias", "outside"])
def test_nonportable_includes_are_rejected_even_without_standalone_check(project, rtl, capsys, route):
    args = ("handoff", "--project", str(project), "--no-check")
    assert _call(capsys, *args)[0] == 0
    manifest = project / "handoff/default/handoff.json"
    target = rtl / "inc/defs.svh"
    if route == "absolute":
        name = str(target)
    elif route == "alias":
        (rtl / "alias.svh").symlink_to(target)
        name = "alias.svh"
    elif route == "dir_alias":
        (rtl / "alias").symlink_to(target.parent, target_is_directory=True)
        name = "alias/defs.svh"
    else:
        # The importer places the contents of rtl/ at a new root.
        (rtl / "design.f").write_text("top.sv\n")
        name = "../rtl/inc/defs.svh"
    source = rtl / "top.sv"
    source.write_text(f'`include "{name}"\n' + source.read_text())
    for options in ((), ("--bundle", "--allow-incomplete")):
        code, records = _call(capsys, *args, *options)
        assert code == 1 and records[0]["error"] == "handoff_inputs_unavailable"
        assert name in records[0]["message"] and str(source) in records[0]["message"]
        assert not manifest.exists()


def test_portable_sibling_include_and_linked_search_directory(tmp_path):
    header = _write(tmp_path / "inc/defs.svh", "`define W 4\n")
    (tmp_path / "linked").symlink_to(header.parent, target_is_directory=True)
    _write(tmp_path / "src/top.sv", '`include "../inc/defs.svh"\n`include "defs.svh"\n')
    filelist = _write(tmp_path / "design.f", "+incdir+linked\nsrc/top.sv\n")
    inputs = _design_inputs({"frontend_design_kind": "generic_rtl", "input_filelist": str(filelist)})
    assert inputs["headers"] == [header] and inputs["incdirs"][0] == header.parent


@pytest.mark.parametrize("mode", [
    "normal", "conflict", "untracked", "absolute", "missing_report", "failed", "no_slang",
])
def test_macro_includes_require_tracked_portable_dependencies(tmp_path, monkeypatch, mode):
    source = _write(tmp_path / "src/top.sv", 'module top; `include `BODY\nendmodule\n')
    name = "body.data" if mode == "untracked" else "body.svh"
    header = _write(tmp_path / "inc" / name, "// body\n")
    _write(tmp_path / "inc/unused.svh", "// unrelated\n")
    local = _write(source.parent / name, "// conflicting\n") if mode == "conflict" else None
    inputs = _write(tmp_path / "design.f", f'+incdir+inc\n-D \'BODY="{name}"\'\nsrc/top.sv\n')
    slang = None if mode == "no_slang" else "/tools/slang"
    monkeypatch.setattr(handoff_handler, "tool_executable", lambda tool: slang)

    def probe(command, **kwargs):
        assert command[0] == "/tools/slang" and "--parse-only" in command
        assert "SYNTHESIS" in command and f'BODY="{name}"' in command
        report = Path(command[command.index("--include-deps") + 1])
        design = Path(command[-1]).parent.parent
        target = design / "inc" / name
        if mode == "absolute":
            target = header
        if local and "--incdir-first" not in command:
            target = local
        if mode != "missing_report":
            report.write_text(str(target) + "\n")
        return handoff_handler.subprocess.CompletedProcess(command, int(mode == "failed"), "", "failed")

    monkeypatch.setattr(handoff_handler.subprocess, "run", probe)
    settings = {"frontend_design_kind": "generic_rtl", "input_filelist": str(inputs)}
    if mode == "normal":
        assert _design_inputs(settings)["headers"] == [header]
    else:
        with pytest.raises(ValueError, match="include.*top.sv"):
            _design_inputs(settings)


def test_cpu_excludes_headers_selected_only_by_a_soc_macro(tmp_path, monkeypatch):
    cpu = _write(tmp_path / "cpu.f", "core.sv\nshared.svh\n")
    _write(tmp_path / "core.sv", "module core; endmodule\n")
    soc = _write(tmp_path / "soc.f", "shell.sv\n")
    _write(tmp_path / "shell.sv", '`define MODEL "shared.svh"\n`include `MODEL\nmodule shell; endmodule\n')
    header = _write(tmp_path / "shared.svh", "`define MODEL_ONLY 1\n")
    monkeypatch.setattr(handoff_handler, "tool_executable", lambda tool: "/tools/slang")

    def probe(command, **kwargs):
        Path(command[command.index("--include-deps") + 1]).write_text(f"{header}\n")
        return handoff_handler.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(handoff_handler.subprocess, "run", probe)
    with pytest.raises(ValueError, match="SoC.*shared.svh"):
        _design_inputs({"frontend_design_kind": "cpu_core", "cpu_filelist": str(cpu),
                        "soc_filelist": str(soc), "required_cpu_top_module": "core"})


@pytest.mark.parametrize("options", [(), ("--bundle",)])
def test_conflicting_local_and_search_headers_retire_manifest(project, rtl, capsys, options):
    args = ("handoff", "--project", str(project), *options)
    assert _call(capsys, *args)[0] == 0
    manifest = project / "handoff/default/handoff.json"
    assert manifest.is_file()
    local = _write(rtl / "a/defs.svh", "`define WIDTH 3\n")
    code, records = _call(capsys, *args)
    assert code == 1 and records[0]["error"] == "handoff_inputs_unavailable"
    for path in (local, rtl / "inc/defs.svh", rtl / "a/util.sv"):
        assert str(path) in records[0]["message"]
    assert not manifest.exists()


def test_nested_include_checks_only_the_first_search_hit(tmp_path):
    source = _write(tmp_path / "top.sv", '`include "sub/a.svh"\n')
    _write(tmp_path / "sub/a.svh", '`include "defs.svh"\n')
    local = _write(tmp_path / "sub/defs.svh", "`define WIDTH 3\n")
    other = _write(tmp_path / "inc/defs.svh", "`define WIDTH 8\n")
    headers, _ = _include_closure([source], [local.parent, other.parent])
    assert local in headers and other not in headers
    with pytest.raises(ValueError, match="ambiguous.*defs.svh"):
        _include_closure([source], [other.parent, local.parent])
    headers, _ = _include_closure([source], [other.parent], scope_only=True)
    assert local in headers and other in headers


def test_ambiguous_library_include_cannot_be_bypassed(project, rtl, capsys):
    library = rtl.parent / "lib"
    _write(library / "helper.v", '`include "defs.svh"\nmodule helper; endmodule\n')
    _write(library / "defs.svh", "`define WIDTH 2\n")
    code, records = _call(capsys, "handoff", "--project", str(project), "--no-check", "--allow-incomplete")
    assert code == 1 and records[0]["error"] == "handoff_inputs_unavailable"
    assert str(library / "defs.svh") in records[0]["message"]
    assert not (project / "handoff/default/handoff.json").exists()


# --- timing constraints -----------------------------------------------------


def _sdc(tmp_path: Path, text: str = "create_clock -period 10 [get_ports clk]\n") -> Path:
    return _write(tmp_path / "src" / "constraints" / "design.sdc", text)


def test_constraints_named_at_handoff_are_described_by_reference(project, tmp_path, capsys) -> None:
    sdc = _sdc(tmp_path)

    exit_code, records = _call(capsys, "handoff", "--project", str(project), "--sdc", str(sdc))

    assert exit_code == 0
    assert records[0]["code"] == "ecc_timing_format"
    assert records[-1]["sdc"] == str(sdc)
    described = _manifest(project, "handoff", "default")["constraints"]["sdc"]
    assert described["path"] == str(sdc)
    assert len(described["sha256"]) == 64
    assert not (project / "handoff" / "default" / "constraints").exists()
    # The field of schema version 1 keeps its documented value.
    assert _manifest(project, "handoff", "default")["design"]["sdc"] is None


def test_a_bundle_takes_the_constraints_along(project, tmp_path, capsys) -> None:
    sdc = _sdc(tmp_path)
    out = tmp_path / "out"

    exit_code, records = _call(
        capsys, "handoff", "--project", str(project), "--bundle", "--sdc", str(sdc),
        "--output", str(out),
    )

    assert exit_code == 0
    assert records[0]["code"] == "ecc_timing_format"
    assert records[-1]["sdc"] == "constraints/design.sdc"
    described = json.loads((out / "handoff.json").read_text(encoding="utf-8"))["constraints"]["sdc"]
    assert described["path"] == "constraints/design.sdc"
    assert (out / "constraints" / "design.sdc").read_text(encoding="utf-8") == sdc.read_text(encoding="utf-8")

    # Without constraints the next handoff does not keep the old copy.
    assert _call(capsys, "handoff", "--project", str(project), "--bundle", "--output", str(out))[0] == 0
    assert json.loads((out / "handoff.json").read_text(encoding="utf-8"))["constraints"]["sdc"] is None
    assert not (out / "constraints").exists()


@pytest.mark.parametrize("bundle", [False, True])
def test_handoff_protects_constraints_in_the_output_directory(project, tmp_path, capsys, bundle):
    out = tmp_path / "out"
    source = _write(out / "constraints/user.sdc", "original input")
    other = _write(out / "constraints/other.txt", "keep")
    args = ("handoff", "--project", str(project), "--output", str(out))
    flags = ("--bundle",) if bundle else ()
    assert _call(capsys, *args, "--sdc", str(source), *flags)[0] == 0
    exported = out / _manifest(out)["constraints"]["sdc"]["path"]
    assert exported.read_bytes() == source.read_bytes()
    assert _call(capsys, *args, "--sdc", str(exported), *flags)[0] == 0
    assert exported.read_text() == "original input"
    assert _call(capsys, *args)[0] == 0
    assert source.read_text() == "original input" and other.read_text() == "keep"


def test_handoff_preserves_edited_copy_and_unrelated_files(project, tmp_path, capsys):
    out = tmp_path / "out"
    args = ("handoff", "--project", str(project), "--output", str(out), "--bundle")
    source = _sdc(tmp_path)
    assert _call(capsys, *args, "--sdc", str(source))[0] == 0
    copy = out / _manifest(out)["constraints"]["sdc"]["path"]
    copy.write_text("local edits")
    keep = _write(copy.parent / "notes.txt", "keep")
    assert _call(capsys, *args, "--sdc", str(source))[0] == 0
    second = out / _manifest(out)["constraints"]["sdc"]["path"]
    assert second.read_bytes() == source.read_bytes()
    assert _call(capsys, *args)[0] == 0
    assert not second.exists() and copy.read_text() == "local edits" and keep.exists()


def test_handoff_rejects_constraints_under_rebuilt_rtl(project, tmp_path, capsys):
    out = tmp_path / "out"
    source = _write(out / "rtl/top.sdc", "keep")
    code, records = _call(capsys, "handoff", "--project", str(project), "--output", str(out),
                          "--sdc", str(source), "--bundle")
    assert code == 1 and records[0]["error"] == "handoff_inputs_unavailable"
    assert source.read_text() == "keep" and not (out / "handoff.json").exists()


def test_the_runs_own_setting_is_used_and_resolved_from_the_project(project, tmp_path, capsys) -> None:
    sdc = _write(project / "constraints.sdc", "create_clock -period 5 [get_ports clk]\n")
    parameters_path = project / "runs" / "default" / "home" / "parameters.json"
    parameters = json.loads(parameters_path.read_text(encoding="utf-8"))
    parameters["design_sdc"] = "constraints.sdc"
    parameters_path.write_text(json.dumps(parameters), encoding="utf-8")

    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 0
    # The run's setting is not the project's, which the handoff also says.
    assert [record["code"] for record in records[:-1]] == ["run_settings_differ", "ecc_timing_format"]
    assert records[-1]["kind"] == "handoff"
    assert records[-1]["sdc"] == str(sdc)

    # The option given now wins over the setting.
    other = _sdc(tmp_path, "create_clock -period 2 [get_ports clk]\n")
    _, records = _call(capsys, "handoff", "--project", str(project), "--sdc", str(other))
    assert records[-1]["sdc"] == str(other)


@pytest.mark.parametrize(("primary", "expected"), [
    ("create_clock -name main -period 10 [get_ports clk]", None),
    ("create_clock -name main -period 5 [get_ports clk]", "ecc_clock_mismatch"),
    ("create_clock -name main -period 10 [get_ports d]", "ecc_clock_mismatch"),
    ("create_clock -name main -period $T [get_ports clk]", "ecc_clock_unverified"),
    ("create_clock -name main -period 0 [get_ports clk]", "ecc_clock_unverified"),
    ("", "ecc_clock_unverified"),
])
def test_ecc_timing_advice_preserves_handoff(project, tmp_path, capsys, primary, expected):
    # Detect the five fields by content, even with an .sdc suffix.
    sdc = _sdc(tmp_path, f'primary_clocks = "{primary}"\n'
               'generated_clocks = ""\nclock_groups = ""\nio_constraints = ""\ntiming_exceptions = ""\n')
    code, records = _call(capsys, "handoff", "--project", str(project), "--bundle", "--sdc", str(sdc))
    assert code == 0 and records[-1]["status"] == "complete"
    assert [row["code"] for row in records[:-1]] == ([expected] if expected else [])
    if expected:
        assert (records[0]["kind"], records[0]["severity"]) == ("handoff_issue", "warning")
    manifest = _manifest(project, "handoff/default")
    assert manifest["design"]["frequency_mhz"] == 100 and manifest["design"]["clock_port"] == "clk"
    assert (project / "handoff/default" / manifest["constraints"]["sdc"]["path"]).read_bytes() == sdc.read_bytes()


def test_ecc_primary_clock_requires_consistent_literal_declarations(tmp_path):
    template = (Path(__file__).parent / "riscv/ysyx-timing.toml").read_text()
    design = {"clock_port": "clk", "clock_port_source": "parameter", "frequency_mhz": 100}
    first = "create_clock -name fast -period 5 [get_ports clk]"
    second = "create_clock -name slow -period 10 [get_ports aux]"

    def notes(text):
        path = _sdc(tmp_path, template.replace(template.splitlines()[0], "primary_clocks = " + json.dumps(text)))
        return timing_notes(path, design)

    issue, = notes(f"# primary\n{first}\n{second}")
    assert issue["code"] == "ecc_clock_mismatch"
    assert (issue["frequency_mhz"], issue["constrained_frequency_mhz"]) == (100, 200)
    assert (issue["clock_port"], issue["constrained_port"]) == ("clk", "clk")
    for tail in (first, second.replace("aux", "clk"), "set invalid 1"):
        assert notes(f"{first}\n{tail}")[0]["code"] == "ecc_clock_unverified"
    design.update(clock_port=None, clock_port_source="none")
    assert notes(second)[0]["code"] == "ecc_clock_mismatch"
    for invalid in (template + "unknown = 1\n", template.replace('io_constraints = ""', 'io_constraints = 1')):
        assert timing_notes(_sdc(tmp_path, invalid), design)[0]["code"] == "ecc_timing_format"


@pytest.mark.parametrize("bundle", [True, False])
def test_timing_checks_each_port_and_preserves_first_clock_override(project, tmp_path, capsys, bundle):
    clocks = (
        'create_clock -period +5 -waveform {0 2.5} -name "main" [get_ports -quiet {clk}]\n'
        'create_clock -name aux -period 8 [get_ports q]\n'
        'create_clock -name slow -period 20 [get_ports ghost]'
    )
    timing = _sdc(tmp_path, f'primary_clocks = {json.dumps(clocks)}\n'
                  'generated_clocks = ""\nclock_groups = ""\nio_constraints = ""\ntiming_exceptions = ""\n')
    code, records = _call(capsys, "handoff", "--project", str(project), "--sdc", str(timing),
                          *(["--bundle"] if bundle else []))
    assert code == 0 and records[-1]["status"] == "complete"
    assert [r["code"] for r in records[:-1]] == ["ecc_clock_mismatch", "ecc_clock_port_invalid"]
    assert records[0]["constrained_frequency_mhz"] == 200
    assert records[1]["ports"] == ["q", "ghost"]
    assert records[1]["severity"] == "warning"
    root = project / "handoff/default"
    described = _manifest(root)["constraints"]["sdc"]
    assert (root / described["path"]).read_bytes() == timing.read_bytes()


@pytest.mark.parametrize("declaration", [
    "-period 5 -name aux -period 2 [get_ports other]",
    "-period 5 -name aux -waveform {2 1} [get_ports other]",
    "-period 5 -name aux -waveform {0 $T} [get_ports other]",
    "-period 5 -name aux [get_ports {other third}]",
    "-period 5 -name aux [get_pins child/clock]",
    "-period 5 -name aux [get_ports other]; puts bad",
    "-period 5 -name aux [get_ports -quiet {clk}]",
])
def test_timing_avoids_partial_predictions_for_unverified_clocks(tmp_path, declaration):
    text = "create_clock -name main -period 5 [get_ports clk]\ncreate_clock " + declaration
    timing = _sdc(tmp_path, f'primary_clocks = {json.dumps(text)}\n'
                  'generated_clocks = ""\nclock_groups = ""\nio_constraints = ""\ntiming_exceptions = ""\n')
    design = {"clock_port": "clk", "clock_port_source": "parameter", "frequency_mhz": 100}
    assert [r["code"] for r in timing_notes(timing, design)] == ["ecc_clock_unverified"]


def test_missing_constraints_are_refused_before_anything_is_written(project, tmp_path, capsys) -> None:
    exit_code, records = _call(
        capsys, "handoff", "--project", str(project), "--sdc", str(tmp_path / "gone.sdc")
    )

    assert exit_code == 1
    assert records[0]["error"] == "handoff_sdc_not_found"
    assert records[0]["reason"] == "named by --sdc"
    assert not (project / "handoff" / "default" / "handoff.json").exists()


@pytest.mark.parametrize(("arguments", "reason"), [
    (("--clock", "nosuch"), "handoff_clock_port_not_found"),
    (("--sdc", "gone.sdc"), "handoff_sdc_not_found"),
])
def test_invalid_clock_or_constraints_retires_previous_manifest(project, capsys, arguments, reason):
    options = ("--project", str(project))
    manifest = project / "handoff/default/handoff.json"
    assert _call(capsys, "handoff", *options)[0] == 0
    assert manifest.is_file()
    code, records = _call(capsys, "handoff", *options, *arguments)
    assert code == 1 and records[0]["error"] == reason
    assert not manifest.exists()
    assert _call(capsys, "handoff", *options)[0] == 0
    assert manifest.is_file()


def test_design_sdc_is_a_parameter_no_step_depends_on(project, capsys) -> None:
    from fecompiler.allflow.steps import step_definitions

    exit_code, records = _call(
        capsys, "param", "set", "design.sdc", "constraints.sdc", "--project", str(project)
    )

    assert exit_code == 0, records
    assert all("design_sdc" not in definition.config_fields for definition in step_definitions())


# --- settings changed after the run -----------------------------------------


def _setting_warnings(records: list[dict]) -> list[dict]:
    return [record for record in records if record.get("code") == "run_settings_differ"]


def test_a_setting_changed_after_the_run_is_warned_about(project, capsys) -> None:
    assert _call(
        capsys, "param", "set", "design.frequency_mhz", "200", "--project", str(project)
    )[0] == 0

    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 0
    (warning,) = _setting_warnings(records)
    assert (warning["kind"], warning["severity"]) == ("handoff_issue", "warning")
    assert warning["settings"] == [
        {"param": "design.frequency_mhz", "run": 100, "project": 200.0}
    ]
    assert "design.frequency_mhz: run 100, project 200.0" in warning["message"]
    assert warning["remediation_cmd"] == f"ecc-fe run --overwrite --project {project}"
    assert warning["then_cmd"] == f"ecc-fe handoff --project {project}"
    # The manifest describes the run, not the project.
    assert _manifest(project, "handoff", "default")["design"]["frequency_mhz"] == 100.0


def test_an_unchanged_project_is_handed_off_without_that_warning(project, capsys) -> None:
    exit_code, records = _call(capsys, "handoff", "--project", str(project))

    assert exit_code == 0
    assert _setting_warnings(records) == []


def test_setting_a_value_says_when_the_run_keeps_another(project, capsys) -> None:
    exit_code, records = _call(
        capsys, "param", "set", "design.frequency_mhz", "200", "--project", str(project)
    )

    assert exit_code == 0
    (record,) = records
    assert (record["value"], record["run"], record["run_value"]) == (200.0, "default", 100)
    assert "keeps the value it was created with" in record["run_note"]
    assert record["overwrite_cmd"] == f"ecc-fe run --overwrite --project {project}"
    assert record["new_run_cmd"] == f"ecc-fe run --run-id <new-run> --project {project}"

    # Back at the run's value there is nothing to say.
    exit_code, records = _call(
        capsys, "param", "unset", "design.frequency_mhz", "--project", str(project)
    )
    assert exit_code == 0
    assert "run_note" not in records[0]


# --- approval ledger ---------------------------------------------------------


def _tracked(run: Path, *, issues=(), unmatched=0, summary=None) -> None:
    workspace = load_existing_workspace(str(run))
    flow = run / "home/flow.json"
    steps = json.loads(flow.read_text())["steps"]
    upstream = None
    for record in steps:
        name, tool = record["name"], record["tool"]
        step = build_step(workspace=workspace, step_name=name, tool=tool)
        if name == "review":
            review = json.dumps({
                "issues": issues, "summary": summary or {},
                "waivers": {"configured": len(issues) + unmatched, "applied": len(issues), "invalid": []},
            })
            _write(Path(step.report["dir"]) / "rtl_review.json", review)
            _write(Path(step.output["json"]), review)
        upstream = build_step_provenance(workspace, name, tool, upstream)
        upstream["output_fingerprint"] = step_output_fingerprint(step)
        record.update(state="Success", provenance=upstream)
    flow.write_text(json.dumps({"steps": steps}))


def _approve(tmp_path, monkeypatch, requests):
    ledger = {
        "schema_version": 1,
        "grants": [{"reviewer": "dv", "rule": r["rule"], "scope": r["scope"]} for r in requests],
        "approvals": [{
            "reviewer": "dv", "owner": "rtl", "reason": "confirmed for this configuration",
            "expires": "2099-01-01T00:00:00Z", "fingerprint": r["fingerprint"],
        } for r in requests],
    }
    path = _write(tmp_path / "approved.json", json.dumps(ledger))
    monkeypatch.setenv("ECOS_FE_APPROVALS", str(path))
    return path, ledger


@pytest.fixture
def external(project, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("ECOS_FE_APPROVALS", raising=False)
    with (project / "ecc-fe.toml").open("a") as config:
        config.write('\n[handoff]\nrequire_approvals=true\nexternal_checks=["structure"]\n')
    run = project / "runs/default"
    _tracked(run)

    def check(*options, code=1, direct=False):
        args = ("--workspace", str(run)) if direct else ("--project", str(project))
        actual, records = _call(capsys, "handoff", *args, *options)
        assert actual == code, records
        if code:
            assert records[0]["error"] == "handoff_not_ready"
            return records[0]["evidence"]["approvals"]
        result = records[-1]
        flow = json.loads(Path(result["path"]).read_text())["flow"]
        assert flow["status"] == ("incomplete" if "--allow-incomplete" in options else "complete")
        return flow["handoff_policy"]["evidence"]["approvals"]

    initial = check()
    assert "missing or unsafe" in initial["failures"][0]
    report = {
        "rule": "structure", "scope": "counter", "binding": initial["bindings"]["default"],
        "tool": "checker", "tool_version": "1.0", "rule_version": "2026.1",
        "status": "pass", "result": "0 conflicts",
    }
    path = _write(project / "evidence/default/structure.json", json.dumps(report))
    pending = check(direct=True)
    assert "ECOS_FE_APPROVALS" in pending["failures"][0]
    ledger, data = _approve(tmp_path, monkeypatch, pending["requests"])
    return check, path, report, ledger, data


def test_external_approval_is_bound_to_current_export(external, project, rtl):
    check, path, report, ledger, data = external
    audit = check("--bundle", code=0)
    approved, = audit["approved"]
    assert audit["ledger_sha256"] == hashlib.sha256(ledger.read_bytes()).hexdigest()
    assert approved["reviewer"] == "dv" and approved["owner"] == "rtl"
    assert approved["report_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert approved["rule_version"] == "2026.1" and approved["tool_version"] == "1.0"
    assert check(code=0, direct=True) == audit
    manifest = project / "handoff/default/handoff.json"
    for file in (rtl / "inc/defs.svh", rtl.parent / "lib/helper.v"):
        previous = file.read_bytes()
        file.write_bytes(previous + b"\n")
        assert "stale approval inputs: step inputs changed" in check()["failures"][0]
        assert not manifest.exists()
        # Even after rerunning the flow, the old external approval cannot be reused.
        _tracked(project / "runs/default")
        assert "binding" in check()["failures"][0]
        assert not manifest.exists()
        file.write_bytes(previous)
        _tracked(project / "runs/default")
        check(code=0)
    assert "binding" in check("--clock", "rst_n")["failures"][0]
    assert "binding" in check("--sdc", str(_sdc(project)))["failures"][0]
    with (project / "ecc-fe.toml").open("a") as config:
        config.write("require_strict=false\n")
    assert check()["bindings"]["default"] != report["binding"]


def test_approval_tracks_constraint_contents_at_the_same_path(external, project, tmp_path, monkeypatch):
    check, report_path, report, _, _ = external
    sdc = _sdc(project)
    args = ("--bundle", "--sdc", str(sdc))
    report["binding"] = check(*args)["bindings"]["default"]
    report_path.write_text(json.dumps(report))
    _approve(tmp_path, monkeypatch, check(*args)["requests"])
    check(*args, code=0)
    manifest = project / "handoff/default/handoff.json"
    original = sdc.read_bytes()
    sdc.write_bytes(original.replace(b"period 10", b"period 20"))
    assert "binding" in check(*args)["failures"][0]
    assert not manifest.exists()
    sdc.write_bytes(original)
    check(*args, code=0)
    assert json.loads(manifest.read_text())["constraints"]["sdc"]["sha256"] == hashlib.sha256(original).hexdigest()


@pytest.mark.parametrize("target", ["source", "bundle", "header", "library", "sdc", "filelist"])
def test_export_checks_actual_contents_without_approval_policy(project, monkeypatch, capsys, target):
    def replace_after_check(rtl, design, destination):
        path = {
            "source": rtl["files"][0]["path"],
            "bundle": rtl["files"][0]["path"],
            "header": rtl["headers"][0]["path"],
            "library": Path(rtl["libdirs"][0]) / "helper.v",
            "sdc": "constraints/" + sdc.name,
            "filelist": "design.f",
        }[target]
        (destination / path).write_text("changed after standalone check")
        return {"status": "pass"}

    sdc = _sdc(project)
    monkeypatch.setattr(handoff_handler, "_standalone_check", replace_after_check)
    args = ["--bundle"] if target != "source" else []
    code, records = _call(capsys, "handoff", "--project", str(project), "--sdc", str(sdc), *args)
    assert code == 1 and "changed during export" in records[0]["reason"]
    assert not (project / "handoff/default/handoff.json").exists()


def test_handoff_rechecks_original_run_after_copy(project, monkeypatch, capsys):
    inspections = iter([({}, True), ({"prepare": "step inputs changed"}, True)])
    monkeypatch.setattr(cli_commands, "_inspect_staleness", lambda *args: next(inspections))
    code, records = _call(capsys, "handoff", "--project", str(project), "--bundle")
    assert code == 1 and "changed during export" in records[0]["reason"]
    assert not (project / "handoff/default/handoff.json").exists()


@pytest.mark.parametrize("target", ["source", "bundle", "library"])
def test_approved_file_replaced_during_export_is_blocked(external, project, monkeypatch, capsys, target):
    def replace_source(rtl, design, destination):
        file = rtl["files"][0]["path"] if target != "library" else Path(rtl["libdirs"][0]) / "helper.v"
        (destination / file).write_text("module changed; endmodule")
        return {"status": "pass"}

    monkeypatch.setattr(handoff_handler, "_standalone_check", replace_source)
    args = ["--bundle"] if target != "source" else []
    code, records = _call(capsys, "handoff", "--project", str(project), *args)
    assert code == 1 and "changed during export" in records[0]["reason"]
    assert not (project / "handoff/default/handoff.json").exists()


@pytest.mark.parametrize("target", ["ledger", "report", "expiry", "policy", "ledger_reissued"])
def test_approval_evidence_must_still_hold_after_elaboration(external, project, monkeypatch, capsys, target):
    from fecompiler.cli.handlers import approvals

    check, path, report, ledger, data = external
    check(code=0)

    class Future(approvals.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2200, 1, 1, tzinfo=tz)

    def change_after_approval(rtl, design, destination):
        if target == "ledger":
            ledger.write_text(json.dumps({**data, "grants": []}))
        elif target == "report":
            path.write_text(json.dumps({**report, "status": "fail"}))
        elif target == "policy":
            with (project / "ecc-fe.toml").open("a") as config:
                config.write("require_standalone=true\n")
        elif target == "ledger_reissued":
            ledger.write_text(json.dumps(data, indent=4))
        else:
            monkeypatch.setattr(approvals, "datetime", Future)
        return {"status": "pass"}

    monkeypatch.setattr(handoff_handler, "_standalone_check", change_after_approval)
    code, records = _call(capsys, "handoff", "--project", str(project), "--bundle")
    assert code == 1 and "approval" in records[0]["reason"]
    assert not (project / "handoff/default/handoff.json").exists()


def test_external_report_fails_closed(external, tmp_path):
    check, path, report, ledger, data = external
    for field in ("binding", "status", "rule", "scope", "tool", "tool_version", "result", "rule_version"):
        path.write_text(json.dumps({**report, field: "changed"}))
        assert check()["failures"]
        assert not check("--allow-incomplete", code=0)["approved"]
    path.write_text('{"status":"fail",' + json.dumps(report)[1:])
    assert "duplicate" in check()["failures"][0]
    path.unlink()
    path.symlink_to(_write(tmp_path / "outside.json", json.dumps(report)))
    assert "unsafe" in check()["failures"][0]


def test_expired_unauthorized_and_ambiguous_decisions_cannot_approve(external, monkeypatch, project):
    check, path, report, ledger, data = external
    row, = data["approvals"]
    grant, = data["grants"]
    for update, reason in [
        ({"grants": [{**grant, "scope": "*"}]}, "unauthorized"),
        ({"grants": [{**grant, "rule": "functional"}]}, "unauthorized"),
        ({"approvals": [{**row, "reviewer": "other"}]}, "unauthorized"),
        ({"approvals": [{**row, "owner": "dv"}]}, "unauthorized"),
        ({"approvals": [{**row, "expires": "2020-01-01T00:00:00Z"}]}, "expired"),
        ({"approvals": [{**row, "expires": "2099-01-01"}]}, "time zone"),
        ({"approvals": [{**row, "reason": " "}]}, "non-empty"),
        ({"approvals": [row, row]}, "duplicate"),
        ({"approvals": []}, "missing approval"),
        ({"schema_version": True}, "schema"),
    ]:
        ledger.write_text(json.dumps({**data, **update}))
        assert reason in check()["failures"][0]
    local = _write(project / "self.json", json.dumps(data))
    monkeypatch.setenv("ECOS_FE_APPROVALS", str(local))
    assert "outside the project" in check()["failures"][0]


def test_unmatched_waiver_requires_complete_analysis_only_in_approval_mode(project, capsys):
    run = project / "runs/default"
    args = ("handoff", "--project", str(project))
    _tracked(run, unmatched=1)
    assert _call(capsys, *args)[0] == 0
    with (project / "ecc-fe.toml").open("a") as config:
        config.write("\n[handoff]\nrequire_approvals=true\n")
    for status, coverage in [("unavailable", "unavailable"), ("skipped", "unknown"),
                             ("completed", "needs_review"), ("completed", "inferred")]:
        _tracked(run, unmatched=1, summary={
            "yosys_precheck": {"status": "success"},
            "clockcross": {"status": status, "constraint_status": coverage},
        })
        code, records = _call(capsys, *args)
        if coverage == "inferred":
            assert code == 0
        else:
            assert code == 1 and "unmatched review waivers" in records[0]["blockers"][0]["reason"]
            assert not (project / "handoff/default/handoff.json").exists()


def test_review_and_lint_waivers_are_individually_approved(project, capsys, monkeypatch, tmp_path):
    with (project / "ecc-fe.toml").open("a") as config:
        config.write("\n[handoff]\nrequire_approvals=true\n")
    run = project / "runs/default"
    _tracked(run)
    args = ("handoff", "--project", str(project))
    assert _call(capsys, *args)[0] == 0  # no waivers
    waiver = _write(project / "allow.vlt", "lint_off -rule WIDTH\n")
    params = run / "home/parameters.json"
    params.write_text(json.dumps({
        **json.loads(params.read_text()), "lint_waivers": ["allow.vlt"], "lint_rules_off": ["UNUSEDSIGNAL"],
    }))
    _tracked(run, issues=[{
        "category": "reset", "fingerprint": "a" * 64, "waived": True, "waiver": {"reason": "reset bridge"},
    }])
    monkeypatch.delenv("ECOS_FE_APPROVALS", raising=False)
    code, records = _call(capsys, *args)
    assert code == 1
    requests = records[0]["evidence"]["approvals"]["requests"]
    assert [r["rule"] for r in requests] == ["review:reset", "lint:file", "lint:UNUSEDSIGNAL"]
    assert requests[0]["target"] == "a" * 64 and requests[0]["basis"] == "reset bridge"
    _approve(tmp_path, monkeypatch, requests[:-1])
    assert _call(capsys, *args)[0] == 1
    _approve(tmp_path, monkeypatch, requests)
    assert _call(capsys, *args)[0] == 0
    review = run / "review_fe/report/rtl_review.json"
    before = review.read_bytes()
    review.write_text("{}")
    assert "differs" in _call(capsys, *args)[1][0]["blockers"][0]["reason"]
    review.write_bytes(before)
    waiver.write_text("lint_off -rule OTHER\n")
    assert "stale" in _call(capsys, *args)[1][0]["blockers"][0]["reason"]


@pytest.mark.parametrize("setting", [
    'require_approvals="true"', 'external_checks=["structure"]',
    'require_approvals=true\nexternal_checks=["../check"]',
    'require_approvals=true\nexternal_checks=["a","a"]',
])
def test_invalid_approval_policy_is_not_ignored(project, setting):
    with (project / "ecc-fe.toml").open("a") as config:
        config.write(f"\n[handoff]\n{setting}\n")
    with pytest.raises(ProjectConfigError, match="handoff"):
        load_project_config(str(project))


def test_functional_approvals_cover_every_merged_run(project, rtl, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ECOS_FE_APPROVALS", raising=False)
    config = project / "ecc-fe.toml"
    with config.open("a") as stream:
        stream.write('\n[handoff]\nrequire_approvals=true\nrequire_plan=true\nmerge_runs=["base"]\n')
    for name in ("base", "default"):
        run = project / "runs" / name
        if name == "base":
            shutil.copytree(project / "runs/default", run)
        params = run / "home/parameters.json"
        params.write_text(json.dumps({
            **json.loads(params.read_text()), "testbench_top": "tb", "testbench_coverage": True,
        }))
        flow = run / "home/flow.json"
        records = json.loads(flow.read_text())
        records["steps"].append({"name": "sim", "tool": "verilator"})
        flow.write_text(json.dumps(records))
        sim = run / "sim_verilator"
        report = sim / "report"
        _write(sim / "analysis/qor_summary.json", json.dumps({
            "context": {"comparison": {"inputs": {"input_fingerprint": "same"}}},
        }))
        coverage.write_points(sim / "one.dat", {
            f"\x01f\x02{rtl / 'top.sv'}\x01l\x021\x01t\x02line\x01o\x02block": 1,
        })
        saved = coverage.write_report(
            [sim / "one.dat"], cases=1, report_dir=report, merged_path=sim / "output/coverage.dat",
            ownership_of=lambda path: "design",
        )
        goals = [
            {"point": "tb.active", "status": "met"},
            {"point": "tb.off", "status": "waived", "waiver": {"reason": "disabled", "reviewer": "dv"}},
        ]
        data = _write(report / "cases.json", json.dumps({
            "kind": "testbench", "cases": [{"name": "tb", "ok": True}],
            "coverage": coverage.brief(saved, report),
            "functional": {"status": "passed", "waived": 1, "goals": goals},
        })).read_bytes()
        _write(report / "sim.rpt", json.dumps({
            "sim": "pass", "cases_sha256": hashlib.sha256(data).hexdigest(),
        }))
        _tracked(run)
    args = ("handoff", "--project", str(project))
    code, records = _call(capsys, *args)
    assert code == 1
    requests = records[0]["evidence"]["approvals"]["requests"]
    assert [(r["run"], r["target"]) for r in requests] == [("base", "tb.off"), ("default", "tb.off")]
    _approve(tmp_path, monkeypatch, requests[1:])
    assert "base functional" in _call(capsys, *args)[1][0]["blockers"][0]["reason"]
    _approve(tmp_path, monkeypatch, requests)
    assert _call(capsys, *args)[0] == 0
    with config.open("a") as stream:
        stream.write("allow_waivers=false\n")
    assert "disallows" in _call(capsys, *args)[1][0]["blockers"][0]["reason"]
