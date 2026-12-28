"""Inspect the elaborated interface before creating a generic RTL project."""

from __future__ import annotations

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fecompiler.tools.common.filelist import read_complete_filelist
from fecompiler.tools.common.process import run_tool, tool_timeout
from fecompiler.tools.common.rtl_inputs import write_generated_rtl_filelist
from fecompiler.tools.common.sv_module import is_simple_sv_identifier
from fecompiler.tools.common.tool_config import config_text
from fecompiler.tools.slang.runner import slang_command

_CLOCK = re.compile(r"(?:^|_)(?:[ah]?clk|clock)\d*(?:_i|_in)?$", re.I)
_RESET = re.compile(r"(?:^|_)(?:a?rst|a?reset)(?:_?n|_?b)?(?:_|$)", re.I)
_DIRECTIONS = {"In": "input", "Out": "output", "InOut": "inout", "Ref": "ref"}


class DiscoveryError(ValueError):
    def __init__(self, code: str, message: str, field: str = "rtl"):
        super().__init__(message)
        self.code = code
        self.field = field


def discover_rtl(
    rtl: tuple[str, ...], filelist: str | None, top: str, clock: str | None
) -> dict[str, Any]:
    """Resolve sources exactly as for a generic project, without creating one."""
    if top and not is_simple_sv_identifier(top):
        raise DiscoveryError("invalid_top", "Use a simple module name with --top.", "top")
    with TemporaryDirectory(prefix="ecc-fe-discovery-") as scratch:
        path = Path(filelist) if filelist else write_generated_rtl_filelist(
            Path(scratch) / "sources.f", list(rtl), enable_difftest=False
        )
        parsed = read_complete_filelist(path)
        if not parsed.sources:
            raise DiscoveryError("no_rtl_sources", "Provide a .v or .sv design source.")
        if parsed.missing_incdirs or parsed.unsupported:
            problems = [str(p) for p in parsed.missing_incdirs] + list(parsed.unsupported)
            raise DiscoveryError(
                "invalid_filelist", "Missing directories or unsupported entries: "
                + ", ".join(problems), "filelist",
            )
        return _inspect(
            Path(scratch), slang_command({"input_filelist": str(parsed.path)}, top),
            [str(source) for source in parsed.sources], top, clock,
        )


def simulation_interface(
    workspace: dict[str, Any], top: str, clock: str | None, sources: list[str], overrides: list[str],
) -> dict[str, Any]:
    """Re-elaborate the actual simulation source set, including parameter overrides."""
    command = slang_command(workspace, top, simulation=True)
    if (int(config_text(workspace, "testbench_rounds", "1")) > 1
            and config_text(workspace, "testbench_stimulus") == "auto"):
        command.append("--ast-json-source-info")
    for item in overrides:
        command.extend(["-G", item])
    with TemporaryDirectory(prefix="ecc-fe-stimulus-") as scratch:
        return _inspect(Path(scratch), command, sources, top, clock, simulation=True)


def _inspect(
    scratch: Path, command: list[str], sources: list[str], top: str, clock: str | None,
    *, simulation: bool = False, ports_only: bool = False,
) -> dict[str, Any]:
    ast = scratch / "design.json"
    command = [*command, "--ast-json", str(ast), "--ast-json-detailed-types", *sources]
    try:
        timeout = tool_timeout("elab")
        if ports_only:
            result = run_tool(command, cwd=scratch, timeout=min(timeout or 15, 15))
        else:
            result = run_tool(command, timeout=timeout)
    except OSError as error:
        raise DiscoveryError(
            "slang_unavailable", f"Cannot start Slang ({error}). Check ECOS_SLANG or use --kind rtl --top without --auto."
        ) from error
    if result.timed_out:
        raise DiscoveryError("discovery_timeout", "Slang timed out during RTL discovery.")
    if result.returncode:
        if ports_only:
            raise DiscoveryError(
                "discovery_failed", "Slang could not elaborate the selected top. Check RTL inputs and parameters."
            )
        raise DiscoveryError("discovery_failed", f"Slang could not elaborate the design: {result.output.strip()}")
    return read_interface(ast, top, clock, simulation=simulation, ports_only=ports_only)


def read_interface(
    ast: Path, top: str, clock: str | None, *, simulation: bool = False,
    verify_clock: bool = False, ports_only: bool = False,
) -> dict[str, Any]:
    """Read a detailed Slang AST from discovery or standalone elaboration."""
    try:
        # Slang includes all nested instances. Bound the in-memory JSON decode.
        if ast.stat().st_size > 128 * 1024 * 1024:
            raise DiscoveryError(
                "discovery_too_large", "Slang AST exceeds 128 MiB. Use --kind rtl --top without --auto."
            )
        return _interface(json.loads(ast.read_bytes()), top, clock, simulation=simulation,
                          verify_clock=verify_clock, ports_only=ports_only)
    except DiscoveryError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise DiscoveryError("invalid_slang_ast", f"Cannot read Slang design JSON: {error}") from error


def _aliases(tree: dict[str, Any]) -> dict[str, Any]:
    """Slang refers to typedefs by address, even with detailed type output."""
    aliases = {}
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("kind") == "TypeAlias":
                aliases[str(node["addr"])] = node["target"]
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return aliases


def _width(dtype: dict[str, Any] | str, aliases: dict | None = None) -> int | None:
    if isinstance(dtype, str):
        target = (aliases or {}).get(dtype.partition(" ")[0])
        return _width(target, aliases) if target else None
    if aliases is not None and dtype["kind"] == "PackedStructType":
        fields = [_width(field["type"], aliases) for field in dtype["members"]]
        return sum(fields) if fields and all(fields) else None
    if dtype["kind"] == "ScalarType":
        return 1
    if dtype["kind"] == "PredefinedIntegerType":
        return {"byte": 8, "shortint": 16, "int": 32, "integer": 32, "longint": 64, "time": 64}.get(dtype["name"])
    if dtype["kind"] == "PackedArrayType":
        bounds = re.fullmatch(r"\[(-?\d+):(-?\d+)\]", dtype["range"])
        element = _width(dtype["elementType"], aliases)
        if bounds and element:
            return (abs(int(bounds[1]) - int(bounds[2])) + 1) * element
    return None


def _event_controls(statement: dict):
    """Slang wraps the event in a Block (sometimes also a List) for always begin ... end."""
    if "timing" in statement:
        yield statement
    elif statement.get("kind") == "Block":
        yield from _event_controls(statement["body"])
    elif statement.get("kind") == "List":
        for item in statement["list"]:
            yield from _event_controls(item)


def _reset_guard(statement: dict) -> str | None:
    """Recognize the signal tested first in a clock + asynchronous reset process."""
    while statement.get("kind") in ("Block", "List"):
        if statement["kind"] == "Block":
            statement = statement["body"]
        else:
            if not statement["list"]:
                return None
            statement = statement["list"][0]
    conditions = statement.get("conditions", [])
    if statement.get("kind") != "Conditional" or len(conditions) != 1:
        return None
    expr = conditions[0].get("expr", {})
    if expr.get("kind") == "BinaryOp" and expr["op"] in ("Equality", "Inequality"):
        left, right = expr["left"], expr["right"]
        if "constant" not in left and "constant" not in right:
            return None
        expr = right if "constant" in left else left
    while expr.get("kind") == "Conversion" or (
        expr.get("kind") == "UnaryOp" and expr["op"] in ("LogicalNot", "BitwiseNot")
    ):
        expr = expr["operand"]
    return expr["symbol"] if expr.get("kind") == "NamedValue" else None


def _edge_inputs(
    members: list[dict[str, Any]], *, simulation: bool, aliases: dict | None = None,
) -> dict[str, set[tuple[str, str]]]:
    """Trace edge controls through scalar connections, aliases and inversions."""
    # Slang can emit an instance body once and reference it by address elsewhere.
    # Summarize each body by formal port name, then bind each instance separately.
    bodies: dict[str, dict] = {}
    # Keep the role per use. A signal can reset one instance and clock another.
    summaries: dict[str, dict[str, set[tuple[str, str]]]] = {}

    def active(items: list[dict]):
        for item in items:
            if item.get("isUninstantiated"):
                continue
            if item["kind"] in ("GenerateBlock", "GenerateBlockArray", "InstanceArray"):
                yield from active(item.get("members", []))
            else:
                yield item

    def index(items: list[dict]) -> None:
        for item in active(items):
            if item["kind"] == "Instance" and isinstance(item["body"], dict):
                body = item["body"]
                bodies[str(body["addr"])] = body
                index(body.get("members", []))

    def collect(items: list[dict]) -> dict[str, set[tuple[str, str]]]:
        names = {
            p["internalSymbol"]: p["name"] for p in items
            if p["kind"] == "Port" and p["direction"] == "In" and p.get("internalSymbol")
            and _width(p["type"], aliases) == 1
        }
        # Net declarations are continuous connections. A variable initializer
        # runs only once and must never be treated as a wire alias.
        drivers: dict[str, dict] = {}
        for member in active(items):
            if member["kind"] == "Net" and "initializer" in member:
                symbol = f"{member['addr']} {member['name']}"
                source = member["initializer"]
            elif member["kind"] == "ContinuousAssign":
                assignment = member["assignment"]
                if assignment["left"]["kind"] != "NamedValue":
                    continue
                symbol = assignment["left"]["symbol"]
                source = assignment["right"]
            else:
                continue
            drivers[symbol] = source if symbol not in drivers else {}

        edges: dict[str, set[tuple[str, str]]] = {}

        def bind(expr: dict, uses: set[tuple[str, str]]) -> None:
            seen = set()
            origin = expr.get("symbol", "").partition(" ")[2] or expr.get("kind", "unconnected port")
            while expr:
                if expr.get("type") and _width(expr["type"], aliases) != 1:
                    break
                if expr["kind"] == "Conversion":
                    expr = expr["operand"]
                    continue
                if expr["kind"] == "UnaryOp" and expr["op"] in ("LogicalNot", "BitwiseNot"):
                    uses = {("posedge" if edge == "negedge" else "negedge", role) for edge, role in uses}
                    expr = expr["operand"]
                    continue
                if expr["kind"] != "NamedValue" or expr["symbol"] in seen:
                    break
                symbol = expr["symbol"]
                seen.add(symbol)
                if symbol in names and symbol not in drivers:
                    edges.setdefault(names[symbol], set()).update(uses)
                    return
                expr = drivers.get(symbol, {})
            if simulation:
                raise DiscoveryError(
                    "unresolved_edge",
                    f"Cannot trace clock or reset edge on {origin} to a single input. "
                    "Supply a testbench for gated, generated or unresolved edges.", "clock",
                )

        for member in active(items):
            if member["kind"] == "ProceduralBlock":
                for statement in _event_controls(member["body"]):
                    timing = statement["timing"]
                    events = [e for e in timing.get("events", [timing]) if e.get("edge") in ("PosEdge", "NegEdge")]
                    guard = _reset_guard(statement.get("stmt", {})) if len(events) == 2 else None
                    if not any(guard == e["expr"].get("symbol") for e in events):
                        guard = None
                    for event in events:
                        expr = event["expr"]
                        role = "clock" if len(events) == 1 else "unknown"
                        if guard:
                            role = "reset" if expr.get("symbol") == guard else "clock"
                        bind(expr, {(event["edge"].lower(), role)})
            elif member["kind"] == "Instance":
                body = member["body"]
                key = str(body["addr"]) if isinstance(body, dict) else body.partition(" ")[0]
                if key not in summaries:
                    summaries[key] = collect(bodies[key].get("members", []))
                for connection in member.get("connections", []):
                    child = summaries[key].get(connection["port"]["name"])
                    if child:
                        bind(connection.get("expr", {}), child)
        return edges

    index(members)
    return collect(members)


def _branch_targets(members: list[dict]) -> list[dict]:
    """Hints for top-level if (input == constant), using symbol identity, not spelling."""
    names = {
        p["internalSymbol"]: p["name"] for p in members
        if p["kind"] == "Port" and p["direction"] == "In" and p.get("internalSymbol")
    }
    pending = [p["body"] for p in members if p["kind"] == "ProceduralBlock"]
    targets = []
    while pending and len(targets) < 256:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        pending.extend(value for key, value in node.items() if key != "type" and isinstance(value, (dict, list)))
        if node.get("kind") != "Conditional" or not node.get("source_file_start"):
            continue
        conditions = node.get("conditions", [])
        if len(conditions) != 1:
            continue
        expr = conditions[0].get("expr", {})
        if expr.get("kind") != "BinaryOp" or expr.get("op") != "Equality":
            continue
        lhs, rhs = expr["left"], expr["right"]
        for port, constant in ((lhs, rhs), (rhs, lhs)):
            name = names.get(port.get("symbol"))
            literal = re.fullmatch(r"(?:\d+'s?d)?(\d{1,1234})", str(constant.get("constant")))
            if name and port["kind"] == "NamedValue" and literal:
                targets.append({
                    "file": str(Path(node["source_file_start"]).resolve()),
                    "line": str(node["source_line_start"]), "input": name, "value": int(literal[1]),
                })
    return targets


def _interface(
    tree: dict[str, Any], top: str, clock: str | None, *, simulation: bool = False,
    verify_clock: bool = False, ports_only: bool = False,
) -> dict[str, Any]:
    roots = [m for m in tree["design"]["members"] if m["kind"] == "Instance"]
    if not roots:
        raise DiscoveryError("top_module_not_found", "No top-level instance. Check the sources and --top.", "top")
    if len(roots) > 1:
        names = ", ".join(sorted(m["name"] for m in roots))
        raise DiscoveryError("top_module_ambiguous", f"Multiple roots ({names}). Select a module with --top.", "top")
    root = roots[0]
    if (top and top != root["name"]) or not is_simple_sv_identifier(root["name"]):
        raise DiscoveryError("invalid_top", "Cannot resolve a simple top module name.", "top")
    # Slang omits the members key for an empty module.
    members = root["body"].get("members", [])
    ports = []
    aliases = _aliases(tree) if ports_only else None
    parameters = {}
    for member in members:
        if member["kind"] == "Port":
            ports.append({
                "name": member["name"], "direction": _DIRECTIONS[member["direction"]],
                "width": _width(member["type"], aliases),
            })
        elif member["kind"] == "InterfacePort":
            ports.append({"name": member["name"], "direction": "interface", "width": None})
        elif member["kind"] == "Parameter" and not member["isLocal"]:
            parameters[member["name"]] = member["value"]

    if ports_only:
        # The editor lets the user correct a missing or misspelled clock. Multiple
        # actual clock domains, however, cannot be described by its one clock field.
        if any(not isinstance(p["width"], int) or not 1 <= p["width"] <= 2**53 - 1
               or not isinstance(p["name"], str) or not p["name"]
               or p["direction"] not in ("input", "output", "inout") for p in ports):
            raise DiscoveryError("unknown_port", "Cannot determine every top-level port direction and width.")
        uses = _edge_inputs(members, simulation=False, aliases=aliases)
        domains = sorted(name for name, edges in uses.items() if any(role == "clock" for _, role in edges))
        if len(domains) > 1:
            raise DiscoveryError(
                "multiple_clocks", f"Multiple clocks detected: {', '.join(domains)}. Use custom SDC constraints."
            )
        return {"ports": ports}

    inputs = [p["name"] for p in ports if p["direction"] == "input" and p["width"] == 1]
    uncertain = [
        p["name"] for p in ports
        if p["direction"] == "input" and p["width"] != 1 and _CLOCK.search(p["name"])
    ]
    if not clock and uncertain:
        raise DiscoveryError(
            "clock_width_unknown",
            f"Cannot use {', '.join(uncertain)} as a one-bit clock. "
            "Expose a scalar clock and select it with --clock, or specify --kind rtl --top without --auto.",
            "clock",
        )
    uses = _edge_inputs(members, simulation=simulation or (verify_clock and not clock))
    edges = {name: {edge for edge, _ in events} for name, events in uses.items()}
    clocks = {name for name, events in uses.items() if any(role == "clock" for _, role in events)}
    async_resets = {name for name, events in uses.items() if any(role == "reset" for _, role in events)} - clocks
    resets = [name for name in inputs if name not in clocks and (name in async_resets or _RESET.search(name))]
    candidates = [
        name for name in inputs
        if name not in resets and (name in edges or _CLOCK.search(name))
    ]
    if clock and clock not in inputs:
        raise DiscoveryError("clock_port_not_found", f"--clock must name a one-bit input of {root['name']}.", "clock")
    if verify_clock:
        triggered = sorted(set(edges) - set(resets))
        if clock in async_resets or (clock and triggered and clock not in triggered):
            raise DiscoveryError(
                "clock_port_mismatch",
                f"Clock {clock} does not match edge-sensitive inputs ({', '.join(triggered)}). Check --clock.",
                "clock",
            )
        if not clock and (edges or candidates):
            signals = sorted(set(edges).union(candidates))
            raise DiscoveryError(
                "clock_port_unknown",
                f"Cannot confirm a clockless design ({', '.join(signals)}). Specify --clock.", "clock",
            )
    if not clock and len(candidates) > 1:
        raise DiscoveryError(
            "clock_port_ambiguous", f"Possible clocks ({', '.join(candidates)}). Select one with --clock.", "clock"
        )
    if not clock and candidates and not _CLOCK.search(candidates[0]):
        raise DiscoveryError(
            "clock_port_unknown",
            f"Edge-sensitive input {candidates[0]} may be a clock. Confirm with --clock.",
            "clock",
        )
    selected = clock or next(iter(candidates), None)
    return {
        "kind": "rtl_interface",
        "top": root["name"],
        "top_source": "explicit" if top else "slang",
        "ports": ports,
        "parameters": parameters,
        "clock": selected,
        "clock_source": "explicit" if clock else "inferred" if selected else "undetected",
        "clock_candidates": candidates,
        "reset_candidates": resets,
        **({
            "edges": {name: sorted(values) for name, values in edges.items()},
            "branch_targets": _branch_targets(members) if "source_file" in root else [],
        } if simulation else {}),
    }
