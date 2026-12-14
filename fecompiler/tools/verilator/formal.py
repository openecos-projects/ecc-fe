"""Run a trusted SymbiYosys job as one RTL verification case."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fecompiler.resources import tool_executable
from fecompiler.tools.common.process import run_tool, tool_timeout


def run_formal(job: dict[str, Any], directory: Path, session_dir: Path) -> dict[str, Any]:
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
    case.update(returncode=result.returncode, formal_status=status)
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
    else:
        case["ok"] = True
    return case
