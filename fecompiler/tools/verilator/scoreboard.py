"""Independent expectations for generated simulation. Never execute project code."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from pathlib import Path

from fecompiler.tools.common.tool_config import resolve_config_path


def _unique(pairs: list) -> dict:
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"Duplicate reference key: {name}")
        result[name] = value
    return result


def _rows(data: object, name: str, ports: dict, limit: int) -> list[dict]:
    if not isinstance(data, list) or not 1 <= len(data) <= limit:
        raise ValueError(f"Reference {name} must contain 1..{limit} rows")
    for index, row in enumerate(data):
        if not isinstance(row, dict) or row.keys() != ports.keys():
            raise ValueError(f"Reference {name}[{index}] must contain exactly {sorted(ports)}")
        for signal, value in row.items():
            if type(value) is not int or value < 0 or value.bit_length() > ports[signal]:
                raise ValueError(f"Invalid unsigned value for {name}[{index}].{signal}")
    return data


def _read_trace(path: Path, info: dict) -> dict:
    limit = 64 * 1024 * 1024
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"testbench.expected needs a regular JSON file up to 64 MiB: {path}")
    raw = path.read_bytes()
    try:
        data = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"Invalid testbench.expected JSON: {error}") from error
    if not isinstance(data, dict) or data.keys() - {"events", "valid", "inputs"}:
        raise ValueError("Expected a reference object with events and optional valid and inputs")
    outputs = dict(info["outputs"])
    if "valid" in data:
        valid = data["valid"]
        if (not info["clock"] or not isinstance(valid, str) or outputs.pop(valid, None) != 1
                or not outputs):
            raise ValueError("Reference valid needs a clock, one-bit output and separate payload")
    count = info["expected_samples"]
    _rows(data.get("events"), "events", outputs, count)
    if "valid" not in data and len(data["events"]) != count:
        raise ValueError(f"Reference needs {count} events for cycle-by-cycle comparison")
    if info["inputs"] or "inputs" in data:
        rows = _rows(data.get("inputs"), "inputs", info["input_widths"], count)
        if len(rows) != count:
            raise ValueError(f"Reference needs {count} input rows")
    info["expected_sha256"] = hashlib.sha256(raw).hexdigest()
    return data


def configure(workspace: dict, info: dict, model: str, expected: str, rounds: int) -> dict:
    """Bind one explicit contract before compiling. Keep large traces out of reports."""
    info["reference"] = model
    if model != "trace" and expected:
        raise ValueError("testbench.expected requires testbench.reference=trace")
    if model == "off":
        return {}
    info["reference_check"] = "incomplete"
    if model == "fifo":
        if info["strategy"] != "fifo":
            raise ValueError("FIFO reference requires testbench.stimulus=fifo")
    elif model == "adder":
        if info["clock"] or set(info["inputs"]) != {"a", "b"} or set(info["outputs"]) != {"y"}:
            raise ValueError("Adder reference requires combinational inputs a,b and output y")
    elif model == "trace":
        if not expected or rounds != 1 or info["strategy"] == "fifo":
            raise ValueError("Trace reference needs testbench.expected, stimulus=auto and rounds=1")
        return _read_trace(resolve_config_path(workspace, expected), info)
    else:
        raise ValueError(f"Unknown testbench.reference: {model}")
    return {}


class Scoreboard:
    """A fresh reference state for each seed. Index events separately from cycles."""

    def __init__(self, info: dict, trace: dict):
        self.info = info
        self.model = info["reference"]
        self.trace = trace
        self.queue: deque[int] = deque()
        self.result = {"compared": 0, "mismatches": 0}
        info["scoreboard"] = self.result
        if self.model == "fifo":
            self.result.update(writes=0, reads=0)
        if "valid" in trace:
            self.result["valid"] = trace["valid"]

    def _difference(self, index: int, signal: str, expected, actual) -> None:
        self.result["mismatches"] += 1
        self.result.setdefault("first_difference", {
            "sample": index, "event": self.result["compared"], "signal": signal,
            "expected": expected, "actual": actual,
        })

    def _fifo(self, row: dict) -> dict | None:
        reset, level = self.info["reset"].split(":")
        if row[reset] == int(level == "high"):
            self.queue.clear()
            return None
        # Predict both handshakes independently, even after a DUT control error.
        expected = {"in_ready": int(len(self.queue) < self.info["fifo_depth"]),
                    "out_valid": int(bool(self.queue))}
        if self.queue:
            expected["out_data"] = self.queue[0]
            if row["out_ready"]:
                self.queue.popleft()
                self.result["reads"] += 1
        if expected["in_ready"] and row["in_valid"]:
            self.queue.append(row["in_data"])
            self.result["writes"] += 1
        return expected

    def observe(self, index: int, row: dict) -> None:
        if self.result.get("input_mismatch"):
            return
        if self.model == "adder":
            expected = {"y": (row["a"] + row["b"]) % (1 << self.info["outputs"]["y"])}
        elif self.model == "fifo":
            expected = self._fifo(row)
            if expected is None:
                return
        else:
            if "inputs" in self.trace:
                for name, value in self.trace["inputs"][index].items():
                    if row[name] != value:
                        self._difference(index, name, value, row[name])
                        self.result["input_mismatch"] = True
                        return
            if "valid" in self.trace and not row[self.trace["valid"]]:
                return
            event = self.result["compared"]
            if event >= len(self.trace["events"]):
                self._difference(index, "event", "end", "extra")
                return
            expected = self.trace["events"][event]
        for name, value in expected.items():
            if row[name] != value:
                self._difference(index, name, value, row[name])
                break
        self.result["compared"] += 1

    def finish(self) -> dict | None:
        compared = self.result["compared"]
        if (self.model == "trace" and compared < len(self.trace["events"])
                and not self.result.get("input_mismatch")):
            self._difference(self.info["samples"], "event", "present", "missing")
        if diff := self.result.get("first_difference"):
            incomplete = self.result.get("input_mismatch", False)
            self.info["reference_check"] = "incomplete" if incomplete else "failed"
            return {
                "kind": "reference_input" if incomplete else "reference_mismatch",
                "message": (f"Reference {self.model} sample {diff['sample']} event {diff['event']}: "
                            f"{diff['signal']} expected {diff['expected']}, got {diff['actual']}"),
                "first_difference": diff,
            }
        if not compared or (self.model == "fifo" and (self.queue or not self.result["reads"])):
            return {"kind": "reference_incomplete", "message": "No comparisons or FIFO did not drain"}
        self.info["reference_check"] = "passed"
        return None
