"""Review's supplemental checker must distinguish missing coverage from a clean run."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fecompiler.tools.common.process import ToolResult
from fecompiler.tools.review import crossings, rtl_buddy
from fecompiler.tools.review.runner import _review_passed


@pytest.fixture
def review(tmp_path, monkeypatch):
    step = SimpleNamespace(report={"dir": str(tmp_path)}, script={"dir": str(tmp_path)})
    sdc = tmp_path / "input timing.sdc"
    sdc.write_text("create_clock -name A -period 10 [get_ports clk]\n")
    workspace = {"review_sdc": str(sdc)}
    tools = {"rtl-buddy-cdc": "/opt/bin/rtl-buddy-cdc"}
    monkeypatch.setattr(crossings, "tool_executable", tools.get)

    def probe(workspace, step, *, flat_netlist, parameters):
        if flat_netlist:
            flat_netlist.write_text("{}")
        return {"status": "success", "top_module": "top"}

    monkeypatch.setattr(crossings, "run_structural_probe", probe)

    def run():
        _, primary, buddy, issues = crossings.run_review_probes(workspace, step)
        assert primary["status"] == "unavailable"
        assert not issues
        return buddy

    return workspace, tools, run


def test_skipped_or_disabled_analysis_clears_prior_evidence(review, tmp_path):
    workspace, tools, run = review
    for name in ("rtl_buddy_cdc.json", "rtl_buddy_cdc.log"):
        (tmp_path / name).write_text("stale")
    workspace["review_rtl_buddy_cdc"] = False
    assert run()["status"] == "disabled"
    assert not list(tmp_path.glob("rtl_buddy_cdc.*"))
    workspace["review_rtl_buddy_cdc"] = True
    workspace["design_parameters"] = ['MODE="test"']
    assert run()["status"] == "skipped"
    assert not (tmp_path / "clockcross_netlist.json").exists()
    assert not list(tmp_path.glob("rtl_buddy_cdc.*"))
    workspace.pop("design_parameters")
    tools.clear()
    assert run()["status"] == "unavailable"
    workspace.pop("review_sdc")
    assert "review.sdc" in run()["reason"]


@pytest.mark.parametrize("mode,expected", [
    ("clean", "completed"), ("finding", "violations"), ("unknown", "partial"),
    ("truncated", "partial"), ("missing", "failed"), ("timeout", "timeout"),
    ("mismatch", "failed"), ("bad_top", "failed"), ("bad_count", "failed"),
    ("bad_json", "failed"), ("crash", "failed"),
])
def test_buddy_can_run_alone_and_validates_its_exit_status(review, monkeypatch, mode, expected):
    workspace, _, run = review

    def analyze(command, *, cwd, log_path, timeout, session_dir):
        assert command[1:4] == ["analyze", "--netlist", "clockcross_netlist.json"]
        assert command[command.index("--sdc") + 1] == workspace["review_sdc"]
        assert (cwd / command[3]).is_file()
        output = Path(command[command.index("--output") + 1])
        assert not output.exists()
        if mode == "missing":
            return ToolResult(0, "")
        if mode == "timeout":
            return ToolResult(124, "", timed_out=True)
        if mode == "crash":
            return ToolResult(2, "analysis failed")
        if mode == "bad_json":
            output.write_text("{")
            return ToolResult(0, "")
        findings = [{"severity": "error", "rule_id": "CDC-016", "message": "opposite edges"}]
        count = int(mode == "finding")
        output.write_text(json.dumps({
            "tool": {"name": "rtl-buddy-cdc", "version": "0.8.2"},
            "module": "other" if mode == "bad_top" else "top",
            "summary": {
                "violations": 42 if mode == "bad_count" else count,
                "domain_unknown": int(mode == "unknown"),
                "crossing_depth_cut": int(mode == "truncated"),
                "crossings": 1, "async_crossings": 1,
            },
            "violations": findings[:count],
        }))
        return ToolResult(1 if mode == "mismatch" else count, "")

    monkeypatch.setattr(rtl_buddy, "run_tool", analyze)
    check = run()
    assert check["status"] == expected
    report = {"source_files": ["top.sv"], "rtl_buddy_cdc": check}
    assert _review_passed(report) == (expected not in {"failed", "timeout"})
