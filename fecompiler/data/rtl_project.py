"""Studio RTL source ownership and immutable experiment inputs."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from fecompiler.data.project_files import MANAGED, project_files
from fecompiler.data.rtl_history import read_revision
from fecompiler.tools.common.rtl_inputs import generated_rtl_text
from fecompiler.utility.atomic_write import atomic_write_json
from fecompiler.utility.workspace_lock import workspace_lock, workspace_lock_path


def local(path: Path) -> Path:
    if path.resolve() != path:
        raise ValueError(f"Unexpected link in RTL project: {path}")
    return path


def parameters(ws: Path) -> dict:
    return json.loads(local(ws / "home/parameters.json").read_bytes())


def shared_root(ws: Path, params: dict) -> Path | None:
    root = params.get("rtl_project_root")
    if not root or params.get("rtl_revision"):
        return None
    if root != str(ws.parent) or params.get("input_filelist") != str(ws.parent / ".ecos" / MANAGED):
        raise ValueError("Shared RTL project path changed. Check the workspace binding.")
    local(ws.parent / ".ecos" / MANAGED)
    return ws.parent


def project_lock(project: Path):
    area = local(project / ".ecos")
    lock = local(workspace_lock_path(area))
    if lock.exists() and (not lock.is_file() or lock.stat().st_nlink != 1):
        raise ValueError("Invalid project lock.")
    return workspace_lock(area)


@contextmanager
def studio_inputs(ws: Path, params: dict, paths: list[str], mode: str, preserve: bool):
    """First workspace publishes the live list. Later ones reuse it or pin a commit."""
    root = ws.parent
    if params["rtl_project_root"] != str(root) or local(ws).name.startswith("."):
        raise ValueError("Create the workspace directly inside its RTL project.")
    if ws.name in {"rtl", "include", "filelists", "archive", "tb", "constraints"}:
        raise ValueError("Choose a workspace name different from a project source folder.")
    revision = params.get("rtl_revision", "")
    if revision:
        files = read_revision(root, revision)
        install_snapshot(ws, files)
        yield [str(ws / "origin" / rel) for rel in files]
        return
    base = root / ".ecos"
    target = base / MANAGED
    with project_lock(root):
        if local(target).exists():
            from fecompiler.cli.project.sources import source_selection
            selection = source_selection(root, base, {"input_filelist": str(target)}, False)
            if not selection.get("revision") or selection.get("missingLinks"):
                raise ValueError(selection.get("reason", "Repair missing project links first."))
            yield selection["paths"]
            return
        if not paths or any(not Path(p).is_file() for p in paths):
            raise ValueError("Select existing RTL files for the new project.")
        with project_files(root, base, paths, mode=mode, preserve=preserve) as imported:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("x", encoding="utf-8") as stream:
                stream.write(generated_rtl_text(imported))
            try:
                yield imported
            except BaseException:
                target.unlink()
                raise


def selected_files(ws: Path, params: dict) -> dict[str, Path]:
    from fecompiler.cli.project.sources import source_selection
    parent = shared_root(ws, params)
    root, base = (parent, parent / ".ecos") if parent else (ws, ws)
    selection = source_selection(root, base, params, False)
    if not selection.get("revision") or selection.get("missingLinks"):
        raise ValueError(selection.get("reason", "Repair missing source links before committing."))
    result = {}
    for raw in selection["paths"]:
        path = local(Path(raw))
        name = selection.get("links", {}).get(raw)
        if not name and path.is_relative_to(root):
            name = str(path.relative_to(root))
        if not name or not name.startswith(("rtl/", "include/")) or name in result:
            raise ValueError(f"Select a managed RTL source: {path}")
        result[name] = path
    return result


def read_files(paths: dict[str, Path]) -> dict[str, bytes]:
    result = {}
    identities = {}
    for name, path in paths.items():
        if not local(path).is_file():
            raise ValueError(f"Missing RTL source: {path}")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, local(path).stat()):
                raise ValueError(f"Invalid RTL source: {path}")
            identities[path] = (info.st_ino, info.st_ctime_ns, info.st_size)
            result[name] = stream.read()
    for path, identity in identities.items():
        current = local(path).stat()
        if identity != (current.st_ino, current.st_ctime_ns, current.st_size):
            raise ValueError(f"Source changed while reading: {path}. Retry.")
    return result


def digest(files: dict[str, bytes]) -> str:
    return hashlib.sha256(json.dumps([
        (path, hashlib.sha256(data).hexdigest()) for path, data in files.items()
    ]).encode()).hexdigest()


def install_snapshot(ws: Path, files: dict[str, bytes]) -> None:
    """Replace only our own snapshot folders, never a symlink or unmanaged directory."""
    origin = local(ws / "origin")
    record = local(origin / ".rtl_snapshot.json")
    previous = json.loads(record.read_bytes()) if record.exists() else {}
    if previous.get("digest") == digest(files):
        if all(local(origin / name).read_bytes() == data for name, data in files.items()):
            return
        raise ValueError("Workspace RTL snapshot was modified.")
    with TemporaryDirectory(dir=origin, prefix=".rtl-") as temp:
        staging = Path(temp)
        for name, data in files.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o444)
        old = staging / "previous"
        old.mkdir()
        moves = []
        try:
            for name in ("rtl", "include"):
                dest = local(origin / name)
                if dest.exists():
                    if not previous or not dest.is_dir():
                        raise ValueError(f"Unmanaged workspace input directory: {dest}")
                    actual = {str(item.relative_to(origin)) for item in dest.rglob("*")
                              if item.is_symlink() or not item.is_dir()}
                    expected = {k for k in previous["files"] if k.startswith(name + "/")}
                    if actual != expected or any(
                        hashlib.sha256(local(origin / key).read_bytes()).hexdigest() != previous["files"][key]
                        for key in expected
                    ):
                        raise ValueError(f"Workspace snapshot was edited. Preserve your changes: {dest}")
                    dest.rename(old / name)
                    moves.append((old / name, dest))
                if (staging / name).exists():
                    (staging / name).rename(dest)
                    moves.append((dest, staging / name))
            atomic_write_json(record, {
                "digest": digest(files),
                "files": {key: hashlib.sha256(data).hexdigest() for key, data in files.items()},
            })
        except BaseException:
            for src, dst in reversed(moves):
                src.rename(dst)
            raise


def check_binding(workspace: dict, step: str) -> None:
    """Verify pinned input before reuse. Capture live RTL only when preparing a run."""
    if not workspace.get("rtl_project_root"):
        return
    ws = Path(workspace["directory"])
    params = parameters(ws)
    revision = params.get("rtl_revision")
    if revision:
        files = read_revision(ws.parent, revision)
        paths = {name: ws / "origin" / name for name in files}
        if (read_files(paths) != files or workspace["input_filelist"] != str(ws / MANAGED)
                or local(ws / MANAGED).read_text() != generated_rtl_text([str(p) for p in paths.values()])):
            raise ValueError("Pinned RTL inputs changed. Recreate this workspace from its commit.")
    elif step == "prepare":
        with project_lock(ws.parent):
            install_snapshot(ws, read_files(selected_files(ws, params)))
