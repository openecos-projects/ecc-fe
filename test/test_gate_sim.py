from __future__ import annotations

from types import SimpleNamespace

import pytest

from fecompiler.cli.handlers.handoff import _gate_passed
from fecompiler.tools.verilator import gate, stimulus
from fecompiler.tools.verilator.gate import _rows


def test_gate_trace_parser_preserves_four_state_values(tmp_path) -> None:
    trace = tmp_path / "trace.tsv"
    trace.write_text("0\t0\tXz\n1\t1\t01\n", encoding="ascii")

    assert _rows(trace, ["clk", "data"]) == [["0", "xz"], ["1", "01"]]


def test_gate_trace_parser_rejects_missing_or_misnumbered_samples(tmp_path) -> None:
    trace = tmp_path / "trace.tsv"
    trace.write_text("1\t0\n", encoding="ascii")

    try:
        _rows(trace, ["out"])
    except ValueError as error:
        assert "malformed sample 0" in str(error)
    else:
        raise AssertionError("malformed gate trace was accepted")


@pytest.mark.parametrize("value", ["", "oops", "04", "0;", "-1", "0 1"])
def test_gate_trace_rejects_non_values(tmp_path, value):
    trace = tmp_path / "trace.tsv"
    trace.write_text(f"0\t{value}\n")
    with pytest.raises(ValueError):
        _rows(trace, ["y"])


def test_gate_evidence_must_be_complete_and_successful() -> None:
    case = {
        "ok": True,
        "stimulus": {"samples": 3, "expected_samples": 3, "sampling": "complete",
                     "input_check": "passed", "vectors_sha256": "a" * 64},
        "gate_equivalence": {"status": "passed", "samples_rtl": 3, "samples_gate": 3,
                             "vectors_sha256": "a" * 64,
                             "expected_samples": 3, "compared": 3, "first_difference": None},
    }
    assert _gate_passed(case)
    for bad in (
        {"ok": False, "gate_equivalence": case["gate_equivalence"]},
        {"ok": True, "gate_equivalence": {"status": "incomplete", "samples_rtl": 3, "samples_gate": 3}},
        {"ok": True, "gate_equivalence": {"status": "passed", "samples_rtl": 3, "samples_gate": 2}},
        {"ok": True, "gate_equivalence": {"status": "passed", "samples_rtl": True, "samples_gate": True}},
    ):
        assert not _gate_passed({**case, **bad})
    for key in ("samples_gate", "compared", "expected_samples", "first_difference", "vectors_sha256"):
        evidence = {**case["gate_equivalence"], key: 1}
        assert not _gate_passed({**case, "gate_equivalence": evidence})
        del evidence[key]
        assert not _gate_passed({**case, "gate_equivalence": evidence})
    assert not _gate_passed({**case, "stimulus": {"samples": 2, "expected_samples": 2}})


@pytest.fixture
def comparison(tmp_path, monkeypatch):
    source = tmp_path / "top.sv"
    source.write_text("module top #(parameter W=4)(output [W-1:0] y); assign y=0; endmodule")
    bench = tmp_path / "tb.sv"
    bench.write_text('  top #(.W(8)) dut (.y(y));\ninitial fd = $fopen("samples.tsv", "w"); $fdisplay(fd, "%h", y);')
    folder = tmp_path / "round-2"
    folder.mkdir()
    vectors = folder / "vectors.hex"
    workspace = {"frontend_design_kind": "generic_rtl", "top_module": "top",
                 "origin_verilog": str(source)}
    info = {"source": str(bench), **stimulus.write_vectors(vectors, [0]), "expected_samples": 1,
            "columns": ["y"], "inputs": [], "input_bits": 0, "strategy": "clock_only"}
    monkeypatch.setattr(gate, "_resolve_yosys", lambda: "yosys")
    monkeypatch.setattr(gate, "tool_executable", lambda name: name)
    monkeypatch.setattr(gate, "_select_yosys_frontend", lambda *args: "read_verilog")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        assert kwargs["cwd"] == folder
        assert kwargs["session_dir"] == folder / "tool_session"
        if command[0] == "yosys":
            (folder / "gate_netlist.v").write_text(source.read_text())
        if command[0] == "vvp":
            trace = "rtl_samples.tsv" if command[2] == "rtl.vvp" else "gate_samples.tsv"
            (folder / trace).write_text("0\t00\n")
        return SimpleNamespace(returncode=0, timed_out=False, output="ECC_FE_STIMULUS_DONE 1")

    monkeypatch.setattr(gate, "run_tool", run)
    return workspace, info, folder, calls


def test_comparison_uses_round_vectors_and_elaborated_parameters(comparison):
    workspace, info, folder, calls = comparison
    args = ["+fault", "+label=two words"]
    result = gate.compare(workspace, info, plusargs=args)
    assert result["status"] == "passed", result
    assert len(calls) == 5
    assert [command for command, _ in calls if command[0] == "vvp"] == [
        ["vvp", "-N", "rtl.vvp", *args], ["vvp", "-N", "gate.vvp", *args],
    ]
    lines = (folder / "gate_synth.ys").read_text().splitlines()
    assert "synth -noabc -top top" in lines
    assert lines.count("check -assert") == 2
    for bench in ("rtl_tb.sv", "gate_tb.sv"):
        assert '"%b"' in (folder / bench).read_text()
    assert "top dut" in (folder / "gate_tb.sv").read_text()
    assert "top #(.W(8)) dut" in (folder / "rtl_tb.sv").read_text()
    assert _gate_passed({"ok": True, "gate_equivalence": result,
                         "stimulus": {**info, "samples": 1, "sampling": "complete", "input_check": "clock_only"}})


def test_matching_wrong_gate_inputs_are_not_evidence(comparison):
    workspace, info, folder, _ = comparison
    info.update(stimulus.write_vectors(folder / "vectors.hex", [1]))
    info.update(strategy="boundary_random", inputs=["a"], input_widths={"a": 2}, input_bits=2, columns=["a"])
    result = gate.compare(workspace, info, plusargs=[])
    assert result["status"] == "incomplete" and "a expected 1, got 0" in result["reason"]


def test_missing_tool_is_incomplete(comparison, monkeypatch):
    workspace, info, _, calls = comparison
    monkeypatch.setattr(gate, "_resolve_yosys", lambda: None)
    result = gate.compare(workspace, info, plusargs=[])
    assert result["status"] == "incomplete" and "required" in result["reason"]
    assert not calls


@pytest.mark.parametrize("stage", [0, 1, 2, 3, 4])
@pytest.mark.parametrize("timeout", [False, True])
def test_tool_failure_never_passes(comparison, monkeypatch, stage, timeout):
    workspace, info, _, calls = comparison
    original = gate.run_tool

    def run(command, **kwargs):
        if len(calls) == stage:
            return SimpleNamespace(returncode=1, timed_out=timeout, output="")
        return original(command, **kwargs)

    monkeypatch.setattr(gate, "run_tool", run)
    assert gate.compare(workspace, info, plusargs=[])["status"] == "incomplete"


def test_unsafe_yosys_input_is_rejected(comparison):
    workspace, info, _, calls = comparison
    workspace["top_module"] = "top; shell touch bad"
    assert "control characters" in gate.compare(workspace, info, plusargs=[])["reason"]
    assert not calls


def test_missing_vectors_is_incomplete(comparison):
    workspace, info, _, calls = comparison
    info["vectors"] += ".absent"
    assert gate.compare(workspace, info, plusargs=[])["status"] == "incomplete"
    assert not calls
