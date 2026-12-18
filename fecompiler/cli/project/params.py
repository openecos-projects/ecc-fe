from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ParameterSchema:
    param: str
    parameter_key: str
    value_type: str
    default: object
    applies: str
    description: str
    choices: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    advanced: bool = False

    @property
    def group(self) -> str:
        return self.param.partition(".")[0]


DEFAULT_RTL_BUDDY_CDC = True

PARAMETERS = (
    ParameterSchema(
        "design.frequency_mhz",
        "Frequency max [MHz]",
        "float",
        100.0,
        "review,sim",
        "Target clock frequency in MHz.",
        minimum=0.000001,
        maximum=10000.0,
    ),
    ParameterSchema(
        "design.parameters",
        "design_parameters",
        "string_list",
        [],
        "review,elab,lint,sim",
        "Top-level parameter overrides as a JSON array of NAME=value.",
        advanced=True,
    ),
    ParameterSchema(
        "design.sdc",
        "design_sdc",
        "string",
        "",
        "",
        "Timing constraints (SDC) of the design; handed off with it, not read by the flow.",
    ),
    ParameterSchema(
        "review.liberty",
        "review_liberty",
        "string",
        "",
        "review",
        "Liberty file or pdk:<filename.lib> in installed PDKs for optional Yosys and ABC mapping.",
        advanced=True,
    ),
    ParameterSchema(
        "review.equivalence",
        "review_equivalence",
        "boolean",
        False,
        "review",
        "Require EQY to prove RTL and mapped netlist equivalence using review.liberty.",
        advanced=True,
    ),
    ParameterSchema(
        "review.timing",
        "review_timing",
        "boolean",
        False,
        "review",
        "Require OpenSTA setup and hold checks with review.liberty and single-clock review.sdc.",
        advanced=True,
    ),
    ParameterSchema(
        "review.timing_corners",
        "review_timing_corners",
        "string_list",
        [],
        "review",
        "Additional Liberty files to check independently on the same netlist when review.timing is enabled.",
        advanced=True,
    ),
    ParameterSchema(
        "review.power",
        "review_power",
        "boolean",
        False,
        "review",
        "Require a pre-layout OpenSTA power estimate with review.liberty and single-clock review.sdc.",
        advanced=True,
    ),
    ParameterSchema(
        "review.power_vcd",
        "review_power_vcd",
        "string",
        "",
        "review",
        "Optional VCD waveform for review.power. Otherwise use OpenSTA default activity.",
        advanced=True,
    ),
    ParameterSchema(
        "review.power_scope",
        "review_power_scope",
        "string",
        "",
        "review",
        "Slash-separated design scope in review.power_vcd, e.g. tb/dut.",
        advanced=True,
    ),
    ParameterSchema(
        "review.waivers",
        "review_waivers",
        "waiver_list",
        [],
        "review",
        "Reviewed exceptions as a JSON array of objects with fingerprint and reason.",
        advanced=True,
    ),
    ParameterSchema(
        "review.sdc",
        "review_sdc",
        "string",
        "",
        "review",
        "Optional crossing and early timing constraints. Review also checks distinct clock domains conservatively.",
        advanced=True,
    ),
    ParameterSchema(
        "review.rtl_buddy_cdc",
        "review_rtl_buddy_cdc",
        "boolean",
        DEFAULT_RTL_BUDDY_CDC,
        "review",
        "Automatically run rtl-buddy-cdc when available with review.sdc. Findings are advisory.",
        advanced=True,
    ),
    ParameterSchema(
        "review.sync_groups",
        "review_sync_groups",
        "string_list",
        [],
        "review",
        'Confirmed related SDC clock names per group, e.g. ["A,B"]. Explicit asynchronous constraints still apply.',
        advanced=True,
    ),
    ParameterSchema(
        "elab.extra_args",
        "elab_extra_args",
        "string_list",
        [],
        "elab",
        "Additional slang arguments as a JSON string array.",
        advanced=True,
    ),
    ParameterSchema(
        "lint.profile",
        "lint_profile",
        "string",
        "all",
        "lint",
        "Warning set: all (every lint and style warning) or basic (Verilator's defaults).",
        choices=("all", "basic"),
    ),
    ParameterSchema(
        "lint.rules_off",
        "lint_rules_off",
        "string_list",
        [],
        "lint",
        "Verilator rules to turn off, as a JSON array such as [\"UNUSEDSIGNAL\"].",
    ),
    ParameterSchema(
        "lint.waiver_files",
        "lint_waivers",
        "string_list",
        [],
        "lint",
        "Verilator waiver (.vlt) files as a JSON array of paths.",
    ),
    ParameterSchema(
        "lint.baseline",
        "lint_baseline",
        "string",
        "",
        "lint",
        "Baseline file; lint fails on warnings of your own code that it does not list.",
    ),
    ParameterSchema(
        "lint.extra_args",
        "lint_extra_args",
        "string_list",
        [],
        "lint",
        "Additional Verilator lint arguments as a JSON string array.",
        advanced=True,
    ),
    ParameterSchema(
        "testbench.stimulus", "testbench_stimulus", "string", "off", "sim",
        "Generate a testbench for plain RTL or a ready/valid FIFO. Comparison is optional.",
        choices=("off", "auto", "fifo"),
    ),
    ParameterSchema(
        "testbench.reference", "testbench_reference", "string", "off", "sim",
        "Require generated samples to match an unsigned adder, a non-bypass FIFO or a JSON trace.",
        choices=("off", "adder", "fifo", "trace"),
    ),
    ParameterSchema(
        "testbench.gate", "testbench_gate", "boolean", False, "sim",
        "Compare the generated stimulus trace against a synthesized zero-delay Yosys netlist.",
    ),
    ParameterSchema(
        "testbench.expected", "testbench_expected", "string", "", "sim",
        "Independent JSON expectations for testbench.reference=trace.",
    ),
    ParameterSchema(
        "testbench.reset", "testbench_reset", "string", "", "sim",
        "Reset input and active level for generated stimulus, e.g. rst_n:low or reset:high.",
    ),
    ParameterSchema(
        "testbench.edge", "testbench_edge", "string", "auto", "sim",
        "Active clock edge for generated stimulus. Auto requires an unambiguous direct edge.",
        choices=("auto", "posedge", "negedge"),
    ),
    ParameterSchema(
        "testbench.seed", "testbench_seed", "integer", 1, "sim",
        "Random seed for generated stimulus.", minimum=0, maximum=2147483647,
    ),
    ParameterSchema(
        "testbench.rounds", "testbench_rounds", "integer", 1, "sim",
        "Maximum generated stimulus rounds. Multiple rounds enable coverage feedback.",
        minimum=1, maximum=32,
    ),
    ParameterSchema(
        "testbench.samples", "testbench_samples", "integer", 256, "sim",
        "Sample budget for plain RTL or random phase length for a FIFO.",
        minimum=1, maximum=65536,
    ),
    ParameterSchema(
        "testbench.fifo_depth", "testbench_fifo_depth", "integer", 0, "sim",
        "Declared ready/valid FIFO depth for generated stimulus. Zero means unspecified.",
        minimum=0, maximum=4096,
    ),
    ParameterSchema(
        "testbench.strict",
        "testbench_strict",
        "boolean",
        False,
        "sim",
        "Require positive simulation evidence, matching design parameters and formal properties.",
    ),
    ParameterSchema(
        "testbench.required",
        "testbench_required",
        "string_list",
        [],
        "sim",
        "Required RTL case names, including individual expanded seeds, as a JSON array.",
    ),
    ParameterSchema(
        "testbench.case_jobs",
        "testbench_case_jobs",
        "integer",
        1,
        "sim",
        "Maximum concurrent RTL simulations and formal tasks after compilation.",
        minimum=1,
        maximum=256,
    ),
    ParameterSchema(
        "testbench.case",
        "testbench_case",
        "string",
        "",
        "sim",
        "Run one named RTL case for diagnosis. A selection is incomplete for handoff.",
    ),
    ParameterSchema(
        "testbench.coverage_plan",
        "testbench_coverage_plan",
        "string",
        "",
        "sim",
        "JSON file of required RTL functional coverage points and minimum hit counts.",
    ),
    ParameterSchema(
        "testbench.suite",
        "testbench_suite",
        "string",
        "",
        "sim",
        "JSON file listing SystemVerilog (Verilator or four_state Icarus), cocotb and SymbiYosys jobs.",
    ),
    ParameterSchema(
        "testbench.top",
        "testbench_top",
        "string",
        "",
        "sim",
        "Top module of the testbench; setting it adds the sim step to an RTL design.",
    ),
    ParameterSchema(
        "testbench.files",
        "testbench_files",
        "string_list",
        [],
        "sim",
        "Testbench source files as a JSON array of paths; not part of the design.",
    ),
    ParameterSchema(
        "testbench.pass_pattern",
        "testbench_pass_pattern",
        "string",
        "",
        "sim",
        "Regular expression the simulation output must match to pass.",
    ),
    ParameterSchema(
        "testbench.fail_pattern",
        "testbench_fail_pattern",
        "string",
        # Not set: the step applies its default rule. The rule is not this
        # parameter's default value, so that an empty value stays valid in
        # the projects that recorded one.
        "",
        "sim",
        "Regular expression that fails the simulation when its output matches. "
        "Not set: a line that opens with FAIL, FAILED or ERROR in capitals, or "
        "an error Verilator reports. `none` switches it off.",
    ),
    ParameterSchema(
        "testbench.plusargs",
        "testbench_plusargs",
        "string_list",
        [],
        "sim",
        "Arguments passed to the simulation, as a JSON array such as [\"+seed=1\"].",
    ),
    ParameterSchema(
        "testbench.extra_args",
        "testbench_extra_args",
        "string_list",
        [],
        "sim",
        "Additional Verilator arguments for building the testbench, as a JSON string array.",
        advanced=True,
    ),
    ParameterSchema(
        "testbench.coverage",
        "testbench_coverage",
        "boolean",
        False,
        "sim",
        "Collect line and toggle coverage of the design while the testbench runs.",
    ),
    ParameterSchema(
        "sim.build_jobs",
        "sim_build_jobs",
        "integer",
        0,
        "sim",
        "Parallel jobs for building the simulation program and the test programs; 0 uses every core.",
        minimum=0,
        maximum=1024,
        advanced=True,
    ),
    ParameterSchema(
        "sim.case_jobs",
        "sim_case_jobs",
        "integer",
        1,
        "sim",
        "Simulation cases run at the same time.",
        minimum=1,
        maximum=256,
    ),
    ParameterSchema(
        "sim.dump_waveform",
        "sim_dump_waveform",
        "boolean",
        True,
        "sim",
        "Write a VCD waveform for every case (CoreMark never does).",
    ),
    ParameterSchema(
        "sim.commit_trace",
        "sim_commit_trace",
        "boolean",
        False,
        "sim",
        "Save an ordered JSON Lines trace of CPU commits for each difftest case.",
    ),
    ParameterSchema(
        "sim.cpu_fetch_ranges",
        "sim_cpu_fetch_ranges",
        "string_list",
        [],
        "sim",
        "CPU instruction fetch ranges at the SoC socket, inclusive START-END. Empty means unknown.",
        advanced=True,
    ),
    ParameterSchema(
        "sim.cpu_data_ranges",
        "sim_cpu_data_ranges",
        "string_list",
        [],
        "sim",
        "CPU data access ranges for linked data and stack, inclusive START-END. Empty means unknown.",
        advanced=True,
    ),
    ParameterSchema(
        "sim.coverage",
        "sim_coverage",
        "boolean",
        False,
        "sim",
        "Collect line and toggle coverage, merged over the cases of the suite.",
    ),
    ParameterSchema(
        "sim.cases",
        "sim_cases",
        "string",
        "smoke",
        "sim",
        "CPU test cases a run simulates: a quick smoke selection, or all of the suite. "
        "A CPU is handed off only after all of them passed.",
        choices=("smoke", "all"),
    ),
    ParameterSchema(
        "sim.history_limit",
        "sim_history_limit",
        "integer",
        20,
        "sim",
        "Number of earlier simulation runs kept under report/runs.",
        minimum=1,
        maximum=100000,
        advanced=True,
    ),
    ParameterSchema(
        "sim.compile_preset",
        "sim_compile_preset",
        "string",
        "balanced",
        "sim",
        "Simulation program compiler preset.",
        choices=("debug", "balanced", "speed", "size", "custom"),
    ),
    ParameterSchema(
        "sim.compile_opt_level",
        "sim_compile_opt_level",
        "string",
        "-O2",
        "sim",
        "Compiler optimization level for simulation programs.",
        choices=("-O0", "-O1", "-O2", "-O3", "-Os", "-Og"),
        advanced=True,
    ),
    ParameterSchema(
        "sim.compile_march",
        "sim_compile_march",
        "string",
        "rv32im_zicsr",
        "sim",
        "RISC-V ISA string used to compile simulation programs.",
        advanced=True,
    ),
    ParameterSchema(
        "sim.compile_mabi",
        "sim_compile_mabi",
        "string",
        "ilp32",
        "sim",
        "RISC-V ABI used to compile simulation programs.",
        choices=("ilp32", "ilp32e", "ilp32f", "ilp32d"),
        advanced=True,
    ),
    ParameterSchema(
        "sim.compile_extra_cflags",
        "sim_compile_extra_cflags",
        "string_list",
        [],
        "sim",
        "Additional compiler flags as a JSON string array.",
        advanced=True,
    ),
    ParameterSchema(
        "sim.coremark_iterations",
        "sim_coremark_iterations",
        "integer",
        1,
        "sim",
        "CoreMark iteration count.",
        minimum=1,
        maximum=1_000_000_000,
        advanced=True,
    ),
    ParameterSchema(
        "sim.coremark_total_data_size",
        "sim_coremark_total_data_size",
        "integer",
        2000,
        "sim",
        "CoreMark total data size in bytes.",
        minimum=1,
        maximum=1_000_000_000,
        advanced=True,
    ),
    ParameterSchema(
        "sim.coremark_max_cycles",
        "sim_coremark_max_cycles",
        "integer",
        200_000_000,
        "sim",
        "Maximum simulation cycles for CoreMark.",
        minimum=1,
        maximum=1_000_000_000_000,
        advanced=True,
    ),
    ParameterSchema(
        "sim.coremark_has_float",
        "sim_coremark_has_float",
        "boolean",
        True,
        "sim",
        "Whether the CoreMark port has floating-point support.",
        advanced=True,
    ),
    ParameterSchema(
        "sim.coremark_use_difftest",
        "sim_coremark_use_difftest",
        "boolean",
        False,
        "sim",
        "Enable reference-model comparison for CoreMark.",
        advanced=True,
    ),
)

_BY_NAME = {schema.param: schema for schema in PARAMETERS}


def lookup_parameter(name: str) -> ParameterSchema | None:
    return _BY_NAME.get(name.strip())


def parse_cli_value(raw: str, schema: ParameterSchema) -> object:
    value: object
    if schema.value_type == "string":
        value = raw.strip()
        if not value:
            raise ValueError("value must not be empty")
    elif schema.value_type == "integer":
        try:
            value = int(raw, 10)
        except ValueError as error:
            raise ValueError("expected an integer") from error
    elif schema.value_type == "float":
        try:
            value = float(raw)
        except ValueError as error:
            raise ValueError("expected a floating-point number") from error
    elif schema.value_type == "boolean":
        normalized = raw.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            value = True
        elif normalized in {"0", "false", "no", "off"}:
            value = False
        else:
            raise ValueError("expected true or false")
    elif schema.value_type in {"string_list", "waiver_list"}:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as error:
            kind = "waiver" if schema.value_type == "waiver_list" else "string"
            raise ValueError(f"expected a JSON {kind} array") from error
    else:
        raise ValueError(f"unsupported parameter type: {schema.value_type}")
    validate_value(value, schema)
    return value


def parse_cli_overrides(
    values: tuple[str, ...],
) -> tuple[dict[str, object], list[str]]:
    overrides: dict[str, object] = {}
    errors: list[str] = []
    for assignment in values:
        key, separator, raw = assignment.partition("=")
        key = key.strip()
        if not separator or not key:
            errors.append(f"expected key=value: {assignment}")
            continue
        schema = lookup_parameter(key)
        if schema is None:
            errors.append(f"unknown parameter: {key}")
            continue
        if schema.param in overrides:
            errors.append(f"duplicate --set parameter: {schema.param}. Supply each key once.")
            continue
        # A generated replay must be able to restore an absent optional input
        # even if a project default has been added since the original run.
        if raw == "" and schema.param in {"testbench.reset", "testbench.expected", "testbench.fail_pattern"}:
            overrides[schema.param] = schema.default
            continue
        try:
            overrides[schema.param] = parse_cli_value(raw, schema)
        except ValueError as error:
            errors.append(f"invalid {schema.param}: {error}")
    return overrides, errors


def validate_value(value: object, schema: ParameterSchema) -> None:
    if schema.value_type == "string":
        # Empty is a value only for a setting whose default is "not set".
        valid_type = isinstance(value, str) and (
            bool(value.strip()) or schema.default == ""
        )
    elif schema.value_type == "integer":
        valid_type = isinstance(value, int) and not isinstance(value, bool)
    elif schema.value_type == "float":
        valid_type = (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    elif schema.value_type == "boolean":
        valid_type = isinstance(value, bool)
    elif schema.value_type == "waiver_list":
        from fecompiler.tools.review.analyzer import review_waivers

        _, invalid = review_waivers(value)
        if invalid:
            raise ValueError(invalid[0]["reason"])
        valid_type = True
    elif schema.value_type == "string_list":
        valid_type = isinstance(value, list) and all(
            isinstance(item, str) for item in value
        )
    else:
        valid_type = False
    if not valid_type:
        raise ValueError(f"expected {schema.value_type}")
    if schema.param == "design.parameters" and isinstance(value, list):
        from fecompiler.tools.common.tool_config import validate_design_parameters

        validate_design_parameters(value)
    if schema.param in {"sim.cpu_fetch_ranges", "sim.cpu_data_ranges"}:
        from fecompiler.tools.verilator.memory import parse_ranges

        parse_ranges(value, schema.param)
    if schema.param == "testbench.required" and isinstance(value, list):
        names = [name.strip() for name in value]
        if not all(names) or len(names) != len(set(names)):
            raise ValueError("expected unique, non-empty required case names")
    if value == "" and schema.default == "":
        return
    if schema.choices and value not in schema.choices:
        raise ValueError(f"expected one of: {', '.join(schema.choices)}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if schema.minimum is not None and value < schema.minimum:
            raise ValueError(f"value must be at least {schema.minimum:g}")
        if schema.maximum is not None and value > schema.maximum:
            raise ValueError(f"value must be at most {schema.maximum:g}")


def effective_default(parameters: dict[str, Any], schema: ParameterSchema) -> object:
    raw = parameters.get(schema.parameter_key)
    if raw is None or raw == "":
        return schema.default
    try:
        return normalize_stored_value(raw, schema)
    except (TypeError, ValueError):
        return schema.default


def normalize_stored_value(value: object, schema: ParameterSchema) -> object:
    if schema.value_type == "integer" and isinstance(value, str):
        value = int(value, 10)
    elif schema.value_type == "float" and isinstance(value, str):
        value = float(value)
    elif schema.value_type == "boolean" and isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            value = True
        elif normalized in {"0", "false", "no", "off"}:
            value = False
    validate_value(value, schema)
    return float(value) if schema.value_type == "float" else value


def parameter_records(
    parameters: dict[str, Any],
    *,
    defaults: dict[str, object] | None = None,
    overrides: dict[str, object] | None = None,
    step: str | None = None,
) -> list[dict[str, object]]:
    configured_defaults = defaults or {}
    configured_overrides = overrides or {}
    selected_step = (step or "").strip().lower()
    records: list[dict[str, object]] = []
    for schema in PARAMETERS:
        if selected_step and selected_step not in {
            schema.group,
            *(item.strip() for item in schema.applies.split(",")),
        }:
            continue
        default = configured_defaults.get(
            schema.param, effective_default(parameters, schema)
        )
        if schema.param in configured_overrides:
            value = configured_overrides[schema.param]
            source = "ecc-fe.toml"
        elif parameters.get(schema.parameter_key) in (None, ""):
            # A sparse snapshot cannot inherit a later edit to the project baseline.
            value = schema.default
            source = "workspace" if value != default else "default"
        else:
            try:
                value = normalize_stored_value(parameters[schema.parameter_key], schema)
            except (TypeError, ValueError):
                value = parameters[schema.parameter_key]
            source = "workspace" if value != default else "default"
        records.append(
            {
                "kind": "param",
                "param": schema.param,
                "group": schema.group,
                "value": value,
                "default": default,
                "source": source,
                "type": schema.value_type,
                "applies": schema.applies,
                "maps_to": f"home/parameters.json:{schema.parameter_key}",
                "description": schema.description,
                "choices": list(schema.choices),
                "minimum": schema.minimum,
                "maximum": schema.maximum,
                "advanced": schema.advanced,
            }
        )
    return records


def run_parameter_records(
    parameters: dict[str, Any],
    *,
    defaults: dict[str, object] | None = None,
    cli_overrides: dict[str, object] | None = None,
    step: str | None = None,
) -> list[dict[str, object]]:
    """Describe the parameters one project run was created with.

    The values are the run's own ``home/parameters.json``. A value that differs
    from the baseline has source ``cli`` when it was given with ``run --set``
    and ``run`` otherwise; the project's current ``[params]`` plays no part.
    """
    given = cli_overrides or {}
    records = parameter_records(parameters, defaults=defaults, overrides=None, step=step)
    for record in records:
        if record["param"] in given:
            record["source"] = "cli"
        elif record["source"] == "workspace":
            record["source"] = "run"
    return records

