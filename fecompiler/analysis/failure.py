"""Say why a flow step failed, from the detail the step left behind.

``doctor`` answers "is the environment usable"; this answers "the tools ran,
so why is the step not a success". The input is the step's
``frontend_detail.json``, which already gathers its state, QoR gates and
normalised results; nothing is run and no log is parsed again unless the
results name no cause at all.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

FAILED_STATES = frozenset({"incomplete", "invalid"})
# How much of a log is searched for a first error when the results name none.
_LOG_SEARCH_BYTES = 256 * 1024
_ERROR_LINE = re.compile(
    # A line that opens with an error marker, or a compiler's
    # "file:line: error: ..." form.
    r"^\s*(?:%Error|\[ERROR\]|ERROR\b|error\b|Error\b|fatal\b"
    r"|Traceback \(most recent call last\)|ecc-fe: .*failed)"
    r"|:\s*(?:fatal )?error\b",
)
_LINE_LIMIT = 300
# States a prepare input contract may have without blocking the flow.
_ACCEPTED_CONTRACT_STATES = frozenset({"ok", "warning", "stub"})

Cause = dict[str, Any]


def diagnose(detail: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``{"reason", "causes", "advice"}`` for the step *detail* describes.

    ``causes`` are ordered from what decided the failure to supporting
    evidence. A step that did not fail has no causes and a reason that says
    which state it is in.
    """
    step = str(detail.get("step") or "")
    state = str(detail.get("state") or "").strip().lower()
    if state not in FAILED_STATES:
        return {"reason": _not_failed_reason(step, state), "causes": [], "advice": []}
    causes: list[Cause] = []
    advice: list[str] = []
    io_error = _mapping(detail.get("info")).get("io_error")
    if io_error:
        causes.append(_cause("io_error", str(io_error), log=detail.get("log")))
    finder = _STEP_CAUSES.get(step)
    if finder is not None:
        finder(detail, causes, advice)
    causes.extend(_failed_gates(detail, causes))
    if not any(cause["category"] != "gate" for cause in causes):
        causes.extend(_log_causes(detail))
    reason = _reason(step, causes)
    return {"reason": reason, "causes": causes, "advice": list(dict.fromkeys(advice))}


def _not_failed_reason(step: str, state: str) -> str:
    if state == "success":
        return f"the {step} step succeeded"
    if state == "ongoing":
        return f"the {step} step did not finish: it is still running or was interrupted"
    if state in {"unstart", "unknown", ""}:
        return f"the {step} step has not run"
    return f"the {step} step is in state {state}"


def _reason(step: str, causes: list[Cause]) -> str:
    decisive = [cause for cause in causes if cause["category"] not in {"gate", "log"}]
    if decisive:
        counts: dict[str, int] = {}
        for cause in decisive:
            counts[cause["category"]] = counts.get(cause["category"], 0) + 1
        parts = [_COUNT_PHRASE[category](count) for category, count in counts.items()]
        return f"the {step} step failed: " + ", ".join(parts)
    if causes:
        return f"the {step} step failed: {causes[0]['message']}"
    return f"the {step} step failed and its results name no cause; read its log"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


_COUNT_PHRASE = {
    "input": lambda count: _plural(count, "input problem"),
    "review_issue": lambda count: _plural(count, "blocking review issue"),
    "power": lambda count: "OpenSTA power estimation was incomplete",
    "timing": lambda count: "OpenSTA timing requirements were not met",
    "equivalence": lambda count: "RTL to netlist equivalence was not established",
    "tool": lambda count: "a tool could not finish",
    "elab_error": lambda count: _plural(count, "elaboration error"),
    "unresolved_module": lambda count: _plural(count, "unresolved module"),
    "lint_error": lambda count: _plural(count, "lint error"),
    "baseline": lambda count: "the lint baseline could not be used",
    "lint_new_warning": lambda count: _plural(count, "warning")
    + " not in the lint baseline",
    "sim_case": lambda count: _plural(count, "failed case"),
    "functional_coverage": lambda count: _plural(count, "unmet functional coverage goal"),
    "sim_build": lambda count: "the simulation did not build",
    "sim_preflight": lambda count: "simulation preflight failed",
    "io_error": lambda count: "an I/O operation failed",
}


def _cause(category: str, message: str, **fields: Any) -> Cause:
    cause: Cause = {"category": category, "message": _clip(message)}
    cause.update(
        {key: value for key, value in fields.items() if value not in (None, "", 0, False)}
    )
    return cause


def _clip(text: object) -> str:
    return " ".join(str(text or "").split())[:_LINE_LIMIT]


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _items(value: object) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _located(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "source": str(item.get("source") or ""),
        "line": _int(item.get("line")),
        "column": _int(item.get("column")),
    }


def _int(value: object) -> int:
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


# --- per step --------------------------------------------------------------


def _prepare_causes(detail: Mapping[str, Any], causes: list[Cause], advice: list[str]) -> None:
    prepare = _mapping(detail.get("prepare"))
    for contract in _items(prepare.get("contracts")):
        if str(contract.get("status") or "").strip().lower() in _ACCEPTED_CONTRACT_STATES:
            continue
        causes.append(
            _cause(
                "input",
                f"{contract.get('label')}: {contract.get('status')}",
                detail=_clip(contract.get("detail")),
            )
        )
    if causes:
        advice.append("fix the inputs the project names, then run again")


def _review_causes(detail: Mapping[str, Any], causes: list[Cause], advice: list[str]) -> None:
    review = _mapping(detail.get("review"))
    power = _mapping(review.get("power"))
    if power and power.get("status") != "estimated":
        causes.append(_cause("power", str(power.get("reason") or "power estimate incomplete"),
                             tool="sta", report=power.get("report"), log=power.get("log")))
        advice.append("check Liberty power models, clock and VCD activity coverage in power.json")
    timing = _mapping(review.get("timing"))
    if timing and timing.get("status") != "met":
        causes.append(_cause("timing", str(timing.get("reason") or "timing check incomplete"),
                             tool="sta", report=timing.get("report"), log=timing.get("log")))
        advice.append("check the constraints, corner coverage and critical paths in timing.json")
    proof = _mapping(review.get("equivalence"))
    if proof and proof.get("status") != "proven":
        causes.append(_cause(
            "equivalence", str(proof.get("reason") or "equivalence check incomplete"),
            tool="eqy", log=proof.get("log"), report=proof.get("report"), trace=proof.get("trace"),
        ))
        if proof.get("trace"):
            advice.append(f"compare the gold and gate outputs in {proof['trace']}")
        else:
            advice.append("check the EQY status and proof inputs in equivalence.json")
    mapping = _mapping(review.get("mapping"))
    if mapping and mapping.get("status") != "complete":
        causes.append(_cause("tool", str(mapping.get("reason") or "technology mapping incomplete"),
                             tool="yosys", log=mapping.get("log"), report=mapping.get("report")))
        advice.append("check review.liberty and the affected modules and cell types in mapping.json")
    buddy = _mapping(review.get("rtl_buddy_cdc"))
    if buddy.get("status") in {"failed", "timeout"}:
        causes.append(_cause("tool", str(buddy.get("reason") or "rtl-buddy-cdc failed"), tool="rtl-buddy-cdc"))
        advice.append("check rtl_buddy_cdc.log and review.sdc")
    crossing = _mapping(review.get("clockcross"))
    constraints = _mapping(crossing.get("constraints"))
    if constraints.get("clock_warnings") or constraints.get("undeclared_domains"):
        advice.append("check review.sdc clock targets against the design ports and nets")
    if constraints.get("conservative_only_pairs"):
        advice.append("verify the conservative clock pairs in rtl_review_summary.md and declare their relationships")
    if crossing.get("status") in {"failed", "timeout"}:
        causes.append(_cause("tool", str(crossing.get("reason") or "Clockcross failed"), tool="clockcross"))
        log = "clockcross_domains.log" if crossing.get("domain_check") else "clockcross.log"
        advice.append(f"check {log}, review.sdc and review.sync_groups")
    precheck = _mapping(review.get("yosys_precheck") or review.get("structural_probe"))
    blocking = [
        item for item in _items(review.get("issues"))
        if item.get("severity") == "error" and item.get("waived") is not True
    ]
    # Older reports and launch failures have no corresponding compiler issue.
    if (
        str(precheck.get("status") or "").lower() == "failed" and precheck.get("reason")
        and not any(_yosys_diagnostic(item) for item in blocking)
    ):
        causes.append(_cause("tool", str(precheck["reason"]), tool="yosys"))
    for issue in blocking:
        causes.append(
            _cause(
                "review_issue",
                str(issue.get("title") or issue.get("detail") or "review issue"),
                tool="yosys" if _yosys_diagnostic(issue) else "",
                rule=str(_mapping(issue.get("evidence")).get("rule") or issue.get("category") or ""),
                advice=_clip(issue.get("recommendation") or issue.get("detail")),
                ownership=str(issue.get("ownership") or ""),
                **_located(issue),
            )
        )
    if any(not _yosys_diagnostic(item) for item in blocking):
        advice.append(
            "fix the issues in your sources; one that is intended can be waived "
            "(review.waivers)"
        )


def _yosys_diagnostic(issue: Mapping[str, Any]) -> bool:
    return issue.get("origin") == "yosys_structural" and _mapping(issue.get("evidence")).get("diagnostic") is True


def _elab_causes(detail: Mapping[str, Any], causes: list[Cause], advice: list[str]) -> None:
    elab = _mapping(detail.get("elab"))
    for diagnostic in _items(elab.get("diagnostics")):
        if diagnostic.get("severity") == "error":
            causes.append(
                _cause("elab_error", str(diagnostic.get("message") or ""),
                       module=diagnostic.get("unresolved_module"), **_located(diagnostic))
            )
    unresolved = elab.get("unresolved_modules")
    for module in unresolved if isinstance(unresolved, list) else []:
        if any(cause.get("module") == module for cause in causes):
            continue
        causes.append(
            _cause("unresolved_module", f"module {module} is instantiated but not defined", module=str(module))
        )
    summary = _mapping(elab.get("summary"))
    if summary.get("top_found") is False:
        causes.append(
            _cause("elab_error", f"top module {summary.get('top_module')} was not found in the sources")
        )
    if any(cause.get("module") for cause in causes):
        advice.append("add the files that define the missing modules to the design's sources")


def _lint_causes(detail: Mapping[str, Any], causes: list[Cause], advice: list[str]) -> None:
    lint = _mapping(detail.get("lint"))
    diagnostics = _items(lint.get("diagnostics"))
    for diagnostic in diagnostics:
        if diagnostic.get("severity") == "error":
            causes.append(
                _cause(
                    "lint_error",
                    str(diagnostic.get("message") or ""),
                    rule=str(diagnostic.get("code") or ""),
                    ownership=str(diagnostic.get("ownership") or ""),
                    **_located(diagnostic),
                )
            )
    baseline = _mapping(lint.get("baseline"))
    if baseline.get("gate") != "failed":
        return
    if baseline.get("error"):
        causes.append(_cause("baseline", str(baseline["error"]), source=str(baseline.get("path") or "")))
        advice.append("write the baseline again with `ecc-fe report lint-baseline`")
        return
    for diagnostic in diagnostics:
        if diagnostic.get("baseline") == "new" and diagnostic.get("actionable") is True:
            causes.append(
                _cause(
                    "lint_new_warning",
                    str(diagnostic.get("message") or ""),
                    rule=str(diagnostic.get("code") or ""),
                    **_located(diagnostic),
                )
            )
    advice.append(
        "fix the new warnings, waive them (lint.waiver_files), or accept them with "
        "`ecc-fe report lint-baseline`"
    )


def _sim_causes(detail: Mapping[str, Any], causes: list[Cause], advice: list[str]) -> None:
    cases = _items(detail.get("cases"))
    sim = _mapping(detail.get("sim"))
    if sim.get("preflight_error"):
        causes.append(_cause("sim_preflight", str(sim["preflight_error"])))
    regression = _mapping(sim.get("regression"))
    new_failures = regression.get("new_failures")
    newly_failing = set(map(str, new_failures)) if isinstance(new_failures, list) else set()
    for case in cases:
        if case.get("ok") is True:
            continue
        failure = _mapping(case.get("failure"))
        kind = str(failure.get("kind") or "")
        returncode = case.get("returncode")
        message = str(failure.get("message") or "") or (
            f"the simulation exited with status {returncode}"
            if returncode not in (None, 0)
            else "the case did not pass"
        )
        causes.append(
            _cause(
                # A testbench that does not build never became a case that ran.
                "sim_build" if kind in {"compile", "settings"} else "sim_case",
                message,
                case=str(case.get("name") or ""),
                failure=kind,
                status=case.get("status"),
                seed=case.get("seed"),
                random_seed=case.get("random_seed"),
                results_xml=case.get("results_xml"),
                evidence=_clip(failure.get("first_error")),
                signal=failure.get("signal"),
                cycle=failure.get("cycle"),
                value=failure.get("value"),
                log=str(case.get("log") or ""),
                wave=str(failure.get("wave") or case.get("wave") or ""),
                # It passed in the previous run of the same suite.
                newly_failing=str(case.get("name") or "") in newly_failing,
            )
        )
    functional = _mapping(sim.get("functional"))
    if functional.get("status") == "failed":
        for goal in _items(functional.get("goals")):
            if goal.get("status") in {"missing", "below_target", "ambiguous", "unsupported"}:
                goal_detail = goal.get("detail")
                causes.append(_cause(
                    "functional_coverage",
                    f"{goal.get('point')} {goal.get('status')}, "
                    f"{goal.get('hits')} hits of {goal.get('min_hits')} required"
                    + (f" ({goal_detail})" if goal_detail else ""),
                ))
        advice.append("inspect the planned point names and passing cases in ecc-fe report coverage")
    if not causes:
        # No case failed, so the step stopped before or while building.
        for log in _named_logs(detail, ("Build programs log", "Step log", "Tool log")):
            line = _first_error_line(log["path"])
            if line:
                causes.append(_cause("sim_build", line, log=log["path"]))
                break
    kinds = {cause.get("failure") for cause in causes}
    if "timeout" in kinds:
        advice.append("a case that needs more cycles or time has limits to raise (sim.* / ECOS_FE_TIMEOUT_SIM_CASE)")
    if kinds & {"difftest_mismatch", "bad_trap"}:
        advice.append("open the case log and its waveform at the first reported error")
    if "four_state" in kinds:
        advice.append("inspect the signal at the reported falling edge and trace its reset and drivers")
    if kinds & {"fail_pattern", "pass_pattern_missing"}:
        advice.append("the verdict comes from testbench.pass_pattern / testbench.fail_pattern; read the case log for what was printed")


_STEP_CAUSES = {
    "prepare": _prepare_causes,
    "review": _review_causes,
    "elab": _elab_causes,
    "lint": _lint_causes,
    "sim": _sim_causes,
}


# --- shared ----------------------------------------------------------------


def _explained_gates(step: object, causes: list[Cause]) -> dict[str, int]:
    """Only fold a failed check when the reported causes account for its measurement."""
    if step == "review":
        issues = [cause for cause in causes if cause["category"] == "review_issue"]
        if any(issue.get("tool") == "yosys" for issue in issues):
            return {"yosys_precheck": 0, "no_actionable_errors": len(issues)}
    if step == "elab":
        errors = [cause for cause in causes if cause["category"] == "elab_error"]
        modules = {str(cause["module"]) for cause in errors if cause.get("module")}
        if errors:
            return {"no_elaboration_errors": len(errors), "all_modules_resolved": len(modules)}
    if step == "lint":
        return {
            f"no_{owner}_lint_errors": sum(
                cause["category"] == "lint_error" and cause.get("ownership") == owner for cause in causes
            )
            for owner in ("cpu", "design")
        }
    return {}


def _failed_gates(detail: Mapping[str, Any], primary: list[Cause]) -> list[Cause]:
    summary = _mapping(_mapping(detail.get("qor")).get("summary"))
    explained = _explained_gates(detail.get("step"), primary)
    causes: list[Cause] = []
    for gate in _items(summary.get("gates")):
        if gate.get("state") != "failed":
            continue
        metric = next(iter(_items(gate.get("metrics"))), {})
        name = str(gate.get("id") or "")
        if (
            name in explained and metric.get("actual") == explained[name]
            and metric.get("operator") == "==" and metric.get("expected") == int(name == "yosys_precheck")
            and len(_items(gate.get("metrics"))) == 1
        ):
            continue
        measured = (
            f" (is {metric.get('actual')}, must be {metric.get('operator')} {metric.get('expected')})"
            if metric
            else ""
        )
        causes.append(
            _cause("gate", f"{gate.get('title') or gate.get('id')}{measured}", gate=str(gate.get("id") or ""))
        )
    return causes


def _named_logs(detail: Mapping[str, Any], order: Iterable[str]) -> list[dict[str, str]]:
    logs = {
        str(item.get("label") or ""): str(item.get("path") or "")
        for item in _items(detail.get("logs"))
        if item.get("path")
    }
    ordered = [name for name in order if name in logs]
    ordered += [name for name in logs if name not in ordered]
    return [{"label": name, "path": logs[name]} for name in ordered]


def _log_causes(detail: Mapping[str, Any]) -> list[Cause]:
    logs = _named_logs(detail, ("Tool log", "Step log"))
    if detail.get("log"):
        logs.append({"label": "Step log", "path": str(detail["log"])})
    for log in logs:
        line = _first_error_line(log["path"])
        if line:
            return [_cause("log", line, log=log["path"])]
    return []


def _first_error_line(path: str) -> str:
    """Return the first line of a log that reads as an error, or ``""``."""
    try:
        with open(path, "rb") as stream:
            text = stream.read(_LOG_SEARCH_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        if _ERROR_LINE.search(line):
            return _clip(line)
    return ""


__all__ = ["FAILED_STATES", "diagnose"]
