"""Find the files SystemVerilog sources pull in with `` `include ``."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from pathlib import Path

from fecompiler.tools.common.sv_module import strip_sv_comments

_INCLUDE = re.compile(r'`include\b(?:\s*"([^"\n]+)")?')


def included_files(
    files: Iterable[str | Path], search_dirs: Iterable[str | Path] = (), *,
    local_first_only: bool = True,
) -> list[Path]:
    """Return every file *files* include, directly or through another include.

    A name is looked up beside the file that includes it, then in
    *search_dirs*. Set local_first_only=False for signatures shared by tools
    with different search orders. Missing names are left out:
    the tool that compiles the sources reports them. Includes in every
    `` `ifdef `` branch are followed, so the result may name more files than
    one particular build reads, never fewer.
    """
    roots = [Path(path).resolve() for path in files]
    seen = set(roots)
    found = []
    for _, targets in include_references(roots, search_dirs, local_first_only=local_first_only):
        for target in targets:
            if target not in seen:
                seen.add(target)
                found.append(target)
    return found


def include_references(
    files: Iterable[str | Path], search_dirs: Iterable[str | Path], *, local_first_only: bool = False,
) -> Iterator[tuple[str | None, tuple[Path, ...]]]:
    """Walk literal includes, reporting a missing target as () and a dynamic name as None.

    By default track both the local match (Slang) and the first search-path
    match (Verilator). Visit each file once, but retain every lookup in order.
    """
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
        if "`include" not in text:
            continue
        for match in _INCLUDE.finditer(strip_sv_comments(text)):
            name = match.group(1)
            if name is None:
                yield None, ()
                continue
            targets = include_targets(name, current.parent, directories, local_first_only=local_first_only)
            yield name, targets
            for target in targets:
                if target not in seen:
                    seen.add(target)
                    pending.append(target)


def include_targets(
    name: str, beside: Path, directories: list[Path], *, local_first_only: bool = False,
) -> tuple[Path, ...]:
    local = beside / name
    targets = (local.resolve(),) if local.is_file() else ()
    if targets and local_first_only:
        return targets
    for directory in directories:
        path = directory / name
        if path.is_file():
            resolved = path.resolve()
            return targets if resolved in targets else (*targets, resolved)
    return targets


__all__ = ["include_references", "include_targets", "included_files"]
