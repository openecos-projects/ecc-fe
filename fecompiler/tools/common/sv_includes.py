"""Find the files SystemVerilog sources pull in with `` `include ``."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator
from pathlib import Path

from fecompiler.tools.common.sv_module import strip_sv_comments

_HDL_INCLUDE_SUFFIXES = frozenset({".h", ".inc", ".orig", ".sv", ".svh", ".v", ".vh"})
_INCLUDE = re.compile(r'"(?:[^"\\]|\\.)*"|(?P<directive>`include\b)(?:\s*"(?P<name>[^"\n]+)")?', re.DOTALL)


def include_names(text: str) -> Iterator[str | None]:
    """Yield inline and line-leading directives, using None for dynamic names."""
    if "`include" in text:
        # Consume complete strings so diagnostic text cannot start a directive.
        for match in _INCLUDE.finditer(strip_sv_comments(text)):
            if match["directive"]:
                yield match["name"]


def included_files(
    files: Iterable[str | Path], search_dirs: Iterable[str | Path] = (), *,
    local_first_only: bool = True, track_dynamic: bool = False,
) -> list[Path]:
    """Return every file *files* include, directly or through another include.

    A name is looked up beside the file that includes it, then in
    *search_dirs*. Set local_first_only=False for signatures shared by tools
    with different search orders. With track_dynamic, a macro include also
    binds the signature to candidate headers in the search directories.
    Missing literal names are left out:
    the tool that compiles the sources reports them. Includes in every
    `` `ifdef `` branch are followed, so the result may name more files than
    one particular build reads, never fewer.
    """
    roots = [Path(path).resolve() for path in files]
    directories = [Path(path) for path in search_dirs]
    seen = set(roots)
    found = []
    dynamic = False
    for name, targets in include_references(roots, directories, local_first_only=local_first_only):
        if name is None:
            dynamic = True
        for target in targets:
            if target not in seen:
                seen.add(target)
                found.append(target)
    if dynamic and track_dynamic:
        locations = [*directories, *(file.parent for file in roots)]
        for directory in dict.fromkeys(locations):
            if directory.is_dir():
                errors: list[OSError] = []
                for path in header_candidates(directory, errors):
                    if path not in seen:
                        seen.add(path)
                        found.append(path)
                if errors:
                    raise errors[0]
    return found


def include_references(
    files: Iterable[str | Path], search_dirs: Iterable[str | Path], *, local_first_only: bool = False,
) -> Iterator[tuple[str | None, tuple[Path, ...]]]:
    """Walk literal includes, reporting a missing target as () and a dynamic name as None.

    By default track both the local match (Slang) and the first search-path
    match (Verilator). Visit each file once, but retain every lookup in order.
    """
    for _, name, targets in include_sites(files, search_dirs, local_first_only=local_first_only):
        yield name, targets


def include_sites(
    files: Iterable[str | Path], search_dirs: Iterable[str | Path], *, local_first_only: bool = False,
) -> Iterator[tuple[Path, str | None, tuple[Path, ...]]]:
    """Like include_references, also identify the file containing each directive."""
    directories = [Path(directory) for directory in search_dirs]
    pending = [Path(path).resolve() for path in files]
    pending.reverse()
    seen = set(pending)
    while pending:
        current = pending.pop()
        try:
            text = current.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for name in include_names(text):
            if name is None:
                yield current, None, ()
                continue
            targets = include_targets(name, current.parent, directories, local_first_only=local_first_only)
            yield current, name, targets
            for target in targets:
                if target not in seen:
                    seen.add(target)
                    pending.append(target)


def include_targets(
    name: str, beside: Path, directories: list[Path], *, local_first_only: bool = False,
) -> tuple[Path, ...]:
    paths = include_matches(name, beside, directories, local_first_only=local_first_only)
    return tuple(dict.fromkeys(path.resolve() for path in paths))


def include_matches(
    name: str, beside: Path, directories: list[Path], *, local_first_only: bool = False,
) -> tuple[Path, ...]:
    """Return the paths as looked up, before resolving any symlink aliases."""
    local = beside / name
    targets = (local,) if local.is_file() else ()
    if targets and local_first_only:
        return targets
    for directory in directories:
        path = directory / name
        if path.is_file():
            return targets if path in targets else (*targets, path)
    return targets


def header_candidates(root: Path, walk_errors: list[OSError]) -> Iterator[Path]:
    """Conservative fallback for dynamic include names, following symlinks once."""
    visited_directories: set[tuple[int, int]] = set()
    for directory, child_directories, filenames in os.walk(
        root,
        followlinks=True,
        onerror=walk_errors.append,
    ):
        current = Path(directory)
        try:
            directory_stat = current.stat()
        except OSError as exc:
            walk_errors.append(exc)
            child_directories.clear()
            continue
        directory_identity = (directory_stat.st_dev, directory_stat.st_ino)
        if directory_identity in visited_directories:
            child_directories.clear()
            continue
        visited_directories.add(directory_identity)
        child_directories.sort()

        for filename in sorted(filenames):
            path = current / filename
            if path.suffix and path.suffix.lower() not in _HDL_INCLUDE_SUFFIXES:
                continue
            if path.is_file():
                yield path


__all__ = [
    "header_candidates", "include_matches", "include_names", "include_references", "include_sites",
    "include_targets", "included_files",
]
