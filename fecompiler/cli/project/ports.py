"""Read-only top-port discovery for the SDC editor, before the first flow run."""
from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from fecompiler.data.rtl_project import read_files
from fecompiler.tools.common.filelist import Filelist, RTL_SUFFIXES, include_dirs
from fecompiler.tools.common.sv_includes import include_matches, include_names
from fecompiler.tools.common.sv_module import is_simple_sv_identifier
from fecompiler.tools.common.tool_config import design_parameter_overrides
from fecompiler.tools.slang.discovery import _inspect
from fecompiler.tools.slang.runner import slang_command


def _mirror(scratch: Path, path: Path) -> Path:
    # Slang expands file patterns and comma-separated lists on the command line.
    if not path.is_absolute() or any(c in str(path) for c in "*?[],\r\n"):
        raise ValueError("Unsupported RTL path for port discovery.")
    return scratch / "inputs" / path.relative_to(path.anchor)


def _stage(
    scratch: Path, sources: list[Path], dirs: list[Path], authorize: Callable[[Path], None],
) -> None:
    """Give Slang a private copy of only the files approved for this inspection.

    Discover literal includes from the approved bytes, never by recursively
    opening an unverified directory. Preserve the local-before-search lookup.
    """
    pending = list(reversed(sources))
    staged = set()
    while pending:
        path = pending.pop()
        if path in staged:
            continue
        staged.add(path)
        physical = path.resolve()
        if physical.suffix.lower() not in (*RTL_SUFFIXES, ".inc", ".h"):
            raise ValueError(f"Unsupported RTL input type: {physical.name}")
        authorize(physical)
        data = read_files({"source": physical})["source"]
        text = data.decode("utf-8")
        for name in include_names(text):
            if (not name or Path(name).is_absolute() or ".." in Path(name).parts
                    or any(char in name for char in "\\$`")):
                raise ValueError("Port discovery requires literal relative includes inside the source folders.")
            pending.extend(include_matches(name, path.parent, dirs, local_first_only=True))
        dest = _mirror(scratch, path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


def inspect_ports(
    top: str, parsed: Filelist | None, params: dict, sources: list[Path], authorize: Callable[[Path], None],
) -> list[dict]:
    if not sources or not is_simple_sv_identifier(top):
        raise ValueError("Select RTL sources and a valid top module before discovering ports.")
    if parsed and (parsed.missing or parsed.missing_incdirs or parsed.unsupported):
        raise ValueError("Fix missing or unsupported filelist entries before discovering ports.")
    if params.get("elab_extra_args") or (parsed and parsed.libdirs):
        raise ValueError("Port discovery does not support custom elaboration flags or library directories.")
    defines = parsed.defines if parsed else ()
    dirs = include_dirs(parsed) if parsed else [source.parent for source in sources]
    overrides = design_parameter_overrides({"design_parameters": params.get("design_parameters")})
    if (any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*(?:=.*)?", item) for item in defines)
            or any(any(c in arg for c in "\r\n\0`") for arg in (*defines, *overrides))):
        raise ValueError("Unsupported macro or parameter for port discovery.")

    with TemporaryDirectory(prefix="ecc-fe-ports-") as folder:
        scratch = Path(folder)
        _stage(scratch, sources, dirs, authorize)
        # Reuse synthesis defaults. Do not pass raw user filelists back to Slang.
        command = slang_command({}, top)
        for directory in dirs:
            staged = _mirror(scratch, directory)
            staged.mkdir(parents=True, exist_ok=True)
            command.extend(["-I", str(staged)])
        for define in dict.fromkeys(defines):
            if define != "SYNTHESIS":
                command.extend(["-D", define])
        for override in overrides:
            command.extend(["-G", override])
        files = [str(_mirror(scratch, path)) for path in sources]
        return _inspect(scratch, command, files, top, None, ports_only=True)["ports"]
