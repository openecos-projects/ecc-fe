"""Supplement Clockcross paths with structural evidence from the same Yosys netlist."""

from __future__ import annotations

from collections import defaultdict

from fecompiler.tools.review.clock_constraints import ClockDeclarations
from fecompiler.tools.review.netlist_graph import _bit_names, _source_location_from_attrs


def _clock(cell: dict) -> tuple[int, str]:
    return cell["connections"]["CLK"][0], cell["parameters"]["CLK_POLARITY"][-1]


def _input_bits(module: dict) -> set[int]:
    return {
        bit for port in module.get("ports", {}).values() if port["direction"] == "input"
        for bit in port["bits"]
    }


def _input_edges(module: dict) -> dict[int, tuple[int, str, dict]]:
    """Find registered input edge detectors by bit identity, independent of RTL names."""
    inputs = _input_bits(module)
    inverted = {}
    gates = {}
    registers = {}
    for cell in module.get("cells", {}).values():
        kind = cell["type"]
        ports = cell["connections"]
        if kind in {"$not", "$logic_not"} and len(ports["A"]) == len(ports["Y"]) == 1:
            inverted[ports["Y"][0]] = ports["A"][0]
        elif kind in {"$and", "$logic_and"} and len(ports["A"]) == len(ports["B"]) == len(ports["Y"]) == 1:
            gates[ports["Y"][0]] = cell
        elif kind in {"$dff", "$adff", "$aldff"} and len(ports["Q"]) == 1:
            if kind == "$aldff" and ports["AD"][0] not in ("0", "1"):
                continue
            registers[ports["Q"][0]] = cell

    edges = {}
    for q, reg in registers.items():
        gate = gates.get(reg["connections"]["D"][0])
        if not gate:
            continue
        a = gate["connections"]["A"][0]
        b = gate["connections"]["B"][0]
        for positive, negative in ((a, b), (b, a)):
            bottom = inverted.get(negative)
            if bottom is None:
                continue
            for current, previous, edge in ((positive, bottom, "rising"), (bottom, positive, "falling")):
                delay = registers.get(previous)
                if current not in inputs or not delay or delay["connections"]["D"] != [current]:
                    continue
                if _clock(delay) == _clock(reg):
                    edges[q] = (current, edge, gate)
    return edges


def pulse_issues(module: dict, reports: tuple[dict, ...], clocks: ClockDeclarations | None) -> list[dict]:
    """A level synchronizer can miss a pulse between destination samples."""
    paths = {
        (row["from"], row["to"], row["from_domain"], row["to_domain"])
        for report in reports for row in report.get("crossings", [])
        if row.get("status") == "synchronized" and row.get("bits") == 1
        and isinstance(row.get("from"), str) and isinstance(row.get("to"), str)
    }
    if not paths:
        return []
    edges = _input_edges(module)
    if not edges:
        return []
    names = _bit_names(module)
    periods = clocks.periods if clocks and clocks.complete else {}
    issues = []
    for source, target, src_clock, dst_clock in sorted(paths):
        bits = module.get("netnames", {}).get(source, {}).get("bits", [])
        if len(bits) != 1 or bits[0] not in edges:
            continue
        src_period = periods.get(src_clock)
        dst_period = periods.get(dst_clock)
        if src_period and dst_period and src_period > dst_period:
            continue
        pin, edge, gate = edges[bits[0]]
        signal = names.get(pin, str(pin))
        timing = (
            f"Source period {src_period:g}, destination period {dst_period:g}."
            if src_period and dst_period else "Check the source and destination periods."
        )
        issues.append({
            "origin": "ecc_fe_cdc", "category": "cdc", "severity": "warning",
            "title": f"CDC-PULSE-WIDTH {source} -> {target}",
            "detail": (
                f"The {edge} edge of {signal} produces a one-cycle pulse in {src_clock}. "
                f"The level synchronizer in {dst_clock} may miss the event. {timing}"
            ),
            "recommendation": "Check the required event rate and use pulse stretching or a handshake if needed.",
            "evidence": {
                "rule": "CDC-PULSE-WIDTH", "net": source, "endpoint": target, "input": signal, "edge": edge,
                "from_domain": src_clock, "to_domain": dst_clock,
                "source_period": src_period, "destination_period": dst_period,
            },
            **_source_location_from_attrs(gate.get("attributes")),
        })
    return issues


def _reset_registers(module: dict) -> dict:
    """Group reset consumers by sampling edge, async reset net and polarity."""
    groups = defaultdict(dict)
    for cell in module.get("cells", {}).values():
        kind = cell["type"]
        if kind not in {"$aldff", "$aldffe", "$adff", "$adffe"}:
            continue
        ports = cell["connections"]
        params = cell["parameters"]
        if kind in {"$aldff", "$aldffe"}:
            pin = "ALOAD"
            values = ports["AD"]
        else:
            pin = "ARST"
            # Yosys parameter strings are MSB first, connection vectors are LSB first.
            values = params["ARST_VALUE"][::-1]
        if not all(value in ("0", "1") for value in values):
            continue
        reset = ports[pin][0]
        polarity = params[pin + "_POLARITY"][-1]
        group = groups[_clock(cell), reset, polarity]
        for q, d, value in zip(ports["Q"], ports["D"], values):
            group[q] = (d, value, cell)
    return groups


def _release_chain(group: dict, tail: int, active: str) -> set[int]:
    """Trace an unconditional shift of the inactive constant into reset stages."""
    stages = set()
    bit = tail
    while bit in group and bit not in stages:
        d, value, cell = group[bit]
        if value != active or cell["type"] not in {"$aldff", "$adff"}:
            return set()
        stages.add(bit)
        bit = d
    if len(stages) >= 2 and bit == ("1" if active == "0" else "0"):
        return stages
    return set()


def _release_name(module: dict, names: dict, bit: int) -> str:
    name = names.get(bit, str(bit))
    net = module.get("netnames", {}).get(name, {})
    bits = net.get("bits", [])
    if len(bits) < 2:
        return name
    index = bits.index(bit)
    if net.get("upto"):
        index = len(bits) - 1 - index
    return f"{name}[{index + net.get('offset', 0)}]"


def reset_bypass_issues(module: dict) -> list[dict]:
    """Report raw reset consumers alongside an actual same-edge release chain."""
    groups = _reset_registers(module)
    if not groups:
        return []
    inputs = _input_bits(module)
    names = _bit_names(module)
    issues = []
    for (clock, reset, _), group in groups.items():
        if reset not in inputs:
            continue
        stages = set()
        tails = []
        # The chain can change polarity. Its reset value must assert the
        # downstream pin, and the constant shifted in must deassert that pin.
        for q, (_, release_active, _) in group.items():
            if (clock, q, release_active) not in groups:
                continue
            chain = _release_chain(group, q, release_active)
            if chain:
                stages.update(chain)
                tails.append(_release_name(module, names, q))
        if not tails or len(stages) == len(group):
            continue
        raw = names.get(reset, str(reset))
        clk = names.get(clock[0], str(clock[0]))
        reported = set()
        for q, (_, _, cell) in group.items():
            endpoint = names.get(q, str(q))
            if q in stages or endpoint in reported:
                continue
            reported.add(endpoint)
            issues.append({
                "origin": "ecc_fe_rdc", "category": "rdc", "severity": "warning",
                "title": f"RDC-RESET-BYPASS {raw} -> {endpoint}",
                "detail": (
                    f"{endpoint} uses raw asynchronous reset {raw} on {clk}. "
                    f"Other registers on the same edge use synchronized release via {', '.join(tails)}."
                ),
                "recommendation": "Verify reset intent and recovery/removal timing for this register.",
                "evidence": {
                    "rule": "RDC-RESET-BYPASS", "net": raw, "endpoint": endpoint,
                    "clock": clk, "release_nets": sorted(tails),
                },
                **_source_location_from_attrs(cell.get("attributes")),
            })
    return issues
