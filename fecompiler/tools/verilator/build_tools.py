"""Host tools used by Verilator's Make-based simulation builds."""

from __future__ import annotations

import os
import re
import shlex
import shutil
from pathlib import Path
from typing import Any

from fecompiler.tools.common.tool_identity import executable_identity, file_identity


def _makefile(verilator: str | None) -> Path | None:
    root = os.getenv("VERILATOR_ROOT")
    if root:
        return Path(root).absolute() / "include/verilated.mk"
    if not verilator:
        return None
    prefix = Path(verilator).resolve().parent.parent
    installed = prefix / "share/verilator/include/verilated.mk"
    return installed if installed.is_file() else prefix / "include/verilated.mk"


def _words(value: str) -> list[str]:
    try:
        return shlex.split(value)
    except ValueError:
        return []


def build_commands(verilator: str | None) -> dict[str, str]:
    """Read literal tool assignments without running Make during status checks."""
    config = _makefile(verilator)
    variables = {}
    if config and config.is_file():
        try:
            text = config.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        variables.update(re.findall(r"^[ \t]*(CXX|LINK|AR)[ \t]*:?=[ \t]*([^#\r\n]*)", text, re.MULTILINE))

    # Ordinary environment CXX does not override the installed Makefile.
    # Command-line assignments inherited through MAKEFLAGS do.
    flags = _words(os.getenv("MAKEFLAGS", ""))
    if "-e" in flags or "--environment-overrides" in flags or (flags and flags[0] == "e"):
        variables.update({key: os.environ[key] for key in ("CXX", "LINK", "AR") if key in os.environ})
    for flag in flags:
        name, sep, value = flag.partition("=")
        if sep and name in {"CXX", "LINK", "AR"}:
            variables[name] = value

    commands = {"make": os.getenv("MAKE") or "make"}
    for name, value in variables.items():
        words = _words(value)
        if words and "$" not in words[0]:
            commands[name.lower()] = words[0]
    if "cxx" not in commands:
        commands["cxx"] = next((c for c in ("c++", "g++", "clang++") if shutil.which(c)), "c++")
    return commands


def build_identity(verilator: str | None) -> dict[str, Any]:
    """Share one identity between step reuse and reuse of compiled objects."""
    identity = executable_identity("verilator", verilator)
    config = _makefile(verilator)
    if config and config.is_file():
        identity["makefile"] = file_identity(config)
    identity["build_tools"] = {
        name: executable_identity(command, shutil.which(command))
        for name, command in build_commands(verilator).items()
    }
    return identity
