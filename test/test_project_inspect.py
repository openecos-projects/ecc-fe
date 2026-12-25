import json
from pathlib import Path

from fecompiler.cli import main
from fecompiler.cli.project.inspect import inspect_project
from fecompiler.runtime.workspace_api import WorkspaceRuntimeApi


def cli(capsys, *args):
    code = main.run([*args, "--json"])
    return code, json.loads(capsys.readouterr().out)["records"][0]


def snapshot(root):
    return {path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in root.rglob("*")}


def test_unrun_project_cli_and_rpc_are_read_only(tmp_path, capsys):
    root = tmp_path / "my project"
    src = tmp_path / "design.sv"
    src.write_text("module dut_top(input clk,output y);assign y=clk;endmodule\n")
    listing = tmp_path / "top.f"
    nested = tmp_path / "rtl.f"
    listing.write_text("-f rtl.f\n")
    nested.write_text("design.sv\n")
    assert cli(capsys, "init", str(root), "--top", "dut_top", "--clock", "clk",
               "--filelist", str(listing))[0] == 0
    nested.write_text("design.sv\n+define+FLAG\nmissing.sv\n+incdir+gone\n")
    before = snapshot(root)
    code, info = cli(capsys, "project", "inspect", "--project", str(root))
    assert code == 0
    assert info["runs"] == [] and info["top"] == "dut_top" and info["clock"] == "clk"
    assert info["defines"] == ["FLAG"]
    files = info["files"]
    assert files[0] == {"path": str(src), "role": "source", "origin": str(nested)}
    assert [Path(f["path"]).name for f in files if f["role"] == "missing"] == ["missing.sv", "gone"]
    assert main.run(["project", "inspect", "--project", str(root)]) == 0
    output = capsys.readouterr().out
    assert f"source 1: {src} (from {nested})" in output
    assert f"missing: {tmp_path / 'missing.sv'} (from {nested})" in output
    rpc = WorkspaceRuntimeApi()
    request = {"directory": str(root), "approved": []}
    for path in (listing, nested):
        assert rpc.project_inspect(request) == {"requires_filelist": str(path)}
        request["approved"].append(str(path))
    assert rpc.project_inspect(request) == info
    assert snapshot(root) == before


def test_direct_and_missing_project(tmp_path, capsys):
    assert cli(capsys, "project", "inspect", "--project", str(tmp_path))[0] != 0
    root = tmp_path / "direct"
    src = tmp_path / "design.v"
    src.write_text("module dut_top(input a,output y);assign y=a;endmodule\n")
    assert cli(capsys, "init", "--workspace", str(root), "--kind", "rtl",
               "--top", "dut_top", "--rtl", str(src))[0] == 0
    before = snapshot(root)
    result = inspect_project(str(root))
    assert result["layout"] == "workspace"
    assert result["files"][0]["path"] == str(src)
    assert snapshot(root) == before


def test_copy_uses_its_own_sources_without_rewriting_either_project(tmp_path, capsys):
    import shutil

    root = tmp_path / "original"
    root.mkdir()
    src = root / "design.v"
    src.write_text("module dut_top(input a,output y);assign y=a;endmodule\n")
    assert cli(capsys, "init", str(root), "--kind", "rtl",
               "--top", "dut_top", "--rtl", str(src))[0] == 0
    copy = tmp_path / "copy of project"
    shutil.copytree(root, copy)
    before = snapshot(tmp_path)
    code, result = cli(capsys, "project", "inspect", "--project", str(copy))
    assert code == 0
    assert result["files"][0]["path"] == str(copy / src.name)
    assert result["files"][0]["origin"].startswith(str(copy) + "/")
    assert snapshot(tmp_path) == before
