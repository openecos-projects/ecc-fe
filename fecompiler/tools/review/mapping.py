"""Optional hierarchical technology mapping and Liberty area estimates."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
from collections import Counter
from graphlib import TopologicalSorter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.tool_config import config_list, config_text, resolve_liberty
from fecompiler.tools.review.equivalence import run_equivalence
from fecompiler.tools.review.power import run_power
from fecompiler.tools.review.probe_diagnostics import _diagnostics_from_log, _yosys_failure_reason
from fecompiler.tools.review.probe_script import INTEGER_PARAMETER, read_design, requires_tcl, yosys_commands
from fecompiler.tools.review.timing import run_timing
from fecompiler.tools.review.yosys_env import _yosys_runtime_env
from fecompiler.utility.atomic_write import atomic_write_json


def _area(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"invalid Liberty area {value}")
    return number


def _instances(modules: dict, top: str) -> Counter:
    """Propagate multiplicities through shared modules in parent-first order."""
    parents = TopologicalSorter()
    for name, module in modules.items():
        parents.add(name)
        for child in module["num_submodules_by_type"]:
            parents.add(child, name)
    counts = Counter({top: 1})
    for name in parents.static_order():
        for child, row in modules[name]["num_submodules_by_type"].items():
            counts[child] += counts[name] * int(row["count"])
    return counts


def summarize(stats: dict, top: str, blackboxes: set[str], models: set[str], sequential_types: set[str]) -> dict:
    """Check the hierarchy against the independent design totals from stat."""
    design = stats["design"]
    modules = {name.removeprefix("\\"): row for name, row in stats["modules"].items()}
    if top not in modules:
        raise ValueError(f"no mapped statistics for top module {top}")
    counts = _instances(modules, top)
    by_type = Counter()
    ranking = []
    gaps = []
    for name, module in modules.items():
        instances = counts[name]
        if not instances:
            continue
        cells = module["num_cells"]
        local_count = int(cells["local_count"]) * instances
        local_area = _area(cells["local_area"]) * instances
        ranking.append({
            "module": name, "instances": instances, "cells": local_count,
            "known_area": round(local_area, 6),
        })
        for kind, item in module["num_cells_by_type"].items():
            count = int(item["local_count"]) * instances
            if not count:
                continue
            by_type[kind] += count
            if kind in blackboxes:
                reason = "blackbox"
            elif kind.startswith("$"):
                reason = "unmapped"
            elif not _area(item["local_area"]):
                reason = "missing_area"
            elif kind not in models:
                reason = "missing_cell_model"
            else:
                continue
            gaps.append({"module": name, "type": kind, "count": count, "reason": reason})

    expected = {kind: int(row["count"]) for kind, row in design["num_cells_by_type"].items()}
    total = _area(design["num_cells"]["area"])
    # stat's sequential_area can omit latches. Classify the actual cell models.
    areas = {kind: _area(row["area"]) for kind, row in design["num_cells_by_type"].items()}
    sequential = round(sum(area for kind, area in areas.items() if kind in sequential_types), 6)
    cell_count = sum(by_type.values())
    if (
        by_type != expected or cell_count != int(design["num_cells"]["count"])
        or sum(row["cells"] for row in ranking) != cell_count
        or sequential > total or sequential < _area(design["sequential_area"]["area"]) - 1e-6 * len(areas)
        or not math.isclose(sum(areas.values()), total, abs_tol=1e-6 * len(areas))
        or not math.isclose(sum(row["known_area"] for row in ranking), total,
                            abs_tol=1e-6 * (1 + sum(counts.values())))
    ):
        raise ValueError("inconsistent hierarchical cell counts or areas from Yosys stat")
    ranking.sort(key=lambda row: (-row["known_area"], row["module"]))
    for row in ranking:
        row["area_percent"] = round(100 * row["known_area"] / total, 3) if total and not gaps else None
    return {
        "status": "partial" if gaps else "complete",
        "reason": f"unverified area for {gaps[0]['module']}: {gaps[0]['type']} ({gaps[0]['reason']})" if gaps else "",
        "yosys": stats["creator"], "cells": cell_count, "cells_by_type": dict(sorted(by_type.items())),
        "unit": "liberty", "known_area": total, "area": None if gaps else total,
        "sequential_area": None if gaps else sequential,
        "combinational_area": None if gaps else round(total - sequential, 6),
        "modules": ranking, "gaps": gaps,
    }


def _script(probe: dict, parameters: tuple[str, ...], prove: bool, *, tcl: bool) -> str:
    lines = read_design(
        probe["inputs"], probe["top_module"], probe["frontend"], parameters, keep_hierarchy=True, tcl=tcl,
    )
    commands = [
        *(["write_rtlil original.il"] if prove else []),
        "proc",
        "tribuf",
        "synth -noabc",
        "dfflibmap -liberty cells.lib",
        "abc -liberty cells.lib",
        "clean",
        "tee -q -o blackboxes.txt select -list-mod =A:blackbox",
        "tee -q -o stats.json stat -json -hierarchy -liberty cells.lib",
        "write_verilog -noattr -noexpr mapped.v",
        "design -reset",
        "read_liberty -ignore_miss_func -ignore_miss_data_latch cells.lib",
        "tee -q -o models.txt select -list-mod *",
        "tee -q -o sequential.txt select -list-mod t:$_DLATCH* t:$_DFF* t:$_SR_* %u %u %m",
    ]
    if tcl:
        # Keep Yosys cell selectors such as $_DFF* literal in Tcl.
        commands = [command.replace("$", r"\$") for command in commands]
    return "\n".join([*lines, *yosys_commands(commands, tcl=tcl), ""])


def run_mapping(workspace: dict, step: Any, probe: dict, *, target: str | None = None) -> tuple[dict, dict, dict, dict]:
    """Keep the RTL and library snapshot alive through equivalence, timing and power analysis."""
    if target:
        workspace = dict(workspace, review_equivalence=target == "equivalence",
                         review_timing=target == "timing", review_power=target == "power")
    prove = config_text(workspace, "review_equivalence").lower() == "true"
    report = Path(step.report["dir"])
    setting = config_text(workspace, "review_liberty")
    if prove or (report / "equivalence.json").is_file():
        for name in ("equivalence.json", "equivalence.log", "counterexample.vcd"):
            (report / name).unlink(missing_ok=True)
    enabled = any(config_text(workspace, key).lower() == "true" for key in ("review_timing", "review_power"))
    if not setting and not prove and not enabled and not any(
        (report / name).exists() for name in ("mapping.json", "timing.json", "timing.log", "power.json", "power.log")
    ):
        return {}, {}, {}, {}
    with TemporaryDirectory(dir=step.output["dir"]) as temporary:
        work = Path(temporary)
        mapping = _map(workspace, step, probe, work, setting, prove)
        proof = run_equivalence(step, probe, mapping, work) if prove else {}
        timing = run_timing(workspace, step, mapping, work) if target in (None, "timing") else {}
        power = run_power(workspace, step, mapping, work) if target in (None, "power") else {}
        return mapping, proof, timing, power


def _map(workspace: dict, step: Any, probe: dict, work: Path, setting: str, prove: bool) -> dict:
    """Publish only current-run artifacts, including diagnostics on a partial map."""
    output = Path(step.output["dir"])
    report = Path(step.report["dir"])
    netlist = output / "mapped.v"
    log = report / "mapping.log"
    path = report / "mapping.json"
    for artifact in (netlist, log, path):
        artifact.unlink(missing_ok=True)
    if not setting:
        return {}

    top = probe.get("top_module", "")
    parameters = tuple(config_list(workspace, "design_parameters"))
    result = {
        "status": "failed", "top": top, "liberty": setting, "parameters": list(parameters),
        "frontend": probe.get("frontend"), "report": str(path),
    }
    try:
        library = resolve_liberty(workspace, setting)
        result["liberty"] = str(library)
        if not library.is_file():
            raise ValueError(f"review.liberty file not found: {library}")
        if not all(INTEGER_PARAMETER.fullmatch(item) for item in parameters):
            raise ValueError("technology mapping requires integer design.parameters")
        if probe["status"] != "success" or not top:
            raise ValueError(f"mapping requires a successful Yosys precheck: {probe.get('reason') or probe['status']}")
        yosys = probe["command"][0]
        # A private snapshot keeps the library path out of the script and gives
        # dfflibmap, ABC and stat identical contents even if the original changes.
        snapshot = work / "cells.lib"
        shutil.copyfile(library, snapshot)
        with snapshot.open("rb") as stream:
            result["liberty_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        tcl = requires_tcl(probe["inputs"])
        script = "mapping.tcl" if tcl else "mapping.ys"
        (work / script).write_text(_script(probe, parameters, prove, tcl=tcl), encoding="utf-8")
        run = run_tool(
            [yosys, "-c" if tcl else "-s", script], cwd=work, log_path=log,
            session_dir=Path(step.script["dir"]),
            # ABC can stall on long temporary paths. The mapping cwd is already
            # private to this run and is removed together with the input snapshot.
            env={**_yosys_runtime_env(yosys), "TMPDIR": "."},
            timeout=tool_timeout("mapping"),
        )
        if run.timed_out:
            result.update(status="timeout", reason="Yosys technology mapping timed out")
        elif run.returncode:
            diagnostics = _diagnostics_from_log(run.output, cwd=work)
            result["reason"] = _yosys_failure_reason(diagnostics, run.output, run.returncode)
        else:
            stats = json.loads((work / "stats.json").read_text(encoding="utf-8"))
            boxes, models, sequential = (
                set((work / name).read_text(encoding="utf-8").splitlines())
                for name in ("blackboxes.txt", "models.txt", "sequential.txt")
            )
            summary = summarize(stats, top, boxes, models, sequential)
            mapped = work / "mapped.v"
            if not mapped.stat().st_size:
                raise ValueError("Yosys produced an empty mapped netlist")
            mapped.replace(netlist)
            result.update(summary, netlist=str(netlist))
    except (OSError, ValueError, RuntimeError) as error:
        result["reason"] = str(error)
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError) as error:
        result["reason"] = f"invalid hierarchical Yosys mapping report: {error}"
    if log.is_file():
        result["log"] = str(log)
    atomic_write_json(path, result)
    return result
