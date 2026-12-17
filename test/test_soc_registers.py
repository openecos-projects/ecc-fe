"""The generation command stays optional. Real exports use the pinned SoC decoder."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from fecompiler.cli import main
from fecompiler.soc import registers


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "test/registers/demo.rdl"
SOC = ROOT / "fecompiler/thirdparty/SoC/ysyxSoCFull.v"
BENCH = ROOT / "test/registers/apb_tb.sv"
needs_peakrdl = pytest.mark.skipif(not shutil.which("peakrdl"), reason="optional PeakRDL not on PATH")


def _call(capsys, source, output, top="demo", *, expected=0):
    code = main.run(["soc", "registers", str(source), "--top", top, "-o", str(output), "--json"])
    result = json.loads(capsys.readouterr().out)["records"][0]
    assert code == expected, result
    return result


def test_missing_optional_tool(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PATH", "")
    result = _call(capsys, SOURCE, tmp_path / "out", expected=1)
    assert result["error"] == "register_generation_failed"
    assert "peakrdl not found" in result["message"]
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("text", ["<% die; %>", '`include "other.rdl"'])
def test_non_static_spec_is_not_run(tmp_path, capsys, text):
    source = tmp_path / "bad.rdl"
    source.write_text(text)
    result = _call(capsys, source, tmp_path / "out", expected=2)
    assert result["error"] == "invalid_register_input"
    assert not (tmp_path / "out").exists()


def test_reject_invalid_paths_and_preserve_existing_output(tmp_path, capsys):
    sentinel = tmp_path / "demo.h"
    sentinel.write_text("previous")
    for source, top, dest in (
        (SOURCE, "demo", tmp_path),
        (SOURCE, "../demo", tmp_path / "out"),
        (tmp_path / "absent.rdl", "demo", tmp_path / "out"),
    ):
        result = _call(capsys, source, dest, top, expected=2)
        assert result["error"] == "invalid_register_input"
    assert sentinel.read_text() == "previous"
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("failure", ["missing", "timeout", "failed", None])
def test_only_complete_exports_are_published(tmp_path, capsys, monkeypatch, failure):
    tool = tmp_path / "peakrdl"
    tool.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    source = tmp_path / "输入 file.rdl"
    source.write_text("addrmap other {};")
    output = tmp_path / "new output"

    def fake_run(cmd, *, cwd, timeout, **kwargs):
        assert cmd[:3] == [str(tool), "--peakrdl-cfg", "peakrdl.toml"]
        if cmd[3].startswith("--"):
            return subprocess.CompletedProcess(cmd, 0, "test-tool", "")
        assert cmd[4:7] == ["bundle/source.rdl", "--top", "other"]
        assert (cwd / cmd[4]).read_text() == "addrmap other {};"
        dest = cwd / cmd[cmd.index("-o") + 1]
        if cmd[3] == "regblock":
            source.write_text("concurrent edit")
            dest.mkdir()
            (dest / "other_pkg.sv").write_text("package")
            (dest / "other.sv").write_text("module")
        elif cmd[3] == "html":
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout)
            if failure == "failed":
                return subprocess.CompletedProcess(cmd, 1, "", "export failed")
            if not failure:
                dest.mkdir()
                (dest / "index.html").write_text("map")
        else:
            dest.write_text(cmd[3])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(registers.subprocess, "run", fake_run)
    result = _call(capsys, source, output, "other", expected=1 if failure else 0)
    assert not list(tmp_path.glob(".registers-*"))
    if failure:
        assert result["error"] == "register_generation_failed"
        assert not output.exists()
    else:
        assert result["artifacts"]["header"] == "other.h"
        assert (output / "source.rdl").read_text() == "addrmap other {};"


@needs_peakrdl
def test_address_conflict(tmp_path, capsys):
    source = tmp_path / "overlap.rdl"
    source.write_text(SOURCE.read_text().replace("@ 0x10", "@ 0x0"))
    result = _call(capsys, source, tmp_path / "out", expected=1)
    assert "overlap" in result["message"]
    assert "control" in result["message"] and "ident" in result["message"]
    assert not (tmp_path / "out").exists()


@needs_peakrdl
@pytest.mark.skipif(not (shutil.which("cc") and shutil.which("verilator") and SOC.is_file()),
                    reason="needs a C compiler, Verilator and the ysyxSoC harness")
@pytest.mark.parametrize("active,hole", [(0x10, 0x20), (0x20, 0x10)])
def test_address_move_across_exports_and_ysyx_bus(tmp_path, capsys, active, hole):
    source = tmp_path / "demo.rdl"
    source.write_text(SOURCE.read_text().replace("@ 0x10", f"@ {active:#x}"))
    out = tmp_path / "out"
    record = _call(capsys, source, out)
    assert record.pop("output") == str(out)
    assert record == json.loads((out / "registers.json").read_text())
    assert record["source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert (out / "source.rdl").read_bytes() == source.read_bytes()

    # Compare against offsets specified by the test, not values parsed from RTL.
    probe = f"""
        #include <stddef.h>
        #include "demo.h"
        _Static_assert(offsetof(demo_t, control) == {active}, "stale control offset");
    """
    subprocess.run(["cc", "-std=gnu11", "-fsyntax-only", "-x", "c", "-"],
                   cwd=out, input=probe, text=True, check=True, timeout=15)
    uvm = (out / "demo_uvm.sv").read_text()
    assert f"add_reg(this.control, 'h{active:x})" in uvm
    data = json.loads((out / "html/data/ral-data-0.json").read_text())
    assert [int(r["offset"], 16) for r in data if r["name"] == "control"] == [active]

    subprocess.run(
        ["verilator", "--binary", "--timing", "-j", "2", "--top-module", "apb_tb",
         "rtl/demo_pkg.sv", "rtl/demo.sv", str(SOC), str(BENCH)],
        cwd=out, check=True, timeout=120,
    )
    result = subprocess.run(
        ["obj_dir/Vapb_tb", f"+active={active:x}", f"+hole={hole:x}"],
        cwd=out, check=True, timeout=15, capture_output=True, text=True,
    )
    assert f"APB PASS active={active:08x} hole={hole:08x}" in result.stdout
