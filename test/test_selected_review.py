"""Selected Review runs are diagnostics, not flow or handoff evidence."""

import json
from pathlib import Path

import pytest

from fecompiler.cli.main import run
from fecompiler.tools.review import crossings, mapping, selected


def call(capsys, *args):
    code = run([*args, "--json"])
    return code, json.loads(capsys.readouterr().out)["records"]


@pytest.fixture
def workspace(tmp_path, capsys):
    rtl = tmp_path / "top.sv"
    rtl.write_text("module top(input a, output b); assign b=a; endmodule\n")
    root = tmp_path / "work"
    code, _ = call(capsys, "init", "--workspace", str(root), "--kind", "rtl",
                   "--top", "top", "--rtl", str(rtl))
    assert code == 0
    return root


def test_source_rerun_refreshes_inputs_without_publishing_review(workspace, capsys, monkeypatch):
    monkeypatch.setattr(selected, "run_structural_probe", lambda *_a, **_k: pytest.fail("unexpected probe"))
    args = ("run", "--workspace", str(workspace), "--only", "review.source")
    code, records = call(capsys, *args)
    assert code == 0
    first = Path(records[0]["report"])
    assert json.loads(first.read_text())["selection"]["outcomes"] == {"source": "passed"}
    with (workspace.parent / "top.sv").open("a") as stream:
        stream.write("// changed RTL\n")
    code, records = call(capsys, *args, "--force")
    assert code == 0
    second = Path(records[0]["report"])
    assert second != first and first.exists()
    assert json.loads(second.read_text())["review"]["summary"]["total_lines"] == 2
    assert not (workspace / "review_fe/report/review.rpt").exists()


@pytest.mark.parametrize("option,value", [("--only", "review.typo"), ("--from", "review.cdc"),
                                          ("--to", "review.timing")])
def test_invalid_selector(workspace, capsys, option, value):
    code, _ = call(capsys, "run", "--workspace", str(workspace), option, value)
    assert code == 2
    assert not list(workspace.glob("review.*-*"))


def test_missing_dependency_and_no_fallback_to_full_review(workspace, capsys, monkeypatch):
    monkeypatch.setattr(selected, "run_structural_probe", lambda *_a, **_k: {"status": "success"})
    monkeypatch.setattr(selected, "run_review_probes", lambda *_a, **_k: pytest.fail("unexpected crossing"))
    code, records = call(capsys, "run", "--workspace", str(workspace), "--only", "review.timing")
    assert code == 1
    check = records[0]["selection"]
    assert check["blocked_by"] == "mapping"
    assert "Liberty" in check["checks"]["mapping"]["reason"]
    assert check["outcomes"] == {"yosys_precheck": "passed", "mapping": "failed", "timing": "skipped"}


@pytest.mark.parametrize("target", ["mapping", "equivalence", "timing", "power"])
def test_only_selected_mapping_consumer(workspace, capsys, monkeypatch, target):
    path = workspace / "home/parameters.json"
    params = dict(json.loads(path.read_text()), review_liberty="cells.lib", review_timing=True,
                  review_equivalence=True, review_power=True)
    path.write_text(json.dumps(params))
    monkeypatch.setattr(selected, "run_structural_probe", lambda *_a, **_k: {"status": "success"})
    calls = []

    def tool(name, status):
        def run_tool(*_args):
            calls.append(name)
            return {"status": status}
        return run_tool

    monkeypatch.setattr(mapping, "_map", tool("mapping", "complete"))
    monkeypatch.setattr(mapping, "run_equivalence", tool("equivalence", "proven"))
    monkeypatch.setattr(mapping, "run_power", tool("power", "estimated"))
    monkeypatch.setattr(mapping, "run_timing", tool("timing", "met"))
    code, records = call(capsys, "run", "--workspace", str(workspace), "--only", f"review.{target}")
    assert code == 0
    assert calls == (["mapping"] if target == "mapping" else ["mapping", target])
    assert records[0]["selection"]["target"] == target
    assert path.read_text() == json.dumps(params)


@pytest.mark.parametrize("target", ["cdc", "rdc"])
def test_crossings_share_one_checker_and_preserve_violations(workspace, capsys, monkeypatch, target):
    monkeypatch.setattr(crossings, "tool_executable", lambda name: {"clockcross": "tool"}[name])
    monkeypatch.setattr(crossings, "run_structural_probe", lambda *_a, **_k: {"status": "success"})
    monkeypatch.setattr(crossings, "run_rtl_buddy", lambda *_: pytest.fail("unexpected advisory"))
    monkeypatch.setattr(crossings, "_check_clockcross", lambda *_: ({"status": "violations"}, []))
    code, records = call(capsys, "run", "--workspace", str(workspace), "--only", f"review.{target}")
    assert code == 1
    assert records[0]["selection"]["outcomes"] == {"yosys_precheck": "passed", "clockcross": "violations"}
