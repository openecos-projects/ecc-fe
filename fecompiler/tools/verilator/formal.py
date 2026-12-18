"""Run a trusted SymbiYosys job as one RTL verification case."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.utility.json import json_read


def formal_evidence(work: Path) -> dict[str, Any]:
    """Read the selected task's resolved config and prepared Yosys model."""
    evidence: dict[str, Any] = {"mode": None, "depth": None, "properties": None}
    config = work / "config.sby"
    model = work / "model" / "design_prep.il"
    try:
        options = False
        for line in config.read_text(encoding="utf-8").splitlines():
            line = line.partition("#")[0].strip()
            if line.startswith("["):
                options = line == "[options]"
            elif options:
                match line.split():
                    case ["mode", mode]:
                        evidence["mode"] = mode
                    case ["depth", depth] if depth.isdecimal():
                        evidence["depth"] = int(depth)
                    case ["skip", skip] if skip.isdecimal():
                        evidence["skip"] = int(skip)
                    case ["multiclock", flag]:
                        evidence["multiclock"] = flag
        properties = {"assert": [], "assume": [], "cover": []}
        source = ""
        with model.open(encoding="utf-8") as stream:
            for line in stream:
                fields = line.strip().split(maxsplit=2)
                if fields[:2] == ["attribute", r"\src"] and len(fields) == 3:
                    source = fields[2].strip('"')
                elif fields and fields[0] == "cell":
                    if len(fields) == 3 and fields[1] in {"$assert", "$assume", "$cover"}:
                        properties[fields[1][1:]].append({
                            "name": fields[2].removeprefix("\\"), "source": source,
                        })
                    source = ""
                elif fields and fields[0] != "attribute":
                    source = ""
        evidence["properties"] = properties
        evidence["counts"] = {key: len(entries) for key, entries in properties.items()}
    except (OSError, ValueError) as error:
        evidence["unavailable"] = str(error)
    return evidence


def crossing_context(directory: Path) -> dict:
    """Read only this run's Review outputs, including the conservative clock pass."""
    result = {"paths": [], "gaps": [], "review": str(directory / "rtl_review.json")}
    review = json_read(result["review"])
    if not isinstance(review, dict) or not isinstance(review.get("clockcross"), dict):
        result["gaps"].append("Review crossing report unavailable")
        return result
    main = review["clockcross"]
    constraints = main.get("constraints", {})
    if not isinstance(constraints, dict):
        constraints = {}
    groups = main.get("clock_groups", [])
    result.update(clock_groups=groups, constraints=constraints,
                  status=main.get("status"), top=main.get("top"))
    buddy = review.get("rtl_buddy_cdc", {})
    if isinstance(buddy, dict):
        result["advisory"] = {k: buddy[k] for k in ("status", "reason", "summary") if k in buddy}
    if main.get("status") not in ("completed", "violations"):
        result["gaps"].append(main.get("reason") or "Clockcross did not finish")
        return result
    if constraints.get("status") != "checked":
        result["gaps"].append(f"Clock constraints: {constraints.get('status', 'unknown')}")
    if not isinstance(groups, list) or not groups or not all(
        isinstance(group, list) and group and all(isinstance(name, str) and name for name in group)
        for group in groups
    ):
        result["gaps"].append("Clock groups unavailable or invalid")
    for key, filename in (("original", "clockcross.json"), ("domain_check", "clockcross_domains.json")):
        if key == "domain_check" and key not in main:
            continue
        data = json_read(directory / filename)
        if (not isinstance(data, dict) or data.get("tool") != "clockcross"
                or not main.get("top") or data.get("top") != main["top"]):
            result["gaps"].append(f"Missing or inconsistent {filename}")
            continue
        for kind, field in (("cdc", "crossings"), ("rdc", "reset_crossings")):
            paths = data.get(field, [])
            if not isinstance(paths, list):
                result["gaps"].append(f"Invalid {filename} {field}")
                continue
            for row in paths:
                if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k]
                                                       for k in ("from", "to", "from_domain", "to_domain")):
                    result["gaps"].append(f"Incomplete {filename} {field}")
                    continue
                result["paths"].append({**row, "kind": kind, "pass": key})
    return result


def _bind_crossings(paths: list[dict], context: dict) -> dict:
    evidence = {key: value for key, value in context.items() if key != "paths"}
    evidence["gaps"] = list(context.get("gaps", []))
    evidence["links"] = []
    for path in paths:
        matches = [row for row in context.get("paths", [])
                   if all(row[key] == path[key] for key in ("kind", "from", "to"))]
        evidence["links"].append({**path, "matches": matches})
        if len({(row["from_domain"], row["to_domain"]) for row in matches}) != 1:
            evidence["gaps"].append(f"Missing or ambiguous {path['kind']} path {path['from']} -> {path['to']}")
    return evidence


def _observations(work: Path, status: str) -> list[dict]:
    # Read the per-task summary. Console output may be truncated or interleaved.
    if status not in ("PASS", "FAIL"):
        return []
    try:
        lines = (work / status).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    events = []
    for line in lines:
        match = re.fullmatch(
            r"\s*(failed assertion|reached cover statement) (\S+) at (.+?)(?: step (\d+))?", line.strip()
        )
        if match:
            action, name, source, step = match.groups()
            events.append({"kind": "assert" if action.startswith("failed") else "cover",
                           "name": name, "source": source, "step": int(step) if step else None})
    return events


def _requirements(job: dict, details: dict, target: str | None) -> list[str]:
    reasons = []
    if "mode" in job and job["mode"] != details["mode"]:
        reasons.append(f"required mode {job['mode']}, got {details['mode']}")
    if "min_depth" in job and ((details["depth"] or 0) < job["min_depth"] or details.get("skip")):
        reasons.append(f"required {job['min_depth']} steps from the initial state")
    active = details.get("properties") or {}
    if "assumptions" in job:
        names = sorted(item["name"] for item in active.get("assume", []))
        if names != sorted(job["assumptions"]):
            reasons.append(f"expected assumptions {job['assumptions']}, got {names}")
    for name in job.get("properties", []):
        matches = [item for item in active.get(target, []) if item["name"] == name]
        if len(matches) != 1:
            reasons.append(f"missing or ambiguous {target} {name}")
        elif target == "cover" and not any(
            event["kind"] == "cover" and event["name"].split(".")[-1] == name
            for event in details["observations"]
        ):
            reasons.append(f"no reachability witness for {name}")
    return reasons + details.get("crossings", {}).get("gaps", [])


def run_formal(
    job: dict[str, Any], directory: Path, session_dir: Path, *, strict: bool = False,
    crossings: dict | None = None,
) -> dict[str, Any]:
    config = Path(job["config"])
    task = job.get("task", "")
    log = directory / "log.txt"
    work = directory / "sby"
    case = {
        "kind": "formal", "name": job["name"], "config": str(config), "task": task,
        "log": str(log), "ok": False, "returncode": None, "failure": None,
        "formal_result": "inconclusive",
    }
    missing = [path for path in (str(config), *job.get("inputs", [])) if not Path(path).is_file()]
    if missing:
        message = "formal input not found: " + ", ".join(missing)
        log.write_text(message + "\n", encoding="utf-8")
        case["failure"] = {"kind": "settings", "message": message}
        return case

    command = [tool_executable("sby") or "sby", "-d", str(work), str(config)]
    if task:
        command.append(task)
    try:
        result = run_tool(
            command, log_path=log, cwd=config.parent,
            timeout=tool_timeout("sim_case"), session_dir=session_dir,
        )
    except OSError as error:
        message = f"failed to execute sby: {error}"
        log.write_text(message + "\n", encoding="utf-8")
        case["failure"] = {"kind": "formal", "message": message}
        return case

    # An SBY job with 'expect fail' can exit successfully with a counterexample.
    status_file = work / "status"
    words = []
    if status_file.is_file():
        words = status_file.read_text(encoding="utf-8", errors="replace").split()
    status = words[0] if words else "MISSING"
    details = formal_evidence(work)
    details["observations"] = _observations(work, status)
    if job.get("crossings"):
        details["crossings"] = _bind_crossings(job["crossings"], crossings or {})
    case.update(returncode=result.returncode, formal_status=status, formal_evidence=details)
    target = {"bmc": "assert", "prove": "assert", "cover": "cover"}.get(details["mode"])
    requirements = {key: job[key] for key in ("mode", "min_depth", "properties", "assumptions") if key in job}
    details["required"] = requirements
    gaps = _requirements(job, details, target)
    if not target or not details.get("counts", {}).get(target):
        gaps.append(f"no active {target or 'supported property'} found for mode {details['mode']}")
    if details.get("skip") and details["mode"] == "prove":
        gaps.append("skipped initial steps cannot establish a complete proof")
    details["gaps"] = gaps
    if result.timed_out:
        case["failure"] = {"kind": "timeout", "message": "SymbiYosys timed out"}
    elif status == "UNKNOWN":
        case["failure"] = {"kind": "unverified", "message": "SymbiYosys status UNKNOWN"}
    elif result.returncode or status != "PASS":
        if status == "FAIL":
            if any(event["kind"] == "assert" for event in details["observations"]):
                case["formal_result"] = "counterexample"
            elif target == "cover":
                case["formal_result"] = "not_reached"
        evidence = ""
        for line in result.output.splitlines():
            if "failed assertion" in line.lower() or "ERROR:" in line:
                evidence = line.split("] ", 1)[-1].removeprefix("summary:").strip()
                break
        message = f"SymbiYosys status {status}, exit {result.returncode}"
        if evidence:
            message += ": " + evidence[:300]
        case["failure"] = {"kind": "formal", "message": message}
    elif gaps and (strict or requirements):
        case["failure"] = {"kind": "unverified", "message": "; ".join(gaps)}
    else:
        case["ok"] = True
        if not gaps:
            case["formal_result"] = {"bmc": "bounded_pass", "prove": "proven", "cover": "reached"}[details["mode"]]
    return case
