"""Match handoff evidence to decisions from an independently managed ledger."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from fecompiler.allflow.profile import flow_steps
from fecompiler.cli.handlers.coverage_history import _passing_cases
from fecompiler.cli.project.layout import resolve_run_dir, resolves_as_spelled
from fecompiler.cli.workspace_access import load_existing_workspace, read_json_object
from fecompiler.data.step import StateEnum
from fecompiler.data.workspace import WorkspaceStep
from fecompiler.engine.flow import stale_steps, step_output_fingerprint
from fecompiler.engine.provenance import stable_fingerprint
from fecompiler.tools.common.tool_config import config_list, config_paths, tool_config
from fecompiler.tools.fe.builder import build_step


def _unique(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field in approval evidence")
    return result


def _fields(record: dict, keys: set[str]) -> None:
    if not isinstance(record, dict) or set(record) != keys or not all(
        isinstance(value, str) and value.strip() and value == value.strip() for value in record.values()
    ):
        raise ValueError("expected non-empty fields: " + ", ".join(sorted(keys)))


def _check_ledger(project: Path, audit: dict) -> None:
    # The caller (e.g. protected CI), not the submitted project, supplies both
    # the authenticated decisions and the reviewers' current permissions.
    path = Path(os.environ.get("ECOS_FE_APPROVALS", ""))
    if not path.is_absolute() or not path.is_file() or path.resolve().is_relative_to(project):
        raise ValueError("set ECOS_FE_APPROVALS to a trusted absolute ledger file outside the project")
    data = path.read_bytes()
    audit["ledger_sha256"] = hashlib.sha256(data).hexdigest()
    ledger = json.loads(data, object_pairs_hook=_unique)
    if (not isinstance(ledger, dict) or set(ledger) != {"schema_version", "grants", "approvals"}
            or type(ledger["schema_version"]) is not int or ledger["schema_version"] != 1
            or not isinstance(ledger["grants"], list) or not isinstance(ledger["approvals"], list)):
        raise ValueError("expected approval ledger schema 1 with grants and approvals")
    for grant in ledger["grants"]:
        _fields(grant, {"reviewer", "rule", "scope"})
    decisions = {}
    for row in ledger["approvals"]:
        _fields(row, {"fingerprint", "reviewer", "owner", "reason", "expires"})
        key = row["fingerprint"]
        if key in decisions:
            raise ValueError("duplicate approval for the same fingerprint")
        decisions[key] = row
    now = datetime.now(timezone.utc)
    for item in audit["requests"]:
        label = f"{item['run']} {item['rule']} {item['target']}"
        row = decisions.get(item["fingerprint"])
        if not row:
            audit["failures"].append(f"{label}: missing approval or evidence changed")
            continue
        expires = datetime.fromisoformat(row["expires"])
        grant = {"reviewer": row["reviewer"], "rule": item["rule"], "scope": item["scope"]}
        if expires.tzinfo is None or expires <= now:
            audit["failures"].append(f"{label}: approval expired or missing time zone")
        elif grant not in ledger["grants"] or row["reviewer"] == row["owner"]:
            audit["failures"].append(f"{label}: unauthorized reviewer")
        else:
            audit["approved"].append({**item, **row})


def _review(step: WorkspaceStep) -> list[dict]:
    report = read_json_object(Path(step.report["dir"]) / "rtl_review.json")
    if report != read_json_object(Path(step.output["json"])):
        raise ValueError("review report differs from saved output")
    waivers = report["waivers"]
    if waivers["invalid"] or not isinstance(report["issues"], list):
        raise ValueError("invalid review waiver or issue data")
    items = []
    for issue in report["issues"]:
        if issue["waived"]:
            items.append({
                "rule": "review:" + issue["category"], "target": issue["fingerprint"],
                "basis": issue["waiver"]["reason"], "evidence": "rtl_review.json",
            })
    if len(items) != waivers["applied"]:
        raise ValueError("inconsistent review waiver count")
    # An unmatched fingerprint does not identify its originating tool. With
    # incomplete analysis we cannot tell a fixed issue from a skipped check.
    if waivers.get("configured", 0) > len(items):
        summary = report.get("summary", {})
        crossing = summary.get("clockcross", {})
        if (summary.get("yosys_precheck", {}).get("status") != "success"
                or crossing.get("status") not in {"completed", "violations"}
                or crossing.get("constraint_status") not in {"checked", "inferred", "no_clocks"}
                or crossing.get("blackbox_instances")):
            raise ValueError(
                "unmatched review waivers with incomplete analysis: check Yosys and Clockcross "
                "coverage or remove obsolete review.waivers"
            )
    return items


def _functional(step: WorkspaceStep, settings: dict) -> list[dict]:
    cases = _passing_cases(Path(step.report["dir"]))
    if "functional" not in cases and not settings.get("testbench_coverage_plan"):
        return []
    plan = cases["functional"]
    if plan["status"] != "passed" or not isinstance(plan["goals"], list) or not plan["goals"]:
        raise ValueError("missing or incomplete functional coverage plan")
    items = []
    for goal in plan["goals"]:
        if goal["status"] == "waived":
            items.append({
                "rule": "functional", "target": goal["point"], "basis": goal["waiver"]["reason"],
                "evidence": "cases.json",
            })
        elif goal["status"] != "met" or "waiver" in goal:
            raise ValueError("inconsistent functional goal")
    if len(items) != plan["waived"] or len(items) == len(plan["goals"]):
        raise ValueError("inconsistent functional waiver count")
    return items


def _run_evidence(workspace: dict, steps: list[dict]) -> tuple[dict, list[dict]]:
    settings = tool_config(workspace)
    if (not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps)
            or [(s["name"], s["tool"]) for s in steps] != flow_steps(settings)
            or any(s["state"] != StateEnum.Success.value for s in steps)):
        raise ValueError("approval requires the complete successful flow")
    stale = stale_steps(workspace, steps)
    if stale:
        raise ValueError(f"stale approval inputs: {stale[0][1]}")
    signatures = {}
    items = []
    for record in steps:
        name = record["name"]
        step = build_step(workspace=workspace, step_name=name, tool=record["tool"])
        provenance = record["provenance"]
        if step_output_fingerprint(step) != provenance["output_fingerprint"]:
            raise ValueError(f"{name} reports changed or lack hashes")
        signatures[name] = {
            key: provenance[key] for key in ("signature", "tool_fingerprint", "output_fingerprint")
        }
        if name == "review":
            found = _review(step)
        elif name == "sim":
            found = _functional(step, settings)
        elif name == "lint":
            found = [
                {"rule": "lint:file", "target": str(path), "evidence": str(path)}
                for path in config_paths(workspace, "lint_waivers")
            ] + [
                {"rule": "lint:" + rule, "target": rule, "evidence": "lint.rules_off"}
                for rule in config_list(workspace, "lint_rules_off")
            ]
        else:
            continue
        for item in found:
            items.append({
                **item, "rule_version": provenance["tool_fingerprint"],
                "output_fingerprint": provenance["output_fingerprint"],
            })
    return signatures, items


def _external(project: Path, run: str, name: str, binding: str, scope: str) -> dict:
    relative = Path("evidence") / run / f"{name}.json"
    path = project / relative
    if not resolves_as_spelled(str(path), str(project)) or not path.is_file():
        raise ValueError(f"missing or unsafe external report: {relative}")
    data = path.read_bytes()
    report = json.loads(data, object_pairs_hook=_unique)
    _fields(report, {"rule", "rule_version", "tool", "tool_version", "status", "scope", "binding", "result"})
    if (report["rule"] != name or report["scope"] != scope or report["binding"] != binding
            or report["status"] != "pass"):
        raise ValueError(f"{relative}: external check failed or does not match rule, scope and binding")
    return {
        "rule": "external:" + name, "rule_version": report["rule_version"], "target": name,
        "tool": report["tool"], "tool_version": report["tool_version"],
        "evidence": str(relative), "report_sha256": hashlib.sha256(data).hexdigest(),
    }


def check_approvals(project: Path, workspace: dict, steps: list[dict], policy: dict, design: dict) -> dict:
    """Return reproducible requests even when no approvals have been issued yet."""
    audit = {"bindings": {}, "requests": [], "approved": [], "failures": []}
    current = Path(workspace["directory"]).name
    scope = design["top"]
    try:
        for run in (*policy.get("merge_runs", []), current):
            if run == current:
                source, records = workspace, steps
            else:
                directory, _ = resolve_run_dir(str(project), run)
                if not resolves_as_spelled(directory, str(project)):
                    raise ValueError(f"unsafe merged run: {run}")
                source = load_existing_workspace(directory)
                if not source:
                    raise ValueError(f"missing merged run: {run}")
                records = read_json_object(Path(source["flow_path"]))["steps"]
            signatures, items = _run_evidence(source, records)
            binding = stable_fingerprint({
                "schema": 1, "design": design, "policy": policy, "run": run, "steps": signatures,
                "merged": audit["bindings"] if run == current else {},
            })
            audit["bindings"][run] = binding
            if run == current:
                for name in policy.get("external_checks", []):
                    try:
                        items.append(_external(project, run, name, binding, scope))
                    except (OSError, ValueError) as error:
                        audit["failures"].append(f"external check {name}: {error}")
            for item in items:
                request = {**item, "binding": binding, "scope": scope, "run": run}
                audit["requests"].append({**request, "fingerprint": stable_fingerprint(request)})
        if audit["requests"]:
            _check_ledger(project, audit)
    except (OSError, ValueError, KeyError, TypeError) as error:
        audit["failures"].append(f"approval evidence: {error}")
    return audit
