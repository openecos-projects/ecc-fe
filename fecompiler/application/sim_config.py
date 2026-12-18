"""Simulation settings of a workspace: SoC runtime defaults, test suites,
CoreMark options, and difftest capability."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fecompiler.allflow.profile import CPU_CORE, normalize_frontend_design_kind
from fecompiler.application.result import WorkspaceCliError
from fecompiler.application.values import (
    _first_text,
    _normalize_bool,
    _normalize_str_list,
    _path_is_relative_to,
    _positive_int,
    _resolve_optional_path,
)
from fecompiler.catalog.capabilities import (
    adapt_sim_cpp_sources as _adapt_sim_cpp_sources_for_cpu,
    cpu_supports_difftest as _cpu_supports_difftest,
    supports_difftest as _supports_difftest,
)
from fecompiler.catalog.registry import DEFAULT_CORE_ID, workspace_core, workspace_core_id, workspace_soc
from fecompiler.resources import resolve_difftest_reference_model
from fecompiler.soc import soc_runtime_options
from fecompiler.utility.atomic_write import atomic_write_json
from fecompiler.utility.json import json_read_strict
from fecompiler.allflow.profile import uses_rtl_testbench
from fecompiler.tools.common.tool_config import tool_config
from fecompiler.tools.verilator.coremark import _program_compile_settings
from fecompiler.tools.verilator.programs import cpu_programs


DEFAULT_FRONTEND_SMOKE_TEST_CASES = ["add"]
DEFAULT_FRONTEND_COREMARK_CASES = ["coremark"]
DEFAULT_COREMARK_COMPILE_PRESET = "balanced"
DEFAULT_COREMARK_OPT_LEVEL = "-O2"
DEFAULT_COREMARK_MARCH = "rv32im_zicsr"
DEFAULT_COREMARK_MABI = "ilp32"
DEFAULT_COREMARK_ITERATIONS = 1
DEFAULT_COREMARK_TOTAL_DATA_SIZE = 2000
DEFAULT_COREMARK_MAX_CYCLES = 200000000
DEFAULT_COREMARK_HAS_FLOAT = True


def _apply_default_soc_runtime_options(data: dict[str, Any]) -> bool:
    defaults = _default_soc_runtime_options(data)
    if not defaults:
        return False

    changed = False
    scalar_fields = (
        "soc_variant",
        "soc_wrapper_id",
        "soc_wrapper_contract",
        "top_module",
        "sim_soc_root",
        "soc_filelist",
        "testbench",
        "sim_build_test_script",
        "sim_programs_dir",
        "sim_tests_dir",
        "soc_supports_difftest",
    )
    for field in scalar_fields:
        value = defaults.get(field, "")
        if value or value is False:
            if str(data.get(field, "")).strip() and not _should_replace_soc_runtime_value(data, defaults, field):
                continue
            if data.get(field) == value:
                continue
            data[field] = value
            changed = True

    for field in ("sim_cpp_sources", "sim_cflags", "sim_ldflags"):
        values = _normalize_str_list(defaults.get(field, []))
        if values and (
            not _normalize_str_list(data.get(field, []))
            or _should_replace_soc_runtime_list(data, defaults, field)
        ):
            if _normalize_str_list(data.get(field, [])) == values:
                continue
            data[field] = values
            changed = True

    adapted_sources = _adapt_sim_cpp_sources_for_cpu(data, _normalize_str_list(data.get("sim_cpp_sources", [])))
    if adapted_sources != _normalize_str_list(data.get("sim_cpp_sources", [])):
        data["sim_cpp_sources"] = adapted_sources
        changed = True

    return changed


def _repair_workspace_sim_defaults(workspace: dict[str, Any]) -> bool:
    if normalize_frontend_design_kind(workspace.get("frontend_design_kind")) != CPU_CORE:
        return False
    defaults = _default_soc_runtime_options(workspace)
    if not defaults:
        return False

    updates: dict[str, Any] = {}
    scalar_fields = (
        "soc_variant",
        "soc_wrapper_id",
        "soc_wrapper_contract",
        "top_module",
        "sim_soc_root",
        "soc_filelist",
        "testbench",
        "sim_build_test_script",
        "sim_programs_dir",
        "sim_tests_dir",
        "soc_supports_difftest",
    )
    for field in scalar_fields:
        value = defaults.get(field, "")
        if value or value is False:
            if str(workspace.get(field, "")).strip() and not _should_replace_soc_runtime_value(workspace, defaults, field):
                continue
            if workspace.get(field) == value:
                continue
            updates[field] = value

    for field in ("sim_cflags", "sim_ldflags"):
        values = _normalize_str_list(defaults.get(field, []))
        if values and (
            not _normalize_str_list(workspace.get(field, []))
            or _should_replace_soc_runtime_list(workspace, defaults, field)
        ):
            if _normalize_str_list(workspace.get(field, [])) == values:
                continue
            updates[field] = values

    existing_sources = _normalize_str_list(workspace.get("sim_cpp_sources", []))
    default_sources = _normalize_str_list(defaults.get("sim_cpp_sources", []))
    source_base = existing_sources or default_sources
    if (
        default_sources
        and _should_replace_soc_runtime_list(workspace, defaults, "sim_cpp_sources")
    ):
        source_base = default_sources
    adapted_sources = _adapt_sim_cpp_sources_for_cpu({**workspace, **updates}, source_base)
    if adapted_sources and adapted_sources != existing_sources:
        updates["sim_cpp_sources"] = adapted_sources

    if not updates:
        return False
    _update_workspace_parameters(workspace, updates)
    return True


def _default_soc_runtime_options(data: dict[str, Any]) -> dict[str, Any]:
    if not _should_apply_soc_runtime_options(data):
        return {}

    defaults = soc_runtime_options(data)
    if defaults:
        return _with_cpu_runtime_options(data, defaults)

    # Backward-compatible fallback for workspaces created before soc_wrapper_id
    # was introduced: infer the wrapper from an explicit SoC root/filelist.
    root = _explicit_soc_root(data)
    if root is None:
        return {}
    inferred = {
        **data,
        "sim_soc_root": str(root),
        "soc_harness_id": _soc_wrapper_id_from_root(root),
    }
    return _with_cpu_runtime_options(data, soc_runtime_options(inferred))


def _with_cpu_runtime_options(data: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    if not defaults:
        return {}
    out = dict(defaults)
    out["soc_supports_difftest"] = (
        _normalize_bool(data.get("soc_supports_difftest", True))
        and defaults.get("soc_supports_difftest") is True
    )
    out["sim_cpp_sources"] = _adapt_sim_cpp_sources_for_cpu(
        {**data, **out}, _normalize_str_list(out.get("sim_cpp_sources", []))
    )
    return out


def _should_replace_soc_runtime_value(data: dict[str, Any], defaults: dict[str, Any], field: str) -> bool:
    current = str(data.get(field, "")).strip()
    expected = str(defaults.get(field, "")).strip()
    if not current or not expected or current == expected:
        return False
    if field in {"soc_wrapper_id", "soc_wrapper_contract", "soc_variant", "top_module", "soc_supports_difftest"}:
        return True
    return _is_builtin_soc_runtime_path(current) and _is_builtin_soc_runtime_path(expected)


def _should_replace_soc_runtime_list(data: dict[str, Any], defaults: dict[str, Any], field: str) -> bool:
    current = _normalize_str_list(data.get(field, []))
    expected = _normalize_str_list(defaults.get(field, []))
    if not current or not expected or current == expected:
        return False
    if field in {"sim_cflags", "sim_ldflags"}:
        return _list_uses_builtin_soc_runtime_path(current) and _list_uses_builtin_soc_runtime_path(expected)
    return all(_is_builtin_soc_runtime_path(item) for item in current) and all(
        _is_builtin_soc_runtime_path(item) for item in expected
    )


def _list_uses_builtin_soc_runtime_path(values: list[str]) -> bool:
    return any(_is_builtin_soc_runtime_path(_strip_cflag_path(value)) for value in values)


def _strip_cflag_path(value: str) -> str:
    text = str(value).strip()
    if text.startswith("-I") and len(text) > 2:
        return text[2:]
    return text


def _is_builtin_soc_runtime_path(value: str) -> bool:
    text = _strip_cflag_path(value)
    if not text:
        return False
    try:
        path = Path(text).expanduser().resolve()
        return any(_path_is_relative_to(path, root) for root in _builtin_soc_runtime_roots())
    except (OSError, ValueError):
        return False


def _builtin_soc_runtime_roots() -> list[Path]:
    roots: list[Path] = []
    env_root = os.getenv("ECOS_FE_COMPILER_ROOT", "").strip()
    if env_root:
        roots.append(Path(env_root).expanduser().resolve() / "fecompiler" / "thirdparty")
    roots.append(Path(__file__).resolve().parents[2] / "fecompiler" / "thirdparty")
    return roots


def _should_apply_soc_runtime_options(data: dict[str, Any]) -> bool:
    return any(
        str(data.get(field, "")).strip()
        for field in ("cpu_filelist", "soc_filelist", "sim_soc_root", "soc_variant", "soc_harness_id", "soc_wrapper_id")
    )


def _explicit_soc_root(data: dict[str, Any]) -> Path | None:
    for field in ("sim_soc_root", "soc_filelist"):
        value = str(data.get(field, "")).strip()
        if not value:
            continue
        path = Path(value).expanduser().resolve()
        if field == "soc_filelist":
            path = path.parent
        if path.exists():
            return path
    return None


def _soc_wrapper_id_from_root(root: Path) -> str:
    name = root.name
    return "ysyx-am-soc"


def _apply_sim_test_suite(
    workspace: dict[str, Any],
    suite: Any,
    cpu_test_mode: Any = "selected",
    cpu_test_cases: Any = None,
) -> None:
    suite_name = str(suite or "").strip()
    if not suite_name or suite_name == "default":
        return

    if suite_name in {"cpu_tests", "cpu-tests", "smoke"}:
        _validate_workspace_test_suite_supported(workspace, "cpu-tests")
        mode = str(cpu_test_mode or "selected").strip().lower()
        cases = _normalize_str_list(cpu_test_cases)
        if mode not in {"all", "selected"}:
            raise WorkspaceCliError("run_step", "failed", f"unknown CPU Tests mode: {mode}")
        if mode == "selected" and not cases:
            cases = _default_cpu_test_cases(workspace)
        benchmark_cases = [name for name in cases if name in DEFAULT_FRONTEND_COREMARK_CASES]
        if benchmark_cases:
            raise WorkspaceCliError(
                "run_step",
                "failed",
                f"use CoreMark suite for benchmark case: {', '.join(benchmark_cases)}",
                data={"test_suite_id": "coremark", "cases": benchmark_cases},
            )
        if mode == "selected":
            _validate_cpu_test_cases(workspace, cases)
        updates = {
            "sim_all_tests": False,
            "sim_images": [],
            "sim_build_all_programs": mode == "all",
            "sim_program_names": [] if mode == "all" else cases,
            "sim_run_args": _default_cpu_tests_run_args(workspace),
        }
    elif suite_name == "coremark":
        _validate_workspace_test_suite_supported(workspace, "coremark")
        _validate_cpu_test_cases(workspace, DEFAULT_FRONTEND_COREMARK_CASES)
        updates = {
            "sim_all_tests": False,
            "sim_images": [],
            "sim_build_all_programs": False,
            "sim_program_names": list(DEFAULT_FRONTEND_COREMARK_CASES),
            "sim_run_args": _default_coremark_run_args(workspace),
            **_default_coremark_compile_settings(workspace),
        }
    else:
        raise WorkspaceCliError("run_step", "failed", f"unknown frontend sim test suite: {suite_name}")

    _update_workspace_parameters(workspace, updates)


def _default_coremark_compile_settings(workspace: dict[str, Any] | None = None) -> dict[str, Any]:
    source = workspace or {}
    return {
        "sim_compile_preset": _first_text(source.get("sim_compile_preset"), DEFAULT_COREMARK_COMPILE_PRESET),
        "sim_compile_opt_level": _first_text(source.get("sim_compile_opt_level"), DEFAULT_COREMARK_OPT_LEVEL),
        "sim_compile_march": _first_text(source.get("sim_compile_march"), DEFAULT_COREMARK_MARCH),
        "sim_compile_mabi": _first_text(source.get("sim_compile_mabi"), DEFAULT_COREMARK_MABI),
        "sim_compile_extra_cflags": _normalize_str_list(source.get("sim_compile_extra_cflags", [])),
        "sim_coremark_iterations": _positive_int(source.get("sim_coremark_iterations"), DEFAULT_COREMARK_ITERATIONS),
        "sim_coremark_total_data_size": _positive_int(
            source.get("sim_coremark_total_data_size"),
            DEFAULT_COREMARK_TOTAL_DATA_SIZE,
        ),
        "sim_coremark_has_float": _normalize_bool(
            source.get("sim_coremark_has_float", DEFAULT_COREMARK_HAS_FLOAT),
        ),
        "sim_coremark_max_cycles": _positive_int(
            source.get("sim_coremark_max_cycles"),
            DEFAULT_COREMARK_MAX_CYCLES,
        ),
        "sim_coremark_use_difftest": _normalize_bool(source.get("sim_coremark_use_difftest", False)),
    }


def _apply_coremark_compile_options(workspace: dict[str, Any], args: argparse.Namespace) -> None:
    updates = _default_coremark_compile_settings(workspace)
    for attr, field in (
        ("sim_compile_preset", "sim_compile_preset"),
        ("sim_compile_opt_level", "sim_compile_opt_level"),
        ("sim_compile_march", "sim_compile_march"),
        ("sim_compile_mabi", "sim_compile_mabi"),
    ):
        value = str(getattr(args, attr, "") or "").strip()
        if value:
            updates[field] = value

    extra = _normalize_str_list(getattr(args, "sim_compile_extra_cflag", []))
    if extra:
        updates["sim_compile_extra_cflags"] = extra

    iterations = getattr(args, "sim_coremark_iterations", None)
    if iterations is not None:
        updates["sim_coremark_iterations"] = _positive_int(iterations, DEFAULT_COREMARK_ITERATIONS)

    data_size = getattr(args, "sim_coremark_total_data_size", None)
    if data_size is not None:
        updates["sim_coremark_total_data_size"] = _positive_int(data_size, DEFAULT_COREMARK_TOTAL_DATA_SIZE)

    max_cycles = getattr(args, "sim_coremark_max_cycles", None)
    if max_cycles is not None:
        updates["sim_coremark_max_cycles"] = _positive_int(max_cycles, DEFAULT_COREMARK_MAX_CYCLES)

    has_float = str(getattr(args, "sim_coremark_has_float", "") or "").strip()
    if has_float:
        updates["sim_coremark_has_float"] = _normalize_bool(has_float)

    _update_workspace_parameters(workspace, updates)


def _apply_workspace_create_test_suite_defaults(workspace: dict[str, Any], test_suite_id: Any) -> None:
    suite = str(test_suite_id or "").strip()
    if not suite or suite == "default":
        return
    if _normalize_str_list(workspace.get("sim_program_names", [])) or _normalize_str_list(workspace.get("sim_images", [])):
        return
    if suite in {"smoke", "cpu-tests", "cpu_tests"}:
        _apply_default_sim_smoke_suite(workspace)
        return
    if suite == "coremark":
        _apply_sim_test_suite(workspace, "coremark")


def _apply_default_sim_smoke_suite(workspace: dict[str, Any]) -> None:
    _validate_workspace_test_suite_supported(workspace, "cpu-tests")
    cases = _default_cpu_test_cases(workspace)
    _validate_cpu_test_cases(workspace, cases)
    if not cases:
        return
    _update_workspace_parameters(
        workspace,
        {
            "sim_all_tests": False,
            "sim_images": [],
            "sim_build_all_programs": False,
            "sim_program_names": cases,
            "sim_run_args": _default_cpu_tests_run_args(workspace),
        },
    )


def _available_cpu_test_cases(workspace: dict[str, Any]) -> list[str]:
    directory = _resolve_optional_path(workspace.get("sim_programs_dir", ""))
    if not directory:
        return []
    try:
        available, _ = cpu_programs(Path(directory), _program_compile_settings(workspace)["march"])
    except (OSError, ValueError):
        # Keep step details readable. The simulator reports the preflight error.
        return []
    return list(available)


def _default_cpu_test_cases(workspace: dict[str, Any]) -> list[str]:
    preferred = list(DEFAULT_FRONTEND_SMOKE_TEST_CASES)
    programs_dir = _resolve_optional_path(workspace.get("sim_programs_dir", ""))
    if not programs_dir:
        return preferred

    path = Path(programs_dir)
    if not path.is_dir():
        return preferred

    available = _available_cpu_test_cases(workspace)
    if not available:
        return []

    selected = [name for name in preferred if name in available]
    for name in available:
        if len(selected) >= len(DEFAULT_FRONTEND_SMOKE_TEST_CASES):
            break
        if name not in selected:
            selected.append(name)
    return selected[: len(DEFAULT_FRONTEND_SMOKE_TEST_CASES)]


def _validate_cpu_test_cases(workspace: dict[str, Any], cases: list[str]) -> None:
    invalid_names = [
        name for name in cases
        if not name or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for char in name)
    ]
    if invalid_names:
        raise WorkspaceCliError("run_step", "failed", f"invalid CPU test case name: {', '.join(invalid_names)}")

    programs_dir = _resolve_optional_path(workspace.get("sim_programs_dir", ""))
    if not programs_dir:
        return

    march = _program_compile_settings(workspace)["march"]
    try:
        available, excluded = cpu_programs(Path(programs_dir), march)
    except (OSError, ValueError) as error:
        raise WorkspaceCliError("run_step", "failed", str(error)) from error
    if not cases and excluded and not available:
        raise WorkspaceCliError("run_step", "failed", f"no applicable CPU programs for {march}: {excluded}")
    for name in cases:
        if name in excluded:
            raise WorkspaceCliError("run_step", "failed", f"{name}: {excluded[name]}")
    missing = [name for name in cases if name not in available and not (Path(programs_dir) / f"{name}.c").is_file()]
    if missing:
        raise WorkspaceCliError("run_step", "failed", f"CPU test case not found: {', '.join(missing)}")


def preview_cpu_test_args(workspace: dict[str, Any]) -> list[str]:
    """Resolve generated CPU test arguments as the next sim would, without writing a run."""
    stored = [str(arg) for arg in workspace.get("sim_run_args", []) or []]
    programs = _normalize_str_list(workspace.get("sim_program_names", []))
    if (
        workspace.get("test_suite_id") not in ("smoke", "cpu-tests", "cpu_tests")
        or workspace.get("sim_images")
        or programs == DEFAULT_FRONTEND_COREMARK_CASES
        or not (programs or workspace.get("sim_build_all_programs"))
    ):
        return stored

    # Leave explicit simulation arguments alone. A saved default can predate
    # the harness or point to the fallback path used before Spike was installed.
    root = _workspace_soc_root(workspace)
    if root and stored in (_cpu_test_args(None), _cpu_test_args(root / "tools/riscv32-spike-so")):
        return _default_cpu_tests_run_args(workspace)
    return stored


def _default_cpu_tests_run_args(workspace: dict[str, Any]) -> list[str]:
    soc_root = _workspace_soc_root(workspace) if _supports_difftest(workspace) else None
    return _cpu_test_args(resolve_difftest_reference_model(soc_root) if soc_root else None)


def _cpu_test_args(ref_so: Path | None) -> list[str]:
    if ref_so is None:
        return ["--max-cycles", "50000000"]
    return [
        "--max-cycles",
        "50000000",
        "--diff",
        "--ref",
        str(ref_so),
        "--diff-image-offset",
        "0x100",
        "--diff-reset-vector",
        "0x80000000",
    ]


def _default_coremark_run_args(workspace: dict[str, Any]) -> list[str]:
    max_cycles = str(_positive_int(workspace.get("sim_coremark_max_cycles"), DEFAULT_COREMARK_MAX_CYCLES))
    args = ["--max-cycles", max_cycles]
    if not _normalize_bool(workspace.get("sim_coremark_use_difftest", False)):
        return args
    if not _supports_difftest(workspace):
        return args
    soc_root = _workspace_soc_root(workspace)
    if not soc_root:
        return args
    ref_so = resolve_difftest_reference_model(soc_root)
    return [
        *args,
        "--diff",
        "--ref",
        str(ref_so),
        "--diff-image-offset",
        "0x100",
        "--diff-reset-vector",
        "0x80000000",
    ]


def _validate_workspace_test_suite_supported(workspace: dict[str, Any], suite_id: str) -> None:
    known, supported = _workspace_test_suite_contract(workspace)
    if known and suite_id not in supported:
        raise WorkspaceCliError(
            "run_step",
            "failed",
            f"{_workspace_core_label(workspace)} on {_workspace_soc_label(workspace)} does not support {suite_id} in the current ECOS adapter.",
            data={
                "core_id": str(workspace.get("cpu_wrapper_id", "")).strip(),
                "soc_harness_id": str(workspace.get("soc_wrapper_id", "")).strip(),
                "test_suite_id": suite_id,
                "supported_test_suites": supported,
            },
        )


def _workspace_supported_test_suites(workspace: dict[str, Any]) -> list[str]:
    return _workspace_test_suite_contract(workspace)[1]


def _workspace_test_suite_contract(workspace: dict[str, Any]) -> tuple[bool, list[str]]:
    # Explicit workspace lists can restrict the adapter, never expand it.
    core = workspace_core({"core_id": workspace_core_id(workspace) or DEFAULT_CORE_ID})
    soc = workspace_soc(workspace)
    suites = None
    for entry, field in ((core, "core_supported_test_suites"), (soc, "soc_supported_test_suites")):
        if entry is not None and not entry.sim_ready:
            return True, []
        declared = _normalize_str_list(entry.data.get("supported_test_suites")) if entry else []
        if field in workspace:
            selected = _normalize_str_list(workspace[field])
            allowed = [s for s in selected if not declared or s in declared]
        elif entry is not None:
            allowed = declared
        else:
            continue
        suites = allowed if suites is None else [s for s in suites if s in allowed]
    return suites is not None, suites or []


def _workspace_core_label(workspace: dict[str, Any]) -> str:
    core = workspace_core(workspace)
    return core.name if core else str(workspace.get("cpu_wrapper_id") or "selected CPU")


def _workspace_soc_label(workspace: dict[str, Any]) -> str:
    soc = workspace_soc(workspace)
    return soc.name if soc else str(workspace.get("soc_wrapper_id") or "selected SoC")


def _workspace_soc_root(workspace: dict[str, Any]) -> Path | None:
    explicit = _resolve_optional_path(workspace.get("sim_soc_root", ""))
    if explicit and Path(explicit).exists():
        return Path(explicit)
    soc_filelist = _resolve_optional_path(workspace.get("soc_filelist", ""))
    if soc_filelist and Path(soc_filelist).exists():
        return Path(soc_filelist).parent
    return None


def _update_workspace_parameters(workspace: dict[str, Any], updates: dict[str, Any]) -> None:
    params_path = str(workspace.get("parameters_path", "")).strip()
    if not params_path:
        workspace.update(updates)
        return
    parameters = json_read_strict(params_path)
    parameters.update(updates)
    atomic_write_json(params_path, parameters)
    workspace.update(updates)


def _configure_sim_run(workspace: dict[str, Any], args: argparse.Namespace | None) -> bool:
    """Select the test suite of the next sim run; return True to force a rerun.

    A named suite in *args* is applied and always re-executed. Otherwise the
    default smoke suite is selected and an existing result may be reused.
    """
    if uses_rtl_testbench(tool_config(workspace)):
        # The design brings its own testbench: there is no CPU suite to select.
        return False
    suite_name = str(getattr(args, "sim_test_suite", "") or "").strip()
    if suite_name and suite_name.lower() != "default":
        if suite_name.lower() == "coremark":
            _apply_coremark_compile_options(workspace, args)
        _apply_sim_test_suite(
            workspace,
            suite_name,
            args.sim_cpu_test_mode,
            args.sim_cpu_test_case,
        )
        return True
    if str(tool_config(workspace).get("sim_cases", "") or "").strip().lower() == "all":
        # Asked for by the run's own setting (sim.cases), not by this call:
        # the result is reused like any other while nothing changed.
        _apply_sim_test_suite(workspace, "cpu-tests", "all", None)
        return False
    _apply_default_sim_smoke_suite(workspace)
    return False


# Steps whose workspace settings are chosen just before they run.
_STEP_RUN_SETUP: dict[str, Callable[[dict[str, Any], argparse.Namespace | None], bool]] = {
    "sim": _configure_sim_run,
}


def _prepare_step_run(
    workspace: dict[str, Any], step_name: str, args: argparse.Namespace | None = None
) -> bool:
    """Apply the pre-run setup of *step_name*; return True to force a rerun."""
    setup = _STEP_RUN_SETUP.get(step_name)
    return setup(workspace, args) if setup is not None else False
