"""Content identities shared by flow provenance and local build caches."""

from __future__ import annotations

import hashlib
import os
import shutil
from functools import lru_cache
from pathlib import Path
from typing import Any


# OSS CAD Suite can keep the launchers unchanged across tool upgrades.
_SUITE_PROGRAMS = {
    "verilator_bin": ("libexec/verilator_bin",),
    "iverilog": ("libexec/iverilog", "lib/ivl/ivl", "lib/ivl/ivlpp", "libexec/ivl", "libexec/ivlpp"),
    "vvp": ("libexec/vvp",),
    "yosys-witness": ("libexec/yosys-witness",),
    "yosys-abc": ("libexec/yosys-abc",),
    "eqy": ("libexec/eqy", "bin/tabbypy3"),
    "sby": ("libexec/sby", "bin/tabbypy3"),
}


@lru_cache(maxsize=128)
def _digest(path: Path, revision: tuple[int, ...]) -> str:
    # One flow checks the same tools repeatedly. The stat key includes ctime
    # and inode so overwrites and replacements with preserved mtime miss it.
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_identity(path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    result = {"path": str(resolved), "available": resolved.is_file()}
    if path != resolved:
        result["invoked_as"] = str(path)
    if not result["available"]:
        return result
    try:
        stat = resolved.stat()
        result.update(size=stat.st_size, mtime_ns=stat.st_mtime_ns)
        result["sha256"] = _digest(resolved, (
            stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
        ))
    except OSError:
        # Execute-only programs can still run. Preserve the metadata and
        # distinguish this case from a verified content digest.
        result["sha256"] = None
    else:
        # mtime invalidates the digest cache, but touching identical bytes
        # must not invalidate the flow result or the compiled program.
        del result["mtime_ns"]
    return result


def executable_identity(name: str, selected: str | None, *, mapping: bool = False) -> dict[str, Any]:
    if not selected:
        return {"path": name, "available": False}
    path = Path(selected).absolute()
    result = file_identity(path)
    companions: list[Path] = []
    if name == "verilator":
        binary = os.getenv("VERILATOR_BIN") or "verilator_bin"
        sibling = path.resolve().parent / binary
        if sibling.is_file() and os.access(sibling, os.X_OK):
            companions.append(sibling)
        elif found := shutil.which(binary):
            companions.append(Path(found).absolute())
        result["verilator_root"] = os.getenv("VERILATOR_ROOT", "")
        result["verilator_bin"] = binary
    elif name == "yosys":
        from fecompiler.tools.review.yosys_env import _yosys_runtime_env

        env = _yosys_runtime_env(str(path))
        result["plugin_path"] = env.get("YOSYS_PLUGINPATH", "")
        result["data_dir"] = env.get("YOSYS_DATDIR", "")
        plugin_dirs = [Path(p) for p in result["plugin_path"].split(os.pathsep) if p]
        if path.parent.name == "bin":
            root = path.parent.parent
            companions.append(root / "libexec/yosys")
            if mapping:
                companions.extend([root / "bin/yosys-abc", root / "libexec/yosys-abc"])
            plugin_dirs.append(root / "share/yosys/plugins")
        for directory in plugin_dirs:
            companions.extend(directory / f"slang.{ext}" for ext in ("so", "dylib", "dll"))
    # Verilator's Perl launcher first selects a second, possibly external,
    # launcher. Look next to the one it actually selected.
    for launcher in (path, *companions):
        if launcher.parent.name == "bin":
            root = launcher.parent.parent
            for item in _SUITE_PROGRAMS.get(launcher.name, ()):
                program = root / item
                if program.is_file():
                    companions.append(program)
    if companions:
        result["companions"] = [file_identity(p) for p in dict.fromkeys(companions) if p.is_file()]
    return result
