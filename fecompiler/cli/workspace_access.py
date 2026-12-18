from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fecompiler.allflow.profile import flow_steps
from fecompiler.data.step import StateEnum
from fecompiler.data.workspace import (
    WorkspaceDataError,
    flow_step_problem,
    load_flow,
    load_workspace,
    read_workspace_object,
)
from fecompiler.tools.common.tool_config import tool_config


def flow_profile_problem(workspace: dict, steps: object) -> str | None:
    """A partial list of successful steps must not look like the entire flow."""
    problem = flow_step_problem(steps)
    if problem:
        return problem
    try:
        expected = flow_steps(tool_config(workspace))
    except ValueError as error:
        return str(error)
    actual = [(s.get("name"), s.get("tool")) for s in steps]
    if actual != expected:
        for name, tool in expected:
            if (name, tool) not in actual:
                return f"{name} step missing or wrong tool, {tool} results unavailable"
        return "flow steps outside the design profile"
    return None


def read_profile_flow(workspace: dict) -> dict:
    path = Path(workspace["flow_path"])
    flow = read_workspace_object(path)
    problem = flow_profile_problem(workspace, flow.get("steps"))
    if problem:
        raise WorkspaceDataError(path, problem)
    return flow


def flow_evidence_problem(workspace: dict, steps: object) -> str | None:
    """Check what a staleness scan of the recorded steps alone cannot establish."""
    problem = flow_profile_problem(workspace, steps)
    if problem:
        return problem
    for step in steps:
        if step["state"] != StateEnum.Success.value:
            continue
        provenance = step.get("provenance")
        if not isinstance(provenance, dict) or not all(
            isinstance(provenance.get(key), str) and provenance[key].strip()
            for key in ("signature", "input_fingerprint", "output_fingerprint")
        ):
            return f"{step['name']} missing step provenance"
    return None


def workspace_markers(directory: str) -> tuple[Path, Path, Path]:
    home = Path(directory).expanduser().resolve() / "home"
    return (
        home / "parameters.json",
        home / "flow.json",
        home / "home.json",
    )


def load_existing_workspace(directory: str, *, validate_steps: bool = False) -> dict[str, Any] | None:
    markers = workspace_markers(directory)
    if not any(path.is_file() for path in markers):
        return None
    for path in markers:
        if not path.is_file():
            raise WorkspaceDataError(path, "missing or unreadable workspace file")
    workspace = load_workspace(directory)
    _, flow_path, _ = markers
    # Diagnostics and incomplete handoff can inspect malformed step lists.
    # A template or a workspace about to be rewritten must be usable as a flow.
    if validate_steps:
        load_flow(flow_path)
    else:
        read_workspace_object(flow_path)
    return workspace


def read_json_object(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise TypeError(f"{path} must contain a JSON object")
    return value
