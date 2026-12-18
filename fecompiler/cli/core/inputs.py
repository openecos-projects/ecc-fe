from __future__ import annotations

from dataclasses import dataclass

from fecompiler.cli.core.types import OutputMode


@dataclass(frozen=True, slots=True)
class CommandInput:
    workspace: str | None
    output_mode: OutputMode
    project: str | None = None
    run_id: str | None = None


@dataclass(frozen=True, slots=True)
class CheckInput(CommandInput):
    step: str | None = None


@dataclass(frozen=True, slots=True)
class DoctorInput(CommandInput):
    step: str | None = None


@dataclass(frozen=True, slots=True)
class InitInput(CommandInput):
    name: str | None = None
    design: str = ""
    auto: bool = False
    top: str | None = None
    # Clock input of an RTL design's top; None: its only clock-named input,
    # or none.
    clock: str | None = None
    # "cpu", "rtl", or None to infer it from the other options.
    kind: str | None = None
    rtl: tuple[str, ...] = ()
    filelist: str | None = None
    testbench: tuple[str, ...] = ()
    testbench_top: str | None = None
    cpu_filelist: str | None = None
    cpu_top_module: str | None = None
    soc_filelist: str | None = None
    core_id: str | None = None
    soc_harness_id: str | None = None


@dataclass(frozen=True, slots=True)
class RunInput(CommandInput):
    step: str | None = None
    rerun: bool = False
    overwrite: bool = False
    resume: bool = False
    from_step: str | None = None
    to_step: str | None = None
    only: str | None = None
    force: bool = False
    clean: bool = False
    param_set: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StatusInput(CommandInput):
    pass


@dataclass(frozen=True, slots=True)
class LogInput(CommandInput):
    step: str | None = None
    lines: int = 80
    follow: bool = False


@dataclass(frozen=True, slots=True)
class ConfigInput(CommandInput):
    step: str | None = None
    resolved: bool = False


@dataclass(frozen=True, slots=True)
class ResourceListInput(CommandInput):
    installed_only: bool = False


@dataclass(frozen=True, slots=True)
class ResourceInstallInput(CommandInput):
    resource_id: str | None = None
    version: str | None = None
    required: bool = False
    archive: str | None = None


@dataclass(frozen=True, slots=True)
class ResourceUninstallInput(CommandInput):
    resource_id: str = ""


@dataclass(frozen=True, slots=True)
class ResourcePruneInput(CommandInput):
    apply: bool = False


@dataclass(frozen=True, slots=True)
class ResourceEnvInput(CommandInput):
    shell: str = "sh"


@dataclass(frozen=True, slots=True)
class ParamListInput(CommandInput):
    step: str | None = None
    all_parameters: bool = False


@dataclass(frozen=True, slots=True)
class ParamShowInput(CommandInput):
    key: str = ""


@dataclass(frozen=True, slots=True)
class ParamSetInput(CommandInput):
    key: str = ""
    value: str = ""


@dataclass(frozen=True, slots=True)
class ParamUnsetInput(CommandInput):
    key: str = ""


@dataclass(frozen=True, slots=True)
class ParamDiffInput(CommandInput):
    pass


@dataclass(frozen=True, slots=True)
class CatalogListInput(CommandInput):
    kind: str | None = None
    status: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogShowInput(CommandInput):
    entry_id: str = ""


@dataclass(frozen=True, slots=True)
class CatalogValidateInput(CommandInput):
    core_id: str | None = None
    soc_harness_id: str | None = None
    toolchain_id: str | None = None
    test_suite_id: str | None = None
    cpu_filelist: str | None = None
    cpu_top_module: str | None = None


@dataclass(frozen=True, slots=True)
class SocRegistersInput(CommandInput):
    source: str = ""
    top: str = ""
    output: str = ""


@dataclass(frozen=True, slots=True)
class ReportQorInput(CommandInput):
    output_path: str | None = None


@dataclass(frozen=True, slots=True)
class ReportFilesInput(CommandInput):
    step: str | None = None


@dataclass(frozen=True, slots=True)
class ReportHistoryInput(CommandInput):
    record: str | None = None
    commit: str | None = None


@dataclass(frozen=True, slots=True)
class ReportCompareInput(CommandInput):
    base: str = ""
    candidate: str = ""
    all_metrics: bool = False
    fail_on_regression: bool = False


@dataclass(frozen=True, slots=True)
class ReportLintBaselineInput(CommandInput):
    output_path: str | None = None


@dataclass(frozen=True, slots=True)
class HandoffInput(CommandInput):
    output_dir: str | None = None
    bundle: bool = False
    allow_incomplete: bool = False
    check: bool = True
    sdc: str | None = None
    clock: str | None = None


@dataclass(frozen=True, slots=True)
class ReportCoverageInput(CommandInput):
    limit: int = 20
    ownership: str | None = None
    merge_runs: tuple[str, ...] = ()
    annotate: str | None = None
    gaps: bool = False
    min_line: float | None = None
    min_toggle: float | None = None
    fail_on_regression: bool = False


@dataclass(frozen=True, slots=True)
class ReportFailureInput(CommandInput):
    step: str | None = None
    limit: int = 10


@dataclass(frozen=True, slots=True)
class ReportExportInput(CommandInput):
    export_format: str = ""
    output_path: str | None = None
    base_dir: str | None = None
    everything: bool = False


@dataclass(frozen=True, slots=True)
class FlowShowInput(CommandInput):
    step: str = ""


@dataclass(frozen=True, slots=True)
class RunsDeleteInput(CommandInput):
    run_ids: tuple[str, ...] = ()


def output_mode(*, json_output: bool, jsonl: bool, plain: bool) -> OutputMode:
    if jsonl:
        return OutputMode.JSONL
    if json_output:
        return OutputMode.JSON
    if plain:
        return OutputMode.PLAIN
    return OutputMode.TEXT
