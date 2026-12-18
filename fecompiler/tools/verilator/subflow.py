"""Verilator sub-flow definitions — one per tool step (lint / sim)."""

from __future__ import annotations

import hashlib
import json
from enum import Enum
from pathlib import Path
from typing import Any

from fecompiler.data.step import StateEnum
from fecompiler.tools.fe.subflow import reset_subflow
from fecompiler.tools.verilator.coverage import REPORT_NAME
from fecompiler.utility.json import json_read


# ── lint sub-steps ─────────────────────────────────────────────────────────────

class LintSubFlowEnum(Enum):
    lint   = "lint"
    report = "report"


# ── sim sub-steps ──────────────────────────────────────────────────────────────

class SimSubFlowEnum(Enum):
    compile  = "compile"
    simulate = "simulate"
    report   = "report"


# ── helpers ────────────────────────────────────────────────────────────────────

def _template(name: str) -> dict[str, Any]:
    return {
        "name":             name,
        "state":            StateEnum.Unstart.value,
        "runtime":          "",
        "peak memory (mb)": 0,
        "info":             {},
    }


def _init(workspace_step: Any, sub_steps: list[Enum]) -> None:
    path     = workspace_step.subflow.get("path", "")
    existing = json_read(path) if path else {}
    if existing.get("steps"):
        workspace_step.subflow["steps"] = existing["steps"]
    else:
        workspace_step.subflow["steps"] = [_template(s.value) for s in sub_steps]
    reset_subflow(workspace_step)


def init_lint_subflow(workspace_step: Any) -> None:
    _init(workspace_step, list(LintSubFlowEnum))


def init_sim_subflow(workspace_step: Any) -> None:
    # These files describe only the current attempt. A crash before publication
    # must not leave a previous verdict in place. Keep archived runs intact.
    report = Path(workspace_step.report["dir"])
    for path in (
        Path(workspace_step.report["step"]), report / "cases.json", report / REPORT_NAME,
        report / "frontend_detail.json", report / "log.txt", report / "build_programs.log.txt",
        Path(workspace_step.log["file"]),
    ):
        path.unlink(missing_ok=True)
    _init(workspace_step, list(SimSubFlowEnum))


def passing_sim_report(step: Any, status_key: str) -> dict[str, Any]:
    """Read the exact case bytes covered by a successful verdict."""
    verdict = json_read(step.report["step"])
    if not isinstance(verdict, dict) or verdict.get(status_key) != "pass":
        return {}
    try:
        data = (Path(step.report["dir"]) / "cases.json").read_bytes()
        if hashlib.sha256(data).hexdigest() != verdict.get("cases_sha256"):
            return {}
        report = json.loads(data)
    except (FileNotFoundError, ValueError):
        return {}
    return report if isinstance(report, dict) else {}
