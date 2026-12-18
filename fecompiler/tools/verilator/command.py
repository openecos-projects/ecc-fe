"""Locate the Verilator executable; shared by the lint and sim steps."""

from __future__ import annotations

from fecompiler.resources import tool_command


def verilator_cmd() -> str:
    """Return the Resource Manager/PATH-provided verilator executable."""
    return tool_command("verilator")
