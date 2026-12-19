"""RTL source ownership classification shared by frontend flow reports."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from fecompiler.allflow.profile import GENERIC_RTL, normalize_frontend_design_kind
from fecompiler.allflow.steps import step_directory_suffixes
from fecompiler.resources import frontend_repo_root
from fecompiler.tools.common.filelist import library_files
from fecompiler.tools.common.sv_includes import include_sites
from fecompiler.utility.json import json_read


RTL_OWNERSHIPS = (
    "cpu",
    "design",
    "adapter",
    "soc",
    "generated",
    "third_party",
    "tool",
    "unknown",
)


def user_rtl_ownership(workspace: dict[str, Any]) -> str:
    return (
        "design"
        if normalize_frontend_design_kind(workspace.get("frontend_design_kind")) == GENERIC_RTL
        else "cpu"
    )


def is_actionable_rtl_ownership(workspace: dict[str, Any], ownership: object) -> bool:
    return str(ownership) == user_rtl_ownership(workspace)


def classify_rtl_source(
    raw_path: str | Path,
    source_group: str = "",
    workspace: dict[str, Any] | None = None,
) -> str:
    path_text = str(raw_path).strip()
    if not path_text:
        return "unknown"
    path = Path(path_text).expanduser().resolve()
    group = str(source_group).strip().lower()
    design_kind = normalize_frontend_design_kind(
        workspace.get("frontend_design_kind") if workspace else ""
    )

    if group == "soc_filelist":
        return "soc"
    if group == "generated":
        return "generated"

    repo_root = frontend_repo_root()
    if _is_relative_to(path, repo_root / "fecompiler" / "adapters"):
        return "adapter"
    if "thirdparty" in {part.lower() for part in path.parts}:
        return "third_party"
    if group in {"input_filelist", "origin_verilog"} and design_kind == GENERIC_RTL:
        return "design"
    if group in {"cpu_filelist", "input_filelist", "origin_verilog", "cpu"}:
        return "cpu"
    if _under_workspace_root(path, workspace, "soc_filelist"):
        return "soc"
    if _is_generated_path(path, workspace):
        return "generated"
    if _under_workspace_root(path, workspace, "cpu_filelist"):
        return "cpu"
    if _is_workspace_file(path, workspace, "origin_verilog"):
        return "design" if design_kind == GENERIC_RTL else "cpu"
    if design_kind == GENERIC_RTL and _is_design_include(path, workspace):
        return "design"
    return "unknown"


def _is_design_include(path: Path, workspace: dict[str, Any] | None) -> bool:
    """Report whether *path* is a header of an RTL design.

    A header is not a compilation unit, so it is not among the prepared RTL
    sources; without this a diagnostic inside it would belong to nobody. It
    is the design's own when it is a listed header, or sits in one of the
    design's include directories or next to its filelist.
    """
    if not workspace:
        return False
    manifest = str(workspace.get("prepared_manifest", "")).strip()
    data: Any = {}
    if manifest and Path(manifest).is_file():
        try:
            data = json_read(manifest)
        except (OSError, ValueError):
            data = {}
    if isinstance(data, dict):
        headers = {str(Path(str(item)).expanduser().resolve()) for item in data.get("header_files", [])}
        if str(path) in headers:
            return True
        for raw in data.get("incdirs", []):
            if _is_relative_to(path, Path(str(raw))):
                return True
    return _under_workspace_root(path, workspace, "input_filelist")


def rtl_source_ownership(
    workspace: dict[str, Any],
    raw_path: str | Path,
    ownership_by_path: dict[str, str] | None = None,
) -> str:
    path_text = str(raw_path).strip()
    if not path_text:
        return "unknown"
    path = Path(path_text).expanduser().resolve()
    ownership_map = ownership_by_path if ownership_by_path is not None else rtl_ownership_map(workspace)
    ownership = ownership_map.get(str(path), "")
    if ownership:
        return ownership
    return classify_rtl_source(path, workspace=workspace)


def rtl_dependencies(
    workspace: dict[str, Any],
    groups: dict[str, dict[str, list[Any]]],
    sources: list[Path],
    incdirs: list[Path],
    libexts: list[str],
) -> list[dict[str, str]]:
    """Record searchable dependencies without turning them into compilation units."""
    search = list(dict.fromkeys([*incdirs, *(source.parent for source in sources)]))
    # A previous run's manifest must not influence a new prepare.
    context = {**workspace, "prepared_manifest": ""}
    roots: dict[Path, str] = {}
    for label, group in groups.items():
        for path in (*group["rtl_files"], *group["header_files"]):
            roots.setdefault(path, label)
    for label, group in groups.items():
        for directory in group["libdirs"]:
            if directory.is_dir():
                for path in library_files(directory, libexts):
                    roots.setdefault(path.resolve(), label)

    # A CPU and its harness share the search path. A possible include from
    # an inactive branch must not reassign an explicitly owned file.
    owners = {
        path: "generated" if _is_generated_path(path, context) else classify_rtl_source(path, label, context)
        for path, label in roots.items()
    }
    # For shared paths outside known roots, traverse user sources first.
    # A vendor file listed earlier must not hide a design diagnostic.
    user = user_rtl_ownership(context)
    ordered = sorted(roots, key=lambda path: owners[path] != user)
    for parent, _, targets in include_sites(ordered, search):
        for path in targets:
            if path in owners:
                continue
            owner = classify_rtl_source(path, workspace=context)
            if owner == "unknown" and user == "design" and any(_is_relative_to(path, d) for d in incdirs):
                owner = "design"
            owners[path] = owners[parent] if owner == "unknown" else owner
            roots[path] = roots[parent]
    compiled = set(sources)
    return [
        {"path": str(path), "ownership": owner, "source": roots[path]}
        for path, owner in owners.items() if path not in compiled
    ]


def rtl_ownership_map(workspace: dict[str, Any], *, include_dependencies: bool = True) -> dict[str, str]:
    ownership_by_path: dict[str, str] = {}
    for record in prepared_rtl_sources(workspace, include_dependencies=include_dependencies):
        try:
            record_path = Path(str(record.get("path", ""))).expanduser().resolve()
        except (OSError, ValueError):
            continue
        ownership = str(record.get("ownership", "")).strip()
        ownership_by_path[str(record_path)] = ownership if ownership in RTL_OWNERSHIPS else "unknown"
    return ownership_by_path


def prepared_rtl_sources(
    workspace: dict[str, Any], *, include_dependencies: bool = False,
) -> list[dict[str, str]]:
    manifest = str(workspace.get("prepared_manifest", "")).strip()
    if not manifest or not Path(manifest).is_file():
        return []
    data = json_read(manifest)
    if not isinstance(data, dict):
        return []
    records = data.get("rtl_sources", [])
    if not isinstance(records, list):
        return []
    if include_dependencies and isinstance(data.get("rtl_dependencies"), list):
        records = [*data["rtl_dependencies"], *records]
    return [record for record in records if isinstance(record, dict)]


def ownership_summary(records: list[dict[str, Any]]) -> dict[str, int]:
    counts = Counter(str(record.get("ownership", "unknown")) for record in records)
    return {ownership: counts[ownership] for ownership in RTL_OWNERSHIPS if counts[ownership]}


def _under_workspace_root(
    path: Path,
    workspace: dict[str, Any] | None,
    filelist_field: str,
) -> bool:
    if not workspace:
        return False
    filelist = str(workspace.get(filelist_field, "")).strip()
    if not filelist:
        return False
    return _is_relative_to(path, Path(filelist).expanduser().resolve().parent)


def _is_generated_path(path: Path, workspace: dict[str, Any] | None) -> bool:
    if not workspace:
        return False
    directory = str(workspace.get("directory", "")).strip()
    if not directory or not _is_relative_to(path, Path(directory).expanduser().resolve()):
        return False
    return any(part.endswith(step_directory_suffixes()) for part in path.parts)


def _is_workspace_file(path: Path, workspace: dict[str, Any] | None, field: str) -> bool:
    if not workspace:
        return False
    value = str(workspace.get(field, "")).strip()
    return bool(value) and path == Path(value).expanduser().resolve()


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.expanduser().resolve())
        return True
    except ValueError:
        return False
