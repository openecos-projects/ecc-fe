"""Deterministic provenance fingerprints for frontend flow steps."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fecompiler.allflow.steps import builds_programs, find_step_definition, step_directory
from fecompiler.resources import frontend_repo_root, tool_executable
from fecompiler.tools.common.rtl_inputs import incdirs, rtl_files, workspace_input_fingerprint
from fecompiler.tools.common.sv_includes import included_files
from fecompiler.tools.common.tool_config import config_paths, resolve_config_path, resolve_liberty
from fecompiler.tools.common.tool_identity import executable_identity
from fecompiler.tools.common.verification_suite import read_suite, suite_sources, suite_tools, testbench_includes
from fecompiler.utility.json import json_read


_SCHEMA_VERSION = 1
# What every step's quality records are built with. The step's own QoR
# module (``analysis/qor/<step>.py``) is added to these.
_COMMON_STEP_SOURCE_FILES = (
    "analysis/qor/__init__.py",
    "analysis/qor/common.py",
    "analysis/qor/fingerprint.py",
    "analysis/qor/store.py",
    "analysis/scoring.py",
    "analysis/scoring_policy.json",
    "tools/common/rtl_inputs.py",
    "tools/common/rtl_ownership.py",
    "tools/common/sv_includes.py",
)


def step_qor_source_file(step_name: str) -> str:
    """The module that judges and scores one step, relative to the package."""
    return f"analysis/qor/{step_name}.py"


def build_step_provenance(
    workspace: dict[str, Any],
    step_name: str,
    tool: str,
    upstream: dict[str, Any] | None,
    *,
    source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the current provenance inputs and their deterministic signature.

    *source* is the workspace input fingerprint when the caller already has
    it; it is the same for every step, and computing it reads all RTL.
    """
    parameters = _workspace_parameters(workspace)
    if source is None:
        source = workspace_input_fingerprint(workspace)
    configuration = _step_configuration(workspace, parameters, step_name)
    resources = _resource_versions(parameters)
    tools = _tool_identity(step_name, tool, configuration)
    upstream_identity = {
        "step": str((upstream or {}).get("step", "")),
        "signature": str((upstream or {}).get("signature", "")),
        "output_fingerprint": str((upstream or {}).get("output_fingerprint", "")),
    }
    inputs = {
        "source": source,
        "upstream": upstream_identity,
    }
    if step_name == "sim" and workspace.get("sim_run_args"):
        models = difftest_inputs(workspace)
        if models:
            inputs["difftest_inputs"] = models
    record = {
        "schema_version": _SCHEMA_VERSION,
        "step": step_name,
        "tool": tool,
        "inputs": inputs,
        "configuration": configuration,
        "resources": resources,
        "tools": tools,
        "input_fingerprint": stable_fingerprint(inputs),
        "config_fingerprint": stable_fingerprint(configuration),
        "tool_fingerprint": stable_fingerprint({"resources": resources, "tools": tools}),
    }
    record["signature"] = stable_fingerprint({
        "schema_version": record["schema_version"],
        "step": step_name,
        "input_fingerprint": record["input_fingerprint"],
        "config_fingerprint": record["config_fingerprint"],
        "tool_fingerprint": record["tool_fingerprint"],
    })
    # Optional evidence for handoff and annotation. Keep the original step
    # signature comparable with runs recorded before coverage source tracking.
    if step_name == "sim" and (configuration.get("testbench_coverage") or configuration.get("sim_coverage")):
        record["coverage_sources"] = coverage_sources(workspace)
    if "difftest_inputs" in inputs:
        record["difftest_inputs"] = inputs["difftest_inputs"]
    return record


def matches_step_provenance(recorded: dict[str, Any], expected: dict[str, Any]) -> bool:
    """Verify the saved inputs themselves, including fields read directly by handoff."""
    # Only compare values reproducible before execution. Timing and output hashes
    # are recorded afterwards, and older runs may lack optional coverage sources.
    keys = expected.keys() - {"coverage_sources"}
    if "difftest_inputs" in recorded:
        keys.add("difftest_inputs")

    def fingerprint(record: dict[str, Any]) -> str:
        return stable_fingerprint({key: record[key] for key in keys if key in record})

    return fingerprint(recorded) == fingerprint(expected)


def difftest_inputs(workspace: dict[str, Any]) -> dict[str, Any]:
    """Identify the external reference and the C++ harness actually selected for a CPU run."""
    from fecompiler.tools.verilator.sim_settings import _option_value, _sim_run_args, sim_cpp_sources

    args = _sim_run_args(workspace)
    if "--diff" not in args:
        return {}
    if sum(a == "--ref" or a.startswith("--ref=") for a in args) != 1:
        return {}
    reference = Path(_option_value(args, "--ref"))
    if not reference.is_absolute():
        return {}
    from fecompiler.tools.verilator.riscv import SPIKE_SHA256, soc_driver_manifest

    inputs = {
        "reference_sha256": _file_sha256(reference),
        "harness_sha256": {name: _file_sha256(Path(name)) for name in sim_cpp_sources(workspace)},
    }
    if inputs["reference_sha256"] != SPIKE_SHA256:
        inputs["reference_manifest_sha256"] = _file_sha256(Path(f"{reference.resolve()}.json"))
    manifest = soc_driver_manifest(workspace)
    if manifest is not None:
        inputs["soc_manifest_sha256"] = _file_sha256(manifest)
    return inputs


def output_fingerprint(paths: list[str]) -> str:
    """Fingerprint selected result artifacts without traversing large output trees."""
    digest = hashlib.sha256()
    for raw_path in sorted({str(path) for path in paths if str(path).strip()}):
        path = Path(raw_path).expanduser().resolve()
        digest.update(str(path).encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()


def stable_fingerprint(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _workspace_parameters(workspace: dict[str, Any]) -> dict[str, Any]:
    path = str(workspace.get("parameters_path", "")).strip()
    if not path:
        return {}
    try:
        data = json_read(path)
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _step_configuration(
    workspace: dict[str, Any],
    parameters: dict[str, Any],
    step_name: str,
) -> dict[str, Any]:
    merged = dict(parameters)
    merged.update(workspace)
    definition = find_step_definition(step_name)
    fields: list[Any] = []
    if definition is not None:
        fields.extend(definition.config_fields)
        if definition.config_prefixes:
            fields.extend(
                sorted(
                    key
                    for key in merged
                    if str(key).startswith(definition.config_prefixes)
                    and key not in definition.config_untracked
                )
            )
    configuration = {
        field: _normalize_value(merged.get(field))
        for field in dict.fromkeys(fields)
        if field in merged
    }
    if step_name == "sim" and merged.get("frontend_design_kind") == "cpu_core":
        from fecompiler.catalog.capabilities import supports_difftest
        from fecompiler.catalog.registry import workspace_core

        core = workspace_core(merged)
        configuration["effective_difftest_support"] = supports_difftest(merged)
        configuration["program_entry_offset"] = core.program_entry_offset if core else ""
        configuration["cpu_isa"] = core.isa if core else []
    if step_name == "sim" and builds_programs(merged):
        from fecompiler.tools.verilator.programs import _build_test_script, program_plan

        try:
            sources, selection = program_plan(merged)
            configuration["program_selection"] = selection
            configuration["program_sha256"] = {str(path): _file_sha256(path) for path in sources}
            script = _build_test_script(merged).resolve()
            common = script.parent.parent / "tests/common"
            configuration["program_layout_sha256"] = {
                str(path): _file_sha256(path)
                for path in (script, common / "linker.ld", common / "start.S", common / "soc_bootloader.ld",
                             common / "soc_bootloader.S")
            }
        except (OSError, ValueError) as error:
            configuration["program_selection_error"] = str(error)
    # A setting that names files also depends on what is in them.
    for field in definition.config_files if definition is not None else ():
        if field in {"testbench_suite", "testbench_coverage_plan", "testbench_expected",
                     "review_liberty", "review_sdc", "review_power_vcd"}:
            # A single path may itself start with a bracket.
            name = str(configuration.get(field) or "").strip()
            try:
                resolve = resolve_liberty if field == "review_liberty" else resolve_config_path
                paths = [resolve(merged, name)] if name else []
            except (OSError, ValueError, RuntimeError) as error:
                configuration[f"{field}:error"] = str(error)
                continue
        else:
            paths = config_paths(workspace, field)
        if paths:
            configuration[f"{field}:content"] = {
                str(path): _file_sha256(path) for path in paths
            }
        if paths and field in definition.config_files_with_includes:
            included = testbench_includes(paths, incdirs(workspace))
            if included:
                configuration[f"{field}:includes"] = {
                    str(path): _file_sha256(path) for path in included
                }
    if step_name == "sim" and configuration.get("testbench_suite"):
        try:
            manifest = resolve_config_path(merged, str(configuration["testbench_suite"]).strip())
            suite = read_suite(manifest)
            sources = suite_sources(suite, incdirs(workspace))
            if any(job.get("crossings") for job in suite["formal"]):
                review = step_directory(workspace["directory"], "review") / "report"
                sources.extend(review / name for name in (
                    "rtl_review.json", "clockcross.json", "clockcross_domains.json",
                ))
            configuration["testbench_suite:tools"] = list(suite_tools(suite))
            configuration["testbench_suite:inputs"] = {
                str(path): _file_sha256(path) if path.is_file() else "" for path in sources
            }
        except (OSError, ValueError, RuntimeError) as error:
            # Keep status readable. Execution reports the invalid manifest as a failed case.
            configuration["testbench_suite:error"] = str(error)
    return configuration


def coverage_sources(workspace: dict[str, Any]) -> dict[str, str]:
    """Bind source annotations to design inputs before simulation starts."""
    sources = [Path(path).resolve() for path in rtl_files(workspace)]
    headers = included_files(sources, incdirs(workspace), local_first_only=False)
    return {str(path): _file_sha256(path) for path in [*sources, *headers]}


def _resource_versions(parameters: dict[str, Any]) -> Any:
    versions = parameters.get("resource_versions", {})
    return _normalize_value(versions) if isinstance(versions, (dict, list)) else {}


def _tool_identity(step_name: str, tool: str, configuration: dict[str, Any]) -> dict[str, Any]:
    root = frontend_repo_root()
    definition = find_step_definition(step_name)
    source_files = [
        root / "fecompiler" / relative
        for relative in (
            *(definition.sources_for(configuration) if definition else ()),
            *((step_qor_source_file(step_name),) if definition else ()),
            *_COMMON_STEP_SOURCE_FILES,
        )
    ]
    executables = {}
    for name in definition.executables_for(configuration) if definition else ():
        selected = tool_executable(name)
        if step_name == "sim" and name == "verilator":
            from fecompiler.tools.verilator.build_tools import build_identity

            executables[name] = build_identity(selected)
        else:
            executables[name] = executable_identity(name, selected, mapping=bool(configuration.get("review_liberty")))
    return {
        "runner": tool,
        "runtime_root": str(root),
        "runner_sources": {
            str(path.relative_to(root)): _file_sha256(path)
            for path in source_files
        },
        "executables": executables,
    }


def _file_sha256(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return ""


def _normalize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _normalize_value(item)
            for key, item in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    if isinstance(value, Path):
        return str(value.expanduser().resolve())
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
