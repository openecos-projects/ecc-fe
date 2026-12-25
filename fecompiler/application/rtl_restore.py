"""Browse and export RTL commits. Restoring live files requires a fresh plan."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from fecompiler.application.rtl_versions import _workspaces
from fecompiler.data.rtl_history import read_revision
from fecompiler.data.rtl_project import (
    digest as content_digest, local, parameters, project_lock, read_files, selected_files,
)


def _require_workspace(ws: Path) -> None:
    if local(ws) not in _workspaces(ws.parent) or not ws.is_dir():
        raise ValueError("Open a registered frontend workspace first.")


def _revision(ws: Path, revision: str) -> dict[str, bytes]:
    _require_workspace(ws)
    return read_revision(ws.parent, revision)


def revision_files(ws: Path, revision: str) -> list[str]:
    return list(_revision(ws, revision))


def revision_text(ws: Path, revision: str, path: str) -> str:
    files = _revision(ws, revision)
    if not isinstance(path, str) or path not in files:
        raise ValueError("Select a file in this RTL revision.")
    data = files[path]
    if len(data) > 2 * 1024 * 1024 or b"\0" in data:
        raise ValueError("Preview requires a UTF-8 text file up to 2 MiB.")
    return data.decode("utf-8")


def _write(path: Path, data: bytes) -> None:
    with local(path).open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _bundle(parent: Path, revision: str, files: dict[str, bytes]) -> Path:
    """All paths come from read_revision, which enforces portable RTL names."""
    if not local(parent).is_dir():
        raise ValueError("Select an existing export folder.")
    if any("$" in name for name in files):
        raise ValueError("Cannot export a literal dollar sign in an RTL filelist.")
    folder = Path(tempfile.mkdtemp(prefix=f"rtl-{revision[:12]}-", dir=parent))
    for name, data in files.items():
        path = folder / name
        local(path.parent).mkdir(parents=True, exist_ok=True)
        _write(path, data)
    dirs = dict.fromkeys(str(Path(name).parent) for name in files)
    lines = [f"-I {shlex.quote(directory)}" for directory in dirs]
    lines.extend(shlex.quote(name) for name in files)
    _write(folder / "design.f", ("\n".join(lines) + "\n").encode())
    return folder


def export_revision(ws: Path, revision: str, parent: Path) -> str:
    return str(_bundle(parent, revision, _revision(ws, revision)))


def _identity(path: Path) -> tuple[int, ...]:
    info = local(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Only ordinary, unshared RTL files can be restored: {path}")
    return (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns, info.st_mode)


def _live(ws: Path) -> dict[str, Path]:
    _require_workspace(ws)
    params = parameters(ws)
    if params.get("rtl_revision"):
        raise ValueError("Pinned RTL workspaces are read only.")
    return selected_files(ws, params)


@dataclass(frozen=True)
class _Plan:
    paths: dict[str, Path]
    identities: dict[str, tuple[int, ...]]
    current: dict[str, bytes]
    target: dict[str, bytes]
    digest: str

    @property
    def changes(self) -> list[str]:
        return [key for key in self.target if self.current[key] != self.target[key]]


def _plan(ws: Path, revision: str) -> _Plan:
    paths = _live(ws)
    target = read_revision(ws.parent, revision)
    if list(paths) != list(target):
        raise ValueError("The RTL selection or order differs. Export this revision instead.")
    identities = {name: _identity(path) for name, path in paths.items()}
    current = read_files(paths)
    for name, path in paths.items():
        if _identity(path) != identities[name]:
            raise ValueError(f"Source changed during restore planning: {path}")
        if current[name] != target[name] and (not identities[name][-1] & 0o222 or not os.access(path, os.W_OK)):
            raise ValueError(f"Read-only RTL source: {path}")
    confirmation = [
        str(ws), revision, content_digest(target), content_digest(current),
        [(name, str(path), identities[name]) for name, path in paths.items()],
    ]
    token = hashlib.sha256(json.dumps(confirmation).encode()).hexdigest()
    return _Plan(paths, identities, current, target, token)


def restore_plan(ws: Path, revision: str) -> dict:
    _require_workspace(ws)
    with project_lock(ws.parent):
        plan = _plan(ws, revision)
        return {"paths": [str(plan.paths[key]) for key in plan.changes], "digest": plan.digest}


def _replace(path: Path, expected: tuple[int, ...], data: bytes) -> None:
    """Stage beside the verified physical target. Never open a source link for writing."""
    parent = os.open(local(path.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    tmp = f".rtl-restore-{uuid4().hex}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        staged = os.fstat(fd)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fchmod(out.fileno(), expected[-1] & 0o777)
                os.fsync(out.fileno())
            if (not os.path.samestat(os.fstat(parent), local(path.parent).stat())
                    or _identity(path) != expected
                    or not os.path.samestat(staged, os.stat(tmp, dir_fd=parent, follow_symlinks=False))):
                raise ValueError(f"RTL source changed during restore: {path}")
            os.replace(tmp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            try:
                if os.path.samestat(staged, os.stat(tmp, dir_fd=parent, follow_symlinks=False)):
                    os.unlink(tmp, dir_fd=parent)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(parent)


def restore_revision(ws: Path, revision: str, digest: str) -> bool:
    _require_workspace(ws)
    with project_lock(ws.parent):
        plan = _plan(ws, revision)
        if digest != plan.digest:
            raise ValueError("RTL sources changed. Review the restore plan again.")
        if not plan.changes:
            return False
        area = local(ws.parent / ".ecos/backups")
        area.mkdir(mode=0o700, parents=True, exist_ok=True)
        backup = _bundle(area, revision, plan.current)
        record = {"restored_from": revision, "targets": {k: str(p) for k, p in plan.paths.items()}}
        _write(backup / "restore.json", json.dumps(record, indent=2).encode())
        if (read_files({k: backup / k for k in plan.paths}) != plan.current
                or _plan(ws, revision).digest != digest):
            raise ValueError("RTL inputs changed while backing up. Review the restore plan again.")
        written = {}
        try:
            for key in plan.changes:
                path = plan.paths[key]
                _replace(path, plan.identities[key], plan.target[key])
                written[key] = _identity(path)
            if (list(_live(ws).items()) != list(plan.paths.items())
                    or read_files(plan.paths) != plan.target
                    or any(_identity(path) != written.get(key, plan.identities[key])
                           for key, path in plan.paths.items())):
                raise ValueError("RTL sources changed during restore.")
        except (OSError, ValueError) as error:
            failed = []
            for key in reversed(written):
                path = plan.paths[key]
                try:
                    if read_files({key: path})[key] != plan.target[key]:
                        raise ValueError("File changed after restore.")
                    _replace(path, written[key], plan.current[key])
                except (OSError, ValueError):
                    failed.append(str(path))
            if failed:
                raise ValueError(f"Check {failed} before continuing. Original files backed up in {backup}") from error
            raise
        return True
