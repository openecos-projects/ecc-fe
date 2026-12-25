"""Project-local views of explicit generic RTL inputs. Never move the original."""

from __future__ import annotations

import json
import os
import shutil
import stat
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from fecompiler.tools.common.filelist import RTL_HEADER_SUFFIXES, RTL_SUFFIXES
from fecompiler.tools.common.sv_includes import include_names, include_targets
from fecompiler.utility.atomic_write import atomic_write_text

INDEX = Path(".ecc-fe/files.json")
DESIGN = Path("filelists/design.f")
MANAGED = Path("origin/.rtl_sources.f")


def source_folder(path: Path) -> str:
    return "include" if path.suffix.lower() in RTL_HEADER_SUFFIXES else "rtl"


def _listing(root: Path, base: Path) -> str:
    return os.path.relpath(base / MANAGED, root / DESIGN.parent)


def _safe_parent(root: Path, rel: Path) -> None:
    parent = root / rel.parent
    if parent.resolve() != parent:
        raise ValueError(f"Project folder is linked: {parent}")


def read_links(root: Path, base: Path, paths: list[str]) -> tuple[dict, bytes]:
    """Recognize only recorded links to declared inputs. Never adopt a foreign entry."""
    _safe_parent(root, INDEX)
    index = root / INDEX
    if index.is_symlink():
        raise ValueError(f"Linked project index: {index}")
    if not index.exists():
        return {}, b""
    if not index.is_file():
        raise ValueError(f"Invalid project index: {index}")
    raw = index.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("links"), dict):
        raise ValueError(f"Unsupported project index: {index}")
    links = data["links"]
    selected = set(paths)
    for target, name in links.items():
        src = Path(target)
        rel = Path(name) if isinstance(name, str) else Path()
        if (target not in selected or not src.is_absolute() or src.is_relative_to(root)
                or src.suffix.lower() not in RTL_SUFFIXES or len(rel.parts) < 2
                or rel.parts[0] != source_folder(src) or ".." in rel.parts
                or str(rel) != name or rel.suffix.lower() != src.suffix.lower()):
            raise ValueError(f"Invalid source link in {index}")
    if len(set(links.values())) != len(links):
        raise ValueError(f"Duplicate link in {index}")
    missing = []
    for target, name in [*links.items(), (_listing(root, base), str(DESIGN))]:
        rel = Path(name)
        _safe_parent(root, rel)
        entry = root / rel
        if entry.is_symlink():
            if os.readlink(entry) != target:
                raise ValueError(f"Project link was redirected: {entry}")
        elif entry.exists():
            raise ValueError(f"Project link was replaced by a local file: {entry}")
        else:
            missing.append(name)
    return {"links": links, "missingLinks": missing}, raw


def _allocate(root: Path, paths: list[str], old: dict[str, str], preserve: bool) -> dict[str, str]:
    external = [Path(p) for p in paths if not Path(p).is_relative_to(root)]
    if not external:
        return {}
    common = Path(os.path.commonpath([p.parent for p in external]))
    reserved = set(old.values())
    result = {}
    for src in external:
        if str(src) in old:
            result[str(src)] = old[str(src)]
            continue
        category = source_folder(src)
        parts = src.relative_to(common).parts
        # Avoid mirroring an entire home directory for unrelated source trees.
        if common == Path(common.anchor) or common == Path.home():
            parts = parts[-2:]
        if len(parts) > 1 and parts[0] in ("rtl", "include"):
            parts = parts[1:]
        rel = Path(category, *parts) if preserve else Path(category, src.name)
        _safe_parent(root, rel)
        candidate = rel
        i = 2
        while str(candidate) in reserved or os.path.lexists(root / candidate):
            candidate = rel.with_name(f"{rel.stem}_{i}{rel.suffix}")
            i += 1
        result[str(src)] = str(candidate)
        reserved.add(str(candidate))
    return result


def _undo_created(folder: int, name: str, identity: os.stat_result) -> None:
    try:
        current = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return
    if os.path.samestat(identity, current) and current.st_ctime_ns == identity.st_ctime_ns:
        os.unlink(name, dir_fd=folder)


class _Files:
    """Keep directory descriptors open until rollback can no longer be needed."""

    def __init__(self, root: Path, handles: ExitStack, undo: ExitStack):
        self.handles = handles
        self.undo = undo
        self.folders = {Path(): self._open(root)}

    def _open(self, path: Path, parent: int | None = None) -> int:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        self.handles.callback(os.close, fd)
        return fd

    def folder(self, rel: Path) -> int:
        if rel not in self.folders:
            parent = self.folder(rel.parent)
            try:
                os.mkdir(rel.name, dir_fd=parent)
            except FileExistsError:
                pass
            else:
                self.undo.callback(os.rmdir, rel.name, dir_fd=parent)
            self.folders[rel] = self._open(Path(rel.name), parent)
        return self.folders[rel]

    def link(self, rel: Path, target: str) -> None:
        fd = self.folder(rel.parent)
        os.symlink(target, rel.name, dir_fd=fd)
        self.undo.callback(_undo_created, fd, rel.name,
                           os.stat(rel.name, dir_fd=fd, follow_symlinks=False))

    def copy(self, rel: Path, target: str, *, allow_missing: bool = False) -> None:
        try:
            source = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if allow_missing:
                return
            raise
        with os.fdopen(source, "rb") as stream:
            before = os.fstat(source)
            if not stat.S_ISREG(before.st_mode) or str(Path(target).resolve()) != target:
                raise ValueError(f"Source changed: {target}")
            dest = self.folder(rel.parent)
            out = os.open(rel.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=dest)
            with os.fdopen(out, "wb") as copy:
                try:
                    shutil.copyfileobj(stream, copy)
                    copy.flush()
                    if os.fstat(out).st_size != before.st_size:
                        raise OSError(f"Incomplete copy: {target}")
                    os.fsync(out)
                finally:
                    self.undo.callback(_undo_created, dest, rel.name, os.fstat(out))
            after = os.stat(target, follow_symlinks=False)
            if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
                raise ValueError(f"Source changed while copying: {target}")

    def detach(self, rel: Path, target: str, batch: Path) -> None:
        fd = self.folder(rel.parent)
        self.copy(batch / rel, target, allow_missing=True)
        if os.readlink(rel.name, dir_fd=fd) != target:
            raise ValueError(f"Project link changed: {rel}")
        os.unlink(rel.name, dir_fd=fd)
        self.undo.callback(os.symlink, target, rel.name, dir_fd=fd)


def _check_copied_includes(paths: list[str], copies: list[str]) -> None:
    """Reject literal includes that still depend on originals or change resolution."""
    mapping = {Path(src): Path(dst) for src, dst in zip(paths, copies, strict=True)}
    before = list(dict.fromkeys(p.parent for p in mapping))
    after = list(dict.fromkeys(p.parent for p in mapping.values()))
    for src, dst in mapping.items():
        for name in include_names(dst.read_text(encoding="utf-8", errors="ignore")):
            if name is None:
                continue  # Macro expansion requires the actual compiler settings.
            targets = include_targets(name, src.parent, before)
            expected = tuple(mapping.get(p) for p in targets)
            if not targets or None in expected or expected != include_targets(name, dst.parent, after):
                raise ValueError(
                    f"Cannot preserve include '{name}' in {src}. "
                    "Select all headers and keep folder structure, or use Link."
                )


@contextmanager
def project_files(
    root: Path, base: Path, paths: list[str], previous: dict | None = None,
    *, mode: str = "link", preserve: bool = True,
):
    """Publish or roll back the visible tree with the caller's config/list write."""
    if not paths:
        yield paths
        return
    paths = list(dict.fromkeys(paths))
    prior, raw = read_links(root, base, (previous or {}).get("paths", []))
    if raw and (not previous or prior["links"] != previous.get("links")):
        raise ValueError("Project files changed. Reopen the project before saving.")
    old = prior.get("links", {})
    missing = prior.get("missingLinks", [])
    planned = _allocate(root, paths, old, preserve)
    links = {} if mode == "copy" else planned
    batch = Path("archive") / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    with ExitStack() as handles, ExitStack() as undo:
        files = _Files(root, handles, undo)
        if not raw or str(DESIGN) in missing:
            files.link(DESIGN, _listing(root, base))
        if mode == "copy":
            for target, name in planned.items():
                files.copy(Path(name), target)
            copies = [str(root / planned[p]) if p in planned else p for p in paths]
            _check_copied_includes(paths, copies)
            paths = copies
        for target, name in links.items():
            if target not in old or name in missing:
                files.link(Path(name), target)
        for target, name in old.items():
            if target not in links and name not in missing:
                files.detach(Path(name), target, batch)
        if not raw or links != old:
            folder = files.folder(INDEX.parent)
            data = json.loads(raw) if raw else {"version": 1}
            data["links"] = links
            content = json.dumps(data, indent=2) + "\n"
            if raw:
                index = root / INDEX
                if index.is_symlink() or index.read_bytes() != raw:
                    raise ValueError("Project index changed during save.")
                atomic_write_text(index, content)
                undo.callback(atomic_write_text, index, raw.decode())
            else:
                fd = os.open(INDEX.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=folder)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    try:
                        stream.write(content)
                        stream.flush()
                        os.fsync(fd)
                    finally:
                        undo.callback(_undo_created, folder, INDEX.name, os.fstat(fd))
        yield paths
        undo.pop_all()
