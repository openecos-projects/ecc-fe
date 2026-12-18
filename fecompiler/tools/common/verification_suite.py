"""Read a project's RTL verification manifest without running any tools."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fecompiler.tools.common.sv_includes import included_files
from fecompiler.tools.common.tool_config import validate_design_parameters

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_SIGNAL = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*(?:\.[A-Za-z_][A-Za-z0-9_$]*)*")
BIN_PREFIX = "covergroup:"
_FIELDS = {
    "cases": {"name", "top", "files", "parameters", "seeds", "plusargs", "cocotb",
              "pass_pattern", "fail_pattern", "four_state"},
    "formal": {"name", "config", "task", "inputs", "mode", "min_depth",
               "properties", "assumptions", "crossings"},
}


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field {key!r}")
        result[key] = value
    return result


def _strings(value: object, field: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() and "\0" not in item for item in value
    ):
        raise ValueError(f"{field} must be an array of non-empty strings")
    return [item.strip() for item in value]


def _validate_four_state(check: object) -> None:
    if not isinstance(check, dict) or check.keys() - {"clock", "signals", "start_cycle", "cycles"}:
        raise ValueError("four_state expects clock, signals, cycles and optional start_cycle")
    clock = check.get("clock")
    signals = _strings(check.get("signals"), "four_state.signals")
    if not isinstance(clock, str) or not _SIGNAL.fullmatch(clock):
        raise ValueError("four_state.clock must be a signal relative to the testbench top")
    if not signals or not all(_SIGNAL.fullmatch(name) for name in signals) or len(signals) != len(set(signals)):
        raise ValueError("four_state.signals must list unique signal paths relative to the testbench top")
    check["signals"] = signals
    check.setdefault("start_cycle", 1)
    for key in ("start_cycle", "cycles"):
        value = check.get(key)
        if type(value) is not int or not 1 <= value <= 2147483647:
            raise ValueError(f"four_state.{key} must be an integer from 1 to 2147483647")


def _validate_case(case: dict[str, Any]) -> None:
    if "four_state" in case:
        _validate_four_state(case["four_state"])
    for key in ("top", "pass_pattern", "fail_pattern"):
        if key in case and not isinstance(case[key], str):
            raise ValueError(f"{key} must be a string")
    for key in ("parameters", "plusargs"):
        if key in case:
            case[key] = _strings(case[key], key)
    validate_design_parameters(case.get("parameters", []))
    if "seeds" in case:
        seeds = case["seeds"]
        if not isinstance(seeds, list) or not seeds or not all(
            type(seed) is int and 1 <= seed <= 2147483647 for seed in seeds
        ):
            raise ValueError("seeds must be an array of integers from 1 to 2147483647")
        if len(set(seeds)) != len(seeds):
            raise ValueError("duplicate seed")


def read_coverage_plan(path: Path) -> list[dict[str, Any]]:
    goals = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(goals, list) or not goals:
        raise ValueError("testbench.coverage_plan must be a non-empty array")
    seen = set()
    for goal in goals:
        if not isinstance(goal, dict) or goal.keys() - {"point", "min_hits", "risk", "waiver"}:
            raise ValueError(f"invalid functional coverage goal: {goal!r}")
        point = _strings([goal.get("point")], "point")[0]
        if "." not in point or "*" in point or point in seen:
            raise ValueError(f"expected a unique, exact hierarchical point: {point!r}")
        if point.startswith(BIN_PREFIX):
            parts = point.removeprefix(BIN_PREFIX).split(".")
            if len(parts) < 3 or any(not part or re.search(r"[\s:]", part) for part in parts):
                raise ValueError(f"expected covergroup:[instance.]group.coverpoint.bin: {point!r}")
        seen.add(point)
        goal["point"] = point
        minimum = goal.setdefault("min_hits", 1)
        if type(minimum) is not int or minimum < 1:
            raise ValueError(f"{point}: min_hits must be a positive integer")
        if "risk" in goal:
            goal["risk"] = _strings([goal["risk"]], "risk")[0]
        if "waiver" in goal:
            waiver = goal["waiver"]
            if not isinstance(waiver, dict) or set(waiver) != {"reason", "reviewer"}:
                raise ValueError(f"{point}: waiver needs a reason and reviewer")
            _strings(list(waiver.values()), "waiver")
    if all("waiver" in goal for goal in goals):
        raise ValueError("a coverage plan needs at least one unwaived goal")
    return goals


def _validate_cocotb(case: dict[str, Any], base: Path) -> None:
    if case.keys() - {"name", "cocotb", "seeds", "plusargs"}:
        raise ValueError("cocotb runs the design top directly and takes its verdict from XML")
    spec = case["cocotb"]
    if not isinstance(spec, dict) or spec.keys() - {"file", "test", "inputs", "waves"}:
        raise ValueError("expected cocotb file, test and optional inputs and waves")
    script = Path(_strings([spec.get("file")], "file")[0])
    if script.suffix != ".py" or not script.stem.isidentifier():
        raise ValueError("cocotb file must name an importable .py module")
    spec["file"] = str((base / script).resolve())
    spec["test"] = _strings([spec.get("test")], "test")[0]
    if not isinstance(spec.get("waves", False), bool):
        raise ValueError("cocotb waves must be a boolean")
    spec["inputs"] = [
        str((base / src).resolve()) for src in _strings(spec.get("inputs", []), "inputs")
    ]


def _validate_formal(entry: dict) -> None:
    if "mode" in entry and entry["mode"] not in ("bmc", "prove", "cover"):
        raise ValueError("formal.mode must be bmc, prove or cover")
    if "min_depth" in entry and (entry.get("mode") != "bmc" or type(entry["min_depth"]) is not int
                                 or entry["min_depth"] < 1):
        raise ValueError("formal.min_depth needs mode bmc and a positive integer")
    for key in ("properties", "assumptions"):
        if key not in entry:
            continue
        names = _strings(entry[key], key)
        if (not names and key == "properties") or len(names) != len(set(names)):
            raise ValueError(f"formal.{key} needs unique names, properties cannot be empty")
        entry[key] = names
    if "crossings" in entry:
        paths = entry["crossings"]
        if not isinstance(paths, list) or not paths:
            raise ValueError("formal.crossings must be a non-empty array")
        for path in paths:
            if (not isinstance(path, dict) or set(path) != {"kind", "from", "to", "property"}
                    or path["kind"] not in ("cdc", "rdc")
                    or path["property"] not in entry.get("properties", [])):
                raise ValueError("formal.crossings needs kind cdc/rdc, from, to and a listed property")
            _strings(list(path.values()), "formal.crossings")


def read_suite(path: Path) -> dict[str, list[dict[str, Any]]]:
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(data, dict) or data.keys() - _FIELDS.keys():
        raise ValueError("expected an object containing only cases and/or formal")
    names = set()
    for section, fields in _FIELDS.items():
        entries = data.setdefault(section, [])
        if not isinstance(entries, list):
            raise ValueError(f"{section} must be an array")
        for entry in entries:
            if not isinstance(entry, dict) or entry.keys() - fields:
                raise ValueError(f"invalid {section} entry or unknown field: {entry!r}")
            name = entry.get("name")
            if not isinstance(name, str) or not _NAME.fullmatch(name) or name in names:
                raise ValueError(f"invalid or duplicate case name: {name!r}")
            names.add(name)
            if section == "cases":
                if "cocotb" in entry:
                    _validate_cocotb(entry, path.parent)
                _validate_case(entry)
                key = "files"
            else:
                config = _strings([entry.get("config")], "config")[0]
                if not config.endswith(".sby"):
                    raise ValueError(f"{name} needs a .sby config")
                entry["config"] = str((path.parent / config).resolve())
                task = entry.get("task", "")
                if not isinstance(task, str) or (task and not _NAME.fullmatch(task)):
                    raise ValueError(f"{name} has an invalid task name")
                _validate_formal(entry)
                key = "inputs"
            if key in entry:
                entry[key] = [
                    str((path.parent / value).resolve()) for value in _strings(entry[key], key)
                ]
    if not names:
        raise ValueError("the suite has no cases or formal tasks")
    # Scheduling and execution both visit simulations before formal jobs.
    return {section: data[section] for section in _FIELDS}


def suite_tools(suite: dict[str, list[dict[str, Any]]]) -> tuple[str, ...]:
    tools = ("verilator",) if any("four_state" not in case for case in suite["cases"]) else ()
    if any("four_state" in case for case in suite["cases"]):
        tools = (*tools, "iverilog", "vvp")
    if any("cocotb" in case for case in suite["cases"]):
        tools = (*tools, "cocotb-config")
    return (*tools, "yosys", "sby") if suite["formal"] else tools


def testbench_includes(files: list[Path], design_dirs: list[str]) -> list[Path]:
    """Match the design-first search path of one Verilator or Icarus invocation."""
    directories = [*design_dirs, *dict.fromkeys(path.parent for path in files)]
    return included_files(files, directories, local_first_only=False, track_dynamic=True)


def suite_sources(suite: dict[str, list[dict[str, Any]]], design_dirs: list[str]) -> list[Path]:
    """Track each compilation separately so one case cannot shadow another's headers."""
    groups = []
    for case in suite["cases"]:
        paths = [Path(src) for src in case.get("files", [])]
        if "cocotb" in case:
            spec = case["cocotb"]
            paths.append(Path(spec["file"]))
            paths.extend(Path(src) for src in spec["inputs"])
        groups.append(paths)
    for job in suite["formal"]:
        config = Path(job["config"])
        paths = [config, *(Path(src) for src in job.get("inputs", []))]
        groups.append(paths)
        if not config.is_file():
            continue
        # Track ordinary SBY [files] entries, including renames.
        in_files = False
        for line in config.read_text(encoding="utf-8").splitlines():
            line = line.partition("#")[0].strip()
            if line.startswith("["):
                in_files = line == "[files]"
            elif in_files and line and not line.endswith(":"):
                paths.append((config.parent / line.split()[-1]).resolve())
    sources = []
    for paths in groups:
        sources.extend(paths)
        sources.extend(testbench_includes(paths, design_dirs))
    return list(dict.fromkeys(sources))
