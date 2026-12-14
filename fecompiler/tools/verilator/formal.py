"""Run a trusted SymbiYosys job as one RTL verification case."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout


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


def run_formal(
    job: dict[str, Any], directory: Path, session_dir: Path, *, strict: bool = False
) -> dict[str, Any]:
    config = Path(job["config"])
    task = job.get("task", "")
    log = directory / "log.txt"
    work = directory / "sby"
    case = {
        "kind": "formal", "name": job["name"], "config": str(config), "task": task,
        "log": str(log), "ok": False, "returncode": None, "failure": None,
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
    case.update(returncode=result.returncode, formal_status=status, formal_evidence=details)
    target = {"bmc": "assert", "prove": "assert", "cover": "cover"}.get(details["mode"])
    if result.timed_out:
        case["failure"] = {"kind": "timeout", "message": "SymbiYosys timed out"}
    elif result.returncode or status != "PASS":
        evidence = ""
        for line in result.output.splitlines():
            if "failed assertion" in line.lower() or "ERROR:" in line:
                evidence = line.split("] ", 1)[-1].removeprefix("summary:").strip()
                break
        message = f"SymbiYosys status {status}, exit {result.returncode}"
        if evidence:
            message += ": " + evidence[:300]
        case["failure"] = {"kind": "formal", "message": message}
    elif strict and (not target or not details.get("counts", {}).get(target)):
        case["failure"] = {
            "kind": "unverified",
            "message": f"no active {target or 'supported property'} found for mode {details['mode']}",
        }
    else:
        case["ok"] = True
    return case
