from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fecompiler.allflow.profile import flow_steps
from fecompiler.data.step import StateEnum
from fecompiler.data.workspace import load_workspace
from fecompiler.tools.common.tool_config import tool_config


def flow_evidence_problem(workspace: dict, steps: object) -> str | None:
    """Check what a staleness scan of the recorded steps alone cannot establish."""
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        return "invalid flow step list"
    try:
        expected = flow_steps(tool_config(workspace))
    except ValueError as error:
        return str(error)
    actual = [(s.get("name"), s.get("tool")) for s in steps]
    if actual != expected:
        for name, tool in expected:
            if (name, tool) not in actual:
                return f"{name} step missing or wrong tool, {tool} results unavailable"
        return "flow steps duplicated, out of order or outside the design profile"
    for step in steps:
        if str(step.get("state")).strip().lower() != "success":
            continue
        # The engine verifies only canonical Success records and permits
        # historical flows without provenance for read-only inspection.
        if step["state"] != StateEnum.Success.value:
            return f"{step['name']} has an invalid success state"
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


def load_existing_workspace(directory: str) -> dict[str, Any] | None:
    markers = workspace_markers(directory)
    if not all(path.is_file() for path in markers):
        return None
    for path in markers:
        read_json_object(path)
    return load_workspace(directory)


def read_json_object(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise TypeError(f"{path} must contain a JSON object")
    return value
