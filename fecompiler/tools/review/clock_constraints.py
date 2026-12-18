"""Evidence for clock relationships in the original and conservative passes."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

# Only accept literal, single-target declarations. Never evaluate user Tcl.
_NAME = r"[a-zA-Z_][\w.:-]*"
_CLOCK = re.compile(
    rf"create_clock(?: -name ({_NAME}))? -period (\d+(?:\.\d*)?|\.\d+)"
    rf"(?: \[get_ports ({_NAME})\])?"
)
_DIVIDER = re.compile(
    rf"create_generated_clock -name ({_NAME}) -source \[get_ports ({_NAME})\] "
    rf"-divide_by 2 \[get_nets ({_NAME})\]"
)
_LITERAL = rf'(?:({_NAME})|\{{ *({_NAME}) *\}}|"({_NAME})")'
_INPUT_CLOCK = re.compile(rf" -clock (?:{_LITERAL}|\[ *get_clocks {_LITERAL} *\])(?= |$)")


def _commands(text: str) -> Iterator[str]:
    """Split simple command lists only at unquoted, top-level semicolons."""
    for line in text.replace("\\\n", " ").splitlines():
        rest = " ".join(line.split())
        while rest and not rest.startswith("#"):
            command, _, tail = rest.partition(";")
            if (
                "\\" in command or command.count('"') % 2
                or command.count("{") != command.count("}")
                or command.count("[") != command.count("]")
            ):
                yield rest
                break
            if command.strip():
                yield command.strip()
            rest = tail.lstrip()


@dataclass
class ClockDeclarations:
    names: set[str] = field(default_factory=set)
    ports: dict[str, str] = field(default_factory=dict)
    periods: dict[str, float] = field(default_factory=dict)
    dividers: dict[str, tuple[str, str]] = field(default_factory=dict)
    inputs: set[str] = field(default_factory=set)
    complete: bool = True


def read_clocks(sdc: Path) -> ClockDeclarations:
    """Keep literal input references even if other commands prevent automatic grouping."""
    clocks = ClockDeclarations()
    try:
        text = sdc.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ClockDeclarations(complete=False)
    for command in _commands(text):
        if any(char in command for char in ";$\\"):
            clocks.complete = False
        if command.startswith("set_input_delay "):
            match = _INPUT_CLOCK.search(command)
            if match:
                clocks.inputs.add(next(name for name in match.groups() if name))
                if '"' in command[:match.start()] + command[match.end():]:
                    clocks.complete = False
            else:
                clocks.complete = False
        elif '"' in command:
            clocks.complete = False
        elif clock := _CLOCK.fullmatch(command):
            name, period, port = clock.groups()
            name = name or port
            if not name:
                clocks.complete = False
                continue
            if name in clocks.names or port in clocks.ports:
                clocks.complete = False
            clocks.names.add(name)
            duration = float(period)
            if math.isfinite(duration) and duration > 0:
                clocks.periods[name] = duration
            else:
                clocks.complete = False
            if port:
                clocks.ports[port] = name
        elif divider := _DIVIDER.fullmatch(command):
            name, source, target = divider.groups()
            if name in clocks.names or any(net == target for _, net in clocks.dividers.values()):
                clocks.complete = False
            clocks.names.add(name)
            clocks.dividers[name] = (source, target)
        elif not command.startswith(("set_clock_groups ", "set_output_delay ", "set_false_path ")):
            clocks.complete = False
    return clocks


def clock_name_conflicts(module: dict, domains: dict) -> list[str]:
    """Detect an SDC alias that masks a different, directly clocked input."""
    # Clockcross names an unconstrained clock after its net. If an SDC
    # clock already has that name, the report can fold both domains into one.
    driven = {
        bit for cell in module.get("cells", {}).values()
        if cell.get("type") in {
            "$dff", "$dffe", "$adff", "$adffe", "$aldff", "$aldffe",
            "$sdff", "$sdffe", "$sdffce", "$dffsr", "$dffsre",
        }
        for bit in cell["connections"]["CLK"] if isinstance(bit, int)
    }
    ports = {
        name: port["bits"][0] for name, port in module.get("ports", {}).items()
        if port["direction"] == "input" and len(port["bits"]) == 1 and port["bits"][0] in driven
    }
    # An input explicitly represented in a different domain has its own
    # binding and does not use its port name as an inferred domain.
    bound = {net for info in domains.values() for net in info.get("derived_clocks", [])}
    conflicts = []
    for name in sorted((ports.keys() & domains.keys()) - bound):
        for target in domains[name].get("derived_clocks", []):
            if target in ports and ports[target] != ports[name]:
                conflicts.append(
                    f"Clock name '{name}' on '{target}' collides with the inferred clock on input '{name}'. "
                    "Declare both input clocks with distinct names in review.sdc."
                )
    return conflicts


def _divider_sources(module: dict) -> dict[int, int]:
    """Map Q to CLK only for one-bit, unconditional Q <= ~Q registers."""
    inverted = {}
    registers = {}
    for cell in module.get("cells", {}).values():
        if cell.get("type") not in {"$not", "$dff"}:
            continue
        ports = cell.get("connections", {})
        bits = {pin: v[0] for pin, v in ports.items() if len(v) == 1 and isinstance(v[0], int)}
        if cell.get("type") == "$not" and {"A", "Y"} <= bits.keys():
            inverted[bits["Y"]] = bits["A"]
        elif cell.get("type") == "$dff" and {"Q", "D", "CLK"} <= bits.keys():
            registers[bits["Q"]] = (bits["D"], bits["CLK"])
    return {q: clk for q, (d, clk) in registers.items() if inverted.get(d) == q}


def group_dividers(clocks: ClockDeclarations, module: dict, domains: dict, groups: list[list[str]]) -> list[dict]:
    """Narrow only the extra pass. Explicit groups and the original pass take precedence."""
    if len(groups) < 2 or not clocks.complete or not clocks.dividers:
        return []
    singletons = {group[0]: group for group in groups if len(group) == 1}
    for domain in domains:
        if "|" in domain:
            for root in domain.split("|"):
                singletons.pop(root, None)
    sources = _divider_sources(module)
    confirmed = []
    for name, (source, target) in clocks.dividers.items():
        master = clocks.ports.get(source)
        if master not in singletons or name not in singletons:
            continue
        port = module.get("ports", {}).get(source, {})
        bits = module.get("netnames", {}).get(target, {}).get("bits", [])
        if port.get("direction") != "input" or len(bits) != 1 or bits[0] not in sources:
            continue
        if port.get("bits") != [sources[bits[0]]]:
            continue
        # Reject muxed domains and ambiguous or additional clock nets.
        if any(
            clock not in domains or domains[clock].get("derived_clocks") != ([] if clock == net else [net])
            for clock, net in ((master, source), (name, target))
        ):
            continue
        singletons[master].append(name)
        groups.remove(singletons[name])
        confirmed.append({"master": master, "clock": name, "source": source, "target": target})
    return confirmed


def _pairs(report: dict) -> set[tuple[str, str]]:
    return {(row["from_domain"], row["to_domain"]) for row in report.get("crossings", [])}


def constraint_coverage(report: dict, conservative: dict, clocks: ClockDeclarations | None) -> dict:
    """Report relationships observed on paths, including synchronized crossings."""
    original = _pairs(report)
    extra = _pairs(conservative) - original
    active = sorted(name for name in report.get("domains", {}) if name != "<none>")
    inputs = clocks.inputs if clocks else set()
    roots = {root for name in active for root in name.split("|")} | inputs
    undeclared = sorted(roots - clocks.names) if clocks and clocks.complete else []
    notes = [
        note for note in report["notes"]
        if isinstance(note, str) and (
            note.startswith(("clock '", "input pattern '")) or "has several targets" in note
            or "create_clock without" in note or "create_generated_clock without" in note
        )
    ]
    if "<none>" in report.get("domains", {}):
        notes.append("Clockcross reports storage without a resolved clock. Check clock pins and constant drivers.")
        status = "needs_review"
    elif clocks is None:
        status = "inferred" if active else "no_clocks"
    elif notes or extra or undeclared or not clocks.complete:
        status = "needs_review"
    else:
        status = "checked" if active else "no_clocks"
    return {
        "status": status, "active_domains": active, "input_clocks": sorted(inputs),
        "undeclared_domains": undeclared, "clock_warnings": notes,
        "unsupported_syntax": bool(clocks and not clocks.complete),
        "original_pairs": sorted(original), "conservative_only_pairs": sorted(extra),
    }
