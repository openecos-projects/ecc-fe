"""Evaluate named SystemVerilog coverage points across passing simulations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fecompiler.tools.verilator.coverage import point_fields, read_points


BUILD_ARGS = ("--assert", "--coverage-user", "--coverage-per-instance")


def collect(path: Path, goals: list[dict[str, Any]]) -> dict[str, int]:
    """Keep zero counters distinct from points absent in this build."""
    planned = {goal["point"] for goal in goals}
    hits = {}
    for key, count in read_points(path).items():
        fields = point_fields(key)
        point = fields.get("h", "")
        if fields.get("t") == "user" and point in planned:
            hits[point] = hits.get(point, 0) + count
    return hits


def evaluate(goals: list[dict[str, Any]], cases: list[dict[str, Any]], *, partial: bool) -> dict:
    results = []
    unmet = []
    waived = 0
    for goal in goals:
        point = goal["point"]
        counts = {
            case["name"]: case["functional_hits"][point]
            for case in cases if case["ok"] and point in case.get("functional_hits", {})
        }
        hits = sum(counts.values())
        if "waiver" in goal:
            status = "waived"
            waived += 1
        elif hits >= goal["min_hits"]:
            status = "met"
        else:
            status = "below_target" if counts else "missing"
            unmet.append(point)
        results.append({**goal, "hits": hits, "by_case": counts, "status": status})

    required = len(goals) - waived
    met = required - len(unmet)
    status = "failed" if unmet else "passed"
    return {
        "status": "partial" if partial else status,
        "met": met, "required": required, "waived": waived,
        "percent": round(100 * met / required, 2),
        "unmet": unmet, "goals": results,
    }


def failure_message(result: dict) -> str:
    return "Functional coverage targets unmet: " + ", ".join(result["unmet"])
