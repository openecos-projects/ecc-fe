"""Static checks for ECOS frontend CPU/SoC adapter contracts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fecompiler.catalog.registry import (
    DEFAULT_SOC_HARNESS_ID,
    adapter_incompatibility,
    catalog_payload,
    cpu_filelist_supports_difftest,
    workspace_core,
    workspace_core_id,
    workspace_soc,
)
from fecompiler.catalog.schema import CatalogEntry
from fecompiler.resources import frontend_repo_root, resolve_thirdparty_path
from fecompiler.tools.common.filelist import Filelist, parse_filelist

CPU_WRAPPER_CONTRACT = "ecos-cpu-wrapper-v1"
CPU_SOCKET_CONTRACT = "ysyx-axi-cpu-socket-v1"
SOC_WRAPPER_CONTRACT = "ecos-sim-wrapper-v1"
SOC_WRAPPER_TOP = "ecos_sim_top"
ECOS_CPU_TOP = "cpu_top"



@dataclass(frozen=True, slots=True)
class ContractIssue:
    severity: str
    code: str
    message: str
    entry_type: str = ""
    entry_id: str = ""
    path: str = ""
    resource_id: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
            "entry_type": self.entry_type,
            "entry_id": self.entry_id,
            "path": self.path,
            **({"resource_id": self.resource_id} if self.resource_id else {}),
        }


@dataclass(frozen=True, slots=True)
class ContractCheckResult:
    ok: bool
    summary: str
    counts: dict[str, int]
    issues: list[ContractIssue] = field(default_factory=list)

    @property
    def missing_resources(self) -> list[str]:
        return list(dict.fromkeys(issue.resource_id for issue in self.issues if issue.resource_id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "summary": self.summary,
            "counts": dict(self.counts),
            "issues": [issue.to_dict() for issue in self.issues],
            **({"missing_resources": self.missing_resources} if self.missing_resources else {}),
        }


def check_catalog_contracts() -> ContractCheckResult:
    """Check that sim-ready catalog entries have concrete adapter collateral."""
    payload = catalog_payload()
    root = _frontend_repo_root()
    cores = _dict_items(payload.get("cores", []))
    socs = _dict_items(payload.get("soc_harnesses", []))
    compatibility = _dict_items(payload.get("compatibility", []))

    issues: list[ContractIssue] = []
    for core in cores:
        issues.extend(_check_cpu_entry(root, core))
    for soc in socs:
        issues.extend(_check_soc_entry(root, soc))
    issues.extend(_check_compatibility_entries(compatibility))

    counts = {
        "cpu_total": len(cores),
        "soc_total": len(socs),
        "sim_ready_cpu": sum(1 for item in cores if _is_sim_ready(item)),
        "sim_ready_soc": sum(1 for item in socs if _is_sim_ready(item)),
        "creatable_pairs": sum(1 for item in compatibility if bool(item.get("can_create_workspace"))),
    }
    return _result(counts, issues)


def check_workspace_contracts(workspace: dict[str, Any], step: str | None) -> ContractCheckResult:
    """Check the selected adapters and the filelists used by this run."""
    root = _frontend_repo_root()
    core = workspace_core(workspace)
    soc = workspace_soc(workspace)
    issues: list[ContractIssue] = []
    cpu_id = workspace_core_id(workspace)
    cpu_list = str(workspace.get("cpu_filelist") or "")
    if core is not None:
        entry = core.to_dict()
        if cpu_list:
            entry["cpu_filelist"] = cpu_list
        issues.extend(_check_cpu_entry(root, entry))
    elif cpu_id:
        issues.append(_issue("error", "unknown_catalog_id", f"Unknown CPU adapter: {cpu_id}", "cpu", cpu_id))
    if not cpu_list and core and core.data.get("requires_filelist"):
        issues.append(_issue("error", "missing_cpu_filelist", "CPU filelist is required", "cpu", cpu_id))
    elif cpu_list and (core is None or core.data.get("requires_filelist")):
        issues.extend(_filelist_missing_issues(parse_filelist(cpu_list), "cpu", cpu_id))

    # Before a harness is installed, prepare and review can inspect CPU RTL alone.
    soc_list = str(workspace.get("soc_filelist") or "")
    if soc is None:
        soc_id = str(workspace.get("soc_wrapper_id") or workspace.get("soc_harness_id") or "")
        issues.append(_issue("error", "unknown_catalog_id", f"Unknown SoC adapter: {soc_id}", "soc", soc_id))
    elif not step or step == "sim":
        entry = soc.to_dict()
        if workspace.get("sim_soc_root"):
            entry["directory"] = workspace["sim_soc_root"]
        issues.extend(_check_soc_entry(root, entry, workspace))
    elif soc_list:
        issues.extend(_soc_filelist_issues(Path(soc_list), soc.data, check_top=step in {"elab", "lint"}))
    elif step not in {"prepare", "review"}:
        issues.append(_issue(
            "error", "missing_soc_filelist", f"Missing SoC RTL for {soc.id}", "soc", soc.id,
            resource_id=_soc_resource(soc.id, root, soc.data.get("directory", "")),
        ))

    incompatible = adapter_incompatibility(core, soc) if core and soc else ""
    if incompatible:
        issues.append(_issue("error", "incompatible_pair", incompatible, "compatibility"))
    counts = {
        "cpu_total": int(core is not None),
        "soc_total": int(soc is not None),
        "sim_ready_cpu": int(bool(core and core.sim_ready)),
        "sim_ready_soc": int(bool(soc and soc.sim_ready)),
        "creatable_pairs": int(bool(core and soc and not incompatible)),
    }
    return _result(counts, issues)


def _result(counts: dict[str, int], issues: list[ContractIssue]) -> ContractCheckResult:
    errors = [issue for issue in issues if issue.severity == "error"]
    if errors:
        summary = f"frontend catalog contract check failed with {len(errors)} error(s)"
    else:
        summary = "frontend catalog contract check passed"
    return ContractCheckResult(ok=not errors, summary=summary, counts=counts, issues=issues)


def _check_cpu_entry(root: Path, entry: dict[str, Any]) -> list[ContractIssue]:
    entry_id = str(entry.get("id", "")).strip()
    if not _is_sim_ready(entry):
        return []

    issues: list[ContractIssue] = []
    issues.extend(_require_value(entry, "cpu", entry_id, "cpu_wrapper_contract", CPU_WRAPPER_CONTRACT))
    issues.extend(_require_value(entry, "cpu", entry_id, "cpu_socket_contract", CPU_SOCKET_CONTRACT))
    issues.extend(_require_text(entry, "cpu", entry_id, "cpu_wrapper_top"))
    issues.extend(_require_nonempty_list(entry, "cpu", entry_id, "supported_test_suites"))
    if "sim_program_entry_offset" in entry and not CatalogEntry.from_dict(entry).program_entry_offset:
        issues.append(_issue("error", "invalid_program_entry_offset",
                             "Invalid RV32 program entry offset", "cpu", entry_id))

    if bool(entry.get("requires_filelist")):
        issues.extend(_require_text(entry, "cpu", entry_id, "cpu_reset_vector"))
        return issues

    filelist_path = _resolve_repo_path(root, str(entry.get("cpu_filelist", "")).strip())
    if filelist_path is None:
        issues.append(_issue("error", "missing_cpu_filelist", "sim-ready CPU requires cpu_filelist", "cpu", entry_id))
        return issues
    if not filelist_path.is_file():
        issues.append(_issue("error", "cpu_filelist_not_found", f"CPU filelist not found: {filelist_path}", "cpu", entry_id, str(filelist_path)))
        return issues

    parsed = parse_filelist(filelist_path)
    bundled = filelist_path.is_relative_to(root / "fecompiler/adapters")
    issues.extend(_filelist_missing_issues(
        parsed, "cpu", entry_id, cpu_tree=root / "fecompiler/thirdparty" if bundled else None,
    ))
    if entry.get("supports_difftest") is True and not cpu_filelist_supports_difftest(filelist_path):
        issues.append(_issue("error", "missing_difftest_adapter",
                             "CPU filelist must provide ECOS_DIFFTEST and a difftest_step or difftest_rvfi_step import",
                             "cpu", entry_id, str(filelist_path)))
    wrapper_top = str(entry.get("cpu_wrapper_top", "")).strip()
    if wrapper_top and not _filelist_defines_module(list(parsed.files), wrapper_top):
        issues.append(
            _issue(
                "error",
                "cpu_wrapper_top_not_in_filelist",
                f"CPU wrapper module not found in filelist RTL: {wrapper_top}",
                "cpu",
                entry_id,
                str(filelist_path),
            )
        )
    if not _filelist_defines_module(list(parsed.files), ECOS_CPU_TOP):
        issues.append(
            _issue(
                "error",
                "cpu_top_not_in_filelist",
                f"sim-ready CPU filelist must define the ECOS CPU top module: {ECOS_CPU_TOP}",
                "cpu",
                entry_id,
                str(filelist_path),
            )
        )
    return issues


def _soc_resource(entry_id: str, root: Path, directory: str | Path) -> str:
    if entry_id == DEFAULT_SOC_HARNESS_ID and (root / directory).resolve() == root / "fecompiler/thirdparty/SoC":
        return "ecc-fe-soc-ysyx-am"
    return ""


def _check_soc_entry(
    root: Path, entry: dict[str, Any], workspace: dict[str, Any] | None = None,
) -> list[ContractIssue]:
    entry_id = str(entry.get("id", "")).strip()
    if not _is_sim_ready(entry):
        return []

    issues: list[ContractIssue] = []
    issues.extend(_require_value(entry, "soc", entry_id, "wrapper_contract", SOC_WRAPPER_CONTRACT))
    issues.extend(_require_value(entry, "soc", entry_id, "wrapper_top", SOC_WRAPPER_TOP))
    issues.extend(_require_value(entry, "soc", entry_id, "cpu_socket_contract", CPU_SOCKET_CONTRACT))
    issues.extend(_require_text(entry, "soc", entry_id, "cpu_reset_vector"))
    issues.extend(_require_text(entry, "soc", entry_id, "default_program_link_base"))
    issues.extend(_require_text(entry, "soc", entry_id, "bootloader_payload_link_base"))
    issues.extend(_require_nonempty_list(entry, "soc", entry_id, "supported_test_suites"))

    directory = _resolve_repo_path(root, str(entry.get("directory", "")).strip())
    if directory is None:
        issues.append(_issue("error", "missing_soc_directory", "sim-ready SoC requires directory", "soc", entry_id))
        return issues
    if not directory.is_dir():
        issues.append(_issue(
            "error", "soc_directory_not_found", f"SoC directory not found: {directory}",
            "soc", entry_id, str(directory), resource_id=_soc_resource(entry_id, root, directory),
        ))
        return issues

    manifest = _load_json(directory / "manifest.json")
    if manifest is None:
        issues.append(_issue("error", "soc_manifest_not_found", f"SoC manifest not found: {directory / 'manifest.json'}", "soc", entry_id, str(directory)))
        return issues

    if workspace:
        # Projects can override the filelist and select a different C++ driver.
        for key in ("soc_filelist", "testbench", "sim_cpp_sources", "sim_build_test_script", "sim_programs_dir"):
            if workspace.get(key):
                manifest[key] = workspace[key]
    for field in ("soc_filelist", "testbench", "sim_build_test_script"):
        value = str(manifest.get(field, "")).strip()
        path = _resolve_manifest_path(directory, value)
        if path is None or not path.is_file():
            issues.append(_issue("error", f"soc_{field}_not_found", f"SoC {field} not found: {value}", "soc", entry_id, str(path or directory)))

    for value in _str_list(manifest.get("sim_cpp_sources", [])):
        path = _resolve_manifest_path(directory, value)
        if path is None or not path.is_file():
            issues.append(_issue("error", "soc_sim_cpp_source_not_found", f"SoC simulator C++ source not found: {value}", "soc", entry_id, str(path or directory)))

    filelist_path = _resolve_manifest_path(directory, str(manifest.get("soc_filelist", "")).strip())
    if filelist_path is not None and filelist_path.is_file():
        issues.extend(_soc_filelist_issues(filelist_path, entry, check_top=True))

    if "cpu-tests" in _str_list(entry.get("supported_test_suites", [])):
        programs_dir = _resolve_manifest_path(directory, str(manifest.get("sim_programs_dir", "")).strip())
        add_case = programs_dir / "add.c" if programs_dir is not None else None
        if add_case is None or not add_case.is_file():
            issues.append(
                _issue(
                    "error",
                    "soc_cpu_tests_smoke_case_not_found",
                    "SoC declares cpu-tests support but its manifest cannot resolve tests/programs/add.c.",
                    "soc",
                    entry_id,
                    str(add_case or directory),
                )
            )
    return issues


def _soc_filelist_issues(path: Path, entry: dict[str, Any], *, check_top: bool) -> list[ContractIssue]:
    entry_id = str(entry.get("id", "")).strip()
    parsed = parse_filelist(path)
    issues = _filelist_missing_issues(parsed, "soc", entry_id)
    wrapper_top = str(entry.get("wrapper_top", "")).strip()
    if check_top and wrapper_top and not _filelist_defines_module(list(parsed.files), wrapper_top):
        issues.append(_issue(
            "error", "soc_wrapper_top_not_in_filelist",
            f"SoC wrapper module not found in filelist RTL: {wrapper_top}", "soc", entry_id, str(path),
        ))
    return issues


def _check_compatibility_entries(entries: list[dict[str, Any]]) -> list[ContractIssue]:
    issues: list[ContractIssue] = []
    for entry in entries:
        if not bool(entry.get("can_create_workspace")):
            continue
        suites = _str_list(entry.get("supported_test_suites", []))
        if not suites:
            pair = f"{entry.get('core_id', '')}+{entry.get('soc_harness_id', '')}"
            issues.append(
                _issue(
                    "error",
                    "creatable_pair_without_tests",
                    "Creatable CPU/SoC pair must expose at least one supported test suite.",
                    "compatibility",
                    pair,
                )
            )
    return issues


def _require_text(entry: dict[str, Any], entry_type: str, entry_id: str, field_name: str) -> list[ContractIssue]:
    if str(entry.get(field_name, "")).strip():
        return []
    return [_issue("error", f"missing_{field_name}", f"sim-ready {entry_type} requires {field_name}", entry_type, entry_id)]


def _require_value(
    entry: dict[str, Any],
    entry_type: str,
    entry_id: str,
    field_name: str,
    expected: str,
) -> list[ContractIssue]:
    actual = str(entry.get(field_name, "")).strip()
    if actual == expected:
        return []
    message = f"sim-ready {entry_type} requires {field_name}={expected}, got {actual or '<empty>'}"
    return [_issue("error", f"invalid_{field_name}", message, entry_type, entry_id)]


def _require_nonempty_list(
    entry: dict[str, Any],
    entry_type: str,
    entry_id: str,
    field_name: str,
) -> list[ContractIssue]:
    if _str_list(entry.get(field_name, [])):
        return []
    return [_issue("error", f"missing_{field_name}", f"sim-ready {entry_type} requires {field_name}", entry_type, entry_id)]


def _filelist_missing_issues(
    parsed: Filelist, entry_type: str, entry_id: str, *, cpu_tree: Path | None = None,
) -> list[ContractIssue]:
    return [
        _issue(
            "error",
            "filelist_rtl_not_found",
            f"RTL file referenced by filelist was not found: {path}",
            entry_type,
            entry_id,
            str(parsed.path),
            resource_id="ecc-fe-cpu-rtl" if cpu_tree and path.is_relative_to(cpu_tree) else "",
        )
        for path in parsed.missing
    ]


def _filelist_defines_module(files: list[Path], module_name: str) -> bool:
    pattern = re.compile(rf"\bmodule\s+{re.escape(module_name)}\b")
    for path in files:
        if path.name == f"{module_name}.v" or path.name == f"{module_name}.sv":
            return True
        try:
            if pattern.search(path.read_text(encoding="utf-8", errors="ignore")):
                return True
        except OSError:
            continue
    return False


def _resolve_repo_path(root: Path, value: str) -> Path | None:
    text = value.strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if path.is_absolute():
        return path.resolve()
    candidate = (root / path).resolve()
    return resolve_thirdparty_path(candidate)


def _resolve_manifest_path(base: Path, value: str) -> Path | None:
    text = value.strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if path.is_absolute():
        return path.resolve()
    candidate = (base / path).resolve()
    return resolve_thirdparty_path(candidate)


def _load_json(path: Path) -> dict[str, Any] | None:
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return dict(data) if isinstance(data, dict) else None


def _frontend_repo_root() -> Path:
    return frontend_repo_root()


def _dict_items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _is_sim_ready(entry: dict[str, Any]) -> bool:
    return str(entry.get("integration_level", "")).strip() == "sim_ready"


def _issue(
    severity: str,
    code: str,
    message: str,
    entry_type: str = "",
    entry_id: str = "",
    path: str = "",
    *,
    resource_id: str = "",
) -> ContractIssue:
    return ContractIssue(
        severity=severity,
        code=code,
        message=message,
        entry_type=entry_type,
        entry_id=entry_id,
        path=path,
        resource_id=resource_id,
    )
