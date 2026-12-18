"""Runtime resource discovery helpers for installable ECC-FE bundles."""

from __future__ import annotations

import json
import os
import platform
import shutil
import sys
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

from fecompiler.allflow.steps import PROGRAM_TOOLS

MANIFEST_SCHEMA_VERSION = 3

_TOOL_HEALTH_MARKERS: dict[str, tuple[tuple[str, str], ...]] = {
    "clockcross": (("bin/clockcross", "executable"),),
    "rtl-buddy-cdc": (("bin/rtl-buddy-cdc", "executable"),),
    "slang": (("bin/slang", "executable"),),
    "verilator": (
        ("bin/verilator", "executable"),
        ("bin/verilator_bin", "executable"),
        ("share/verilator/include/verilated.cpp", "file"),
    ),
    "yosys": (("bin/yosys", "executable"),),
    "riscv-toolchain": (
        ("bin/riscv64-unknown-elf-gcc", "executable"),
        ("bin/riscv64-unknown-elf-ld", "executable"),
        ("bin/riscv64-unknown-elf-objdump", "executable"),
        ("bin/riscv64-unknown-elf-objcopy", "executable"),
    ),
    "ecc-fe": (("bin/ecc-fe", "executable"), ("fecompiler", "directory")),
    "ecc-fe-soc-ysyx-am": (
        ("manifest.json", "file"),
        ("catalog.json", "file"),
        ("filelist.soc.f", "file"),
        ("driver/main.cpp", "file"),
    ),
    "ecc-fe-cpu-rtl": (
        ("thirdparty/README", "file"),
        ("thirdparty/cv32e40p", "directory"),
        ("thirdparty/cva6", "directory"),
        ("thirdparty/darkriscv", "directory"),
        ("thirdparty/ibex", "directory"),
        ("thirdparty/learn-fpga", "directory"),
        ("thirdparty/picorv32", "directory"),
        ("thirdparty/scr1", "directory"),
        ("thirdparty/serv", "directory"),
        ("thirdparty/vexriscv", "directory"),
    ),
    "ecc-fe-difftest-ref": (("tools/riscv32-spike-so", "file"),),
    "ecc-fe-examples": (
        ("examples/ysyx_00000000/filelist.cpu.f", "file"),
        ("examples/ysyx_00000000/rtl/ysyx_00000000.sv", "file"),
        ("examples/ysyx_00000000/rtl/ysyx_00000000_difftest.sv", "file"),
    ),
    "surfer": (
        ("index.html", "file"),
        ("integration.js", "file"),
        ("surfer.js", "file"),
        ("surfer_bg.wasm", "file"),
    ),
}

_RUNTIME_ALIASES: dict[str, tuple[str, ...]] = {
    "clockcross": ("clockcross",),
    "rtl-buddy-cdc": ("rtl-buddy-cdc",),
    "ecc-fe": ("ecc-fe", "fecompiler"),
    "slang": ("slang",),
    "verilator": ("verilator",),
    "yosys": ("yosys",),
    "riscv-toolchain": ("riscv64-unknown-elf-gcc",),
}


_CROSSING_TOOL_ENV = {"clockcross": "ECOS_CLOCKCROSS", "rtl-buddy-cdc": "ECOS_RTL_BUDDY_CDC"}
YOSYS_SUITE_DIRS = ("CHIPCOMPILER_OSS_CAD_DIR", "ECOS_ELECTRON_OSS_CAD_DIR", "ECOS_OSS_CAD_DIR")
_YOSYS_EXECUTABLES = ("YOSYS", "ECOS_YOSYS", "ECOS_OSS_CAD_BIN")
_TOOL_VARIABLES = {
    "yosys": (*_YOSYS_EXECUTABLES, *YOSYS_SUITE_DIRS),
    "slang": ("ECOS_SLANG", "SLANG"),
    "verilator": ("ECOS_VERILATOR", "VERILATOR"),
    **{name: (variable,) for name, variable in _CROSSING_TOOL_ENV.items()},
}


def tool_variable(name: str) -> str | None:
    """The first non-empty selector wins, even when it points to a missing tool."""
    return next((key for key in _TOOL_VARIABLES.get(name, ()) if os.getenv(key, "").strip()), None)


def tool_command(name: str) -> str:
    """Keep the selected command for diagnostics and resolve paths before changing cwd."""
    variable = tool_variable(name)
    command = os.path.expanduser(os.environ[variable].strip()) if variable else name
    if variable in YOSYS_SUITE_DIRS:
        command = os.path.join(command, "bin", "yosys.exe" if os.name == "nt" else "yosys")
    if os.path.dirname(command):
        return os.path.abspath(command)
    found = shutil.which(command)
    return os.path.abspath(found) if found else command


def tool_executable(name: str) -> str | None:
    """Resolve the same tool for execution and the run's provenance."""
    if name in PROGRAM_TOOLS:
        from fecompiler.tools.verilator.program_build import program_tool

        return program_tool(name, os.environ)
    if name == "yosys":
        from fecompiler.tools.review.yosys_env import _resolve_yosys

        return _resolve_yosys() or None
    command = tool_command(name)
    if os.path.isabs(command) and os.path.isfile(command) and os.access(command, os.X_OK):
        return command
    return None


def frontend_repo_root() -> Path:
    """Return the installed ECC-FE runtime root."""
    env_root = os.getenv("ECOS_FE_COMPILER_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return _default_frontend_repo_root()


def _default_frontend_repo_root() -> Path:
    if getattr(sys, "frozen", False):
        installed = Path(sys.executable).resolve().parent.parent
        if (installed / "fecompiler").is_dir():
            return installed
    return Path(__file__).resolve().parents[1]


def xdg_data_home(environ: MutableMapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    value = env.get("XDG_DATA_HOME", "").strip()
    return Path(value).expanduser() if value else Path.home() / ".local" / "share"


def xdg_state_home(environ: MutableMapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    value = env.get("XDG_STATE_HOME", "").strip()
    return Path(value).expanduser() if value else Path.home() / ".local" / "state"


def xdg_cache_home(environ: MutableMapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    value = env.get("XDG_CACHE_HOME", "").strip()
    return Path(value).expanduser() if value else Path.home() / ".cache"


def managed_tools_dir(environ: MutableMapping[str, str] | None = None) -> Path:
    return xdg_data_home(environ) / "ecos-studio" / "tools"


def resource_manifest_path(environ: MutableMapping[str, str] | None = None) -> Path:
    return xdg_state_home(environ) / "ecos-studio" / "resources" / "manifest.json"


def empty_resource_manifest(
    environ: MutableMapping[str, str] | None = None,
) -> dict[str, Any]:
    data_home = xdg_data_home(environ) / "ecos-studio"
    resources_dir = resource_manifest_path(environ).parent
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "resources_dir": str(resources_dir),
        "tools_dir": str(data_home / "tools"),
        "pdks_dir": str(data_home / "pdks"),
        "mpcs_dir": str(data_home / "mpcs"),
        "required_resources": [],
        "installed": {},
        "pdk_references": [],
    }


class ResourceManifestError(ValueError):
    """The resource manifest exists and cannot be used.

    Carries where the file is and why it was refused, so the message names
    both instead of a bare parser error.
    """

    def __init__(self, path: Path, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"resource manifest {path} cannot be used: {reason}")

    @property
    def remediation(self) -> str:
        return (
            f"move {self.path} aside and install the resources again "
            "(`ecc-fe resource install --required`); the installed tools "
            "themselves are not touched and are replaced in place"
        )


def _load_resource_manifest(manifest_path: Path) -> dict[str, Any] | None:
    """Return the manifest, ``None`` when there is none; raise when it is damaged."""
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        raise ResourceManifestError(manifest_path, f"it cannot be read ({error})") from error
    try:
        value = json.loads(text)
    except ValueError as error:
        reason = "it is empty" if not text.strip() else f"it is not valid JSON ({error})"
        raise ResourceManifestError(manifest_path, reason) from error
    if not isinstance(value, dict):
        raise ResourceManifestError(manifest_path, "its content is not a JSON object")
    if not isinstance(value.get("installed", {}), dict):
        raise ResourceManifestError(manifest_path, 'its "installed" field is not an object')
    return value


def read_resource_manifest(
    path: Path | None = None,
    *,
    environ: MutableMapping[str, str] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Read the manifest; a missing one is empty.

    A damaged one raises :class:`ResourceManifestError` when *strict*, and is
    otherwise read as empty: see :func:`resource_manifest_problem` for telling
    the user that this happened.
    """
    manifest_path = path or resource_manifest_path(environ)
    try:
        value = _load_resource_manifest(manifest_path)
    except ResourceManifestError:
        if strict:
            raise
        return empty_resource_manifest(environ)
    return value if value is not None else empty_resource_manifest(environ)


def resource_manifest_problem(
    path: Path | None = None,
    *,
    environ: MutableMapping[str, str] | None = None,
) -> ResourceManifestError | None:
    """Return why the manifest is being read as empty, or ``None`` when it is fine."""
    try:
        _load_resource_manifest(path or resource_manifest_path(environ))
    except ResourceManifestError as error:
        return error
    return None


def required_tool_health_markers(name: str) -> tuple[tuple[str, str], ...]:
    normalized = name.strip().lower()
    if normalized.startswith("ecc-fe-cpu-") and normalized != "ecc-fe-cpu-rtl":
        return (("thirdparty", "directory"),)
    if normalized.startswith("ecc-fe-test-"):
        return (("tests", "directory"),)
    return _TOOL_HEALTH_MARKERS.get(normalized, ())


def tool_entry_health(entry: dict[str, Any]) -> dict[str, object]:
    location = entry.get("path")
    root = Path(location).expanduser() if isinstance(location, str) and location.strip() else None
    name = str(entry.get("name", "")).strip().lower()
    markers = required_tool_health_markers(name)
    # Older desktop manifests register the upstream archive's standalone binary.
    if (
        name == "slang" and root is not None and not (root / "bin/slang").exists()
        and (entry.get("executable") == "slang" or (root / "slang").is_file())
    ):
        markers = (("slang", "executable"),)
    missing: list[str] = []
    if root is None or not root.is_dir():
        return {
            "status": "missing",
            "path_exists": False,
            "required_markers": [path for path, _ in markers],
            "missing_markers": [path for path, _ in markers],
        }
    for relative, kind in markers:
        candidate = root / relative
        present = candidate.is_dir() if kind == "directory" else candidate.is_file()
        if present and kind == "executable":
            present = os.access(candidate, os.X_OK)
        if not present:
            missing.append(relative)
    return {
        "status": "invalid" if missing else "ok",
        "path_exists": True,
        "required_markers": [path for path, _ in markers],
        "missing_markers": missing,
    }


def installed_tool_entries(
    manifest: dict[str, Any] | None = None,
    *,
    environ: MutableMapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    source = manifest or read_resource_manifest(environ=environ)
    installed = source.get("installed", {})
    if not isinstance(installed, dict):
        return {}
    tools: dict[str, dict[str, Any]] = {}
    for resource_id, raw_entry in installed.items():
        if not isinstance(raw_entry, dict) or raw_entry.get("type") != "tool":
            continue
        name = str(raw_entry.get("name") or str(resource_id).removeprefix("tool:"))
        tools[name] = {**raw_entry, "name": name}
    return tools


def activate_managed_resources(
    environ: MutableMapping[str, str] | None = None,
    *,
    manifest_path: Path | None = None,
) -> dict[str, str]:
    """Add healthy desktop/CLI-managed resources to an ECC-FE process environment."""
    env = environ if environ is not None else os.environ
    before = dict(env)
    env.setdefault("ECOS_FE_COMPILER_ROOT", str(_default_frontend_repo_root()))
    manifest = read_resource_manifest(manifest_path, environ=env)
    resource_paths: list[str] = []
    path_dirs: list[str] = []
    suite_dirs: list[str] = []
    runtime_tools: dict[str, tuple[Path, Path]] = {}

    for name, entry in installed_tool_entries(manifest).items():
        if (
            entry.get("active", True) is False
            or tool_entry_health(entry)["status"] != "ok"
        ):
            continue
        root = Path(str(entry.get("path", ""))).expanduser().resolve()
        normalized = name.strip().lower()
        if normalized.startswith("ecc-fe-") and normalized != "ecc-fe":
            resource_paths.append(str(root))
            if normalized.startswith("ecc-fe-soc-"):
                env.setdefault("ECOS_FE_SOC_ROOT", str(root))
            continue
        if normalized == "surfer":
            env.setdefault("ECOS_SURFER_ASSETS_PATH", str(root))
            continue
        provided: dict[str, Path] = {}
        for capability, aliases in _RUNTIME_ALIASES.items():
            executable = _resolve_runtime_executable(entry, root, aliases)
            if executable is not None:
                provided[capability] = executable
        # A suite may include other tools. Prefer the matching installation
        # independently of the order in which the manifest was written.
        directories = suite_dirs if len(provided) > 1 else path_dirs
        for capability, executable in provided.items():
            if capability == normalized or capability not in runtime_tools:
                runtime_tools[capability] = (executable, root)
            directories.append(str(executable.parent))

    # Each tool is described by a group of variables that only make sense
    # together. A group is filled in from the managed tool unless the user
    # already chose another one: see ``_adopt_managed_tool``.
    for name, variable in _CROSSING_TOOL_ENV.items():
        if name in runtime_tools:
            _adopt_managed_tool(env, {variable: str(runtime_tools[name][0])})
    if "slang" in runtime_tools:
        _adopt_managed_tool(
            env, {"ECOS_SLANG": str(runtime_tools["slang"][0])}, chosen_by=("SLANG",)
        )
    if "ecc-fe" in runtime_tools:
        _adopt_managed_tool(env, {"ECOS_FE_CLI": str(runtime_tools["ecc-fe"][0])})
    if "verilator" in runtime_tools:
        executable, root = runtime_tools["verilator"]
        _adopt_managed_tool(
            env,
            {
                "ECOS_VERILATOR": str(executable),
                "VERILATOR_ROOT": str(root / "share" / "verilator"),
            },
            chosen_by=("VERILATOR",),
        )
    if "yosys" in runtime_tools:
        root = runtime_tools["yosys"][1]
        _adopt_managed_tool(
            env,
            {
                "CHIPCOMPILER_OSS_CAD_DIR": str(root),
                "ECOS_ELECTRON_OSS_CAD_DIR": str(root),
            },
            chosen_by=(*_YOSYS_EXECUTABLES, "ECOS_OSS_CAD_DIR"),
        )
    if "riscv-toolchain" in runtime_tools:
        executable, root = runtime_tools["riscv-toolchain"]
        values = {"RISCV": str(root), "RISCV_TOOLCHAIN": str(root)}
        suffix = "gcc"
        if executable.name.endswith(suffix):
            values["RISCV_PREFIX"] = str(executable)[: -len(suffix)]
        _adopt_managed_tool(env, values)

    if resource_paths:
        env["ECOS_FE_RESOURCE_ROOTS"] = _merge_path_values(
            env.get("ECOS_FE_RESOURCE_ROOTS", ""), resource_paths
        )
    path_dirs.extend(suite_dirs)
    if path_dirs:
        env["PATH"] = _merge_path_values(env.get("PATH", ""), path_dirs, prepend=True)
    return {key: value for key, value in env.items() if before.get(key) != value}


def _adopt_managed_tool(
    env: MutableMapping[str, str],
    values: dict[str, str],
    *,
    chosen_by: tuple[str, ...] = (),
) -> bool:
    """Point the variables of one tool at its managed installation, or at nothing.

    The variables of a tool belong together: an executable with the data
    directory of another installation does not work. So when the user has
    chosen a tool of their own, through one of these variables set to
    something else or through one of *chosen_by*, none of them is touched.
    Explicit settings take precedence, and they are not mixed with managed
    ones. Returns whether the managed tool was adopted.
    """
    if any(env.get(name, "").strip() for name in chosen_by):
        return False
    for name, value in values.items():
        current = env.get(name, "").strip()
        if current and os.path.realpath(current) != os.path.realpath(value):
            return False
    for name, value in values.items():
        env.setdefault(name, value)
    return True


def current_registry_platform() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system}-{machine}"


def resource_roots() -> list[Path]:
    """Return external ECC-FE resource roots in priority order."""
    roots: list[Path] = []
    seen: set[Path] = set()

    for value in _split_path_env(os.getenv("ECOS_FE_RESOURCE_ROOTS", "")):
        _append_root(roots, seen, Path(value).expanduser())

    soc_root = os.getenv("ECOS_FE_SOC_ROOT", "").strip()
    if soc_root:
        _append_root(roots, seen, Path(soc_root).expanduser())

    return roots


def catalog_manifest_roots(kind: str) -> list[Path]:
    """Return roots that may contain catalog manifests for a catalog kind."""
    return _dedupe_candidates(
        [
            frontend_repo_root() / "fecompiler" / kind,
            *resource_roots(),
        ]
    )


def soc_manifest_roots() -> list[Path]:
    """Return roots that may contain SoC runtime manifests."""
    return _dedupe_candidates(
        [
            frontend_repo_root() / "fecompiler" / "thirdparty",
            *resource_roots(),
        ]
    )


def builtin_soc_runtime_roots() -> list[Path]:
    """Return roots considered managed SoC runtime roots."""
    return soc_manifest_roots()


def thirdparty_roots() -> list[Path]:
    """Return roots that may contain ECC-FE thirdparty resources."""
    candidates: list[Path] = []
    for root in resource_roots():
        candidates.extend(
            [
                root / "thirdparty",
                root / "fecompiler" / "thirdparty",
                root,
            ]
        )
    candidates.append(frontend_repo_root() / "fecompiler" / "thirdparty")
    return _dedupe_candidates(candidates)


def resolve_thirdparty_path(path: Path) -> Path:
    """Resolve a path that may have moved into an external thirdparty bundle."""
    resolved = path.expanduser().resolve()
    if resolved.exists():
        return resolved

    parts = resolved.parts
    try:
        index = parts.index("thirdparty")
    except ValueError:
        return resolved

    rel = Path(*parts[index + 1 :])
    if not rel.parts:
        return resolved

    for root in thirdparty_roots():
        candidate = (root / rel).resolve()
        if candidate.exists():
            return candidate
    return resolved


def resolve_difftest_reference_model(soc_root: Path | None = None) -> Path:
    """Return the preferred difftest reference model path."""
    if soc_root is not None:
        candidate = (soc_root / "tools" / "riscv32-spike-so").expanduser().resolve()
        if candidate.exists():
            return candidate

    for root in resource_roots():
        for rel in (
            Path("tools") / "riscv32-spike-so",
            Path("difftest") / "riscv32-spike-so",
            Path("thirdparty") / "SoC" / "tools" / "riscv32-spike-so",
            Path("fecompiler") / "thirdparty" / "SoC" / "tools" / "riscv32-spike-so",
        ):
            candidate = (root / rel).resolve()
            if candidate.exists():
                return candidate

    fallback_root = (
        soc_root
        if soc_root is not None
        else frontend_repo_root() / "fecompiler" / "thirdparty" / "SoC"
    )
    return (fallback_root / "tools" / "riscv32-spike-so").expanduser().resolve()


def _split_path_env(value: str) -> list[str]:
    if not value:
        return []
    return [item for item in value.split(os.pathsep) if item.strip()]


def _dedupe_candidates(roots: list[Path]) -> list[Path]:
    out: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        _append_root(out, seen, root, require_exists=False)
    return out


def _append_root(
    roots: list[Path],
    seen: set[Path],
    root: Path,
    *,
    require_exists: bool = True,
) -> None:
    resolved = root.expanduser().resolve()
    if require_exists and not resolved.exists():
        return
    if resolved in seen:
        return
    seen.add(resolved)
    roots.append(resolved)


def _resolve_runtime_executable(
    entry: dict[str, Any],
    root: Path,
    aliases: tuple[str, ...],
) -> Path | None:
    candidates: list[Path] = []
    detected = entry.get("detected_executables", [])
    if not isinstance(detected, list):
        detected = []
    for raw in [entry.get("executable", ""), *detected]:
        text = str(raw).strip()
        if text:
            candidates.append(Path(text).expanduser())
    candidates.extend(root / "bin" / alias for alias in aliases)
    candidates.extend(root / alias for alias in aliases)
    for alias in aliases:
        found = shutil.which(alias, path=str(root / "bin"))
        if found:
            candidates.append(Path(found))
    for candidate in candidates:
        resolved = candidate if candidate.is_absolute() else root / candidate
        if (
            resolved.name in aliases
            and resolved.is_file()
            and os.access(resolved, os.X_OK)
        ):
            # Absolute discovery hints can still point to a working copy of
            # the previous installation after the managed directory moves.
            if entry.get("managed", True) is not False and not resolved.parent.resolve().is_relative_to(root):
                continue
            return resolved.resolve()
    return None


def _merge_path_values(
    current: str,
    additions: list[str],
    *,
    prepend: bool = False,
) -> str:
    existing = _split_path_env(current)
    values = [*additions, *existing] if prepend else [*existing, *additions]
    merged: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(Path(value).expanduser())
        if text in seen:
            continue
        seen.add(text)
        merged.append(text)
    return os.pathsep.join(merged)
