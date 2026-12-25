"""Shared RTL / include / define input helpers for tool runners."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
from pathlib import Path
from typing import Any

from fecompiler.tools.common.filelist import Filelist, include_dirs, library_files, parse_filelist
from fecompiler.tools.common.sv_includes import included_files
from fecompiler.tools.common.tool_config import config_base_dir
from fecompiler.utility.json import json_read


_SLANG_ELAB_DEFAULT_DEFINES = ("SYNTHESIS",)
_VERILATOR_LINT_DEFAULT_DEFINES = ("SYNTHESIS",)
_ECOS_DIFFTEST_DEFINE = "ECOS_DIFFTEST"
_DIFFTEST_IMPORT_RE = re.compile(
    r'import\s+"DPI-C"\s+function\s+int\s+difftest_(?:rvfi_)?step\b'
)
_FINGERPRINT_SOURCE_PATH_FIELDS = (
    "cpu_filelist",
    "soc_filelist",
    "filelist",
    "origin_verilog",
)
_FINGERPRINT_TEXT_FIELDS = (
    "cpu_wrapper_top",
    "soc_wrapper_id",
    "soc_harness_id",
    "soc_wrapper_top",
    "top_module",
    "cpu_socket_contract",
    "required_cpu_top_module",
)


def rtl_source_key(source: str, workspace: dict[str, Any]) -> str:
    """Keep source directories distinct across runs and checkout locations."""
    if not source or not Path(source).is_absolute():
        return source
    filelist = workspace.get("cpu_filelist") or workspace.get("input_filelist")
    base = Path(filelist).resolve().parent if filelist else None
    # Generated filelists live below runs/<id>/origin, outside the user's RTL.
    if workspace.get("directory") and (
        base is None or base == Path(workspace["directory"]).resolve() / "origin"
    ):
        base = config_base_dir(workspace)
    return os.path.relpath(Path(source).resolve(), base) if base else source


def workspace_input_fingerprint(workspace: dict[str, Any]) -> dict[str, str]:
    fingerprint: dict[str, str] = {}
    path_fields = list(_FINGERPRINT_SOURCE_PATH_FIELDS)
    # A CPU/SoC run replaces input_filelist with an output of prepare.
    # In a single-list workspace it is an original input, even on legacy runs.
    if not _uses_explicit_frontend_inputs(workspace):
        path_fields.append("input_filelist")
    lists = {}
    for field in path_fields:
        path = _normalized_path_text(workspace.get(field, ""))
        fingerprint[field] = path
        if path and field != "origin_verilog":
            lists[field] = parse_filelist(path)
        else:
            fingerprint[f"{field}_content_sha256"] = _rtl_content_sha256(Path(path)) if path else ""
    merged = tuple(lists[key] for key in ("cpu_filelist", "soc_filelist") if key in lists)
    for field, parsed in lists.items():
        group = merged if field in ("cpu_filelist", "soc_filelist") else (parsed,)
        fingerprint[f"{field}_content_sha256"] = _filelist_tree_sha256(parsed, group)
    for field in _FINGERPRINT_TEXT_FIELDS:
        fingerprint[field] = str(workspace.get(field, "") or "").strip()
    return fingerprint


def _rtl_content_sha256(path: Path) -> str:
    headers = included_files([path], [path.parent], local_first_only=False, track_dynamic=True)
    return _files_sha256([path, *headers])


def _filelist_tree_sha256(parsed: Filelist, group: tuple[Filelist, ...]) -> str:
    """Track explicit files and implicit library and include dependencies."""
    sources = list(parsed.files)
    extensions = [ext for item in group for ext in item.libexts]
    for directory in parsed.libdirs:
        if directory.is_dir():
            sources.extend(library_files(directory, extensions))
    headers = included_files(sources, include_dirs(parsed), local_first_only=False, track_dynamic=True)
    if len(group) > 1:
        # Standalone export and merged compilation can resolve different headers.
        headers.extend(included_files(sources, include_dirs(*group), local_first_only=False, track_dynamic=True))
    return _files_sha256([*parsed.filelists, *sources, *parsed.missing, *headers], parsed)


def rtl_sources_provide_difftest_adapter(sources: list[str | Path]) -> bool:
    """Return whether selected RTL contains the ECC difftest DPI entrypoint."""
    for source in sources:
        path = Path(source).expanduser().resolve()
        if path.suffix.lower() not in {".v", ".sv", ".vh", ".svh"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
        text = re.sub(r"//[^\r\n]*", "", text)
        if _DIFFTEST_IMPORT_RE.search(text):
            return True
    return False


def write_generated_rtl_filelist(
    filelist_path: Path,
    sources: list[str],
    *,
    enable_difftest: bool = True,
    description: str = "selected CPU RTL files",
) -> Path:
    """Write a deterministic filelist with absolute, shell-quoted RTL paths."""
    content = generated_rtl_text(sources, enable_difftest=enable_difftest, description=description)
    filelist_path.parent.mkdir(parents=True, exist_ok=True)
    filelist_path.write_text(content, encoding="utf-8")
    return filelist_path.resolve()


def generated_rtl_text(
    sources: list[str], *, enable_difftest: bool = False, description: str = "selected RTL files"
) -> str:
    resolved: list[Path] = []
    seen: set[Path] = set()
    for source in sources:
        path = Path(source).expanduser().resolve()
        if path in seen:
            continue
        seen.add(path)
        resolved.append(path)

    include_dirs = list(dict.fromkeys(path.parent for path in resolved))
    lines = [f"# Generated by ecc-fe from {description}"]
    if enable_difftest and rtl_sources_provide_difftest_adapter(resolved):
        lines.append(f"+define+{_ECOS_DIFFTEST_DEFINE}")
    lines.extend(f"+incdir+{shlex.quote(str(path))}" for path in include_dirs)
    lines.extend(shlex.quote(str(path)) for path in resolved)
    return "\n".join(lines) + "\n"


def _files_sha256(paths: list[Path], parsed: Filelist | None = None) -> str:
    digest = hashlib.sha256()
    if parsed is not None:
        # prepare persists expanded paths. A variable or symlink can redirect
        # a search directory without changing the filelist or its current RTL.
        for kind, directories in (("include", parsed.incdirs), ("library", parsed.libdirs)):
            for directory in directories:
                digest.update(f"{kind}\0{directory}\0{directory.is_dir()}\0".encode("utf-8"))
    seen: set[Path] = set()
    for raw_path in paths:
        path = raw_path.expanduser().resolve()
        if path in seen:
            continue
        seen.add(path)
        digest.update(str(path).encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()


def prepared_inputs_current(workspace: dict[str, Any], data: dict[str, Any] | None = None) -> bool:
    if data is None:
        manifest = str(workspace.get("prepared_manifest", "")).strip()
        if not manifest or not Path(manifest).exists():
            return not _uses_explicit_frontend_inputs(workspace)
        loaded = json_read(manifest)
        data = loaded if isinstance(loaded, dict) else {}

    actual = data.get("source_fingerprint")
    if not isinstance(actual, dict):
        return not _uses_explicit_frontend_inputs(workspace)
    expected = workspace_input_fingerprint(workspace)
    actual_text = {str(key): str(value) for key, value in actual.items()}
    for key, expected_value in expected.items():
        actual_value = actual_text.get(key)
        if actual_value is None and expected_value == "":
            continue
        if actual_value != expected_value:
            return False
    return True


def prepared_inputs(workspace: dict[str, Any]) -> dict[str, Any]:
    """Load normalized prepare artifact if available."""
    manifest = str(workspace.get("prepared_manifest", "")).strip()
    if manifest and Path(manifest).exists():
        data = json_read(manifest)
        if isinstance(data, dict) and data.get("rtl_files") and prepared_inputs_current(workspace, data):
            return data
    return {}


def rtl_files(workspace: dict[str, Any]) -> list[str]:
    """Collect RTL files (prefer prepare manifest, then filelist / origin)."""
    prepared = prepared_inputs(workspace)
    if prepared:
        return [str(p) for p in prepared.get("rtl_files", [])]

    if _uses_explicit_frontend_inputs(workspace):
        return []

    fallback = _unprepared_filelist(workspace)
    if fallback is not None:
        return [str(path) for path in fallback.sources]

    verilog = workspace.get("origin_verilog", "")
    if verilog and Path(verilog).exists():
        return [verilog]
    return []


def incdirs(workspace: dict[str, Any]) -> list[str]:
    """Return ordered include directories from manifest and RTL parent dirs."""
    prepared = prepared_inputs(workspace)
    seen: set[str] = set()
    ordered: list[str] = []

    listed = prepared.get("incdirs", []) if prepared else []
    if not prepared:
        fallback = _unprepared_filelist(workspace)
        if fallback is not None:
            listed = [
                *fallback.incdirs,
                *(header.parent for header in fallback.headers),
            ]
    for inc in listed:
        text = str(inc).strip()
        if text and text not in seen:
            seen.add(text)
            ordered.append(text)

    for rtl in rtl_files(workspace):
        parent = str(Path(rtl).expanduser().resolve().parent)
        if parent and parent not in seen:
            seen.add(parent)
            ordered.append(parent)
    return ordered


def defines(workspace: dict[str, Any]) -> list[str]:
    """Return ordered defines from prepare manifest."""
    prepared = prepared_inputs(workspace)
    if prepared:
        return [str(define) for define in prepared.get("defines", [])]
    fallback = _unprepared_filelist(workspace)
    return list(fallback.defines) if fallback is not None else []


def library_dirs(workspace: dict[str, Any]) -> list[str]:
    """Return the ``-y`` library directories of the design."""
    prepared = prepared_inputs(workspace)
    if prepared:
        return [str(path) for path in prepared.get("libdirs", [])]
    fallback = _unprepared_filelist(workspace)
    return [str(path) for path in fallback.libdirs] if fallback is not None else []


def library_extensions(workspace: dict[str, Any]) -> list[str]:
    """Return the ``+libext+`` suffixes searched in the library directories."""
    prepared = prepared_inputs(workspace)
    if prepared:
        return [str(item) for item in prepared.get("libexts", [])]
    fallback = _unprepared_filelist(workspace)
    return list(fallback.libexts) if fallback is not None else []


def verilator_library_args(workspace: dict[str, Any]) -> list[str]:
    args: list[str] = []
    for directory in library_dirs(workspace):
        args.extend(["-y", directory])
    extensions = library_extensions(workspace)
    if extensions:
        args.append("+libext+" + "+".join(extensions))
    return args


def slang_library_args(workspace: dict[str, Any]) -> list[str]:
    args: list[str] = []
    for directory in library_dirs(workspace):
        args.extend(["-y", directory])
    for extension in library_extensions(workspace):
        args.extend(["-Y", extension])
    return args


def _unprepared_filelist(workspace: dict[str, Any]):
    """Parse the input filelist of a workspace that has no current prepare result.

    Used only for the single-filelist form; it yields the same files, include
    directories, and defines prepare would, so a tool run without a fresh
    prepare still sees the whole filelist. A workspace with CPU/SoC filelists
    gets nothing here and must be prepared first.
    """
    if _uses_explicit_frontend_inputs(workspace):
        return None
    filelist = workspace.get("input_filelist", "")
    if filelist and Path(filelist).exists():
        return parse_filelist(filelist)
    return None


def _merge_defines(*groups: list[str] | tuple[str, ...]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for group in groups:
        for define in group:
            text = str(define).strip()
            if text and text not in seen:
                seen.add(text)
                ordered.append(text)
    return ordered


def slang_defines(workspace: dict[str, Any]) -> list[str]:
    """Return ordered defines for Slang elaboration checks.

    Slang elab is a pre-sim semantic gate, so we default it to synthesis-like
    assertion behavior to avoid third-party assertion-only hierarchy breakage.
    """
    return _merge_defines(_SLANG_ELAB_DEFAULT_DEFINES, defines(workspace))


def verilator_lint_defines(workspace: dict[str, Any]) -> list[str]:
    """Return ordered defines for Verilator lint.

    Lint is a pre-synthesis quality gate, so keep simulation-only debug blocks
    behind SYNTHESIS while preserving user / catalog defines.
    """
    return _merge_defines(_VERILATOR_LINT_DEFAULT_DEFINES, defines(workspace))


def slang_incdir_args(workspace: dict[str, Any]) -> list[str]:
    args: list[str] = []
    for inc in incdirs(workspace):
        args.extend(["-I", inc])
    return args


def slang_define_args(workspace: dict[str, Any]) -> list[str]:
    args: list[str] = []
    for define in slang_defines(workspace):
        args.extend(["-D", define])
    return args


def verilator_incdir_args(workspace: dict[str, Any]) -> list[str]:
    return [f"+incdir+{inc}" for inc in incdirs(workspace)]


def verilator_define_args(workspace: dict[str, Any]) -> list[str]:
    return [f"+define+{define}" for define in defines(workspace)]


def verilator_lint_define_args(workspace: dict[str, Any]) -> list[str]:
    return [f"+define+{define}" for define in verilator_lint_defines(workspace)]


def _uses_explicit_frontend_inputs(workspace: dict[str, Any]) -> bool:
    return any(
        str(workspace.get(field, "") or "").strip()
        for field in ("cpu_filelist", "soc_filelist")
    )


def _normalized_path_text(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text
