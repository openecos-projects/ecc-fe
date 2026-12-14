"""Supplemental CDC/RDC analysis on Review's flattened Yosys netlist."""

from __future__ import annotations

from pathlib import Path

from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.review.netlist_graph import _read_json


def run_rtl_buddy(
    requested: bool, executable: str | None, sdc: Path | None, flat: Path,
    directory: Path, top: str | None, skip_reason: str,
) -> dict:
    if not requested:
        return {"status": "disabled"}
    # Upstream exits successfully without running the rules if no SDC is given.
    if not sdc:
        return {"status": "skipped", "reason": "rtl-buddy-cdc requires review.sdc"}
    if not executable:
        return {"status": "unavailable", "reason": "rtl-buddy-cdc not found"}
    if skip_reason:
        return {"status": "skipped", "reason": skip_reason}
    if not flat.is_file() or not sdc.is_file():
        return {"status": "failed", "reason": "Missing flattened Yosys netlist or review.sdc file"}

    output = directory / "rtl_buddy_cdc.json"
    log = directory / "rtl_buddy_cdc.log"
    command = [
        str(Path(executable).absolute()), "analyze", "--netlist", flat.name,
        "--sdc", str(sdc), "--format", "json", "--output", str(output.resolve()),
    ]
    check = {
        "tool": "rtl-buddy-cdc", "command": command, "cwd": str(flat.parent),
        "log": str(log), "status": "failed",
    }
    try:
        result = run_tool(
            command, cwd=flat.parent, log_path=log, timeout=tool_timeout("review"),
            session_dir=flat.parent,
        )
    except OSError as exc:
        return dict(check, reason=str(exc))
    check["returncode"] = result.returncode
    if result.timed_out:
        return dict(check, status="timeout", reason="rtl-buddy-cdc timed out")
    if result.returncode not in (0, 1):
        return dict(check, reason=result.output.strip()[:500] or "rtl-buddy-cdc failed")

    try:
        report = _read_json(output)
    except UnicodeDecodeError:
        return dict(check, reason="rtl-buddy-cdc report is not UTF-8")
    if not _valid_report(report, result.returncode, top):
        return dict(check, reason="Missing, invalid or inconsistent rtl-buddy-cdc report")

    summary = report["summary"]
    findings = report["violations"]
    check.update(
        status="violations" if findings else "completed",
        report=str(output), version=report["tool"]["version"], top=report["module"],
        summary=summary, violations=findings,
    )
    if summary["domain_unknown"] or summary["crossing_depth_cut"] or any(
        item["rule_id"] in {"CDC-021", "CDC-BBX"} for item in findings
    ):
        check.update(status="partial", reason="Unresolved clocks, black boxes or truncated paths")
    return check


def _valid_report(report: dict, code: int, top: str | None) -> bool:
    tool = report.get("tool")
    summary = report.get("summary")
    findings = report.get("violations")
    if not (
        isinstance(tool, dict) and tool.get("name") == "rtl-buddy-cdc" and tool.get("version")
        and report.get("module") and (not top or report["module"] == top)
        and isinstance(summary, dict) and isinstance(findings, list)
        and all(type(summary.get(key)) is int and summary[key] >= 0
                for key in ("violations", "domain_unknown", "crossing_depth_cut", "crossings", "async_crossings"))
        and summary["async_crossings"] <= summary["crossings"]
        and summary["violations"] == len(findings) and code == int(bool(findings))
    ):
        return False
    return all(
        isinstance(item, dict)
        and item.get("severity") in ("error", "warning", "info")
        and all(isinstance(item.get(key), str) and item[key] for key in ("rule_id", "message"))
        for item in findings
    )
