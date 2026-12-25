import json

import pytest

from fecompiler.application.rtl_versions import commit, project_state, history
from fecompiler.cli.project.inspect import inspect_project
from fecompiler.cli.project.sources import update_sources
from fecompiler.data.rtl_project import check_binding
from fecompiler.data.workspace import CreateWorkspaceData, create_workspace
from fecompiler.tools.common.rtl_inputs import workspace_input_fingerprint


def setup(tmp_path, name="ws_0001", revision="", mode="link"):
    root = tmp_path / "chip"
    ws = root / name
    source = tmp_path / "external.sv"
    if not root.exists():
        source.write_text("module top; endmodule\n")
    config = {"rtl_revision": revision, "rtl_project_root": str(root),
              "Top module": "top", "Design Tool": "frontend"}
    workspace = create_workspace(CreateWorkspaceData(
        directory=str(ws), frontend_design_kind="generic_rtl",
        rtl_list=[str(source)], parameters=config, rtl_import_mode=mode,
    ))
    file = root / "project.json"
    manifest = json.loads(file.read_text()) if file.exists() else {
        "root_path": str(root), "project_type": "frontend", "name": "chip", "workspaces": [],
    }
    manifest["workspaces"].append({"workspace_id": name, "workspace_path": str(ws)})
    file.write_text(json.dumps(manifest))
    return source, ws, workspace


def test_manual_and_pinned(tmp_path):
    src, ws, live = setup(tmp_path)
    root = ws.parent
    assert (root / "rtl/external.sv").is_symlink()
    assert history(root) == []
    report = inspect_project(str(ws), approved=set())
    assert report["sourceRoot"] == str(root)
    paths = report["selection"]["paths"]
    assert paths == [str(src)]
    assert project_state(ws)["changes"] == [{"path": "rtl/external.sv", "status": "A"}]
    with pytest.raises(ValueError):
        commit(ws, "  ", "", paths)
    with pytest.raises(ValueError):
        commit(ws, "first", "", [])
    state = commit(ws, "初始版本", "", paths)
    oid = state["history"][0]["id"]
    assert state["changes"] == []
    original = src.read_bytes()
    check_binding(live, "prepare")
    assert (ws / "origin/rtl/external.sv").read_bytes() == original
    src.write_text("module top; wire x; endmodule\n")
    assert project_state(ws)["changes"][0]["status"] == "M"
    check_binding(live, "prepare")
    assert (ws / "origin/rtl/external.sv").read_bytes() == src.read_bytes()
    assert len(history(root)) == 1
    src.unlink()
    _, fixed, snapshot = setup(tmp_path, "100MHz", oid)
    assert (fixed / "origin/rtl/external.sv").read_bytes() == original
    assert "reason" in inspect_project(str(fixed))["selection"]
    assert project_state(fixed)["workspaces"][1]["revision"] == oid
    check_binding(snapshot, "prepare")
    target = fixed / "origin/rtl/external.sv"
    target.chmod(0o644)
    target.write_text("tampered")
    with pytest.raises(ValueError, match="Pinned RTL"):
        check_binding(snapshot, "review")
    assert not src.exists()


def test_shared_selection_and_status(tmp_path):
    src, first, a = setup(tmp_path)
    _, second, b = setup(tmp_path, "ws_0002")
    for ws, data in [(first, a), (second, b)]:
        flow = ws / "home/flow.json"
        state = json.loads(flow.read_text())
        state["steps"][0].update(state="Success", provenance={
            "inputs": {"source": workspace_input_fingerprint(data)}})
        flow.write_text(json.dumps(state))
    def statuses():
        return [item["status"] for item in project_state(first)["workspaces"]]
    assert statuses() == ["current", "current"]
    original = src.read_bytes()
    src.write_bytes(original + b"// changes")
    assert statuses() == ["outdated", "outdated"]
    src.write_bytes(original)
    assert statuses() == ["current", "current"]
    selection = inspect_project(str(first))["selection"]
    paths = [str(src), str(first.parent / "include/defs.svh")]
    update_sources(str(first), selection["revision"], paths, {"defs.svh": "// hi"})
    assert inspect_project(str(second))["selection"]["paths"] == paths
    assert statuses() == ["outdated", "outdated"]
    assert not history(first.parent)
    assert src.read_bytes() == original


def test_copy_and_redirect(tmp_path):
    src, ws, _ = setup(tmp_path, mode="copy")
    copy = ws.parent / "rtl/external.sv"
    assert copy.read_bytes() == src.read_bytes() and not copy.is_symlink()
    copy.unlink()
    copy.symlink_to(src)
    with pytest.raises(ValueError):
        commit(ws, "reject", "", [str(copy)])
    assert not history(ws.parent)


def test_commit_checks_headers_and_registered_workspace(tmp_path):
    source, ws, _ = setup(tmp_path)
    source.write_text('`include "defs.svh"\nmodule top; endmodule\n')
    header = tmp_path / "defs.svh"
    header.write_text("// common\n")
    with pytest.raises(ValueError, match="Select header"):
        commit(ws, "missing header", "", [str(source)])
    selection = inspect_project(str(ws))["selection"]
    paths = [str(source), str(header)]
    update_sources(str(ws), selection["revision"], paths, {})
    oid = commit(ws, "include common header", "", paths)["history"][0]["id"]
    _, fixed, data = setup(tmp_path, "fixed", oid)
    header.write_text("// new\n")
    check_binding(data, "prepare")
    assert (fixed / "origin/include/defs.svh").read_text() == "// common\n"
    assert project_state(ws)["changes"] == [{"path": "include/defs.svh", "status": "M"}]
    with pytest.raises(ValueError, match="read only"):
        commit(fixed, "blocked", oid, paths)
    with pytest.raises(ValueError, match="registered"):
        commit(ws.parent / "unregistered", "blocked", oid, paths)


def test_refuse_snapshot_overwrite_of_user_content(tmp_path):
    source, ws, data = setup(tmp_path)
    check_binding(data, "prepare")
    extra = ws / "origin/rtl/manual.sv"
    extra.write_text("user file")
    source.write_text("module top; wire x; endmodule")
    with pytest.raises(ValueError, match="snapshot was edited"):
        check_binding(data, "prepare")
    assert extra.read_text() == "user file"
