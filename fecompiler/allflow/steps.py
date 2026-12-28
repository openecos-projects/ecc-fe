"""The registry of frontend flow steps.

Each :class:`StepDefinition` is the single description of one step: which tool
runs it, where its directory lives, which handler executes it, and what makes
its result stale. Flow profiles, the engine, provenance, and the CLI all read
this registry instead of keeping their own tables of step names.

Adding a step means adding one definition here, listing it in the profiles
that run it (``allflow/profile.py``), and giving it a QoR builder
(``analysis/qor/<step>.py``, listed in ``analysis/qor/store.py``).

This module imports nothing from the rest of the package, so every layer can
depend on it; handlers are imported only when a step is about to run.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Final

EQY_TOOLS = ("sby", "yosys-abc", "yosys-witness")
PROGRAM_TOOLS = ("riscv-gcc", "riscv-ld", "riscv-objdump", "riscv-objcopy", "hexdump")


def builds_programs(settings: dict[str, Any]) -> bool:
    return any(settings.get(key) for key in ("sim_build_all_programs", "sim_program_names", "sim_program_sources"))


@dataclass(frozen=True, slots=True)
class StepDefinition:
    name: str
    tool: str
    # "package.module:ClassName" of the BaseStep subclass that runs the step.
    handler: str
    # File below the step's report/ directory that QoR analysis reads.
    qor_report: str
    # Workspace parameters whose change makes a successful result stale.
    config_fields: tuple[str, ...] = ()
    # Parameters naming files (one path or a list) whose content is tracked too.
    config_files: tuple[str, ...] = ()
    # Of those, the ones naming SystemVerilog sources: the files they
    # `include are tracked as well.
    config_files_with_includes: tuple[str, ...] = ()
    # Every parameter whose name starts with one of these is tracked as well.
    config_prefixes: tuple[str, ...] = ()
    # Parameters under those prefixes that change how the step runs, not what
    # it produces; changing them leaves a result valid.
    config_untracked: tuple[str, ...] = ()
    # Runner sources, relative to the package root, hashed into the provenance.
    source_files: tuple[str, ...] = ()
    # External programs whose identity is part of the provenance.
    executables: tuple[str, ...] = ()
    # Environment checks `ecc-fe doctor --step <name>` performs.
    doctor_checks: tuple[str, ...] = ()
    # True for the one step that produces the prepared inputs later steps read.
    prepares_inputs: bool = False

    @property
    def directory_name(self) -> str:
        return step_directory_name(self.name, self.tool)

    def directory(self, workspace_dir: str | Path) -> Path:
        return Path(workspace_dir) / self.directory_name

    def _uses_gate_sim(self, settings: dict[str, Any]) -> bool:
        return self.name == "sim" and str(settings.get("testbench_gate", "")).lower() in {
            "true", "1", "yes", "on",
        }

    def sources_for(self, settings: dict[str, Any]) -> tuple[str, ...]:
        if self._uses_gate_sim(settings):
            return (*self.source_files, "tools/verilator/gate.py",
                    "tools/review/probe_script.py", "tools/review/yosys_env.py")
        return self.source_files

    def executables_for(self, settings: dict[str, Any]) -> tuple[str, ...]:
        """Track optional tools only for steps configured to use them."""
        if self.name == "sim" and settings.get("testbench_suite:tools"):
            return tuple(settings["testbench_suite:tools"])
        if self._uses_gate_sim(settings):
            return ("slang", "yosys", "iverilog", "vvp", *self.executables)
        if self.name == "sim" and settings.get("testbench_stimulus") in ("auto", "fifo"):
            return ("slang", *self.executables)
        if self.name == "sim" and builds_programs(settings):
            return (*self.executables, *PROGRAM_TOOLS)
        if self.name == "review":
            disabled = set()
            if not settings.get("review_sdc") or str(settings.get("review_rtl_buddy_cdc", True)).lower() != "true":
                disabled.add("rtl-buddy-cdc")
            if not any(str(settings.get(key)).lower() == "true" for key in ("review_timing", "review_power")):
                disabled.add("sta")
            if str(settings.get("review_equivalence")).lower() != "true":
                disabled.update(("eqy", "make", *EQY_TOOLS))
            return tuple(name for name in self.executables if name not in disabled)
        return self.executables

    def create_handler(self) -> Any:
        module_name, _, attribute = self.handler.partition(":")
        return getattr(import_module(module_name), attribute)()


def step_directory_name(name: str, tool: str) -> str:
    """Return the directory name of a step inside a workspace."""
    return f"{name}_{tool}"


_DEFINITIONS: Final[tuple[StepDefinition, ...]] = (
    StepDefinition(
        name="prepare",
        tool="fe",
        handler="fecompiler.tools.prepare.runner:PrepareStep",
        qor_report="prepare.rpt",
        config_fields=(
            "top_module",
            "cpu_wrapper_id",
            "cpu_wrapper_contract",
            "cpu_socket_contract",
            "cpu_wrapper_top",
            "required_cpu_top_module",
            "required_cpu_top_ports",
            "required_cpu_top_port_contract",
            "cpu_reset_vector",
            "soc_cpu_reset_vector",
            "soc_wrapper_id",
            "soc_wrapper_contract",
            "soc_wrapper_top",
        ),
        source_files=("tools/prepare/runner.py",),
        prepares_inputs=True,
    ),
    StepDefinition(
        name="review",
        tool="fe",
        handler="fecompiler.tools.review.runner:RtlReviewStep",
        qor_report="rtl_review.json",
        config_fields=(
            "review_waivers", "review_sdc", "review_sync_groups", "review_rtl_buddy_cdc",
            "review_liberty", "review_equivalence", "review_timing", "review_timing_corners",
            "review_power", "review_power_vcd", "review_power_scope", "design_parameters",
            "Frequency max [MHz]", "frequency_max",
        ),
        config_files=("review_sdc", "review_liberty", "review_timing_corners", "review_power_vcd"),
        source_files=(
            "tools/review/runner.py",
            "tools/review/mapping.py",
            "tools/review/equivalence.py",
            "tools/review/timing.py",
            "tools/review/power.py",
            "tools/common/tool_config.py",
            "tools/review/analyzer.py",
            "tools/review/crossings.py",
            "tools/review/clock_constraints.py",
            "tools/review/crossing_patterns.py",
            "tools/review/rtl_buddy.py",
            "tools/review/inputs.py",
            "tools/review/structural_probe.py",
            "tools/review/probe_common.py",
            "tools/review/yosys_env.py",
            "tools/review/probe_inputs.py",
            "tools/review/probe_script.py",
            "tools/review/netlist_graph.py",
            "tools/review/probe_diagnostics.py",
            "tools/review/probe_risks.py",
        ),
        executables=("yosys", "clockcross", "rtl-buddy-cdc", "eqy", "make", *EQY_TOOLS, "sta"),
        doctor_checks=("yosys", "clockcross", "rtl-buddy-cdc"),
    ),
    StepDefinition(
        name="elab",
        tool="slang",
        handler="fecompiler.tools.slang.runner:SlangElabStep",
        qor_report="elab_summary.json",
        config_fields=("top_module", "design_parameters", "elab_extra_args"),
        source_files=("tools/slang/runner.py",),
        executables=("slang",),
        doctor_checks=("slang",),
    ),
    StepDefinition(
        name="lint",
        tool="verilator",
        handler="fecompiler.tools.verilator.lint:VerilatorLintStep",
        qor_report="lint_summary.json",
        config_fields=(
            "top_module",
            "design_parameters",
            "lint_profile",
            "lint_rules_off",
            "lint_extra_args",
            "lint_baseline",
            "lint_waivers",
        ),
        config_files=("lint_baseline", "lint_waivers"),
        source_files=("tools/verilator/lint.py", "tools/verilator/command.py"),
        executables=("verilator",),
        doctor_checks=("verilator",),
    ),
    StepDefinition(
        name="sim",
        tool="verilator",
        handler="fecompiler.tools.verilator.sim:SimStep",
        qor_report="cases.json",
        config_fields=(
            "testbench",
            "design_parameters",
            "frequency_max",
            "Frequency max [MHz]",
            "cpu_supports_difftest",
            "soc_supports_difftest",
            "soc_harness_id",
            "soc_wrapper_id",
        ),
        config_files=("testbench_files", "testbench_suite", "testbench_coverage_plan", "testbench_expected"),
        config_files_with_includes=("testbench_files",),
        config_prefixes=("sim_", "testbench_"),
        config_untracked=(
            "sim_build_jobs",
            "sim_case_jobs",
            "testbench_case_jobs",
            "sim_history_limit",
            "sim_reuse_binary",
        ),
        source_files=(
            "tools/verilator/sim.py",
            "tools/verilator/subflow.py",
            "tools/verilator/runner.py",
            "tools/verilator/sim_settings.py",
            "tools/verilator/riscv.py",
            "tools/verilator/memory.py",
            "catalog/capabilities.py",
            "catalog/registry.py",
            "catalog/compatibility.py",
            "catalog/schema.py",
            "tools/verilator/programs.py",
            "tools/verilator/cases.py",
            "tools/verilator/coremark.py",
            "tools/verilator/regression.py",
            "tools/verilator/parallel.py",
            "tools/verilator/build_stamp.py",
            "tools/verilator/build_tools.py",
            "tools/verilator/program_build.py",
            "tools/verilator/testbench.py",
            "tools/verilator/stimulus.py",
            "tools/verilator/scoreboard.py",
            "tools/verilator/feedback.py",
            "tools/slang/discovery.py",
            "tools/slang/runner.py",
            "tools/common/verification_suite.py",
            "tools/verilator/formal.py",
            "tools/verilator/four_state.py",
            "tools/verilator/verification.py",
            "tools/verilator/coverage.py",
            "tools/verilator/functional.py",
            "tools/verilator/cocotb_sim.py",
            "tools/verilator/cocotb_runner.py",
            "tools/verilator/command.py",
        ),
        executables=("verilator",),
        doctor_checks=("verilator", "cxx", "make", "riscv"),
    ),
)

_BY_NAME: Final[dict[str, StepDefinition]] = {
    definition.name: definition for definition in _DEFINITIONS
}
if len(_BY_NAME) != len(_DEFINITIONS):  # pragma: no cover - registry authoring error
    raise RuntimeError("duplicate frontend flow step name")


def step_definitions() -> tuple[StepDefinition, ...]:
    """Return every known step in canonical flow order."""
    return _DEFINITIONS


def step_names() -> tuple[str, ...]:
    return tuple(definition.name for definition in _DEFINITIONS)


def is_step(name: object) -> bool:
    return name in _BY_NAME


def find_step_definition(name: object) -> StepDefinition | None:
    return _BY_NAME.get(name)  # type: ignore[arg-type]


def step_definition(name: str) -> StepDefinition:
    """Return the definition of *name*; ``KeyError`` names the known steps."""
    try:
        return _BY_NAME[name]
    except KeyError:
        known = ", ".join(step_names())
        raise KeyError(f"unknown frontend flow step {name!r}; known steps: {known}") from None


def input_preparation_step() -> StepDefinition:
    """Return the step whose output every later step reads its inputs from."""
    return next(definition for definition in _DEFINITIONS if definition.prepares_inputs)


def step_directory(workspace_dir: str | Path, name: str) -> Path:
    """Return the directory of a registered step inside *workspace_dir*."""
    return step_definition(name).directory(workspace_dir)


def step_directory_suffixes() -> tuple[str, ...]:
    """Return the ``_<tool>`` suffixes that mark step directories in a workspace."""
    return tuple(dict.fromkeys(f"_{definition.tool}" for definition in _DEFINITIONS))


__all__ = [
    "StepDefinition",
    "find_step_definition",
    "input_preparation_step",
    "is_step",
    "step_definition",
    "step_definitions",
    "step_directory",
    "step_directory_name",
    "step_directory_suffixes",
    "step_names",
]
