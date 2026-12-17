"""Builtin frontend catalog registry and compatibility checks."""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

from fecompiler.catalog.compatibility import (
    compatibility_for_pair,
    compatibility_matrix,
)
from fecompiler.catalog.schema import CatalogEntry, ValidationIssue, ValidationResult
from fecompiler.resources import (
    catalog_manifest_roots,
    frontend_repo_root,
    resolve_thirdparty_path,
)
from fecompiler.tools.common.filelist import parse_filelist
from fecompiler.tools.common.rtl_inputs import rtl_sources_provide_difftest_adapter
from fecompiler.tools.common.sv_module import (
    UNDRIVEN_PORTS_TEXT,
    is_simple_sv_identifier,
    macro_names,
    module_definitions,
    module_port_contract_from_files,
    outputs_beyond,
)

CATALOG_VERSION = 1
DEFAULT_CORE_ID = "custom-filelist"
DEFAULT_SOC_HARNESS_ID = "ysyx-am-soc"
DEFAULT_TOOLCHAIN_ID = "riscv32-unknown-elf"
DEFAULT_TEST_SUITE_ID = "cpu-tests"
ECOS_CPU_TOP = "cpu_top"
ECOS_DIFFTEST_DEFINE = "ECOS_DIFFTEST"
# Outputs of a custom CPU top beyond the socket interface: allowed, and reported.
UNCONNECTED_OUTPUTS_CODE = "cpu_top_outputs_unconnected"

_CATEGORY_FILES = {
    "cores": "cores.json",
    "soc_harnesses": "soc_harnesses.json",
    "toolchains": "toolchains.json",
    "test_suites": "test_suites.json",
}


def catalog_payload() -> dict[str, Any]:
    """Return the full catalog payload used by CLI and GUI."""
    catalog = _active_catalog()
    compatibility = compatibility_matrix(
        catalog["cores"],
        catalog["soc_harnesses"],
        catalog["test_suites"],
    )
    return {
        "version": CATALOG_VERSION,
        "defaults": {
            "core_id": DEFAULT_CORE_ID,
            "soc_harness_id": DEFAULT_SOC_HARNESS_ID,
            "toolchain_id": DEFAULT_TOOLCHAIN_ID,
            "test_suite_id": DEFAULT_TEST_SUITE_ID,
        },
        **{
            category: [entry.to_dict() for entry in entries]
            for category, entries in catalog.items()
        },
        "compatibility": [entry.to_dict() for entry in compatibility],
    }


def validate_frontend_config(config: dict[str, Any]) -> ValidationResult:
    """Validate a proposed frontend workspace combination."""
    catalog = _active_catalog()
    core_id = _read_id(config, "core_id", DEFAULT_CORE_ID)
    soc_id = _read_id(config, "soc_harness_id", DEFAULT_SOC_HARNESS_ID)
    toolchain_id = _read_id(config, "toolchain_id", DEFAULT_TOOLCHAIN_ID)
    test_suite_id = _read_id(config, "test_suite_id", DEFAULT_TEST_SUITE_ID)

    core = _find(catalog["cores"], core_id)
    soc = _find(catalog["soc_harnesses"], soc_id)
    toolchain = _find(catalog["toolchains"], toolchain_id)
    test_suite = _find(catalog["test_suites"], test_suite_id)

    issues: list[ValidationIssue] = []
    for field, entry_id, entry in (
        ("core_id", core_id, core),
        ("soc_harness_id", soc_id, soc),
        ("toolchain_id", toolchain_id, toolchain),
        ("test_suite_id", test_suite_id, test_suite),
    ):
        if entry is None:
            issues.append(ValidationIssue("error", "unknown_catalog_id", f"Unknown {field}: {entry_id}", field))

    requested_cpu_top = str(config.get("cpu_top_module", "")).strip()
    if requested_cpu_top and core is not None and core.id != DEFAULT_CORE_ID:
        issues.append(
            ValidationIssue(
                "error",
                "builtin_core_does_not_accept_cpu_top_module",
                "CPU top module can only be set when My CPU Top is selected.",
                "cpu_top_module",
            )
        )
    if requested_cpu_top and not is_simple_sv_identifier(requested_cpu_top):
        issues.append(
            ValidationIssue(
                "error",
                "invalid_cpu_top_module",
                f"CPU top module is not a valid SystemVerilog identifier: {requested_cpu_top}",
                "cpu_top_module",
            )
        )
    required_cpu_top = _required_user_cpu_top_module(core, requested_cpu_top)

    user_cpu_filelist = str(config.get("cpu_filelist", "")).strip()
    core_cpu_filelist = _core_cpu_filelist(core)
    requires_user_cpu_filelist = core is None or bool(core.data.get("requires_filelist"))
    effective_cpu_filelist = user_cpu_filelist if requires_user_cpu_filelist else core_cpu_filelist
    if user_cpu_filelist and not Path(user_cpu_filelist).expanduser().exists():
        issues.append(ValidationIssue("error", "cpu_filelist_not_found", f"CPU filelist not found: {user_cpu_filelist}", "cpu_filelist"))
    elif user_cpu_filelist and core is not None and bool(core.data.get("requires_filelist")):
        issues.extend(
            _validate_user_cpu_filelist_contract(
                core,
                Path(user_cpu_filelist).expanduser(),
                required_cpu_top,
            )
        )
    elif user_cpu_filelist and core is not None:
        issues.append(
            ValidationIssue(
                "error",
                "builtin_core_does_not_accept_cpu_filelist",
                "Built-in CPUs use their bundled RTL. Select My CPU Top to provide a CPU filelist.",
                "cpu_filelist",
            )
        )
    if core is not None and bool(core.data.get("requires_filelist")):
        filelist = effective_cpu_filelist
        if not filelist:
            issues.append(ValidationIssue("error", "missing_cpu_filelist", "CPU filelist is required.", "cpu_filelist"))
        elif not user_cpu_filelist and not Path(filelist).expanduser().exists():
            issues.append(ValidationIssue("error", "cpu_filelist_not_found", f"CPU filelist not found: {filelist}", "cpu_filelist"))

    entries = [entry for entry in (core, soc, toolchain, test_suite) if entry is not None]
    compatibility = None
    if len(entries) == 4:
        compatibility = compatibility_for_pair(core, soc, catalog["test_suites"])
        if not _isa_compatible(core, soc, toolchain, test_suite):
            issues.append(
                ValidationIssue(
                    "error",
                    "isa_not_compatible",
                    "Selected CPU, SoC harness, toolchain, and test suite do not share a compatible ISA.",
                    "isa",
                )
            )

        if not compatibility.can_create_workspace:
            for issue in compatibility.issues:
                issues.append(
                    ValidationIssue(
                        "error",
                        str(issue.get("code", "combination_not_ready")),
                        str(issue.get("message", "CPU/SoC combination is not ready.")),
                        "compatibility",
                    )
                )
        if not _cpu_socket_compatible(core, soc):
            issues.append(
                ValidationIssue(
                    "error",
                    "catalog_wrapper_contract_violation",
                    f"Internal catalog error: CPU wrapper {core.name} declares "
                    f"{core.data.get('cpu_socket_contract', 'unknown CPU socket')}, "
                    f"but SoC wrapper {soc.name} declares "
                    f"{soc.data.get('cpu_socket_contract', 'unknown CPU socket')}. "
                    "Wrapper authors must keep this contract consistent.",
                    "catalog",
                )
            )

        if not core.sim_ready:
            issues.append(
                ValidationIssue(
                    "error",
                    "core_sim_adapter_not_implemented",
                    _core_adapter_message(core, soc),
                    "core_id",
                )
            )
        if not soc.sim_ready:
            issues.append(
                ValidationIssue(
                    "error",
                    "soc_adapter_not_implemented",
                    f"{soc.name} is listed as {soc.status}; simulation is not wired yet.",
                    "soc_harness_id",
                )
            )
        if not _suite_supported_by_harness(test_suite, soc):
            severity = "error" if _soc_supported_test_suites(soc) else "warning"
            issues.append(
                ValidationIssue(
                    severity,
                    "soc_test_suite_not_supported" if severity == "error" else "suite_harness_contract",
                    f"{test_suite.name} is not declared for {soc.name}.",
                    "test_suite_id",
                )
            )
        if compatibility is not None and test_suite.id not in compatibility.supported_test_suites:
            issues.append(
                ValidationIssue(
                    "error",
                    "combination_test_suite_not_supported",
                    f"{test_suite.name} is not ready for {core.name} on {soc.name}.",
                    "test_suite_id",
                )
            )
        if not _suite_supported_by_core(test_suite, core):
            issues.append(
                ValidationIssue(
                    "error",
                    "core_test_suite_not_supported",
                    f"{core.name} does not support {test_suite.name} in the current ECOS adapter.",
                    "test_suite_id",
                )
            )
        if test_suite.status == "planned":
            issues.append(
                ValidationIssue(
                    "error",
                    "test_suite_not_implemented",
                    f"{test_suite.name} is listed as planned; its runner is not wired yet.",
                    "test_suite_id",
                )
            )

    has_errors = any(issue.severity == "error" for issue in issues)
    # Unconnected outputs say something about the user's CPU, not about how
    # well the combination is supported.
    warnings = [
        issue
        for issue in issues
        if issue.severity == "warning" and issue.code != UNCONNECTED_OUTPUTS_CODE
    ]
    if has_errors:
        support_level = "unsupported"
    elif warnings:
        support_level = "experimental"
    elif compatibility is not None:
        support_level = compatibility.support_level
    else:
        support_level = "supported"
    summary = _summary_for(support_level, core, soc, test_suite)
    cpu_diff = cpu_adapter_supports_difftest(core, effective_cpu_filelist)
    soc_diff = soc_adapter_supports_difftest(soc)
    normalized = {
        "core_id": core_id,
        "soc_harness_id": soc_id,
        "soc_variant": str(soc.data.get("variant", "")) if soc is not None else "",
        "toolchain_id": toolchain_id,
        "test_suite_id": test_suite_id,
        "cpu_filelist": effective_cpu_filelist,
        "core_cpu_filelist": core_cpu_filelist,
        "core_capability": core.integration_level if core is not None else "",
        "cpu_wrapper_contract": str(core.data.get("cpu_wrapper_contract", "")) if core is not None else "",
        "cpu_socket_contract": str(core.data.get("cpu_socket_contract", "")) if core is not None else "",
        "cpu_top_module": required_cpu_top,
        "cpu_wrapper_top": (
            required_cpu_top
            if core is not None and core.id == DEFAULT_CORE_ID
            else str(core.data.get("cpu_wrapper_top", "")) if core is not None else ""
        ),
        "required_cpu_top_module": required_cpu_top,
        "required_cpu_top_ports": _required_user_cpu_top_ports(core),
        "required_cpu_top_port_contract": _required_user_cpu_top_port_contract(core),
        "required_cpu_reset_vector": str(core.data.get("cpu_reset_vector", "")) if core is not None else "",
        "cpu_isa": list(core.isa) if core else [],
        "soc_isa": list(soc.isa) if soc else [],
        "cpu_supports_difftest": cpu_diff,
        "difftest_supported": not has_errors and cpu_diff and soc_diff,
        "core_sim_program_entry_offset": core.program_entry_offset if core else "",
        "core_supported_test_suites": _core_supported_test_suites(core),
        "core_sim_program_link_base": str(core.data.get("sim_program_link_base", "")) if core is not None else "",
        "core_sim_compile_preset": str(core.data.get("sim_compile_preset", "")) if core is not None else "",
        "core_sim_compile_opt_level": str(core.data.get("sim_compile_opt_level", "")) if core is not None else "",
        "core_sim_compile_march": str(core.data.get("sim_compile_march", "")) if core is not None else "",
        "core_sim_compile_mabi": str(core.data.get("sim_compile_mabi", "")) if core is not None else "",
        "core_sim_compile_extra_cflags": _core_sim_compile_extra_cflags(core),
        "core_sim_coremark_iterations": str(core.data.get("sim_coremark_iterations", "")) if core is not None else "",
        "core_sim_coremark_total_data_size": str(core.data.get("sim_coremark_total_data_size", "")) if core is not None else "",
        "core_sim_coremark_max_cycles": str(core.data.get("sim_coremark_max_cycles", "")) if core is not None else "",
        "core_sim_coremark_has_float": core.data.get("sim_coremark_has_float", "") if core is not None else "",
        "core_sim_coremark_use_difftest": core.data.get("sim_coremark_use_difftest", "") if core is not None else "",
        "soc_harness_capability": soc.integration_level if soc is not None else "",
        "soc_wrapper_contract": str(soc.data.get("wrapper_contract", "")) if soc is not None else "",
        "soc_wrapper_top": str(soc.data.get("wrapper_top", "")) if soc is not None else "",
        "soc_cpu_socket_contract": str(soc.data.get("cpu_socket_contract", "")) if soc is not None else "",
        "soc_cpu_reset_vector": str(soc.data.get("cpu_reset_vector", "")) if soc is not None else "",
        "soc_default_program_link_base": str(soc.data.get("default_program_link_base", "")) if soc is not None else "",
        "soc_bootloader_payload_link_base": str(soc.data.get("bootloader_payload_link_base", "")) if soc is not None else "",
        "soc_supports_difftest": soc_diff,
        "soc_supported_test_suites": _soc_supported_test_suites(soc),
        "required_capability": "sim_ready",
        "compatibility_status": compatibility.status if compatibility is not None else "",
        "compatibility_summary": compatibility.summary if compatibility is not None else "",
        "compatible_test_suites": compatibility.supported_test_suites if compatibility is not None else [],
    }
    return ValidationResult(
        ok=not has_errors,
        support_level=support_level,
        summary=summary,
        normalized=normalized,
        issues=issues,
    )


def _active_catalog() -> dict[str, list[CatalogEntry]]:
    # The same process may switch between installed and project resources.
    return _catalog(tuple(catalog_manifest_roots("adapters")), tuple(catalog_manifest_roots("thirdparty")))


@lru_cache(maxsize=1)
def _catalog(adapter_roots: tuple[Path, ...], soc_roots: tuple[Path, ...]) -> dict[str, list[CatalogEntry]]:
    catalog = {
        category: [CatalogEntry.from_dict(item) for item in _load_builtin(filename)]
        for category, filename in _CATEGORY_FILES.items()
    }
    catalog["cores"] = _merge_catalog_manifests(
        catalog["cores"],
        list(adapter_roots),
        "adapters",
    )
    catalog["soc_harnesses"] = _merge_catalog_manifests(
        catalog["soc_harnesses"],
        list(soc_roots),
        "thirdparty",
    )
    return catalog


def _load_builtin(filename: str) -> list[dict[str, Any]]:
    package = "fecompiler.catalog.builtin"
    with resources.files(package).joinpath(filename).open(encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise TypeError(f"catalog file must contain a list: {filename}")
    return [dict(item) for item in data if isinstance(item, dict)]


def _merge_catalog_manifests(
    entries: list[CatalogEntry],
    roots: list[Path],
    kind: str,
) -> list[CatalogEntry]:
    by_id = {entry.id: entry for entry in entries}
    order = [entry.id for entry in entries]

    for item in _load_catalog_manifests(roots, kind):
        entry = CatalogEntry.from_dict(item)
        if not entry.id:
            continue
        if entry.id not in by_id:
            order.append(entry.id)
        by_id[entry.id] = entry

    return [by_id[entry_id] for entry_id in order if entry_id in by_id]


def _load_catalog_manifests(roots: list[Path], kind: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for root in roots:
        if not root.exists():
            continue
        for manifest_path in _resource_catalog_paths(root):
            try:
                with manifest_path.open(encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                item = dict(data)
                if not _catalog_entry_matches_kind(item, kind):
                    continue
                item.setdefault("manifest_path", str(manifest_path))
                items.append(_resolve_catalog_entry_paths(item, manifest_path))
    return items


def _catalog_entry_matches_kind(item: dict[str, Any], kind: str) -> bool:
    if kind == "adapters":
        return "cpu_wrapper_contract" in item or "cpu_wrapper_top" in item or "cpu_filelist" in item
    if kind == "thirdparty":
        return "wrapper_contract" in item or "wrapper_top" in item or "cpu_socket_contract" in item
    return True


def _resource_catalog_paths(root: Path) -> list[Path]:
    paths = []
    direct = root / "catalog.json"
    if direct.is_file():
        paths.append(direct)
    paths.extend(sorted(root.glob("*/catalog.json")))
    return paths


def _resolve_catalog_entry_paths(item: dict[str, Any], manifest_path: Path) -> dict[str, Any]:
    for field in ("directory", "cpu_filelist"):
        value = str(item.get(field, "")).strip()
        if not value:
            continue
        path = Path(value).expanduser()
        if path.is_absolute():
            item[field] = str(path.resolve())
            continue
        if field == "directory" and value == "fecompiler/thirdparty/SoC":
            candidate = manifest_path.parent
        elif value.startswith("fecompiler/"):
            candidate = frontend_repo_root() / value
        else:
            candidate = manifest_path.parent / value
        item[field] = str(resolve_thirdparty_path(candidate))
    return item


def _frontend_repo_root() -> Path:
    return frontend_repo_root()


def _read_id(config: dict[str, Any], field: str, fallback: str) -> str:
    aliases = {
        "core_id": ("core_id", "coreId", "frontend_core_id"),
        "soc_harness_id": ("soc_harness_id", "socHarnessId", "soc_id", "soc_variant"),
        "toolchain_id": ("toolchain_id", "toolchainId"),
        "test_suite_id": ("test_suite_id", "testSuiteId", "sim_test_suite"),
    }
    for key in aliases.get(field, (field,)):
        value = str(config.get(key, "")).strip()
        if not value:
            continue
        if field == "soc_harness_id":
            return _normalize_soc_id(value)
        if field == "test_suite_id" and value == "cpu_tests":
            return "cpu-tests"
        return value
    return fallback


def _normalize_soc_id(value: str) -> str:
    variant_map = {
        "SoC": "ysyx-am-soc",
        "SoC2": "ysyx-am-soc",
        "SoC3": "ysyx-am-soc",
        "soc1": "ysyx-am-soc",
        "soc2": "ysyx-am-soc",
        "soc3": "ysyx-am-soc",
        "ysyx-am-soc-alt": "ysyx-am-soc",
        "ysyx-am-soc-extended": "ysyx-am-soc",
    }
    return variant_map.get(value, value)


def _find(entries: list[CatalogEntry], entry_id: str) -> CatalogEntry | None:
    return next((entry for entry in entries if entry.id == entry_id), None)


def workspace_core_id(workspace: dict[str, Any]) -> str:
    return str(
        workspace.get("cpu_wrapper_id") or workspace.get("frontend_core_id") or workspace.get("core_id") or ""
    ).strip()


def workspace_core(workspace: dict[str, Any]) -> CatalogEntry | None:
    core_id = workspace_core_id(workspace)
    if core_id == "standard-cpu-filelist":
        core_id = DEFAULT_CORE_ID
    return _find(_active_catalog()["cores"], core_id) if core_id else None


def workspace_soc(workspace: dict[str, Any]) -> CatalogEntry | None:
    soc_id = workspace.get("soc_wrapper_id") or workspace.get("soc_harness_id") or DEFAULT_SOC_HARNESS_ID
    return _find(_active_catalog()["soc_harnesses"], _normalize_soc_id(str(soc_id).strip()))


def adapter_incompatibility(core: CatalogEntry, soc: CatalogEntry) -> str:
    result = compatibility_for_pair(core, soc, _active_catalog()["test_suites"])
    return "" if result.can_create_workspace else result.summary


def _core_cpu_filelist(core: CatalogEntry | None) -> str:
    if core is None or bool(core.data.get("requires_filelist")):
        return ""
    builtin = str(core.data.get("cpu_filelist", "")).strip()
    if not builtin:
        return ""
    path = Path(builtin).expanduser()
    if path.is_absolute():
        return str(path)
    return str(resolve_thirdparty_path(frontend_repo_root() / path))


def _validate_user_cpu_filelist_contract(
    core: CatalogEntry,
    filelist_path: Path,
    required_top: str,
) -> list[ValidationIssue]:
    if not required_top:
        return []

    parsed = parse_filelist(filelist_path)
    issues = [
        ValidationIssue(
            "error",
            "cpu_filelist_rtl_not_found",
            f"RTL file referenced by CPU filelist was not found: {path}",
            "cpu_filelist",
        )
        for path in parsed.missing
    ]
    macros = macro_names(parsed.defines)
    top_count = _filelist_module_count(list(parsed.files), required_top, macros)
    if top_count != 1:
        code = "cpu_top_module_not_found" if top_count == 0 else "cpu_top_module_count_mismatch"
        issues.append(
            ValidationIssue(
                "error",
                code,
                f"CPU filelist must define exactly one CPU top module {required_top}; found {top_count}.",
                "cpu_filelist",
            )
        )
        return issues

    required_ports = _required_user_cpu_top_ports(core)
    if required_ports:
        found_contract = _filelist_module_port_contract(
            list(parsed.files), required_top, macros
        )
        found_ports = [str(port.get("name", "")) for port in found_contract]
        missing = [port for port in required_ports if port not in found_ports]
        extra_outputs = outputs_beyond(required_ports, found_contract)
        extra = [
            port for port in found_ports if port not in required_ports and port not in extra_outputs
        ]
        if missing or extra:
            detail = []
            if missing:
                detail.append(f"missing: {', '.join(missing)}")
            if extra:
                detail.append(f"{UNDRIVEN_PORTS_TEXT}: {', '.join(extra)}")
            issues.append(
                ValidationIssue(
                    "error",
                    "cpu_top_ports_mismatch",
                    f"CPU top module {required_top} ports must match the required interface ({'; '.join(detail)}).",
                    "cpu_filelist",
                )
            )
        else:
            if extra_outputs:
                issues.append(
                    ValidationIssue(
                        "warning",
                        UNCONNECTED_OUTPUTS_CODE,
                        f"CPU top module {required_top} has outputs beyond the required "
                        f"interface; the SoC socket leaves them unconnected: "
                        f"{', '.join(extra_outputs)}.",
                        "cpu_filelist",
                    )
                )
            expected_contract = {
                str(port["name"]): port
                for port in _required_user_cpu_top_port_contract(core)
            }
            actual_contract = {str(port["name"]): port for port in found_contract}
            mismatches = []
            for name in required_ports:
                expected = expected_contract.get(name)
                actual = actual_contract.get(name)
                if expected is None or actual is None:
                    continue
                expected_direction = str(expected.get("direction", ""))
                actual_direction = str(actual.get("direction", ""))
                expected_width = int(expected.get("width", 0))
                actual_width = int(actual.get("width", 0))
                if expected_direction != actual_direction or expected_width != actual_width:
                    mismatches.append(
                        f"{name}: expected {expected_direction}[{expected_width}], "
                        f"found {actual_direction or 'unknown'}[{actual_width or 'unknown'}]"
                    )
            if mismatches:
                issues.append(
                    ValidationIssue(
                        "error",
                        "cpu_top_port_contract_mismatch",
                        f"CPU top module {required_top} port direction/width mismatch ({'; '.join(mismatches)}).",
                        "cpu_filelist",
                    )
                )
    return issues


def _required_user_cpu_top_module(core: CatalogEntry | None, requested_top: str = "") -> str:
    if core is None or not bool(core.data.get("requires_filelist")):
        return ""
    if core.id == DEFAULT_CORE_ID and requested_top:
        return requested_top
    return str(
        core.data.get("required_cpu_top_module")
        or core.data.get("cpu_wrapper_top")
        or ECOS_CPU_TOP
    ).strip()


def _required_user_cpu_top_ports(core: CatalogEntry | None) -> list[str]:
    if core is None or not bool(core.data.get("requires_filelist")):
        return []
    ports = core.data.get("required_cpu_top_ports")
    if not isinstance(ports, list):
        return []
    return [str(port).strip() for port in ports if str(port).strip()]


def _required_user_cpu_top_port_contract(core: CatalogEntry | None) -> list[dict[str, Any]]:
    if core is None or not bool(core.data.get("requires_filelist")):
        return []
    raw_ports = core.data.get("required_cpu_top_port_contract")
    if not isinstance(raw_ports, list):
        return []
    ports: list[dict[str, Any]] = []
    for raw_port in raw_ports:
        if not isinstance(raw_port, dict):
            continue
        name = str(raw_port.get("name", "")).strip()
        direction = str(raw_port.get("direction", "")).strip().lower()
        try:
            width = int(raw_port.get("width", 0))
        except (TypeError, ValueError):
            width = 0
        if name and direction in {"input", "output", "inout"} and width > 0:
            ports.append({"name": name, "direction": direction, "width": width})
    return ports


def core_review_skip_files(core_id: object) -> list[str]:
    """The sources of a catalog core that the Yosys precheck of review skips.

    A core names them (``review_skip_files``, by file name) when they are
    simulation-only and Yosys cannot read them; elaboration and lint still
    read them. Read when review runs, so a project made before a core named
    them gets them too.
    """
    core = _find(_active_catalog()["cores"], str(core_id or "").strip())
    raw = core.data.get("review_skip_files") if core is not None else None
    return [str(item).strip() for item in raw if str(item).strip()] if isinstance(raw, list) else []


def cpu_filelist_supports_difftest(filelist_path: str | Path) -> bool:
    """Return whether a CPU filelist explicitly provides the ECC DPI adapter."""
    path = Path(filelist_path).expanduser()
    if not path.is_file():
        return False
    parsed = parse_filelist(path)
    has_capability_define = any(
        str(define).partition("=")[0].strip() == ECOS_DIFFTEST_DEFINE
        for define in parsed.defines
    )
    if not has_capability_define or parsed.missing:
        return False
    return rtl_sources_provide_difftest_adapter(list(parsed.files))


def _filelist_module_count(
    files: list[Path], module_name: str, macros: frozenset[str] = frozenset()
) -> int:
    # Count under the filelist's own defines; if that selects no definition,
    # count every branch so the message reflects what the files contain.
    selected = module_definitions(files, module_name, defined_macros=macros)
    return len(selected or module_definitions(files, module_name))


def _filelist_module_port_contract(
    files: list[Path], module_name: str, macros: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    _, contract = module_port_contract_from_files(
        files, module_name, defined_macros=macros
    )
    return contract


def _core_adapter_message(core: CatalogEntry, soc: CatalogEntry | None) -> str:
    soc_name = soc.name if soc is not None else "the selected SoC harness"
    if core.filelist_ready:
        return (
            f"{core.name} has a built-in RTL filelist, but it does not yet have "
            f"a simulation adapter for {soc_name}."
        )
    return f"{core.name} is listed as {core.status}; use it as metadata until an adapter is implemented."


def _isa_compatible(*entries: CatalogEntry) -> bool:
    isa_sets = [_expanded_isa_set(entry.isa) for entry in entries if entry.isa]
    if not isa_sets:
        return True
    common = isa_sets[0]
    for isa in isa_sets[1:]:
        common = common.intersection(isa)
    return bool(common)


def _cpu_socket_compatible(core: CatalogEntry, soc: CatalogEntry) -> bool:
    core_socket = str(core.data.get("cpu_socket_contract", "")).strip()
    soc_socket = str(soc.data.get("cpu_socket_contract", "")).strip()
    return not core_socket or not soc_socket or core_socket == soc_socket


def _expanded_isa_set(values: list[str]) -> set[str]:
    out: set[str] = set()
    for value in values:
        lower = value.lower()
        out.add(lower)
        if lower.startswith("rv32"):
            out.add("rv32")
        if lower.startswith("rv64"):
            out.add("rv64")
        if lower.startswith("loongarch32"):
            out.add("loongarch32")
        if lower.startswith("loongarch64"):
            out.add("loongarch64")
    return out


def _suite_supported_by_harness(test_suite: CatalogEntry, soc: CatalogEntry) -> bool:
    supported = _soc_supported_test_suites(soc)
    if supported:
        return test_suite.id in supported

    requirements = {str(item) for item in test_suite.data.get("requires", [])}
    if not requirements:
        return True
    if soc.id in requirements:
        return True
    if "sim_ready_harness" in requirements and soc.sim_ready:
        return True
    if "ysyx-am-soc" in requirements and soc.id.startswith("ysyx-am-soc"):
        return True
    return not any(req.endswith("-soc") or req == "sim_ready_harness" for req in requirements)


def _suite_supported_by_core(test_suite: CatalogEntry, core: CatalogEntry) -> bool:
    supported = _core_supported_test_suites(core)
    return not supported or test_suite.id in supported


def _core_supported_test_suites(core: CatalogEntry | None) -> list[str]:
    if core is None:
        return []
    return [str(item).strip() for item in core.data.get("supported_test_suites", []) if str(item).strip()]


def _core_sim_compile_extra_cflags(core: CatalogEntry | None) -> list[str]:
    if core is None:
        return []
    return [str(item).strip() for item in core.data.get("sim_compile_extra_cflags", []) if str(item).strip()]


def cpu_adapter_supports_difftest(
    core: CatalogEntry | None,
    cpu_filelist: str,
) -> bool:
    if core is None or not core.sim_ready:
        return False
    if not core.data.get("requires_filelist") and core.data.get("supports_difftest") is not True:
        return False
    return cpu_filelist_supports_difftest(cpu_filelist or _core_cpu_filelist(core))


def soc_adapter_supports_difftest(soc: CatalogEntry | None) -> bool:
    return soc is not None and soc.sim_ready and soc.data.get("supports_difftest") is True


def _soc_supported_test_suites(soc: CatalogEntry | None) -> list[str]:
    if soc is None:
        return []
    return [str(item).strip() for item in soc.data.get("supported_test_suites", []) if str(item).strip()]


def _summary_for(
    support_level: str,
    core: CatalogEntry | None,
    soc: CatalogEntry | None,
    test_suite: CatalogEntry | None,
) -> str:
    if support_level == "supported":
        return f"{core.name} can run {test_suite.name} on {soc.name}." if core and soc and test_suite else "Configuration is supported."
    if support_level == "experimental":
        return f"{core.name} can run {test_suite.name} on {soc.name} with experimental support." if core and soc and test_suite else "Configuration is usable with experimental support."
    if core is not None and core.filelist_ready and not core.sim_ready:
        return f"{core.name} RTL filelist is ready, but simulation workspace creation still needs a SoC adapter."
    return "Configuration is not ready to create a frontend workspace."
