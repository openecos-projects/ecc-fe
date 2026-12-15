"""Evaluate named SystemVerilog coverage points across passing simulations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fecompiler.tools.common.verification_suite import BIN_PREFIX
from fecompiler.tools.verilator.coverage import point_fields, read_points


BUILD_ARGS = ("--assert", "--coverage-user", "--coverage-per-instance")


def collect(
    path: Path, goals: list[dict[str, Any]], *, case: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Keep zero counters distinct from points absent in this build."""
    planned = {goal["point"] for goal in goals}
    hits: dict[str, int] = {}
    sources: dict[str, str] = {}
    issues: dict[str, tuple[str, str]] = {}
    aggregates = set()
    for key, count in read_points(path).items():
        fields = point_fields(key)
        name = fields.get("h", "")
        if fields.get("t") == "user" and name in planned and not name.startswith(BIN_PREFIX):
            hits[name] = hits.get(name, 0) + count
        if fields.get("t") != "covergroup":
            continue
        if name.count(".") == 2:
            aggregates.add(name)
        point = BIN_PREFIX + name
        if point not in planned:
            continue
        if point in sources:
            issues[point] = ("ambiguous", "multiple bin definitions")
        elif fields.get("bin_type"):
            issues[point] = ("unsupported", f"bin_type={fields['bin_type']}")
        elif fields.get("bin") != name.rsplit(".", 1)[-1] or not fields.get("f") or not fields.get("l"):
            issues[point] = ("unsupported", "missing or inconsistent bin metadata")
        else:
            sources[point] = f"{fields['f']}:{fields['l']}:{fields.get('n', '')}"
            hits[point] = count
    # Verilator can emit one group total even with --coverage-per-instance.
    for point in planned - hits.keys() - issues.keys():
        if point.startswith(BIN_PREFIX):
            parts = point.removeprefix(BIN_PREFIX).split(".")
            if len(parts) > 3 and ".".join(parts[-3:]) in aggregates:
                issues[point] = ("ambiguous", "simulator emitted only group totals")
    for point in issues:
        hits.pop(point, None)
    if case is not None:
        if sources:
            case["bin_sources"] = sources
        if issues:
            case["bin_issues"] = issues
    return hits


def _bin_issue(point: str, cases: list[dict[str, Any]]) -> tuple[str, str] | None:
    sources = {}
    for case in cases:
        if issue := case.get("bin_issues", {}).get(point):
            status, reason = issue
            return status, f"{reason} in {case['name']}"
        if source := case.get("bin_sources", {}).get(point):
            sources.setdefault(source, case["name"])
    if len(sources) > 1:
        definitions = ", ".join(f"{source} in {name}" for source, name in sources.items())
        return "ambiguous", f"multiple bin definitions: {definitions}"
    return None


def evaluate(goals: list[dict[str, Any]], cases: list[dict[str, Any]], *, partial: bool) -> dict:
    results = []
    unmet = []
    waived = 0
    passing = [case for case in cases if case["ok"] and "functional_hits" in case]
    for goal in goals:
        point = goal["point"]
        is_bin = point.startswith(BIN_PREFIX)
        issue = _bin_issue(point, passing) if is_bin else None
        counts = {
            case["name"]: case["functional_hits"][point]
            for case in passing if point in case["functional_hits"]
        } if not issue else {}
        hits = sum(counts.values())
        entry = {**goal, "hits": hits, "by_case": counts}
        if "waiver" in goal:
            status = "waived"
            waived += 1
        elif hits >= goal["min_hits"]:
            status = "met"
        else:
            status = "below_target" if counts else "missing"
            if issue:
                status, entry["detail"] = issue
            elif is_bin and counts:
                entry["detail"] = ", ".join(f"{name}={n}" for name, n in counts.items())
            elif is_bin:
                names = ", ".join(case["name"] for case in passing)
                entry["detail"] = (
                    f"no matching bin in {names or 'passing simulations'}. Check name and simulator support"
                )
            unmet.append(point)
        results.append({**entry, "status": status})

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
    details = {goal["point"]: goal["detail"] for goal in result.get("goals", []) if goal.get("detail")}
    return "Functional coverage targets unmet: " + ", ".join(
        f"{point} ({details[point]})" if point in details else point for point in result["unmet"]
    )
