"""Read the inputs of a new run without creating, relocating or opening a workspace."""

import os
import shlex
from pathlib import Path
from typing import Any

from fecompiler.cli.project.sources import source_selection
from fecompiler.cli.project.config import load_project_config, next_run_parameters
from fecompiler.cli.project.layout import (
    TEMPLATE_RELATIVE,
    _replace_path_prefix,
    is_safe_run_directory,
    is_valid_run_id,
    is_workspace,
)
from fecompiler.cli.project.relocate import _template_location, _workspace_location
from fecompiler.tools.common.tool_config import resolve_liberty, resolve_config_path
from fecompiler.cli.workspace_access import read_json_object
from fecompiler.tools.common.filelist import filelist_tokens, include_dirs, parse_filelist


class ExternalListRequired(ValueError):
    def __init__(self, path: Path):
        self.path = path
        super().__init__(f"External filelist requires approval: {path}")


def _runs(root: Path) -> list[str]:
    runs = root / "runs"
    if runs.is_symlink() or not runs.is_dir():
        return []
    return sorted(
        path.name for path in runs.iterdir()
        if is_valid_run_id(path.name) and is_safe_run_directory(str(path)) and is_workspace(str(path))
    )


def inspect_project(
    directory: str, *, approved: set[str] | None = None, discover_ports: bool = False,
) -> dict[str, Any]:
    """None means local CLI access. Desktop callers authorize each external read."""
    root = Path(directory).expanduser().resolve()
    direct = (root / "home").is_dir()
    base = root if direct else root / TEMPLATE_RELATIVE
    parameter_file = base / "home/parameters.json"
    if (
        parameter_file.resolve() != parameter_file
        or not is_safe_run_directory(str(base))
        or not is_workspace(str(base))
        or (root / "ecc-fe.toml").is_symlink()
    ):
        raise ValueError(f"Not an ECC-FE project or workspace: {root}")
    config = load_project_config(str(root))
    if not direct and (config is None or not config.uses_project_layout):
        raise ValueError(f"Missing project configuration in {root}")
    params = read_json_object(parameter_file)
    # Mirror relocation of home JSON and generated origin lists in memory only.
    previous = _workspace_location(base) if direct else _template_location(base)
    if previous and previous != root and previous.is_absolute() and previous.parent != previous:
        params = _replace_path_prefix(params, str(previous), str(root))
    else:
        previous = None
    params = next_run_parameters(params, config)
    result = {
        "kind": "project_inputs",
        "root": str(root),
        "layout": "workspace" if direct else "project",
        "design": str(params.get("Design", root.name)),
        "top": str(params.get("Top module", "")),
        "clock": str(params.get("Clock", "")),
        "design_kind": str(params.get("frontend_design_kind", "cpu_core")),
        "runs": [] if direct else _runs(root),
    }
    if result["design_kind"] != "generic_rtl":
        return result

    from fecompiler.data.rtl_project import shared_root
    shared = shared_root(root, params) if direct else None
    if shared:
        result["sourceRoot"] = str(shared)

    def read_list(path: Path) -> str:
        if not path.exists():
            raise FileNotFoundError(path)
        if not path.is_file():
            raise ValueError(f"Not a regular filelist: {path}")
        if approved is not None:
            if path.suffix.lower() not in (".f", ".fl", ".filelist"):
                raise ValueError(f"Unsupported desktop filelist extension: {path}")
            if (not path.is_relative_to(root) and str(path) not in approved
                    and not (shared and str(path) == params["input_filelist"])):
                raise ExternalListRequired(path)
        content = path.read_text(encoding="utf-8", errors="ignore")
        if previous and path.parent == base / "origin":
            # Quote each expanded token again: the new root may contain spaces.
            content = "\n".join(
                shlex.join(
                    token.replace(str(previous) + os.sep, str(root) + os.sep)
                    for token in filelist_tokens(line)
                )
                for line in content.splitlines()
            )
        return content

    files: list[dict[str, str]] = []

    def add(role: str, path: Path, origin: str = "") -> None:
        files.append({"role": role, "path": str(path), "origin": origin})

    def resolve(value: str) -> Path:
        return resolve_config_path({"directory": str(base)}, value)

    defines, extensions, unsupported = (), (), ()
    parsed = None
    filelist = params.get("input_filelist")
    origin = params.get("origin_verilog")
    if discover_ports and direct and not filelist and not origin:
        # Older workspaces only carry the copied design in origin/. Respect the
        # same fallback and priority as elaboration without writing a new config.
        from fecompiler.data.workspace import load_workspace
        legacy = load_workspace(str(root)) or {}
        filelist, origin = legacy.get("input_filelist"), legacy.get("origin_verilog")

    if filelist:
        parsed = parse_filelist(resolve(filelist), read_list=read_list)
        defines, extensions, unsupported = parsed.defines, parsed.libexts, parsed.unsupported
        for path in parsed.sources:
            add("source", path, str(parsed.origins[path]))
        for path in parsed.headers:
            add("header", path, str(parsed.origins[path]))
        for path in include_dirs(parsed):
            if path not in parsed.missing_incdirs:
                add("include", path, str(parsed.origins.get(path, "")))
        for path in parsed.libdirs:
            if path not in parsed.missing_incdirs:
                add("library_dir", path, str(parsed.origins.get(path, "")))
        for path in parsed.filelists:
            add("filelist", path, str(parsed.origins.get(path, "")))
        for path in (*parsed.missing, *parsed.missing_incdirs):
            add("missing", path, str(parsed.origins.get(path, parsed.path)))
    elif origin:
        source = resolve(origin)
        add("source" if source.is_file() else "missing", source, "origin_verilog")
    else:
        raise ValueError("No RTL input filelist or Verilog source configured")

    if discover_ports:
        from fecompiler.cli.project.ports import inspect_ports

        def authorize(path: Path) -> None:
            if approved is not None and not path.is_relative_to(root) and str(path) not in approved:
                raise ExternalListRequired(path)

        try:
            result["ports"] = inspect_ports(
                result["top"], parsed, params, [Path(f["path"]) for f in files if f["role"] == "source"],
                authorize,
            )
        except ExternalListRequired:
            raise
        except (OSError, ValueError) as error:
            # Port discovery is optional. The input browser must still work with broken RTL.
            result["ports"] = []
            result["port_error"] = str(error)[:512]

    for key, role in (
        ("design_sdc", "constraint"),
        ("review_sdc", "constraint"),
        ("review_liberty", "library"),
        ("review_timing_corners", "library"),
        ("testbench_suite", "testbench"),
        ("testbench_files", "testbench"),
    ):
        value = params.get(key)
        for entry in (value if isinstance(value, list) else [value]):
            if entry:
                if role == "library" and entry.startswith("pdk:"):
                    try:
                        path = resolve_liberty({"directory": str(base)}, entry)
                    except ValueError as error:
                        add("missing", Path(entry), f"{key} ({error})")
                        continue
                else:
                    path = resolve(entry)
                add(role if path.is_file() else "missing", path, key)
    return {
        **result,
        "selection": source_selection(shared or root, shared / ".ecos" if shared else base,
                                      params, previous is not None),
        "files": files,
        "defines": list(defines),
        "extensions": list(extensions),
        "unsupported": list(unsupported),
    }
