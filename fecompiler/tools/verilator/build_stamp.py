"""Remember what a simulation program was built from.

A built program may be reused instead of rebuilt, but only while it still
corresponds to its inputs. After a successful build a stamp is written beside
the program: the build command and a hash of every file the build read. The
files come from the dependency files Verilator and the C++ compiler leave in
the build directory, so included headers are covered as well as the sources
named on the command line.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from fecompiler.tools.common.tool_identity import executable_identity

# Earlier stamps could reuse objects after a change in header or library lookup.
_SCHEMA_VERSION = 4


def _tool(command: Sequence[str]) -> dict:
    return executable_identity("verilator", shutil.which(str(command[0])))


def stamp_path(program: Path) -> Path:
    return program.with_name(program.name + ".build.json")


def record_build(
    program: Path, build_dir: Path, command: Sequence[str], inputs: Iterable[str]
) -> None:
    """Write the stamp of a program that was just built."""
    stamp_path(program).write_text(
        json.dumps(_stamp(program, build_dir, command, inputs), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


@dataclass(frozen=True, slots=True)
class BuildStatus:
    stale_reason: str | None
    incremental: bool = False


def build_status(program: Path, command: Sequence[str], inputs: Iterable[str]) -> BuildStatus:
    """Decide whether the binary or just its intermediate objects can be reused."""
    if not program.is_file():
        return BuildStatus("the program does not exist")
    try:
        recorded = json.loads(stamp_path(program).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return BuildStatus("it has no build record")
    if not isinstance(recorded, dict) or recorded.get("schema_version") != _SCHEMA_VERSION:
        return BuildStatus("its build record is not readable")
    if recorded.get("command") != [str(item) for item in command]:
        return BuildStatus("the build command changed")
    if recorded.get("tool") != _tool(command):
        return BuildStatus("the Verilator installation changed")
    if not _matches_program(program, recorded):
        return BuildStatus("the simulation binary changed")
    files = recorded.get("files")
    if not isinstance(files, dict):
        return BuildStatus("its build record is not readable")
    explicit = _explicit(inputs)
    if explicit != recorded.get("inputs"):
        return BuildStatus("the resolved build inputs changed")
    paths = set(files).union(explicit)
    changed = sorted(path for path in paths if not files.get(path) or files[path] != _sha256(Path(path)))
    if not changed:
        return BuildStatus(None, incremental=True)

    # Make only notices newer prerequisites. Archives and checkouts can restore
    # changed sources with timestamps older than the objects they should replace.
    try:
        built = max(program.stat().st_mtime_ns, stamp_path(program).stat().st_mtime_ns)
        incremental = all(path in files and Path(path).stat().st_mtime_ns > built for path in changed)
    except OSError:
        incremental = False
    more = f" and {len(changed) - 1} more" if len(changed) > 1 else ""
    return BuildStatus(f"{changed[0]}{more} changed since it was built", incremental=incremental)


def _matches_program(program: Path, recorded: dict) -> bool:
    return bool(recorded.get("program_sha256")) and os.access(program, os.X_OK) and (
        recorded["program_sha256"] == _sha256(program)
    )


def _stamp(program: Path, build_dir: Path, command: Sequence[str], inputs: Iterable[str]) -> dict[str, object]:
    explicit = _explicit(inputs)
    paths = {*explicit, *_dependencies(build_dir)}
    return {
        "schema_version": _SCHEMA_VERSION,
        "command": [str(item) for item in command],
        "tool": _tool(command),
        "program_sha256": _sha256(program),
        "inputs": explicit,
        "files": {path: _sha256(Path(path)) for path in sorted(paths)},
    }


def _explicit(inputs: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(str(Path(item).expanduser().resolve()) for item in inputs if str(item).strip()))


def _dependencies(build_dir: Path) -> set[str]:
    """Return every file outside *build_dir* that its dependency files name."""
    root = build_dir.resolve()
    found: set[str] = set()
    for dependency_file in sorted(root.glob("*.d")):
        try:
            text = dependency_file.read_text(encoding="utf-8", errors="replace")
            tokens = shlex.split(text.replace("\\\n", " "), comments=False)
        except (OSError, ValueError):
            continue
        separator = next(
            (index for index, token in enumerate(tokens) if token.endswith(":")), None
        )
        if separator is None:
            continue
        for token in tokens[separator + 1 :]:
            if not token or token == "\\":
                continue
            path = Path(token)
            # The compiler runs in the build directory, Verilator where it was started.
            candidates = [path] if path.is_absolute() else [root / path, Path.cwd() / path]
            resolved = next(
                (item.resolve() for item in candidates if item.exists()), candidates[0].resolve()
            )
            if root != resolved and root not in resolved.parents:
                found.add(str(resolved))
    return found


def _sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


__all__ = ["BuildStatus", "build_status", "record_build", "stamp_path"]
