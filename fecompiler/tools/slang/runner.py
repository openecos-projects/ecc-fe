"""Slang elaboration step implementation."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fecompiler.resources import tool_command
from fecompiler.tools.fe.base import BaseStep
from fecompiler.data.workspace import WorkspaceStep
from fecompiler.tools.common.process import run_tool, tool_exit_reason, tool_timeout
from fecompiler.tools.common.tool_config import config_list, design_parameter_overrides
from fecompiler.tools.common.rtl_inputs import (
    defines,
    incdirs,
    rtl_files,
    slang_define_args,
    slang_defines,
    slang_incdir_args,
    slang_library_args,
)
from fecompiler.tools.common.rtl_ownership import rtl_ownership_map, rtl_source_ownership
from fecompiler.tools.fe.subflow import update_substep_ok
from fecompiler.tools.slang.subflow import SlangSubFlowEnum, init_slang_subflow
from fecompiler.utility.atomic_write import atomic_write_json
from fecompiler.utility.json import json_read


# ── slang binary location ─────────────────────────────────────────────────────

_MODULE_BLOCK_RE = re.compile(
    r"\bmodule\s+(?P<name>[A-Za-z_][\w$]*)\b(?P<body>.*?)(?:\bendmodule\b|\Z)",
    re.DOTALL | re.MULTILINE,
)
_MODULE_HEADER_RE = re.compile(
    r"^\s*(?:#\s*\((?P<params>.*?)\)\s*)?(?P<ports>\(.*?\))?\s*;",
    re.DOTALL,
)
_INSTANCE_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<type>[A-Za-z_][\w$]*)\s*"
    r"(?:#\s*\([^;]*?\)\s*)?(?P<name>[A-Za-z_][\w$]*)\s*\(",
    re.DOTALL | re.MULTILINE,
)
_DIAGNOSTIC_RE = re.compile(
    r"(?P<source>[^:\n]+):"
    r"(?P<line>\d+)(?::(?P<column>\d+))?:\s*"
    r"(?P<severity>error|warning|note|info):\s*(?P<message>.*)",
    re.IGNORECASE,
)
_DIAGNOSTIC_FALLBACK_RE = re.compile(
    r"(?P<severity>error|warning|note|info):\s*(?P<message>.*)",
    re.IGNORECASE,
)
_SUMMARY_ERRORS_RE = re.compile(r"\b(?P<count>\d+)\s+errors?\b", re.IGNORECASE)
_SUMMARY_WARNINGS_RE = re.compile(r"\b(?P<count>\d+)\s+warnings?\b", re.IGNORECASE)
_UNKNOWN_MODULE_RES = (
    re.compile(r"\bunknown\s+module\s+['\"`]?(?P<module>[A-Za-z_][\w$]*)", re.IGNORECASE),
    re.compile(
        r"\b(?:cannot|could\s+not)\s+(?:find|resolve)\s+(?:definition\s+of\s+)?module\s+"
        r"['\"`]?(?P<module>[A-Za-z_][\w$]*)",
        re.IGNORECASE,
    ),
)
_INSTANCE_KEYWORDS = {
    "always",
    "assign",
    "begin",
    "case",
    "else",
    "end",
    "for",
    "forever",
    "fork",
    "function",
    "generate",
    "if",
    "initial",
    "interface",
    "module",
    "package",
    "primitive",
    "property",
    "repeat",
    "task",
    "while",
}
_SYSTEMVERILOG_PRIMITIVES = {
    "and",
    "buf",
    "bufif0",
    "bufif1",
    "cmos",
    "nand",
    "nmos",
    "nor",
    "not",
    "notif0",
    "notif1",
    "or",
    "pmos",
    "pullup",
    "pulldown",
    "rcmos",
    "rnmos",
    "rpmos",
    "rtran",
    "rtranif0",
    "rtranif1",
    "tran",
    "tranif0",
    "tranif1",
    "xnor",
    "xor",
}


def _slang_cmd() -> str:
    """Return the Resource Manager/PATH-provided slang executable."""
    return tool_command("slang")


def slang_command(workspace: dict[str, Any], top: str, *, simulation: bool = False) -> list[str]:
    """Use the same compilation settings for interface discovery and elaboration."""
    macros = slang_define_args(workspace)
    if simulation:
        # The Verilator simulation does not add lint's SYNTHESIS define.
        macros = [arg for name in ["VERILATOR", *defines(workspace)] for arg in ("-D", name)]
    return [
        _slang_cmd(),
        "--allow-use-before-declare",
        "--timescale", "1ns/1ps",
        *(["--top", top] if top else []),
        "--diag-column",
        "--diag-location",
        "--diag-source",
        *slang_incdir_args(workspace),
        *slang_library_args(workspace),
        *macros,
    ]


# ── SlangElabStep ─────────────────────────────────────────────────────────────

class SlangElabStep(BaseStep):
    """Run slang elaboration check on RTL.

    Sub-steps: elaborate → report
    Success: slang exits successfully and reports no elaboration errors.
    """

    def run(self, step: WorkspaceStep, workspace: dict[str, Any]) -> None:
        init_slang_subflow(step)
        run_info = self._run_elaborate(step, workspace)
        self._write_report(step, workspace, run_info)

    def check_result(self, step: WorkspaceStep) -> bool:
        log_path = Path(step.report["dir"]) / "log.txt"
        summary_path = Path(step.report["dir"]) / "elab_summary.json"
        if not log_path.exists() or not summary_path.exists():
            return False
        summary = json_read(summary_path)
        if not isinstance(summary, dict):
            return False
        try:
            returncode = int(summary.get("returncode", 1))
        except (TypeError, ValueError):
            return False
        content = log_path.read_text(encoding="utf-8", errors="ignore")
        return summary.get("status") == "pass" and returncode == 0 and self._is_elab_log_ok(content)

    def _run_elaborate(
        self,
        step: WorkspaceStep,
        workspace: dict[str, Any],
    ) -> dict[str, Any]:
        files = rtl_files(workspace)
        top       = workspace.get("top_module", "top")
        log_path = Path(step.report["dir"]) / "log.txt"

        parameter_args: list[str] = []
        setting_error = ""
        try:
            for override in design_parameter_overrides(workspace):
                parameter_args.extend(["-G", override])
        except ValueError as error:
            setting_error = str(error)
        cmd = [
            *slang_command(workspace, top),
            *parameter_args,
            *config_list(workspace, "elab_extra_args"),
        ] + files

        log_path.parent.mkdir(parents=True, exist_ok=True)
        timeout = tool_timeout("elab")
        try:
            if setting_error:
                raise OSError(setting_error)
            result = run_tool(
                cmd,
                log_path=log_path,
                timeout=timeout,
                session_dir=Path(step.log["dir"]),
            )
            returncode = result.returncode
            output = result.output.strip()
            if result.timed_out:
                output += f"\nerror: slang did not finish within {timeout:g}s"
            elif not output:
                output = (f"error: slang {tool_exit_reason(returncode)}" if returncode
                          else "Build succeeded: 0 errors, 0 warnings")
        except OSError as exc:
            returncode = 127
            output = f"error: failed to execute slang: {exc}"
        log_path.write_text(output, encoding="utf-8")

        ok = returncode == 0
        update_substep_ok(
            step,
            SlangSubFlowEnum.elaborate.value,
            ok,
            info={
                "top_module": top,
                "rtl_files": len(files),
                "returncode": returncode,
            },
        )
        return {
            "command": cmd,
            "returncode": returncode,
            "rtl_files": files,
            "top_module": top,
            "log_path": str(log_path),
        }

    def _write_report(
        self,
        step: WorkspaceStep,
        workspace: dict[str, Any],
        run_info: dict[str, Any],
    ) -> None:
        log_path = Path(step.report["dir"]) / "log.txt"
        content = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        summary_path = Path(step.report["dir"]) / "elab_summary.json"
        elab_summary = build_elab_summary(
            workspace,
            run_info,
            content,
            summary_path=summary_path,
        )
        atomic_write_json(summary_path, elab_summary)
        ok = elab_summary["status"] == "pass" and self._is_elab_log_ok(content)

        atomic_write_json(step.report["step"], {
            "elaborate": "pass" if ok else "fail",
            "report":    str(log_path),
            "summary":   str(summary_path),
            "errors":    elab_summary["summary"]["errors"],
            "warnings":  elab_summary["summary"]["warnings"],
            "modules":   elab_summary["summary"]["modules"],
            "unresolved_modules": elab_summary["summary"]["unresolved_modules"],
        })
        update_substep_ok(
            step,
            SlangSubFlowEnum.report.value,
            True,
            info={
                "summary": str(summary_path),
                "errors": elab_summary["summary"]["errors"],
                "warnings": elab_summary["summary"]["warnings"],
                "modules": elab_summary["summary"]["modules"],
                "unresolved_modules": elab_summary["summary"]["unresolved_modules"],
            },
        )

    @staticmethod
    def _is_elab_log_ok(content: str) -> bool:
        text = content.lower()
        if "error:" not in text:
            return True
        return re.search(r"\b0\s+errors\b", text) is not None


def build_elab_summary(
    workspace: dict[str, Any],
    run_info: dict[str, Any],
    log_content: str,
    *,
    summary_path: Path,
) -> dict[str, Any]:
    """Build an ELAB summary with compiler diagnostics as the authoritative result."""
    files = [str(path) for path in run_info.get("rtl_files", [])]
    structure = scan_rtl_structure(files)
    diagnostics = parse_slang_diagnostics(log_content)
    ownership_by_path = rtl_ownership_map(workspace)
    for diagnostic in diagnostics:
        source = diagnostic.get("source")
        if source and not Path(source).is_absolute() and Path(source).is_file():
            diagnostic["source"] = str(Path(source).resolve())
        diagnostic["ownership"] = rtl_source_ownership(
            workspace,
            str(diagnostic.get("source", "")),
            ownership_by_path,
        )
    for module in structure["modules"]:
        module["ownership"] = rtl_source_ownership(
            workspace,
            str(module.get("path", "")),
            ownership_by_path,
        )
    errors = _diagnostic_count(log_content, diagnostics, "error")
    warnings = _diagnostic_count(log_content, diagnostics, "warning")
    status = "pass" if int(run_info.get("returncode", 1)) == 0 and errors == 0 else "fail"
    top_module = str(run_info.get("top_module") or workspace.get("top_module") or "top")
    unresolved_modules = compiler_unresolved_modules(diagnostics, annotate=True)
    source_top_found = top_module in {str(item.get("module")) for item in structure["modules"]}
    top_found = status == "pass" or source_top_found

    return {
        "schema_version": 2,
        "path": str(summary_path),
        "tool": "slang",
        "status": status,
        "returncode": int(run_info.get("returncode", 1)),
        "top_module": top_module,
        "command": [str(part) for part in run_info.get("command", [])],
        "inputs": {
            "rtl_files": files,
            "rtl_file_count": len(files),
            "incdirs": incdirs(workspace),
            "defines": slang_defines(workspace),
        },
        "summary": {
            "status": status,
            "errors": errors,
            "warnings": warnings,
            "rtl_files": len(files),
            "modules": len(structure["modules"]),
            "referenced_modules": len(structure["referenced_modules"]),
            "unresolved_modules": len(unresolved_modules),
            "heuristic_unresolved_candidates": len(structure["unresolved_modules"]),
            "top_module": top_module,
            "top_found": top_found,
            "module_inventory_source": "source_scan",
            "module_inventory_authoritative": False,
            "elaboration_mode": "full",
        },
        "compiler": {
            "source": "slang",
            "authoritative": True,
            "elaboration_mode": "full",
            "unresolved_modules": unresolved_modules,
        },
        "diagnostics": diagnostics,
        "modules": structure["modules"],
        "referenced_modules": structure["referenced_modules"],
        "unresolved_modules": unresolved_modules,
        "heuristic_unresolved_candidates": structure["unresolved_modules"],
        "inventory": {
            "source": "source_scan",
            "authoritative": False,
            "note": "Module inventory is informational; Slang diagnostics determine elaboration readiness.",
        },
        "reports": {
            "log": str(run_info.get("log_path", "")),
            "summary": str(summary_path),
        },
    }


def compiler_unresolved_modules(diagnostics: list[dict[str, Any]], *, annotate: bool = False) -> list[str]:
    """Extract only module names explicitly reported unresolved by Slang."""
    unresolved: set[str] = set()
    for diagnostic in diagnostics:
        if str(diagnostic.get("severity", "")).lower() != "error":
            continue
        message = str(diagnostic.get("message", ""))
        for pattern in _UNKNOWN_MODULE_RES:
            match = pattern.search(message)
            if match is not None:
                unresolved.add(match.group("module"))
                if annotate:
                    diagnostic["unresolved_module"] = match.group("module")
                break
    return sorted(unresolved)


def scan_rtl_structure(files: list[str]) -> dict[str, Any]:
    """Collect a lightweight module / instance inventory from RTL sources."""
    module_by_name: dict[str, dict[str, Any]] = {}
    referenced: set[str] = set()

    for raw_path in files:
        path = Path(raw_path)
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        stripped = _strip_comments(content)
        for block in _MODULE_BLOCK_RE.finditer(stripped):
            name = block.group("name")
            body = block.group("body") or ""
            header_info = _split_module_header(body)
            module = module_by_name.setdefault(
                name,
                {
                    "module": name,
                    "path": str(path),
                    "line": _line_number(stripped, block.start()),
                    "ports": _count_ports(header_info, body),
                    "parameters": _count_parameters(header_info, body),
                    "instances": 0,
                    "instantiates": [],
                },
            )
            instantiates = _module_instantiates(body)
            module["instances"] = len(instantiates)
            module["instantiates"] = sorted(set(instantiates))
            referenced.update(instantiates)

    defined = set(module_by_name)
    unresolved = sorted(
        item
        for item in referenced
        if item not in defined
        and item not in _SYSTEMVERILOG_PRIMITIVES
        and item.lower() not in _INSTANCE_KEYWORDS
    )
    modules = sorted(
        module_by_name.values(),
        key=lambda item: (-int(item.get("instances", 0)), str(item.get("module", ""))),
    )
    return {
        "modules": modules,
        "referenced_modules": sorted(referenced),
        "unresolved_modules": unresolved,
    }


def parse_slang_diagnostics(content: str) -> list[dict[str, Any]]:
    """Parse Slang log diagnostics into clickable records."""
    diagnostics: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int, int, str]] = set()
    for line in content.splitlines():
        text = line.strip()
        if not text:
            continue
        diagnostic = _parse_slang_diagnostic_line(text)
        if not diagnostic:
            continue
        key = (
            diagnostic["severity"],
            str(diagnostic.get("source", "")),
            int(diagnostic.get("line", 0) or 0),
            int(diagnostic.get("column", 0) or 0),
            diagnostic["message"],
        )
        if key in seen:
            continue
        seen.add(key)
        diagnostics.append(diagnostic)
    return diagnostics


def _parse_slang_diagnostic_line(line: str) -> dict[str, Any] | None:
    match = _DIAGNOSTIC_RE.match(line)
    if match:
        severity = _normalize_diagnostic_severity(match.group("severity"))
        return {
            "severity": severity,
            "message": match.group("message").strip(),
            "source": match.group("source").strip(),
            "line": int(match.group("line") or 0),
            "column": int(match.group("column") or 1),
        }

    fallback = _DIAGNOSTIC_FALLBACK_RE.match(line)
    if not fallback:
        return None
    severity = _normalize_diagnostic_severity(fallback.group("severity"))
    return {
        "severity": severity,
        "message": fallback.group("message").strip(),
        "source": "",
        "line": 0,
        "column": 0,
    }


def _normalize_diagnostic_severity(value: str) -> str:
    lowered = value.lower()
    if lowered == "warning":
        return "warning"
    if lowered == "error":
        return "error"
    return "info"


def _diagnostic_count(
    content: str,
    diagnostics: list[dict[str, Any]],
    severity: str,
) -> int:
    pattern = _SUMMARY_ERRORS_RE if severity == "error" else _SUMMARY_WARNINGS_RE
    matches = [int(match.group("count")) for match in pattern.finditer(content)]
    if matches:
        return matches[-1]
    return len([item for item in diagnostics if item.get("severity") == severity])


def _strip_comments(content: str) -> str:
    without_block = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), content, flags=re.DOTALL)
    return re.sub(r"//.*", "", without_block)


def _line_number(content: str, offset: int) -> int:
    return content.count("\n", 0, offset) + 1


def _split_module_header(module_body: str) -> dict[str, str]:
    match = _MODULE_HEADER_RE.search(module_body)
    if not match:
        return {"header": "", "params": "", "ports": "", "body": module_body}
    return {
        "header": match.group(0) or "",
        "params": match.group("params") or "",
        "ports": match.group("ports") or "",
        "body": module_body[match.end():],
    }


def _count_parameters(header_info: dict[str, str], module_body: str) -> int:
    header_params = _split_declaration_items(header_info.get("params", ""))
    body = header_info.get("body", module_body)
    body_params = re.findall(r"\b(?:parameter|localparam)\b\s+([^;]+);", body, flags=re.DOTALL)
    count = len(header_params)
    for declaration in body_params:
        count += len(_split_declaration_items(declaration))
    return count


def _count_ports(header_info: dict[str, str], module_body: str) -> int:
    header_ports = _split_declaration_items(_strip_wrapping_parens(header_info.get("ports", "")))
    if header_ports:
        return len(header_ports)
    body = header_info.get("body", module_body)
    declarations = re.findall(
        r"\b(?:input|output|inout|ref)\b\s+([^;]+);",
        body,
        flags=re.DOTALL,
    )
    count = 0
    for declaration in declarations:
        count += len(_split_declaration_items(declaration))
    return count


def _strip_wrapping_parens(value: str) -> str:
    text = value.strip()
    if text.startswith("(") and text.endswith(")"):
        return text[1:-1]
    return text


def _split_declaration_items(text: str) -> list[str]:
    if not text.strip():
        return []
    items: list[str] = []
    for chunk in _split_top_level_commas(text):
        name = _declaration_name(chunk)
        if name:
            items.append(name)
    return items


def _split_top_level_commas(text: str) -> list[str]:
    items: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char in "([{":
            depth += 1
        elif char in ")]}" and depth > 0:
            depth -= 1
        elif char == "," and depth == 0:
            items.append(text[start:index])
            start = index + 1
    items.append(text[start:])
    return items


def _declaration_name(chunk: str) -> str:
    text = re.sub(r"=.*$", "", chunk.strip(), flags=re.DOTALL).strip()
    text = re.sub(r"\[[^\]]+\]", " ", text)
    tokens = re.findall(r"[A-Za-z_][\w$]*", text)
    keywords = {
        "input",
        "output",
        "inout",
        "ref",
        "wire",
        "reg",
        "logic",
        "signed",
        "unsigned",
        "tri",
        "parameter",
        "localparam",
        "integer",
        "int",
        "longint",
        "shortint",
        "bit",
    }
    names = [token for token in tokens if token not in keywords]
    return names[-1] if names else ""


def _module_instantiates(module_body: str) -> list[str]:
    candidates: list[str] = []
    for match in _INSTANCE_RE.finditer(module_body):
        module_type = match.group("type")
        instance_name = match.group("name")
        if module_type.lower() in _INSTANCE_KEYWORDS:
            continue
        if module_type in {"logic", "wire", "reg", "assign"}:
            continue
        if instance_name in {"if", "for", "while"}:
            continue
        candidates.append(module_type)
    return candidates
