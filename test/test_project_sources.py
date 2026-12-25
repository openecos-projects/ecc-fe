import json
import shutil
from pathlib import Path

import pytest

from fecompiler.cli import main
from fecompiler.cli.project import sources
from fecompiler.cli.project.inspect import inspect_project
from fecompiler.runtime.workspace_api import WorkspaceRuntimeApi
from fecompiler.utility.workspace_lock import workspace_lock, WorkspaceBusyError


def cli(capsys, *args, expected=0):
    code = main.run([*map(str, args), "--json"])
    data = json.loads(capsys.readouterr().out)["records"][0]
    assert code == expected, data
    return data


@pytest.fixture
def design(tmp_path, capsys):
    src = tmp_path / "top.sv"
    src.write_text("module dut(input clk,output y);assign y=clk;endmodule\n")
    root = tmp_path / "my design"
    cli(capsys, "init", root, "--kind", "rtl", "--top", "dut", "--clock", "clk", "--rtl", src)
    return root, str(src), root / ".ecc-fe/template/origin/.rtl_sources.f"


def test_edit_and_reopen(design, tmp_path, capsys):
    root, top, listing = design
    other = tmp_path / "other space.v"
    other.write_text("module other(); endmodule\n")
    cli(capsys, "project", "add", other, "--project", root)
    cli(capsys, "project", "move", other, "--to", 1, "--project", root)
    assert inspect_project(str(root))["selection"]["paths"] == [str(other), top]
    cli(capsys, "project", "remove", other, "--project", root)
    assert other.is_file()
    cli(capsys, "project", "new", "defs.svh", "--project", root)
    assert (root / "include/defs.svh").is_file()
    assert not (root / "include/defs.svh").is_symlink()
    assert not list((root / "runs").iterdir())
    assert str(other) not in listing.read_text()


def test_rpc_conflicts_and_rollback(design, monkeypatch):
    root, top, listing = design
    original = listing.read_bytes()
    revision = inspect_project(str(root))["selection"]["revision"]
    new = root / "rtl/a.sv"
    change = dict(directory=str(root), revision=revision, paths=[top, str(new)],
                  create={"a.sv": "module a; endmodule\n"})
    with pytest.raises(ValueError, match="Top module"):
        sources.update_sources(**{**change, "paths": [str(new)]})
    assert not new.exists()
    assert listing.read_bytes() == original
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError("full")
        patch.setattr(sources, "atomic_write_text", fail)
        with pytest.raises(OSError, match="full"):
            sources.update_sources(**change)
    assert not new.exists()
    assert listing.read_bytes() == original
    rpc = WorkspaceRuntimeApi()
    new_info = rpc.project_update_sources(change)
    assert new_info["selection"]["paths"] == [top, str(new)]
    assert new.read_text() == change["create"]["a.sv"]
    with pytest.raises(ValueError, match="changed"):
        sources.update_sources(**change)
    with pytest.raises(FileExistsError):
        sources.update_sources(**{**change, "revision": new_info["selection"]["revision"]})
    assert new.read_text() == change["create"]["a.sv"]


def test_user_modified_and_saved_runs_are_protected(design):
    root, top, listing = design
    old = inspect_project(str(root))["selection"]
    run = root / "runs/check"
    shutil.copytree(root / ".ecc-fe/template", run)
    assert "revision" not in inspect_project(str(run))["selection"]
    listing.write_text(listing.read_text() + "+define+USER\n")
    assert "revision" not in inspect_project(str(root))["selection"]
    with pytest.raises(ValueError, match="changed"):
        sources.update_sources(str(root), old["revision"], [top], {})
    assert "+define+USER" in listing.read_text()


def test_direct_lock_and_unsafe_creation(design, tmp_path, capsys):
    _, top, _ = design
    root = tmp_path / "direct"
    cli(capsys, "init", "--workspace", root, "--kind", "rtl", "--top", "dut", "--rtl", top)
    rev = inspect_project(str(root))["selection"]["revision"]
    path = root / "rtl/new.v"
    with workspace_lock(root):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(1) as executor, pytest.raises(WorkspaceBusyError):
            executor.submit(sources.update_sources, str(root), rev, [top], {}).result()
    (root / "rtl").rename(root / "original-rtl")
    (root / "rtl").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="read only"):
        sources.update_sources(str(root), rev, [top, str(path)], {"new.v": ""})
    assert not (tmp_path / "new.v").exists()


def test_rollback_preserves_concurrent_edit(design, monkeypatch):
    root, top, listing = design
    original = listing.read_bytes()
    rev = inspect_project(str(root))["selection"]["revision"]
    new = root / "rtl/other.sv"

    def edit_then_fail(*args, **kwargs):
        new.write_text("saved by editor")
        raise OSError("write failed")

    monkeypatch.setattr(sources, "atomic_write_text", edit_then_fail)
    with pytest.raises(OSError):
        sources.update_sources(str(root), rev, [top, str(new)], {"other.sv": ""})
    assert new.read_text() == "saved by editor"
    assert listing.read_bytes() == original


def test_recheck_after_flushing_filelist(design, monkeypatch):
    root, top, listing = design
    rev = inspect_project(str(root))["selection"]["revision"]
    new = root / "rtl/other.sv"
    original = listing.read_bytes()
    fsync = sources.os.fsync

    def external_change(fd):
        fsync(fd)
        if any(listing.parent.glob("*.tmp")):
            listing.write_bytes(original + b"+define+EXTERNAL\n")

    monkeypatch.setattr(sources.os, "fsync", external_change)
    with pytest.raises(ValueError, match="changed"):
        sources.update_sources(str(root), rev, [top, str(new)], {"other.sv": ""})
    assert not new.exists()
    assert listing.read_bytes() == original + b"+define+EXTERNAL\n"


def test_relink_missing_top_in_place(design, tmp_path, capsys):
    root, top, listing = design
    other = tmp_path / "other.v"
    other.write_text("module other; endmodule\n")
    cli(capsys, "project", "add", other, "--project", root)
    moved = tmp_path / "renamed top.sv"
    Path(top).rename(moved)
    assert any(item["role"] == "missing" and item["path"] == top
               for item in inspect_project(str(root))["files"])
    cli(capsys, "project", "replace", top, moved, "--project", root)
    assert inspect_project(str(root))["selection"]["paths"] == [str(moved), str(other)]
    assert top not in listing.read_text()


def test_source_flush_failure_rolls_back_batch(design, monkeypatch):
    root, top, listing = design
    original = listing.read_bytes()
    rev = inspect_project(str(root))["selection"]["revision"]
    create = {"ok.sv": "// first", "fail.sv": "// failed"}
    paths = [top, *(str(root / "rtl" / name) for name in create)]
    fsync = sources.os.fsync

    def fail_second(fd):
        if (root / "rtl/fail.sv").exists():
            raise OSError("source sync failed")
        fsync(fd)

    monkeypatch.setattr(sources.os, "fsync", fail_second)
    with pytest.raises(OSError, match="source sync failed"):
        sources.update_sources(str(root), rev, paths, create)
    assert list((root / "rtl").iterdir()) == [root / "rtl/top.sv"]
    assert (root / "rtl/top.sv").resolve() == Path(top)
    assert listing.read_bytes() == original


@pytest.mark.parametrize("direct", [False, True])
def test_file_tree_order_collision_and_archive(tmp_path, capsys, direct):
    root = tmp_path / "demo"
    local = root / "rtl/uart/common.sv"
    local.parent.mkdir(parents=True)
    local.write_text("// belongs to user")
    sources = tmp_path / "external source"
    a = sources / "uart/common.sv"
    b = sources / "spi/common.sv"
    header = sources / "include/defines.svh"
    for path in (a, b, header):
        path.parent.mkdir(parents=True)
    a.write_text("module dut(input clk);endmodule\n")
    b.write_text("module spi;endmodule\n")
    header.write_text("// include\n")
    target = ["--workspace", root] if direct else ["--project", root]
    cli(capsys, "init", *(target if direct else [root]), "--kind", "rtl",
        "--top", "dut", "--clock", "clk", "--rtl", a, "--rtl", b, "--rtl", header)
    listing = root / "filelists/design.f"
    assert listing.is_symlink() and not listing.readlink().is_absolute()
    info = inspect_project(str(root))["selection"]
    assert info["links"] == {str(a): "rtl/uart/common_2.sv", str(b): "rtl/spi/common.sv",
                             str(header): "include/defines.svh"}
    for path, rel in info["links"].items():
        assert (root / rel).is_symlink() and (root / rel).resolve() == Path(path)
    assert local.read_text() == "// belongs to user"
    assert not (root / "rtl").is_symlink()
    assert not (root / "include").is_symlink()
    cli(capsys, "project", "move", b, "--to", 1, *target)
    assert listing.read_text().index(str(b)) < listing.read_text().index(str(a))
    link = root / info["links"][str(b)]
    link.write_text("// edited through project\n")
    assert b.read_text() == "// edited through project\n"
    cli(capsys, "project", "remove", link, *target)
    assert not link.is_symlink()
    saved, = (root / "archive").rglob("common.sv")
    assert not saved.is_symlink() and saved.read_bytes() == b.read_bytes()
    b.write_text("// another edit")
    assert saved.read_text() == "// edited through project\n"
    assert str(b) not in listing.read_text()
    assert local.read_text() == "// belongs to user"


def test_undo_tree_changes_if_list_commit_fails(design, tmp_path, monkeypatch, capsys):
    root, top, listing = design
    other = tmp_path / "other.sv"
    other.write_text("module other;endmodule")
    cli(capsys, "project", "add", other, "--project", root)
    index = root / ".ecc-fe/files.json"
    before = index.read_bytes(), listing.read_bytes()
    selection = inspect_project(str(root))["selection"]
    replace = sources.os.replace

    def interrupt(src, dst):
        if dst == listing:
            raise OSError("commit failed")
        replace(src, dst)

    monkeypatch.setattr(sources.os, "replace", interrupt)
    with pytest.raises(OSError, match="commit failed"):
        sources.update_sources(str(root), selection["revision"], [top], {})
    assert (index.read_bytes(), listing.read_bytes()) == before
    assert (root / "rtl/other.sv").readlink() == other
    assert not (root / "archive").exists()
    assert inspect_project(str(root))["selection"] == selection


def test_repair_missing_link_and_protect_replaced_link(design, tmp_path):
    root, top, listing = design
    link = root / "rtl/top.sv"
    link.unlink()
    current = inspect_project(str(root))["selection"]
    assert current["missingLinks"] == ["rtl/top.sv"]
    repaired = sources.update_sources(str(root), current["revision"], [top], {})
    assert not repaired["selection"]["missingLinks"]
    assert link.readlink() == Path(top)
    link.unlink()
    link.write_text("mine")
    assert "reason" in inspect_project(str(root))["selection"]
    with pytest.raises(ValueError, match="read only"):
        sources.update_sources(str(root), repaired["selection"]["revision"], [top], {})
    assert link.read_text() == "mine" and top in listing.read_text()


def test_reserved_and_linked_directories_are_not_overwritten(tmp_path, capsys):
    top = tmp_path / "top.sv"
    top.write_text("module dut;endmodule")
    for conflict in ("filelists", "rtl", "manual"):
        root = tmp_path / conflict
        root.mkdir()
        if conflict == "manual":
            (root / "filelists").mkdir()
            (root / "filelists/design.f").write_text("user")
        else:
            (root / conflict).symlink_to(tmp_path, target_is_directory=True)
        cli(capsys, "init", root, "--kind", "rtl", "--top", "dut", "--rtl", top, expected=1)
        assert not (root / "ecc-fe.toml").exists()
        assert not (tmp_path / "design.f").exists()
        if conflict == "manual":
            assert (root / "filelists/design.f").read_text() == "user"
    assert top.read_text() == "module dut;endmodule"


@pytest.mark.parametrize("mode", ["link", "copy"])
@pytest.mark.parametrize("preserve", [True, False])
def test_wizard_import(tmp_path, mode, preserve):
    src = tmp_path / "input trees"
    top, other, header = src / "a/top.sv", src / "b/top.sv", src / "include/defs.svh"
    for path in (top, other, header):
        path.parent.mkdir(parents=True)
    top.write_text('`include "defs.svh"\nmodule dut;endmodule\n')
    other.write_text("module other;endmodule\n")
    header.write_text("// header\n")
    root = tmp_path / "my project"
    WorkspaceRuntimeApi().create_workspace(dict(
        directory=str(root), frontend_design_kind="generic_rtl", top_module="dut",
        rtl_list=list(map(str, [top, other, header, top])),
        rtl_import_mode=mode, rtl_preserve_structure=preserve,
    ))
    entries = [root / name for name in (
        "rtl/a/top.sv" if preserve else "rtl/top.sv",
        "rtl/b/top.sv" if preserve else "rtl/top_2.sv",
        "include/defs.svh",
    )]
    for original, entry in zip((top, other, header), entries, strict=True):
        assert entry.read_bytes() == original.read_bytes()
        assert entry.is_symlink() == (mode == "link")
    top.write_text("// changed")
    assert (entries[0].read_text() == "// changed") == (mode == "link")
    info = inspect_project(str(root))["selection"]
    assert info["paths"] == [str(p.resolve()) for p in entries]
    if mode == "copy":
        assert not info["links"]
        assert str(src) not in (root / "filelists/design.f").read_text()
        entries[1].write_text("// changed copy")
        assert other.read_text() == "module other;endmodule\n"


def test_copy_rejects_missing_includes_and_rolls_back(tmp_path):
    from fecompiler.data.project_files import project_files

    root = tmp_path / "project"
    root.mkdir()
    src = tmp_path / "top.sv"
    src.write_text('`include "defs.svh"\nmodule dut;endmodule\n')
    (tmp_path / "defs.svh").write_text("// not selected")
    with pytest.raises(ValueError, match="Cannot preserve include"):
        with project_files(root, root, [str(src)], mode="copy"):
            pytest.fail("unexpected copy")
    assert not list(root.iterdir())
    assert src.is_file()


@pytest.mark.parametrize("options", [
    {"rtl_import_mode": "move"}, {"rtl_preserve_structure": "false"},
])
def test_invalid_wizard_options_never_fall_back_to_link(tmp_path, options):
    from fecompiler.runtime.workspace_api import RuntimeApiError

    source = tmp_path / "top.v"
    source.write_text("module dut;endmodule")
    root = tmp_path / "demo"
    with pytest.raises(RuntimeApiError, match="Invalid RTL import options"):
        WorkspaceRuntimeApi().create_workspace(dict(
            directory=str(root), frontend_design_kind="generic_rtl", top_module="dut",
            rtl_list=[str(source)], **options,
        ))
    assert not root.exists()


def test_copy_rollback_on_partial_write(tmp_path, monkeypatch):
    from fecompiler.data.project_files import project_files

    root = tmp_path / "demo"
    root.mkdir()
    src = tmp_path / "top.sv"
    src.write_text("module dut;endmodule")
    monkeypatch.setattr(shutil, "copyfileobj", lambda source, dest: dest.write(b"partial"))
    with pytest.raises(OSError, match="Incomplete copy"):
        with project_files(root, root, [str(src)], mode="copy"):
            pytest.fail("unexpected copy")
    assert not list(root.iterdir())
    assert src.read_text() == "module dut;endmodule"
