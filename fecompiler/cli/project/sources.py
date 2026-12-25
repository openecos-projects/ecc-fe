"""Transactional updates for explicit RTL selections. Never edit user filelists."""

import hashlib
import os
import re
import shlex
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from fecompiler.cli.project.layout import TEMPLATE_RELATIVE, enclosing_project
from fecompiler.data.project_files import MANAGED, project_files, read_links, source_folder
from fecompiler.tools.common.filelist import RTL_SOURCE_SUFFIXES, RTL_SUFFIXES
from fecompiler.tools.common.rtl_inputs import generated_rtl_text
from fecompiler.utility.atomic_write import atomic_write_text
from fecompiler.utility.workspace_lock import workspace_lock, workspace_lock_path


def source_selection(root: Path, base: Path, params: dict, moved: bool) -> dict:
    """A recognizable header alone cannot authorize overwriting a hand-edited list."""
    if params.get("rtl_revision"):
        return {"reason": "Pinned RTL versions are read only."}
    path = base / MANAGED
    if enclosing_project(str(root)) or root.parts[-2:] == TEMPLATE_RELATIVE.parts:
        return {"reason": "Saved runs and internal templates are read only. Open the project root."}
    if moved:
        return {"reason": "This project has moved. Refresh its paths with ECC-FE before editing."}
    if params.get("input_filelist") != str(path):
        return {"reason": "User-managed filelist. Edit the original list to change its inputs."}
    if path.resolve() != path or not path.is_file():
        return {"reason": "The generated filelist is missing or linked."}
    raw = path.read_bytes()
    try:
        entries = [shlex.split(line) for line in raw.decode().splitlines()[1:]
                   if not line.startswith("+incdir+")]
        paths = [entry[0] for entry in entries if len(entry) == 1]
        if not paths or generated_rtl_text(paths).encode() != raw:
            raise ValueError
    except ValueError:
        return {"reason": "The generated filelist was edited outside ECC-FE. Changes are protected."}
    try:
        view, index = read_links(root, base, paths)
    except (OSError, ValueError) as error:
        return {"reason": f"Check project links before editing: {error}"}
    digest = hashlib.sha256()
    for data in (
        raw, index, repr(view.get("missingLinks")).encode(),
        (base / "home/parameters.json").read_bytes() if base != root / ".ecos" else b"",
        (root / "ecc-fe.toml").read_bytes() if (root / "ecc-fe.toml").is_file() else b"",
    ):
        digest.update(hashlib.sha256(data).digest())
    return {"revision": digest.hexdigest(), "paths": paths, **view}


@contextmanager
def _create(root: Path, name: str, content: str):
    """Create exclusively. Undo only a file still owned by this operation on failure."""
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_ .-]*\.(?:svh?|vh?)", name, re.I):
        raise ValueError("Choose an RTL filename such as counter.sv, without a directory.")
    if not isinstance(content, str) or "\0" in content or len(content.encode()) > 2 * 1024 * 1024:
        raise ValueError("New RTL files require at most 2 MiB of text.")
    folder = root / source_folder(Path(name))
    made_dir = not folder.exists()
    if made_dir:
        folder.mkdir()
    try:
        directory = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
                         dir_fd=directory)
            identity = os.fstat(fd)
            try:
                # Snapshot our own writes before syncing. A failed sync still
                # needs to roll back this batch, while later edits must survive.
                with os.fdopen(fd, "wb", buffering=0) as stream:
                    remaining = memoryview(content.encode("utf-8"))
                    while remaining:
                        written = stream.write(remaining)
                        if not written:
                            raise OSError(f"Could not write {folder / name}")
                        remaining = remaining[written:]
                        identity = os.fstat(stream.fileno())
                    os.fsync(stream.fileno())
                yield
            except BaseException as failure:
                try:
                    current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    raise failure
                if (os.path.samestat(identity, current)
                        and identity.st_ctime_ns == current.st_ctime_ns
                        and identity.st_size == current.st_size):
                    os.unlink(name, dir_fd=directory)
                    raise
                raise OSError(f"New source changed during save. Preserved {folder / name}. "
                              f"Original error: {failure}") from failure
        finally:
            os.close(directory)
    except BaseException:
        if made_dir and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
        raise


def _validate_sources(paths: list[str], report: dict) -> None:
    from fecompiler.cli.commands import _generic_init_issues
    from fecompiler.cli.core.inputs import InitInput
    from fecompiler.cli.core.types import OutputMode

    for name in paths:
        path = Path(name)
        if (path.resolve() != path or not path.is_file() or path.suffix.lower() not in RTL_SUFFIXES
                or any(char in name for char in "\r\n$") or "+" in str(path.parent)):
            raise ValueError(f"Missing, linked or unsupported RTL input: {path}")
    units = tuple(p for p in paths if Path(p).suffix.lower() in RTL_SOURCE_SUFFIXES)
    issues = _generic_init_issues(InitInput(
        workspace=None, output_mode=OutputMode.TEXT, top=report["top"],
        clock=report["clock"], rtl=units,
    ))
    for issue in issues:
        if issue["severity"] == "error":
            raise ValueError(issue["message"])


def update_sources(directory: str, revision: str, paths: list[str], create: dict[str, str]) -> dict[str, Any]:
    from fecompiler.cli.project.inspect import inspect_project

    from fecompiler.data.rtl_project import parameters, shared_root
    workspace = Path(directory).resolve()
    shared = shared_root(workspace, parameters(workspace)) if (workspace / "home").is_dir() else None
    root = shared or workspace
    if (not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths)
            or len(set(paths)) != len(paths) or not isinstance(create, dict)):
        raise ValueError("Provide an ordered selection of unique RTL paths.")
    base = (root / ".ecos" if shared else
            root if (root / "home").is_dir() else root / TEMPLATE_RELATIVE)
    target = base / MANAGED

    def current():
        report = inspect_project(str(workspace), approved=set())
        selected = report.get("selection", {})
        if not selected.get("revision") or selected["revision"] != revision:
            raise ValueError("Source selection changed or is read only. Reopen the project and retry.")
        return report

    current()
    if any(path.is_symlink() or (path.exists() and path.stat().st_nlink != 1)
           for path in (workspace_lock_path(base), base / ".ecc-fe.lock")):
        raise ValueError("Unsafe workspace lock file.")
    with workspace_lock(base), ExitStack() as staged:
        report = current()
        if (not create and paths == report["selection"]["paths"]
                and report["selection"].get("missingLinks") == []):
            return report
        for name, content in create.items():
            if not isinstance(name, str) or str(root / source_folder(Path(name)) / name) not in paths:
                raise ValueError("New files must be in the source selection.")
            staged.enter_context(_create(root, name, content))
        _validate_sources(paths, report)
        content = generated_rtl_text(paths)
        def publish_links():
            current()
            original = target.read_bytes()
            staged.enter_context(project_files(root, base, paths, report["selection"]))
            if target.resolve() != target or target.read_bytes() != original:
                raise ValueError("Source selection changed during save.")

        atomic_write_text(target, content, before_replace=publish_links)
    return inspect_project(str(workspace), approved=set())
