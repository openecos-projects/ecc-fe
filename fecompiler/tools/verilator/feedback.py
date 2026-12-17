"""Coverage feedback for repeated executions of one generated testbench."""

from __future__ import annotations

import hashlib
import json
import random
import shlex
from collections import Counter
from pathlib import Path

from fecompiler.tools.common.rtl_ownership import rtl_ownership_map, rtl_source_ownership
from fecompiler.tools.common.tool_config import config_text, design_parameter_overrides
from fecompiler.tools.verilator import coverage, stimulus
from fecompiler.utility.atomic_write import atomic_write_json
from fecompiler.utility.program import program_name


def round_limit(workspace: dict, mode: str) -> int:
    limit = int(config_text(workspace, "testbench_rounds", "1"))
    if not 1 <= limit <= 32:
        raise ValueError("testbench.rounds must be in 1..32")
    if limit > 1 and mode == "off":
        raise ValueError("testbench.rounds requires testbench.stimulus=auto or fifo")
    return limit


def _points(path: Path, workspace: dict, bench: str) -> dict[str, int]:
    owners = rtl_ownership_map(workspace)
    sources = {}
    selected = {}
    for key, count in coverage.read_points(path).items():
        fields = coverage.point_fields(key)
        source = fields.get("f")
        if not source or source == bench or fields.get("t") not in ("line", "branch", "toggle"):
            continue
        if source not in sources:
            sources[source] = rtl_source_ownership(workspace, source, owners)
        if sources[source] in coverage.DESIGN_OWNERSHIPS:
            selected[key] = count
    return selected


def _inputs(info: dict, seed: int, gaps: Counter, targets: list[dict]) -> tuple[str, list[int]]:
    count, bits = info["expected_samples"], info["input_bits"]
    if info["strategy"] == "fifo":
        # Preserve the constrained handshake and reset phases for every seed.
        return "fifo", stimulus._fifo_vectors(bits - 3, info["budget"], seed, info["fifo_depth"])
    rng = random.Random(seed)
    mask = (1 << bits) - 1
    if targets:
        values = []
        for target in targets[:count]:
            offset = target["offset"]
            field = ((1 << target["width"]) - 1) << offset
            values.append((rng.getrandbits(bits) & ~field) | (target["value"] << offset))
        strategy = "branch_inputs"
    elif gaps["toggle"]:
        # Exercise both directions of every input bit, even after exhaustive enumeration.
        values = [mask, 0, mask][:count] if count > 1 else [rng.randrange(1, mask + 1)]
        strategy = "toggle_pairs"
    else:
        values = []
        strategy = "random"
    values.extend(rng.getrandbits(bits) for _ in range(count - len(values)))
    return strategy, values


def next_round(base: dict, index: int, gaps: Counter, targets: list[dict]) -> dict:
    seed = (base["seed"] + index) % (1 << 31)
    strategy, values = _inputs(base, seed, gaps, targets)
    directory = Path(base["source"]).parent / f"round-{index + 1}"
    directory.mkdir()
    vectors = directory / "vectors.hex"
    vectors.write_text("".join(f"{v:x}\n" for v in values), encoding="ascii")
    return {
        **base, "seed": seed, "strategy": strategy,
        "targets": targets[:len(values)],
        "vectors": str(vectors), "trace": str(directory / "samples.tsv"),
    }


def replay_command(workspace: dict, config: dict, folder: Path) -> str:
    root = Path(workspace["directory"]).resolve()
    command = [*program_name().split(), "run"]
    if root.parent.name != "runs" or not (root.parent.parent / "ecc-fe.toml").is_file():
        return shlex.join([*command, "--workspace", str(root), "--only", "sim", "--force"])
    args = [*command, "--project", str(root.parent.parent), "--run-id", f"replay-{folder.name}"]
    for key, value in config.items():
        if value != "":
            args.extend(["--set", f"{key}={value}"])
    return shlex.join(args)


class Feedback:
    def __init__(self, workspace: dict, info: dict, limit: int, settings: dict):
        self.workspace = workspace
        self.base = dict(info)
        self.total: set[str] = set()
        self.covered: set[str] = set()
        self.gaps = Counter()
        self.targets = []
        self.stall = 0
        self.folder = Path(info["source"]).parent
        config = {
            "testbench.stimulus": "fifo" if info["strategy"] == "fifo" else "auto",
            "testbench.reference": info.get("reference", "off"),
            "testbench.gate": str(settings.get("gate", False)).lower(),
            "testbench.expected": config_text(workspace, "testbench_expected"),
            "testbench.seed": info["seed"], "testbench.samples": info["budget"],
            "testbench.rounds": limit, "testbench.fifo_depth": info["fifo_depth"],
            "testbench.reset": info["reset"] or "", "testbench.edge": info["edge"] or "auto",
            "testbench.coverage": str(settings["coverage"]).lower(),
            "testbench.plusargs": json.dumps(settings["plusargs"]),
            "testbench.fail_pattern": config_text(workspace, "testbench_fail_pattern"),
            "design.parameters": json.dumps(design_parameter_overrides(workspace)),
        }
        self.summary = {
            "limit": limit, "rounds": [], "stop": None, "reference_check": "not_performed",
            "config": config, "replay_cmd": replay_command(workspace, config, self.folder),
        }

    def record(self, case: dict, path: Path | None) -> None:
        info = case["stimulus"]
        row = {
            key: info[key] for key in (
                "seed", "strategy", "samples", "sampling", "activity", "vectors", "trace",
            )
        }
        with Path(info["vectors"]).open("rb") as stream:
            row["vectors_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        row.update(new_points=None, log=case["log"])
        row["reference_check"] = info.get("reference_check", "not_performed")
        if "gate_equivalence" in case:
            row["gate_equivalence"] = case["gate_equivalence"]
        self.summary["reference_check"] = row["reference_check"]
        for key in ("scoreboard", "expected_sha256"):
            if key in info:
                row[key] = info[key]
        if info.get("targets"):
            row["targets"] = info["targets"]
        rounds = self.summary["rounds"]
        rounds.append(row)
        if not case["ok"]:
            self.summary["first_failure"] = {"seed": info["seed"], **case["failure"]}
            self.summary["stop"] = "failure"
            return
        if path is None:
            self.summary["stop"] = "coverage_off"
            return
        points = _points(path, self.workspace, info["source"])
        if not points or (self.total and self.total != points.keys()):
            reason = "no_design_points" if not points else "point_set_changed"
            self.summary["stop"] = reason
            if self.summary["limit"] > 1:
                case.update(ok=False, failure={"kind": "coverage", "message": f"Coverage feedback: {reason}"})
                self.summary["first_failure"] = {"seed": info["seed"], **case["failure"]}
            return
        if not self.total:
            self.total = set(points)
        hits = {key for key, count in points.items() if count > 0}
        added = hits - self.covered
        self.covered.update(hits)
        self.gaps.clear()
        missing = set()
        for key in self.total - self.covered:
            fields = coverage.point_fields(key)
            self.gaps[fields["t"]] += 1
            if fields["t"] == "branch" and fields.get("o") == "if":
                missing.add((fields["f"], fields.get("l")))
        self.targets = [
            target for target in self.base.get("branch_targets", [])
            if (target["file"], target["line"]) in missing
        ]
        self.stall = 0 if added else self.stall + 1
        detail = Path(info["vectors"]).with_name("new-points.dat")
        coverage.write_points(detail, {k: points[k] for k in added})
        row.update(
            new_points=len(added), covered=len(self.covered), total=len(self.total),
            new_by_kind=dict(Counter(coverage.point_fields(k)["t"] for k in added)),
            remaining=dict(self.gaps), points=str(detail),
        )
        if not self.gaps:
            self.summary["stop"] = "all_covered"
        elif not info["input_bits"]:
            self.summary["stop"] = "clock_only"
        elif self.stall >= 2:
            self.summary["stop"] = "no_progress"
        elif len(rounds) >= self.summary["limit"]:
            self.summary["stop"] = "round_limit"

    def save(self) -> dict:
        path = self.folder / "feedback.json"
        self.summary["report"] = str(path)
        atomic_write_json(path, self.summary)
        return self.summary
