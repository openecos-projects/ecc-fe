"""Local Studio project browser. Inspection never commits or updates a run."""
from __future__ import annotations

import json
import os
from pathlib import Path

from fecompiler.data.rtl_history import commit_revision, list_revisions, read_revision
from fecompiler.data.rtl_project import (
    check_binding, local, parameters, project_lock, read_files, selected_files,
)
from fecompiler.data.workspace import load_workspace
from fecompiler.tools.common.rtl_inputs import workspace_input_fingerprint
from fecompiler.tools.common.sv_includes import include_names, include_targets


def _manifest(root: Path) -> dict | None:
    path = local(root / "project.json")
    if not path.is_file():
        return None
    manifest = json.loads(path.read_bytes())
    if manifest.get("project_type") != "frontend" or manifest.get("root_path") != str(root):
        return None
    return manifest


def history(root: Path) -> list[dict]:
    return list_revisions(root) if _manifest(root) else []


def _workspaces(root: Path) -> dict[Path, dict]:
    result = {}
    for entry in (_manifest(root) or {}).get("workspaces", []):
        name = entry.get("workspace_id", "")
        path = root / name
        if (not name or name.startswith(".") or path.parent != root or path.name != name
                or entry.get("workspace_path") != str(path) or path.is_symlink()
                or entry.get("status") == "archived"):
            continue
        result[path] = entry
    return result


def _status(path: Path, params: dict) -> str:
    flow = json.loads(local(path / "home/flow.json").read_bytes())
    workspace = load_workspace(str(path))
    if not workspace:
        return "missing"
    if params.get("rtl_revision"):
        check_binding(workspace, "verify")
    steps = flow.get("steps", [])
    if not steps or all(step.get("state") == "Unstart" for step in steps):
        return "unrun"
    if any(step.get("info", {}).get("stale") for step in steps):
        return "outdated"
    recorded = [step.get("provenance", {}).get("inputs", {}).get("source") for step in steps
                if step.get("state") == "Success"]
    if not recorded:
        return "unknown"
    # Fingerprints include the workspace-local origin path even for a shared filelist.
    current = workspace_input_fingerprint(workspace)
    return "current" if all(before == current for before in recorded) else "outdated"


def project_state(ws: Path) -> dict | None:
    root = ws.parent
    entries = _workspaces(root)
    if ws not in entries:
        return None
    result = {"root": str(root), "name": _manifest(root)["name"],
              "workspaces": [], "history": [], "changes": []}
    for path in entries:
        item = {"root": str(path), "name": path.name, "revision": "", "status": "missing"}
        try:
            params = parameters(path)
            item["revision"] = params.get("rtl_revision", "")
            item["status"] = _status(path, params)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if path == ws:
                result["error"] = str(exc)
        result["workspaces"].append(item)
    try:
        versions = result["history"] = list_revisions(root)
        params = parameters(ws)
        if params.get("rtl_revision"):
            return result
        current = read_files(selected_files(ws, params))
        previous = read_revision(root, versions[0]["id"]) if versions else {}
        old_order = {name: index for index, name in enumerate(previous)}
        for index, (name, content) in enumerate(current.items()):
            if name not in previous:
                result["changes"].append({"path": name, "status": "A"})
            elif previous[name] != content or old_order[name] != index:
                result["changes"].append({"path": name, "status": "M"})
        for name in previous.keys() - current.keys():
            result["changes"].append({"path": name, "status": "D"})
    except (OSError, ValueError) as exc:
        result["error"] = str(exc)
    return result


def _check_includes(paths: dict[str, Path], files: dict[str, bytes]) -> None:
    """Refuse a version that would silently depend on unselected external headers."""
    mapped = {path: key for key, path in paths.items()}
    dirs = list(dict.fromkeys(p.parent for p in paths.values()))
    logical = {Path("/") / name: name for name in paths}
    search = list(dict.fromkeys(p.parent for p in logical))
    for key, data in files.items():
        for name in include_names(data.decode(errors="replace")):
            if name is None or Path(name).is_absolute():
                raise ValueError(f"Cannot freeze a dynamic or absolute include in {key}.")
            src = paths[key]
            before = [mapped.get(p) for p in include_targets(name, src.parent, dirs)]
            roots = [(Path("/") / key).parent, *search]
            after = list(dict.fromkeys(logical[relative] for parent in roots
                        if (relative := Path(os.path.normpath(parent / name))) in logical))
            if not before or before != after[:len(before)] or None in before:
                raise ValueError(f"Select header {name} and preserve its include path before committing.")


def commit(ws: Path, message: str, expected_head: str, approved: list[str]) -> dict:
    root = ws.parent
    if ws not in _workspaces(root):
        raise ValueError("Open a registered frontend workspace first.")
    with project_lock(root):
        params = parameters(ws)
        paths = selected_files(ws, params)
        if list(map(str, paths.values())) != approved:
            raise ValueError("Selection changed. Refresh before committing.")
        files = read_files(paths)
        _check_includes(paths, files)
        commit_revision(root, files, message, expected_head)
    return project_state(ws)
