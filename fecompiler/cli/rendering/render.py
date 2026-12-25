from __future__ import annotations

import json
import sys
from typing import TextIO

from fecompiler.cli.core.types import CommandResult, OutputMode
from fecompiler.utility.program import program_name


def render_result(
    command: str,
    result: CommandResult,
    mode: OutputMode,
    *,
    file: TextIO | None = None,
    error_file: TextIO | None = None,
) -> None:
    """Write *result* in *mode*.

    Structured modes write every record, errors included, to *file* so a
    consumer reads one stream. Text mode is for people: error records go to
    *error_file* (stderr) and everything else to *file* (stdout).
    """
    target = file or sys.stdout
    if mode == OutputMode.JSON:
        print(
            json.dumps({"records": list(result.records)}, ensure_ascii=False),
            file=target,
        )
        return
    if mode == OutputMode.JSONL:
        for record in result.records:
            print(json.dumps(record, ensure_ascii=False), file=target)
        return
    if mode == OutputMode.PLAIN:
        for record in result.records:
            print(_plain_record(record), file=target)
        return
    _render_text(command, result, target, error_file or file or sys.stderr)


def _render_text(
    command: str, result: CommandResult, target: TextIO, error_target: TextIO
) -> None:
    errors = [record for record in result.records if record.get("kind") == "error"]
    records = [record for record in result.records if record.get("kind") != "error"]
    if command == "resource.env" and len(records) == 1 and "content" in records[0]:
        print(str(records[0]["content"]), file=target)
    elif command == "project.inspect" and records:
        print("[project.inspect]", file=target)
        record = records[0]
        _render_fields({k: v for k, v in record.items() if k not in {"files", "selection"}}, target)
        order = 0
        for entry in record.get("files", []):
            label = entry["role"]
            if label == "source":
                order += 1
                label = f"source {order}"
            origin = f" (from {entry['origin']})" if entry["origin"] else ""
            print(f"  {label}: {entry['path']}{origin}", file=target)
    elif command == "report.qor" and records:
        _render_qor_text(records[0], target)
    elif command in _COMPACT_TEXT and records:
        print(f"[{command}]", file=target)
        _render_fields(records[0], target)
        for record in records[1:]:
            print(f"  {_COMPACT_TEXT[command](record)}", file=target)
    elif records:
        print(f"[{command}]", file=target)
        for index, record in enumerate(records):
            if index:
                print(file=target)
            _render_fields(record, target)
    for record in errors:
        print(f"{program_name()}: error: {record.get('error')}", file=error_target)
        _render_fields(
            {key: value for key, value in record.items() if key not in {"kind", "error"}},
            error_target,
        )


def _run_line(record: dict[str, object]) -> str:
    parts = [
        f"{record.get('run')}:",
        str(record.get("state")),
        f"{record.get('steps_done', 0)}/{record.get('steps_total', 0)} steps",
    ]
    if record.get("failed_step"):
        parts.append(f"failed in {record['failed_step']}")
    verification = record.get("verification")
    if isinstance(verification, dict):
        parts.append(f"{verification['passed']}/{verification['total']} cases passed")
        parts.append(f"{verification.get('elapsed_s')}s with {verification.get('case_jobs')} slots")
        if verification.get("partial"):
            parts.append("(partial)")
    if record.get("modified"):
        parts.append(str(record["modified"]))
    overrides = record.get("overrides")
    if isinstance(overrides, dict) and overrides:
        parts.append(" ".join(f"{key}={value}" for key, value in overrides.items()))
    if record.get("selected"):
        parts.append("(selected)")
    if record.get("message"):
        parts.append(str(record["message"]))
    return "  ".join(parts)


def _arrow(base: object, run: object) -> str:
    def show(value: object) -> str:
        return "-" if value is None else _scalar(value)

    return show(base) if base == run else f"{show(base)} -> {show(run)}"


def _compare_line(record: dict[str, object]) -> str:
    if record.get("kind") == "qor_metric":
        delta = record.get("delta")
        change = f" ({delta:+g})" if isinstance(delta, (int, float)) else ""
        return (
            f"{record.get('step')}.{record.get('metric')}: "
            f"{_arrow(record.get('base'), record.get('run'))}{change}"
            f"  {record.get('verdict')}"
        )
    if record.get("kind") != "qor_step":
        return " ".join(f"{key}={value}" for key, value in record.items())
    parts = [
        f"{record.get('step')}:",
        _arrow(record.get("base_state"), record.get("run_state")),
        f"quality {_arrow(record.get('base_quality'), record.get('run_quality'))}",
        f"score {_arrow(record.get('base_score'), record.get('run_score'))}",
    ]
    if record.get("same_inputs") is False:
        parts.append("(inputs or settings differ)")
    return "  ".join(parts)


def _flow_line(record: dict[str, object]) -> str:
    if record.get("in_flow"):
        return (
            f"{int(record.get('index', 0)) + 1}  {str(record.get('step')):<8}  "
            f"{str(record.get('tool')):<10}  {record.get('directory')}"
        )
    return f"-  {str(record.get('step')):<8}  not in this flow: {record.get('reason')}"


def _failure_line(record: dict[str, object]) -> str:
    where = str(record.get("source") or "")
    if where and record.get("line"):
        where += f":{record['line']}"
        if record.get("column"):
            where += f":{record['column']}"
    subject = where or str(record.get("case") or record.get("gate") or record.get("module") or "")
    parts = [f"[{record.get('category')}]"]
    if subject:
        parts.append(subject)
    if record.get("rule"):
        parts.append(str(record["rule"]))
    if record.get("failure"):
        parts.append(str(record["failure"]))
    parts.append(str(record.get("message")))
    line = "  ".join(parts)
    for key in ("detail", "evidence", "advice", "log", "wave", "case_cmd"):
        if record.get(key):
            line += f"\n      {key}: {record[key]}"
    return line


def _coverage_line(record: dict[str, object]) -> str:
    if record.get("kind") == "coverage_gap":
        return (
            f"{record['file']}:{record['line']}:{record['column']}  {record['type']}"
            f"  {record['instance']}  {record['point']}"
        )
    if record.get("kind") == "coverage_run":
        values = []
        for name in ("line", "toggle"):
            percent = record[name]["percent"]
            delta = record["delta_pp"][name]
            change = f" ({delta:+.2f} pp)" if delta is not None else ""
            values.append(f"{name} {percent}%{change}" if percent is not None else f"{name} -")
        return f"{record['run']}  " + "  ".join(values)
    if record.get("kind") == "functional_coverage":
        return (
            f"Functional coverage {record['status']}  {record['met']}/{record['required']} goals met"
            f"  {record['waived']} waived"
        )
    if record.get("kind") == "coverage_goal":
        line = f"{record['status']}  {record['point']}  hits={record['hits']} target={record['min_hits']}"
        if record.get("detail"):
            line += f"  {record['detail']}"
        if record.get("risk"):
            line += f"  risk={record['risk']}"
        waiver = record.get("waiver")
        if isinstance(waiver, dict):
            line += f"  {waiver.get('reason')} (reviewer={waiver.get('reviewer')})"
        return line

    def show(kind: str) -> str:
        numbers = record.get(kind)
        if not isinstance(numbers, dict) or not numbers.get("total"):
            return f"{kind} -"
        return f"{kind} {numbers.get('percent'):.1f}% ({numbers.get('covered')}/{numbers.get('total')})"

    kinds = [key for key, value in record.items() if isinstance(value, dict)]
    owner = f"  [{record['ownership']}]" if record.get("ownership") else ""
    return "  ".join(show(kind) for kind in kinds) + f"  {record.get('file')}{owner}"


def _history_line(record: dict) -> str:
    def ratio(numbers):
        return f"{numbers['covered']}/{numbers['total']}" if numbers else "-"

    coverage = record["coverage"] or {}
    lint = record["steps"].get("lint", {}).get("metrics", {})
    cases = record["cases"]
    changes = record["changes"] or {}
    parts = [
        record["commit"][:12], record["run"],
        f"cases {sum(c['ok'] for c in cases.values())}/{len(cases)}" if cases else "cases -",
        f"line {ratio(coverage.get('line'))}", f"toggle {ratio(coverage.get('toggle'))}",
        f"new line {ratio(changes.get('new_line'))}",
        f"lint warnings {lint.get('design_lint_warning_count', '-')}",
    ]
    if record.get("partial") or record.get("coverage_status") == "partial":
        parts.append("(partial)")
    for name, step in record["steps"].items():
        if step["state"] != "success":
            parts.append(f"{name}: {step['state']}")
    if changes.get("reason"):
        parts.append(changes["reason"])
    for key in ("added", "removed"):
        if changes.get(key):
            parts.append(f"{key}: " + ", ".join(changes[key]))
    return "  ".join(parts)


def _prune_line(record: dict[str, object]) -> str:
    size = int(record.get("bytes") or 0)
    return (
        f"{str(record.get('status')):<12}  {str(record.get('category')):<11}  "
        f"{size / 1e6:8.1f} MB  {record.get('path')}"
    )


_COMPACT_TEXT = {
    "resource.prune": _prune_line,
    "report.coverage": _coverage_line,
    "report.failure": _failure_line,
    "runs.list": _run_line,
    "report.compare": _compare_line,
    "report.history": _history_line,
    "flow.list": _flow_line,
}


def _render_fields(record: dict[str, object], target: TextIO) -> None:
    # Field names are printed as they are in the structured modes, so a
    # follow-up command (`status_cmd`) never collides with a value (`status`).
    for key, value in record.items():
        if value is None:
            continue
        if key == "content":
            print(str(value), file=target)
        elif isinstance(value, (dict, list, tuple)):
            encoded = json.dumps(value, ensure_ascii=False)
            print(f"  {key}: {encoded}", file=target)
        else:
            print(f"  {key}: {_scalar(value)}", file=target)


def _scalar(value: object) -> str:
    # Booleans read the same in every mode: `true`/`false`, as in JSON.
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _render_review_scope(scope: dict, target: TextIO) -> None:
    print(f"    review_scope: {scope['status']}", file=target)
    if scope.get("reason"):
        print(f"      {scope['reason']}", file=target)
    for key, label in (
        ("yosys_precheck", "Yosys structural precheck"),
        ("clockcross", "ClockCross (CDC/RDC)"),
        ("rtl_buddy_cdc", "rtl-buddy-cdc (advisory)"),
        ("mapping", "Technology mapping / area"),
        ("equivalence", "EQY equivalence"),
        ("timing", "OpenSTA timing"),
        ("power", "OpenSTA power"),
    ):
        check = scope.get("checks", {}).get(key)
        if not check:
            continue
        details = [str(check["status"])]
        outcome = scope.get("outcomes", {}).get(key)
        if outcome and outcome != check["status"]:
            details.append(f"outcome={outcome}")
        if check.get("reason"):
            details.append(" ".join(str(check["reason"]).split()))
        for field in (
            "gate", "constraint_status", "blackbox_instances", "unwaived_errors", "advisories", "missing_tool",
        ):
            if check.get(field) and check[field] != "unavailable":
                details.append(f"{field}={check[field]}")
        for field in ("area", "total_w"):
            if check.get(field) is not None:
                details.append(f"{field}={check[field]}")
        print(f"      {label}: {'  '.join(details)}", file=target)
        notes = check.get("ignored_constraint_notes")
        if isinstance(notes, list):
            for note in notes:
                print("        " + " ".join(str(note).split()), file=target)
    if scope.get("doctor_cmd"):
        print(f"    doctor_cmd: {scope['doctor_cmd']}", file=target)


def _render_qor_text(report: dict[str, object], target: TextIO) -> None:
    print("[report.qor]", file=target)
    for key in ("workspace", "design", "top_module", "status", "freshness", "freshness_reason"):
        value = report.get(key)
        if value is not None:
            print(f"  {key}: {value}", file=target)
    steps = report.get("steps", {})
    qor_steps = report.get("qor", {})
    stale = report.get("stale_reasons", {})
    if report.get("freshness") == "stale":
        print("  Stale scores describe an earlier run. Recheck before handoff.", file=target)
        print(f"  resume_cmd: {report['resume_cmd']}", file=target)
    if isinstance(steps, dict) and isinstance(qor_steps, dict):
        for step, state in steps.items():
            quality = "unavailable"
            score_text = ""
            qor = qor_steps.get(step)
            if isinstance(qor, dict):
                summary = qor.get("summary")
                if isinstance(summary, dict):
                    quality = str(summary.get("quality_status", quality))
                    score = summary.get("score")
                    if isinstance(score, dict) and score.get("value") is not None:
                        maximum = score.get("maximum", 100)
                        score_text = f" score={score['value']}/{maximum}"
            reason = stale.get(step) if isinstance(stale, dict) else None
            suffix = f" [stale: {reason}]" if reason else ""
            print(
                f"  {step}: {state} quality={quality}{score_text}{suffix}",
                file=target,
            )
            scope = report.get("review_scope")
            if step == "review" and isinstance(scope, dict):
                _render_review_scope(scope, target)
    if report.get("path"):
        print(f"  path: {report['path']}", file=target)


def _plain_record(record: dict[str, object]) -> str:
    fields: list[str] = []
    for key, value in record.items():
        if value is None:
            continue
        if isinstance(value, (dict, list, tuple)):
            raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        else:
            raw = _scalar(value)
        fields.append(f"{key}={_quote_plain(raw)}")
    return " ".join(fields)


def _quote_plain(value: str) -> str:
    if any(char.isspace() for char in value) or any(char in value for char in '\\"='):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return value
