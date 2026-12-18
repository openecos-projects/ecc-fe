"""Advisory history of project runs. Never used as handoff evidence."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from difflib import SequenceMatcher
from pathlib import Path

from fecompiler.allflow.steps import step_definition
from fecompiler.cli.core.inputs import CommandInput, ReportHistoryInput
from fecompiler.cli.core.records import FAILED_STATES, error_record, failure_record, normalize_state
from fecompiler.cli.core.types import CommandContext, CommandResult
from fecompiler.cli.handlers.coverage_history import _read_points
from fecompiler.cli.handlers.report import _read_qor_artifacts
from fecompiler.cli.handlers.runs import _require_project
from fecompiler.cli.project.layout import is_safe_run_directory, is_valid_run_id, resolve_run_dir, resolves_as_spelled
from fecompiler.cli.workspace_access import load_existing_workspace, read_json_object
from fecompiler.engine.flow import step_output_fingerprint
from fecompiler.engine.provenance import stable_fingerprint
from fecompiler.tools.fe.builder import build_step
from fecompiler.tools.verilator import coverage
from fecompiler.utility.workspace_lock import WorkspaceBusyError, workspace_lock


def _source_lines(sources: dict, points: dict, digests: dict) -> dict | None:
    """Keep hashes, not RTL text. Missing or edited sources cannot establish a diff."""
    files = {}
    for source in sources:
        path = Path(source)
        if not digests.get(source) or not path.is_absolute() or not path.is_file():
            return None
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if hashlib.sha256(data).hexdigest() != digests[source]:
            return None
        files[source] = {
            "lines": [hashlib.sha256(line).hexdigest() for line in data.splitlines()],
            "points": {},
        }
    for key, count in points.items():
        fields = coverage.point_fields(key)
        if fields["t"] == "toggle":
            continue
        file = files[fields["f"]]
        line = int(fields["l"])
        if not 1 <= line <= len(file["lines"]):
            return None
        pair = file["points"].setdefault(str(line), [0, 0])
        pair[0] += int(count > 0)
        pair[1] += 1
    return files


def _new_coverage(before: dict | None, after: dict | None) -> dict | None:
    if not before or not after or not before.keys() & after.keys():
        return None
    covered = total = 0
    for source, file in after.items():
        previous = before.get(source, {}).get("lines", [])
        if previous == file["lines"]:
            continue
        diff = SequenceMatcher(None, previous, file["lines"], autojunk=False)
        for tag, _, _, start, end in diff.get_opcodes():
            if tag in {"replace", "insert"}:
                for line in range(start + 1, end + 1):
                    hits, size = file["points"].get(str(line), (0, 0))
                    covered += hits
                    total += size
    return {"covered": covered, "total": total, "percent": round(100 * covered / total, 2) if total else None}


def _simulation(root: Path, provenance: dict, snapshot: dict) -> None:
    report = root / "report"
    data = (report / "cases.json").read_bytes()
    results = json.loads(data)
    if results.get("kind") == "testbench":
        verdict = read_json_object(report / "sim.rpt")
        if verdict.get("cases_sha256") != hashlib.sha256(data).hexdigest():
            raise ValueError("verification results changed or incomplete")
    cases = {}
    for case in results["cases"]:
        name = case["name"]
        if not isinstance(name, str) or not name or name in cases or type(case["ok"]) is not bool:
            raise ValueError("invalid or duplicate simulation case")
        cases[name] = {key: case[key] for key in (
            "kind", "seed", "ok", "status", "assertions_requested", "formal_result", "formal_status",
        ) if key in case}
        if evidence := case.get("formal_evidence"):
            cases[name]["formal_evidence"] = {
                key: evidence.get(key) for key in ("mode", "depth", "counts", "properties", "gaps")
            }
    plan = results.get("verification", {})
    selection = results.get("program_selection", {})
    scheduled = plan.get("scheduled", selection.get("selected", []))
    if not isinstance(scheduled, list):
        raise ValueError("invalid simulation schedule")
    partial = bool(plan.get("partial") or selection.get("mode") == "selected")
    complete = bool(cases) and not partial and not plan.get("missing") and not any(
        (case.get("failure") or {}).get("kind") == "settings" for case in results["cases"]
    )
    if "verification" in results or selection:
        complete = complete and len(scheduled) == len(cases) and set(scheduled) == cases.keys()
    elif results.get("suite") == "cpu_tests":
        complete = False
    snapshot.update(
        cases=cases, suite=results.get("suite", results.get("kind")), partial=partial,
        functional=results.get("functional"), scheduled=scheduled,
        complete_cases=complete,
    )
    if "coverage" not in results:
        return
    path = report / coverage.REPORT_NAME
    saved = read_json_object(path)
    brief = results["coverage"]
    if any(brief.get(key) != saved.get(key) for key in ("status", "kinds", "data_sha256")):
        raise ValueError("coverage differs from simulation results")
    snapshot["reports"].append(str(path))
    snapshot["coverage_status"] = saved["status"]
    if saved["status"] != "ok":
        return
    if not saved.get("data_sha256"):
        raise ValueError("missing coverage data hash")
    sources, points = _read_points(root, saved, coverage.DESIGN_OWNERSHIPS)
    snapshot["coverage"] = coverage.design_coverage(saved)
    snapshot["reports"].append(str(root / "output" / coverage.MERGED_NAME))
    simulations = sum(case.get("kind") not in {"formal", "four_state"} for case in cases.values())
    if complete and simulations == saved["cases"] == saved["cases_with_data"]:
        snapshot["sources"] = _source_lines(sources, points, provenance.get("coverage_sources", {}))
    else:
        snapshot["coverage_status"] = "partial"


def _snapshot(directory: str, run: str) -> dict:
    workspace = load_existing_workspace(directory)
    if not workspace:
        raise ValueError(f"missing project run: {run}")
    flow = read_json_object(Path(workspace["flow_path"]))
    snapshot = {
        "run": run, "design": workspace["design"], "top": workspace["top_module"],
        "steps": {}, "reports": [workspace["flow_path"]], "coverage": None,
        "cases": {}, "complete_cases": False, "sources": None,
    }
    for step in flow["steps"]:
        name = step["name"]
        state = normalize_state(step["state"])
        if state == "unstart":
            continue
        if state not in {"success", *FAILED_STATES} or name in snapshot["steps"]:
            raise ValueError(f"invalid or unfinished step: {name}")
        definition = step_definition(name)
        root = definition.directory(directory)
        prov = step.get("provenance", {}) if state == "success" else {}
        built = build_step(workspace=workspace, step_name=name, tool=definition.tool)
        if state == "success" and step_output_fingerprint(built) != prov.get("output_fingerprint"):
            raise ValueError(f"{name} reports changed or lack hashes")
        artifacts, error = _read_qor_artifacts(Path(directory), name)
        if error or not artifacts:
            raise ValueError(f"{name}: {error or 'missing quality reports'}")
        summary = artifacts["summary"]
        comparison = summary.get("context", {}).get("comparison", {})
        snapshot["steps"][name] = {
            "state": state, "quality": summary.get("quality_status"),
            "generation": summary["generation"], "tool": definition.tool,
            "input_fingerprint": comparison.get("inputs", {}).get("input_fingerprint"),
            "comparison": comparison.get("fingerprint"),
            "run_input_fingerprint": prov.get("input_fingerprint"),
            "tool_fingerprint": prov.get("tool_fingerprint"),
            "config_fingerprint": prov.get("config_fingerprint"),
            "executables": prov.get("tools", {}).get("executables"),
            "resources": prov.get("resources"),
            "output_fingerprint": prov.get("output_fingerprint"),
            "metrics": {m["id"]: m.get("value") for m in artifacts["metrics"]["metrics"]},
        }
        snapshot["reports"].extend(artifacts["paths"].values())
        path = root / "report" / definition.qor_report
        if path.is_file():
            snapshot["reports"].append(str(path))
            with path.open("rb") as stream:
                snapshot["steps"][name]["report_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        if name == "review":
            review = read_json_object(path)
            if state == "success" and review != read_json_object(Path(built.output["json"])):
                raise ValueError("review report differs from saved output")
            snapshot["crossings"] = {k: review["summary"].get(k) for k in ("clockcross", "rtl_buddy_cdc")}
            snapshot["ppa"] = {k: review.get(k) for k in ("mapping", "timing", "power")}
        if name == "sim":
            _simulation(root, prov, snapshot)
    if not snapshot["steps"]:
        raise ValueError("no completed step to record")
    return snapshot


def _changes(previous: dict, current: dict) -> dict:
    if (previous["design"], previous["top"]) != (current["design"], current["top"]):
        return {"reason": "different design or top"}
    delta = {"new_line": None}
    if previous["complete_cases"] and current["complete_cases"] and previous["suite"] == current["suite"]:
        before, after = previous["cases"], current["cases"]
        delta.update(added=sorted(after.keys() - before.keys()), removed=sorted(before.keys() - after.keys()))
        delta["new_line"] = _new_coverage(previous["sources"], current["sources"])
    else:
        delta["reason"] = "missing, different or partial suites"
    for field in ("input_fingerprint", "config_fingerprint", "tool_fingerprint"):
        a, b = (item["steps"].get("sim", {}).get(field) for item in (previous, current))
        delta["same_" + field] = a == b if a and b else None
    return delta


def _store(db: sqlite3.Connection, snapshot: dict, commit: str) -> str:
    # Equal QoR scores do not identify an execution. Exclude live source
    # availability so a later edit cannot turn a repeated import into a new run.
    key = stable_fingerprint([snapshot["run"], snapshot["steps"]])
    payload = json.dumps(snapshot, sort_keys=True, allow_nan=False)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sqlite_master").fetchone():
            db.execute("CREATE TABLE history_v1 (id INTEGER PRIMARY KEY, result TEXT UNIQUE, revision TEXT, payload TEXT)")
        row = db.execute("SELECT revision FROM history_v1 WHERE result = ?", (key,)).fetchone()
        if row:
            if row[0] != commit:
                raise ValueError(f"result already recorded for {row[0]}")
            return "duplicate"
        db.execute("INSERT INTO history_v1(result,revision,payload) VALUES (?,?,?)", (key, commit, payload))
    return "recorded"


def history(command_input: CommandInput, context: CommandContext) -> CommandResult:
    assert isinstance(command_input, ReportHistoryInput)
    refused = _require_project(context)
    if refused:
        return refused
    run, commit = command_input.record, command_input.commit
    if (run is not None or commit is not None) and (
        not is_valid_run_id(run or "") or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", commit or "")
    ):
        return CommandResult.err(
            [error_record("invalid_history_input", reason="supply --record RUN and --commit FULL_HASH")],
            exit_code=2,
        )
    path = Path(context.project_dir) / ".ecc-fe" / "history.sqlite3"
    try:
        if path.is_symlink() or not resolves_as_spelled(str(path), context.project_dir):
            raise ValueError("history must not follow symlinks")
        status = "listed"
        if run and commit:
            directory, _ = resolve_run_dir(context.project_dir, run)
            if not resolves_as_spelled(directory, context.project_dir) or not is_safe_run_directory(directory):
                raise ValueError(f"missing or unsafe run: {run}")
            with workspace_lock(directory):
                snapshot = _snapshot(directory, run)
            with closing(sqlite3.connect(path)) as db:
                status = _store(db, snapshot, commit.lower())
        rows = []
        if path.exists():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                previous = None
                for revision, payload in db.execute("SELECT revision,payload FROM history_v1 ORDER BY id"):
                    current = json.loads(payload)
                    changes = _changes(previous, current) if previous is not None else None
                    rows.append({
                        "kind": "history_run", "commit": revision, "changes": changes,
                        **{k: v for k, v in current.items() if k != "sources"},
                    })
                    previous = current
        return CommandResult.ok([{
            "kind": "history_summary", "status": status, "runs": len(rows),
            "database": str(path), "advisory_only": True,
        }, *rows])
    except (OSError, sqlite3.Error, WorkspaceBusyError, ValueError, TypeError, KeyError, AttributeError) as error:
        return CommandResult.err([failure_record("history_failed", error)])
