"""Evidence and selection rules for RTL verification runs."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.tool_config import design_parameter_overrides


def expanded_names(entry: dict[str, Any]) -> list[str]:
    if "seeds" in entry:
        return [f"{entry['name']}[seed={seed}]" for seed in entry["seeds"]]
    return [entry["name"]]


def select_jobs(suite: dict, selected: str) -> list[str]:
    """Restrict the pending jobs before any build. Return all scheduled names."""
    names = [name for entries in suite.values() for entry in entries for name in expanded_names(entry)]
    if not selected:
        return names
    if selected not in names:
        raise ValueError(f"unknown testbench.case {selected!r}, use an exact expanded case name")
    for section, entries in suite.items():
        suite[section] = [entry for entry in entries if selected in expanded_names(entry)]
        for entry in suite[section]:
            if "seeds" in entry:
                index = expanded_names(entry).index(selected)
                entry["seeds"] = [entry["seeds"][index]]
    return names


def case_status(case: dict) -> str:
    if case["ok"]:
        return "passed"
    kind = case["failure"]["kind"]
    if kind in {"settings", "not_run"}:
        return "not_run"
    if kind == "timeout":
        return "timeout"
    if kind in {"compile", "tool_error"}:
        return "tool_error"
    if kind == "formal" and case.get("formal_status") != "FAIL":
        return "tool_error"
    if kind in {"parameter_mismatch", "unverified", "pass_pattern_missing"}:
        return "unverified"
    return "failed"


def _parameters(module: dict) -> dict[str, str]:
    values = {}
    for item in module["stmtsp"]:
        if item.get("isGParam") or item.get("varType") == "GPARAM":
            value = item.get("valuep", [])
            if len(value) != 1 or value[0].get("type") != "CONST":
                raise ValueError(f"unresolved parameter {item['name']}")
            values[item["name"]] = value[0]["name"]
    return values


def compare_parameters(
    workspace: dict, case: dict, directory: Path, session_dir: Path,
    base: list[str], design: list[str], simulation: list[str],
) -> dict[str, str] | None:
    """Compare elaborated DUT variants, including defaults and hard-coded overrides."""
    top = workspace.get("top_module", "")
    assignments = design_parameter_overrides(workspace)
    reference = [*(f"-G{item}" for item in assignments), "--top-module", top, *design]
    evidence: dict[str, Any] = {"top": top, "status": "unverified"}
    case["parameter_check"] = evidence
    for label, args in (("design", reference), ("simulation", simulation)):
        dest = directory / f"{label}.json"
        log = directory.parent / f"{label}.parameters.log"
        try:
            result = run_tool(
                [*base, "--json-only", "--json-only-output", str(dest),
                 "--Mdir", str(directory), *args],
                session_dir=session_dir, timeout=tool_timeout("sim_compile"), log_path=log,
            )
            if result.timed_out or result.returncode:
                return {
                    "kind": "timeout" if result.timed_out else "tool_error",
                    "message": f"Verilator parameter inspection failed, see {log}",
                }
            modules = json.loads(dest.read_text(encoding="utf-8"))["modulesp"]
            variants = [
                _parameters(module) for module in modules
                if module.get("type") == "MODULE" and module.get("origName") == top
                and (label == "design" or module.get("level", 0) > 1)
            ]
            if not variants:
                raise ValueError(f"no elaborated {top} instance in {label}")
            evidence[label] = variants
        except OSError as error:
            return {"kind": "tool_error", "message": f"parameter inspection failed: {error}"}
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            return {"kind": "unverified", "message": f"cannot verify {top} parameters: {error}"}
    expected = evidence["design"][0]
    if any(item.split("=", 1)[0] not in expected for item in assignments):
        return {"kind": "unverified", "message": f"missing declared parameter in {top}"}
    for actual in evidence["simulation"]:
        if actual != expected:
            evidence["status"] = "mismatch"
            return {
                "kind": "parameter_mismatch",
                "message": f"{top} parameter mismatch: design {expected}, simulation {actual}",
            }
    evidence["status"] = "matched"
    return None


def _simulator_line(line: str, four_state: bool) -> bool:
    if four_state:
        return (line.startswith("VCD info: dumpfile ")
                or bool(re.fullmatch(r".+:\d+: \$finish called at \d+ \(.+\)", line)))
    return (line.startswith(("- Verilator: $finish at ", "- Verilator: cpu ",
                             "- S i m u l a t i o n   R e p o r t:"))
            or bool(re.fullmatch(r"- .+:\d+: Verilog \$finish", line)))


def verdict_output(output: str, *, four_state: bool) -> str:
    """Keep simulator file names and statistics out of testbench pattern matching."""
    return "".join(line for line in output.splitlines(keepends=True)
                   if not _simulator_line(line.rstrip("\r\n"), four_state))


def large_log_evidence(path: Path, settings: dict) -> str:
    """Scan the complete log, retaining only the lines needed by the verdict."""
    passed, failed = settings["pass_pattern"], settings["fail_pattern"]
    for key in ("pass_pattern", "fail_pattern"):
        rule = settings[key]
        if rule is None or (key == "fail_pattern" and settings["fail_pattern_is_default"]):
            continue
        # Only stream expressions known to be local to a line. A missing
        # cross-line failure could otherwise turn a failed test into a pass.
        if any(token in rule.pattern for token in ("\n", "\r", "\\", "[", "(?")):
            raise ValueError(f"cannot safely stream testbench.{key} on a large log; "
                             "use a simple single-line marker or reduce simulation output")
    marker = ""
    if "stimulus" in settings:
        marker = f"ECC_FE_STIMULUS_DONE {settings['stimulus']['expected_samples']}"
    if not (passed or failed or marker):
        return ""
    success = done = ""
    with path.open(encoding="utf-8", errors="replace") as stream:
        while line := stream.readline(1024 * 1024 + 1):
            if len(line) > 1024 * 1024:
                raise ValueError("cannot verify a large simulation log with lines over 1 MiB")
            text = line.rstrip("\n")
            if _simulator_line(text, "four_state" in settings):
                continue
            if failed and failed.search(line):
                return line
            if passed and not success and passed.search(line):
                if not settings["strict"] or positive_evidence(line, passed) is None:
                    success = line
            if marker and text == marker:
                done = line
    return success + done


def positive_evidence(output: str, pattern: re.Pattern[str] | None) -> dict[str, str] | None:
    if pattern is not None and any(match.group().strip() for match in pattern.finditer(output)):
        return None
    return {
        "kind": "unverified",
        "message": "strict verification requires a non-empty testbench.pass_pattern match",
    }
