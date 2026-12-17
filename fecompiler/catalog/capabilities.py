"""Resolve CPU simulation capabilities from the selected adapters and workspace."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fecompiler.catalog.registry import (
    adapter_incompatibility,
    cpu_adapter_supports_difftest,
    cpu_filelist_supports_difftest,
    soc_adapter_supports_difftest,
    workspace_core,
    workspace_core_id,
    workspace_soc,
)


def _enabled(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def cpu_supports_difftest(workspace: dict[str, Any]) -> bool:
    if workspace.get("frontend_design_kind") == "generic_rtl":
        return False
    flag = workspace.get("cpu_supports_difftest")
    if flag is not None and not _enabled(flag):
        return False
    core = workspace_core(workspace)
    filelist = str(workspace.get("cpu_filelist") or "").strip()
    if core is None:
        # Pre-catalog harnesses have no core ID. Never apply that default to
        # an unrecognised named adapter or to an unverified RTL filelist.
        if workspace_core_id(workspace):
            return False
        if not filelist:
            return True
        return cpu_filelist_supports_difftest(filelist)
    if core.data.get("requires_filelist"):
        if flag is None:
            return False
        # Directly selected sources have been checked before the generated
        # filelist is materialised in the workspace.
        if not filelist:
            return _enabled(flag)
    return cpu_adapter_supports_difftest(core, filelist)


def soc_supports_difftest(workspace: dict[str, Any]) -> bool:
    return _enabled(workspace.get("soc_supports_difftest", True)) and soc_adapter_supports_difftest(
        workspace_soc(workspace)
    )


def difftest_unavailable_reason(workspace: dict[str, Any]) -> str:
    if not cpu_supports_difftest(workspace):
        return "CPU adapter unavailable or disabled (requires ECOS_DIFFTEST and difftest_step or difftest_rvfi_step)"
    if not soc_supports_difftest(workspace):
        return "SoC difftest driver unavailable or disabled"
    core = workspace_core(workspace)
    soc = workspace_soc(workspace)
    # Recheck the current adapter pair when a saved project is reopened.
    return adapter_incompatibility(core, soc) if core and soc else ""


def supports_difftest(workspace: dict[str, Any]) -> bool:
    return not difftest_unavailable_reason(workspace)


def adapt_sim_cpp_sources(workspace: dict[str, Any], sources: list[str]) -> list[str]:
    """Select the same driver during workspace preparation and compilation."""
    driver = "difftest.cpp" if supports_difftest(workspace) else "difftest_stub.cpp"
    result = []
    for source in sources:
        path = Path(source)
        if path.name in {"difftest.cpp", "difftest_stub.cpp"}:
            source = str(path.with_name(driver))
        if source and source not in result:
            result.append(source)
    return result
