"""History operations always use disposable projects and source files."""
import json
import os
from pathlib import Path

import pytest

from fecompiler.application import rtl_restore
from fecompiler.application.rtl_restore import (
    export_revision, restore_plan, restore_revision, revision_files, revision_text,
)
from fecompiler.application.rtl_versions import history
from fecompiler.data.rtl_history import commit_revision
from fecompiler.data.rtl_project import parameters, read_files, selected_files
from fecompiler.data.workspace import CreateWorkspaceData, create_workspace
from fecompiler.tools.common.filelist import read_complete_filelist


def workspace(root, sources, name="ws_0001", revision=""):
    ws = root / name
    create_workspace(CreateWorkspaceData(
        directory=str(ws), frontend_design_kind="generic_rtl", rtl_list=[str(p) for p in sources],
        parameters={"rtl_revision": revision, "rtl_project_root": str(root),
                    "Top module": "top", "Design Tool": "frontend"},
    ))
    manifest = root / "project.json"
    data = json.loads(manifest.read_text()) if manifest.is_file() else {
        "name": "Chip", "project_type": "frontend", "root_path": str(root), "workspaces": [],
    }
    data["workspaces"].append({"workspace_id": name, "workspace_path": str(ws)})
    manifest.write_text(json.dumps(data))
    return ws


@pytest.fixture
def design(tmp_path):
    top = tmp_path / "top a.sv"
    header = tmp_path / "defs.svh"
    top.write_text("module top; endmodule\n")
    header.write_text("// 头文件\n")
    ws = workspace(tmp_path / "test chip", [top, header])
    files = read_files(selected_files(ws, parameters(ws)))
    revision = commit_revision(ws.parent, files, "Initial", "")
    return ws, [top, header], files, revision


def test_browse_and_export_never_need_live_sources(design, tmp_path):
    ws, sources, files, revision = design
    pinned = workspace(ws.parent, sources, "fixed", revision)
    for path in sources:
        path.unlink()
    assert revision_files(pinned, revision) == list(files)
    for path, data in files.items():
        assert revision_text(ws, revision, path) == data.decode()
    with pytest.raises(ValueError):
        revision_text(ws, revision, "../test.txt")
    with pytest.raises(ValueError):
        revision_files(tmp_path, revision)
    with pytest.raises(ValueError):
        revision_files(ws, "HEAD")
    export = Path(export_revision(pinned, revision, tmp_path))
    assert export.parent == tmp_path
    listing = export / "design.f"
    parsed = read_complete_filelist(listing)
    assert list(parsed.files) == [export / name for name in files]
    assert str(tmp_path) not in listing.read_text()
    for name, data in files.items():
        assert (export / name).read_bytes() == data and not (export / name).is_symlink()
    listing.write_text("User change")
    assert export_revision(ws, revision, tmp_path) != str(export)
    assert listing.read_text() == "User change"
    assert not any(path.exists() for path in sources)
    linked = tmp_path / "relinked"
    linked.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="link"):
        export_revision(ws, revision, linked)


@pytest.mark.parametrize("value", [b"\x00", b"\xff", b"A" * (2 * 1024 * 1024 + 1)])
def test_preview_text_only(design, value):
    ws, _, _, prior = design
    oid = commit_revision(ws.parent, {"rtl/example.sv": value}, "Large", prior)
    with pytest.raises(ValueError):
        revision_text(ws, oid, "rtl/example.sv")


def test_confirm_restore_persists_backup_no_commits(design):
    ws, sources, files, revision = design
    top, header = sources
    before = history(ws.parent)
    initial = restore_plan(ws, revision)
    assert initial["paths"] == []
    assert not restore_revision(ws, revision, initial["digest"])
    assert not (ws.parent / ".ecos/backups").exists()
    top.write_bytes(b"working copy\n")
    top.chmod(0o640)
    link = ws.parent / next(iter(files))
    link_id = link.lstat().st_ino
    header_id = header.stat().st_ino
    plan = restore_plan(ws, revision)
    assert plan["paths"] == [str(top)]
    assert restore_revision(ws, revision, plan["digest"])
    assert read_files(selected_files(ws, parameters(ws))) == files
    assert os.readlink(link) == str(top) and link.lstat().st_ino == link_id
    assert top.stat().st_mode & 0o777 == 0o640
    assert header.stat().st_ino == header_id
    assert history(ws.parent) == before
    backup, = (ws.parent / ".ecos/backups").iterdir()
    assert (backup / next(iter(files))).read_bytes() == b"working copy\n"
    assert json.loads((backup / "restore.json").read_text())["restored_from"] == revision
    with pytest.raises(ValueError, match="changed"):
        restore_revision(ws, revision, plan["digest"])


def test_wrong_commit_changed_contents_or_identical_replacement_rejected(design):
    ws, (top, _), files, revision = design
    top.write_bytes(b"changed")
    token = restore_plan(ws, revision)["digest"]
    changed = dict.fromkeys(files, b"another")
    other = commit_revision(ws.parent, changed, "other", revision)
    with pytest.raises(ValueError, match="changed"):
        restore_revision(ws, other, token)
    tmp = top.with_suffix(".tmp")
    tmp.write_bytes(top.read_bytes())
    tmp.replace(top)
    with pytest.raises(ValueError, match="changed"):
        restore_revision(ws, revision, token)
    token = restore_plan(ws, revision)["digest"]
    top.write_bytes(b"again")
    with pytest.raises(ValueError, match="changed"):
        restore_revision(ws, revision, token)
    assert top.read_bytes() == b"again"
    assert not (ws.parent / ".ecos/backups").exists()


def test_selection_order_pinned_workspace_links_and_hardlinks(design, tmp_path):
    ws, sources, files, revision = design
    pinned = workspace(ws.parent, sources, "fixed", revision)
    with pytest.raises(ValueError, match="Pinned"):
        restore_plan(pinned, revision)
    reordered = commit_revision(ws.parent, dict(reversed(files.items())), "reverse", revision)
    with pytest.raises(ValueError, match="order"):
        restore_plan(ws, reordered)
    changed = commit_revision(ws.parent, {"rtl/new.sv": b"new"}, "replace", reordered)
    with pytest.raises(ValueError, match="selection"):
        restore_plan(ws, changed)
    top = sources[0]
    top.write_text("uncommitted")
    token = restore_plan(ws, revision)["digest"]
    alias = tmp_path / "alias"
    alias.hardlink_to(top)
    with pytest.raises(ValueError):
        restore_revision(ws, revision, token)
    top.unlink()
    top.symlink_to(alias)
    with pytest.raises(ValueError):
        restore_revision(ws, revision, token)
    assert alias.read_text() == "uncommitted" and top.is_symlink()


def test_backup_redirection_and_changed_during_backup(design, tmp_path, monkeypatch):
    ws, sources, _, revision = design
    sources[0].write_text("uncommitted")
    token = restore_plan(ws, revision)["digest"]
    redirected = ws.parent / ".ecos/backups"
    redirected.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="link"):
        restore_revision(ws, revision, token)
    redirected.unlink()
    bundle = rtl_restore._bundle

    def edit(*args):
        result = bundle(*args)
        sources[1].write_text("concurrent edit")
        return result

    monkeypatch.setattr(rtl_restore, "_bundle", edit)
    with pytest.raises(ValueError, match="changed"):
        restore_revision(ws, revision, token)
    assert [path.read_text() for path in sources] == ["uncommitted", "concurrent edit"]


def test_failure_halfway_rolls_back_only_our_writes(design, monkeypatch):
    ws, sources, _, revision = design
    for path in sources:
        path.write_text("uncommitted")
    token = restore_plan(ws, revision)["digest"]
    replace = rtl_restore._replace

    def fail(path, *args):
        if path == sources[-1]:
            raise OSError("disk full")
        replace(path, *args)

    monkeypatch.setattr(rtl_restore, "_replace", fail)
    with pytest.raises(OSError, match="disk full"):
        restore_revision(ws, revision, token)
    assert [path.read_text() for path in sources] == ["uncommitted"] * 2
    assert len(history(ws.parent)) == 1


def test_rollback_never_overwrites_external_edits(design, monkeypatch):
    ws, sources, _, revision = design
    for path in sources:
        path.write_text("uncommitted")
    token = restore_plan(ws, revision)["digest"]
    replace = rtl_restore._replace

    def concurrent_edit(path, *args):
        if path == sources[-1]:
            sources[0].write_text("edited outside Studio")
            raise OSError("second write interrupted")
        replace(path, *args)

    monkeypatch.setattr(rtl_restore, "_replace", concurrent_edit)
    with pytest.raises(ValueError, match="backed up"):
        restore_revision(ws, revision, token)
    assert [path.read_text() for path in sources] == ["edited outside Studio", "uncommitted"]
    backup, = (ws.parent / ".ecos/backups").iterdir()
    assert (backup / "rtl/top a.sv").read_text() == "uncommitted"
