from __future__ import annotations

import json
import math
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fecompiler.allflow.profile import parameter_groups_outside
from fecompiler.cli.project.params import (
    DEFAULT_RTL_BUDDY_CDC,
    PARAMETERS,
    ParameterSchema,
    effective_default,
    lookup_parameter,
    normalize_stored_value,
)
from fecompiler.cli.project.layout import RUN_ID_RULE, is_valid_run_id
from fecompiler.cli.workspace_access import read_json_object
from fecompiler.resources import frontend_repo_root, managed_tools_dir, resource_roots
from fecompiler.utility.atomic_write import atomic_write_json, atomic_write_text

CONFIG_FILENAME = "ecc-fe.toml"
CONFIG_SCHEMA_VERSION = 1
_CONFIG_KEYS = {
    "schema_version",
    "design",
    "frontend",
    "flow",
    "defaults",
    "params",
    "handoff",
}


_CONFIG_HEADER = (
    "# ECC-FE project configuration.",
    "#",
    "# [params] holds the settings new runs are created with; edit it here or",
    "# with `ecc-fe param set`. [flow].run is the run used without --run-id.",
    "# [defaults] is the parameter baseline. [design] and [frontend] describe",
    "# the original inputs, which are kept in .ecc-fe/template.",
    "",
)


class ProjectConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    path: Path
    design: dict[str, object]
    frontend: dict[str, object]
    flow: dict[str, object]
    defaults: dict[str, object]
    overrides: dict[str, object]
    handoff: dict[str, Any] = field(default_factory=dict)

    @property
    def run_id(self) -> str:
        return _flow_run_id(self.flow)

    @property
    def uses_project_layout(self) -> bool:
        return bool(self.flow)


def project_config_path(directory: str) -> Path:
    return Path(directory).expanduser().resolve() / CONFIG_FILENAME


def _flow_run_id(flow: dict[str, object]) -> str:
    value = flow.get("run", "default")
    if not isinstance(value, str) or not is_valid_run_id(value):
        raise ProjectConfigError(f"Unsupported flow.run {value!r}: {RUN_ID_RULE}")
    return value


def _read_project(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ProjectConfigError(f"Unable to read {path}: {error}") from error
    version = raw.get("schema_version")
    if type(version) is not int or version != CONFIG_SCHEMA_VERSION:
        raise ProjectConfigError(
            f"Unsupported {CONFIG_FILENAME} schema_version: {raw.get('schema_version')}"
        )
    unknown_keys = sorted(set(raw) - _CONFIG_KEYS)
    if unknown_keys:
        raise ProjectConfigError(
            f"Unknown top-level key in {path}: {', '.join(unknown_keys)}"
        )
    return raw


def _project_flow(raw: dict[str, Any], path: Path) -> dict[str, object]:
    flow = _table(raw, "flow", path)
    unknown_flow = sorted(set(flow) - {"run"})
    if unknown_flow:
        raise ProjectConfigError(
            f"Unknown [flow] key in {path}: {', '.join(unknown_flow)}. "
            'Set flow.run with run = "default" under [flow].'
        )
    return flow


def handoff_run_id(directory: str) -> str | None:
    """Select the target before checking policy under its workspace lock.

    Even invalid policy must retire the selected run's previous manifest.
    An invalid selector must never retire another run's manifest.
    """
    path = project_config_path(directory)
    raw = _read_project(path)
    flow = _project_flow(raw, path) if raw is not None else {}
    return _flow_run_id(flow) if flow else None


def load_project_config(directory: str) -> ProjectConfig | None:
    path = project_config_path(directory)
    raw = _read_project(path)
    if raw is None:
        return None
    design = _table(raw, "design", path)
    frontend = _table(raw, "frontend", path)
    flow = _project_flow(raw, path)
    defaults = _validated_parameter_table(raw, "defaults", path)
    # Early projects recorded false here even when no user preference existed.
    # Use the schema default for this switch and retain explicit [params] values.
    defaults["review.rtl_buddy_cdc"] = DEFAULT_RTL_BUDDY_CDC
    overrides = _validated_parameter_table(raw, "params", path)
    handoff = _table(raw, "handoff", path)
    _validate_handoff(handoff)
    config = ProjectConfig(path, design, frontend, flow, defaults, overrides, handoff)
    if flow:
        config.run_id
    return config


def _validate_handoff(policy: dict[str, Any]) -> None:
    for key, value in policy.items():
        if key in {"min_line", "min_toggle"}:
            if type(value) not in (int, float) or not 0 <= value <= 100:
                raise ProjectConfigError(f"handoff.{key} must be a percentage from 0 to 100")
        elif key in {
            "require_strict", "require_plan", "allow_waivers", "require_standalone",
            "require_difftest", "fail_on_regression", "require_approvals",
        }:
            if not isinstance(value, bool):
                raise ProjectConfigError(f"handoff.{key} must be boolean")
        elif key in {"merge_runs", "required_cases", "external_checks"}:
            if (
                not isinstance(value, list)
                or not all(isinstance(item, str) and item and item.strip() == item for item in value)
                or len(value) != len(set(value))
            ):
                raise ProjectConfigError(f"handoff.{key} must list unique non-empty names")
            if key == "merge_runs" and not all(is_valid_run_id(item) for item in value):
                raise ProjectConfigError("invalid handoff.merge_runs run name")
            if key == "external_checks" and not all(is_valid_run_id(item) for item in value):
                raise ProjectConfigError("invalid handoff.external_checks check name")
        else:
            raise ProjectConfigError(f"unknown handoff setting: {key}")
    if policy.get("fail_on_regression") and not policy.get("merge_runs"):
        raise ProjectConfigError("handoff.fail_on_regression requires handoff.merge_runs")
    if policy.get("external_checks") and not policy.get("require_approvals"):
        raise ProjectConfigError("handoff.external_checks requires handoff.require_approvals")


def _validated_parameter_table(
    raw: dict[str, Any], key: str, path: Path
) -> dict[str, object]:
    values = _parameter_table(raw, key, path)
    normalized: dict[str, object] = {}
    for param, value in values.items():
        schema = lookup_parameter(param)
        if schema is None:
            raise ProjectConfigError(f"Unknown parameter in {path}: {param}")
        if schema.param != param:
            raise ProjectConfigError(
                f'Invalid parameter {param!r} in [{key}] in {path}. Use "{schema.param}".'
            )
        try:
            normalized[param] = normalize_stored_value(value, schema)
        except (TypeError, ValueError) as error:
            raise ProjectConfigError(f"Invalid {param} in {path}: {error}") from error
    return normalized


def create_project_config(
    directory: str,
    parameters: dict[str, Any],
    *,
    overwrite: bool = False,
    project_layout: bool = False,
) -> ProjectConfig:
    path = project_config_path(directory)
    if path.exists() and not overwrite:
        raise ProjectConfigError(f"Project config already exists: {path}")
    # Parameters that do not apply to this design are left out.
    try:
        absent = parameter_groups_outside(parameters)
    except ValueError:
        absent = frozenset()
    defaults = {
        schema.param: effective_default(parameters, schema)
        for schema in PARAMETERS
        if schema.group not in absent
    }
    design = {
        "kind": "rtl"
        if str(parameters.get("frontend_design_kind", "")).strip() == "generic_rtl"
        else "cpu",
        "name": str(parameters.get("Design", Path(directory).name)),
        "top": str(parameters.get("Top module", "top")),
        "clock_port": str(parameters.get("Clock", "clk")),
        "frequency_mhz": defaults.get("design.frequency_mhz"),
    }
    frontend = {
        key: parameters[key]
        for key in (
            "frontend_core_id",
            "soc_harness_id",
            "toolchain_id",
            "test_suite_id",
            "cpu_filelist",
            "soc_filelist",
        )
        if key in parameters
        and parameters[key] is not None
        and parameters[key] != ""
        and parameters[key] != []
        # A filelist that ships with ECC-FE or an installed resource follows
        # from the ids above; its location on this machine is not recorded.
        and not (key.endswith("_filelist") and _is_managed_path(parameters[key]))
    }
    flow = {"run": "default"} if project_layout else {}
    text = _render_config(design, frontend, flow, defaults, {})
    atomic_write_text(path, text)
    loaded = load_project_config(directory)
    if loaded is None:
        raise ProjectConfigError(f"Unable to create project config: {path}")
    return loaded


def _is_managed_path(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        path = Path(value).expanduser().resolve()
        roots = [frontend_repo_root(), managed_tools_dir(), *resource_roots()]
        return any(path.is_relative_to(Path(root).resolve()) for root in roots)
    except (OSError, ValueError):
        return False


def ensure_project_config(directory: str, parameters: dict[str, Any]) -> ProjectConfig:
    config = load_project_config(directory)
    return config or create_project_config(directory, parameters)


def write_parameter_override(
    config: ProjectConfig, key: str, value: object | None, *, unset: bool = False
) -> ProjectConfig:
    overrides = dict(config.overrides)
    if unset:
        overrides.pop(key, None)
    else:
        overrides[key] = value
    original = config.path.read_text(encoding="utf-8")
    updated = _updated_config_text(original, overrides, config.path)
    atomic_write_text(config.path, updated)
    loaded = load_project_config(str(config.path.parent))
    if loaded is None:
        raise ProjectConfigError(f"Unable to update project config: {config.path}")
    return loaded


def apply_project_overrides(
    directory: str,
    *,
    config_directory: str | None = None,
    extra_overrides: dict[str, object] | None = None,
) -> tuple[ProjectConfig | None, list[str]]:
    config = load_project_config(config_directory or directory)
    if config is None:
        return None, []
    parameters_path = Path(directory).expanduser().resolve() / "home" / "parameters.json"
    parameters = read_json_object(parameters_path)
    updates = _parameter_updates(parameters, config, extra_overrides)
    if updates:
        parameters.update({schema.parameter_key: value for schema, value in updates})
        atomic_write_json(parameters_path, parameters)
    return config, [schema.param for schema, _ in updates]


def next_run_parameters(
    parameters: dict[str, object],
    config: ProjectConfig | None,
    extra_overrides: dict[str, object] | None = None,
) -> dict[str, object]:
    """Preview the same changes that creating a new run will write."""
    effective = dict(parameters)
    if config is not None:
        for schema, value in _parameter_updates(parameters, config, extra_overrides):
            effective[schema.parameter_key] = value
    return effective


def run_setting_differences(
    run_dir: str, *, config_directory: str
) -> list[dict[str, object]]:
    """Compare a saved run to new project settings, excluding its own --set values."""
    config = load_project_config(config_directory)
    if config is None:
        return []
    parameters = read_json_object(Path(run_dir) / "home" / "parameters.json")
    updates = _parameter_updates(parameters, config)
    if not updates:
        return []
    given = load_run_parameter_overrides(run_dir)
    return [
        {
            "param": schema.param,
            "run": parameters.get(schema.parameter_key, schema.default),
            "project": value,
        }
        for schema, value in updates
        if schema.param not in given
        and parameters.get(schema.parameter_key, schema.default) != value
    ]


def _parameter_updates(
    parameters: dict[str, object],
    config: ProjectConfig,
    extra_overrides: dict[str, object] | None = None,
) -> list[tuple[ParameterSchema, object]]:
    """Resolve run-local > project > baseline, keeping implicit defaults sparse."""
    changed = []
    runtime_overrides = extra_overrides or {}
    try:
        absent = parameter_groups_outside(parameters)
    except ValueError:
        absent = frozenset()
    for schema in PARAMETERS:
        key = schema.param
        value = runtime_overrides.get(
            key, config.overrides.get(key, config.defaults.get(key, schema.default))
        )
        if (
            schema.parameter_key not in parameters
            and key not in runtime_overrides
            and key not in config.overrides
            and (value == schema.default or schema.group in absent)
        ):
            continue
        current = parameters.get(schema.parameter_key)
        try:
            normalized_current = normalize_stored_value(current, schema)
        except (TypeError, ValueError):
            normalized_current = current
        if normalized_current != value:
            changed.append((schema, value))
    return changed


def restore_parameter_default(directory: str, config: ProjectConfig, key: str) -> bool:
    schema = lookup_parameter(key)
    if schema is None:
        raise ProjectConfigError(f"Unknown parameter: {key}")
    return set_workspace_parameter(
        directory, key, config.defaults.get(key, schema.default)
    )


def set_workspace_parameter(directory: str, key: str, value: object) -> bool:
    """Write one parameter into a workspace's home/parameters.json.

    Returns whether the stored value changed. In a direct workspace this file
    is the only source of parameter values.
    """
    schema = lookup_parameter(key)
    if schema is None:
        raise ProjectConfigError(f"Unknown parameter: {key}")
    parameters_path = (
        Path(directory).expanduser().resolve() / "home" / "parameters.json"
    )
    parameters = read_json_object(parameters_path)
    current = parameters.get(schema.parameter_key)
    try:
        normalized_current = normalize_stored_value(current, schema)
    except (TypeError, ValueError):
        normalized_current = current
    if normalized_current == value:
        return False
    parameters[schema.parameter_key] = value
    atomic_write_json(parameters_path, parameters)
    return True


def _table(raw: dict[str, Any], key: str, path: Path) -> dict[str, object]:
    value = raw.get(key, {})
    if not isinstance(value, dict):
        raise ProjectConfigError(f"[{key}] in {path} must be a table")
    return dict(value)


def _parameter_table(raw: dict[str, Any], key: str, path: Path) -> dict[str, object]:
    value = _table(raw, key, path)
    if any(isinstance(item, dict) for item in value.values()):
        raise ProjectConfigError(
            f'[{key}] in {path} must use quoted flat parameter names, e.g. "design.frequency_mhz" = 150'
        )
    return value


def _render_config(
    design: dict[str, object],
    frontend: dict[str, object],
    flow: dict[str, object],
    defaults: dict[str, object],
    overrides: dict[str, object],
) -> str:
    lines = [*_CONFIG_HEADER, f"schema_version = {CONFIG_SCHEMA_VERSION}", ""]
    lines.extend(_render_table("design", design))
    lines.extend(_render_table("frontend", frontend))
    if flow:
        lines.extend(_render_table("flow", flow))
    lines.extend(_render_table("defaults", defaults, quote_keys=True))
    lines.extend(_render_table("params", overrides, quote_keys=True))
    return "\n".join(lines).rstrip() + "\n"


def _render_table(
    name: str, values: dict[str, object], *, quote_keys: bool = False
) -> list[str]:
    lines = [f"[{name}]"]
    for key, value in values.items():
        rendered_key = json.dumps(key, ensure_ascii=False) if quote_keys else key
        lines.append(f"{rendered_key} = {_toml_value(value)}")
    lines.append("")
    return lines


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ProjectConfigError("TOML values must be finite")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(
            f"{_toml_value(key)} = {_toml_value(item)}" for key, item in value.items()
        ) + " }"
    raise ProjectConfigError(f"Unsupported TOML value: {type(value).__name__}")


_TABLE_RE = re.compile(r"(?m)^[ \t]*\[([^\]]+)\][ \t]*(?:#.*)?$")
_HEADER_LINE = re.compile(r"[ \t]*\[\[?[^\]]+\]\]?[ \t]*(?:#.*)?")
_KEY_LINE = re.compile(
    r"""[ \t]*("(?:[^"\\]|\\.)*"|'[^']*'|[A-Za-z0-9_-]+)[ \t]*="""
)


def _updated_config_text(text: str, overrides: dict[str, object], path: Path) -> str:
    """Return *text* with ``[params]`` set to *overrides* and nothing else changed.

    The edit keeps comments and untouched entries. Whatever it produces is
    parsed before it is written: if the result is not the same document with
    only ``[params]`` changed, a plain rewrite of the table is tried, and if
    that fails too the file is left alone.
    """
    try:
        before = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ProjectConfigError(f"Unable to read {path}: {error}") from error
    expected = {**before, "params": overrides}
    if not overrides and "params" not in before:
        return text
    # A line that looks like the [params] header can also sit inside a
    # multi-line string, so every such line is tried until one checks out.
    headers = [
        index
        for index, line in enumerate(text.splitlines())
        if _is_params_header(line)
    ]
    candidates = [
        *(_edit_params_table(text, overrides, start) for start in headers),
        _replace_params_table(text, overrides),
    ]
    for candidate in candidates:
        try:
            after = tomllib.loads(candidate)
        except tomllib.TOMLDecodeError:
            continue
        after.setdefault("params", {})
        if _same_document(after, {**expected, "params": dict(overrides)}):
            return candidate
    raise ProjectConfigError(
        f"Unable to update [params] in {path} without changing the rest of the "
        "file; edit the table by hand"
    )


def _same_document(left: dict[str, Any], right: dict[str, Any]) -> bool:
    def canonical(value: object) -> object:
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in sorted(value.items())}
        if isinstance(value, (list, tuple)):
            return [canonical(item) for item in value]
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value

    return canonical(left) == canonical(right)


def _is_params_header(line: str) -> bool:
    return (
        _HEADER_LINE.fullmatch(line) is not None
        and not line.lstrip().startswith("[[")
        and line.split("#", 1)[0].strip().strip("[]").strip() == "params"
    )


def _edit_params_table(text: str, overrides: dict[str, object], start: int) -> str:
    """Edit the ``[params]`` table whose header is line *start*, entry by entry.

    Comments and entries whose value does not change are kept as written.
    """
    lines = text.splitlines()
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if _HEADER_LINE.fullmatch(lines[index])
        ),
        len(lines),
    )
    body = lines[start + 1 : end]
    kept: list[str] = []
    seen: set[str] = set()
    last_entry_end: int | None = None
    index = 0
    while index < len(body):
        entry = _entry_at(body, index)
        if entry is None:
            kept.append(body[index])
            index += 1
            continue
        key, value, length = entry
        if key in overrides:
            seen.add(key)
            if _same_document({"v": value}, {"v": overrides[key]}):
                kept.extend(body[index : index + length])
            else:
                kept.append(f"{json.dumps(key, ensure_ascii=False)} = {_toml_value(overrides[key])}")
            last_entry_end = len(kept)
        index += length
    added = [
        f"{json.dumps(key, ensure_ascii=False)} = {_toml_value(value)}"
        for key, value in sorted(overrides.items())
        if key not in seen
    ]
    # New entries follow the last entry; in an empty table they follow
    # whatever comes first, before the blank lines that end the table.
    tail = last_entry_end
    if tail is None:
        tail = len(kept)
        while tail and not kept[tail - 1].strip():
            tail -= 1
    kept[tail:tail] = added
    result = "\n".join([*lines[: start + 1], *kept, *lines[end:]])
    return result + "\n" if text.endswith("\n") or not result.endswith("\n") else result


def _entry_at(body: list[str], index: int) -> tuple[str, object, int] | None:
    """Parse the ``key = value`` entry starting at *index*, which may span lines."""
    if _KEY_LINE.match(body[index]) is None:
        return None
    for length in range(1, len(body) - index + 1):
        try:
            parsed = tomllib.loads("\n".join(body[index : index + length]))
        except tomllib.TOMLDecodeError:
            continue
        if len(parsed) == 1:
            key, value = next(iter(parsed.items()))
            if not isinstance(value, dict):
                return key, value, length
        return None
    return None


def _replace_params_table(text: str, overrides: dict[str, object]) -> str:
    body = _render_table("params", dict(sorted(overrides.items())), quote_keys=True)
    replacement = "\n".join(body).rstrip() + "\n"
    match = next(
        (
            item
            for item in _TABLE_RE.finditer(text)
            if item.group(1).strip() == "params"
        ),
        None,
    )
    if match is None:
        return text.rstrip() + "\n\n" + replacement
    next_table = _TABLE_RE.search(text, match.end())
    end = next_table.start() if next_table else len(text)
    suffix = text[end:]
    if suffix and not replacement.endswith("\n\n"):
        replacement += "\n"
    return text[: match.start()] + replacement + suffix


def load_run_parameter_overrides(run_dir: str) -> dict[str, object]:
    """Return the ``run --set`` overrides recorded when a project run was created."""
    path = Path(run_dir) / "home" / "cli-param-overrides.json"
    if not path.is_file():
        return {}
    raw = read_json_object(path)
    overrides: dict[str, object] = {}
    for key, value in raw.items():
        schema = lookup_parameter(key)
        if schema is None:
            raise ProjectConfigError(
                f"Invalid CLI parameter provenance: unknown parameter {key}"
            )
        try:
            overrides[schema.param] = normalize_stored_value(value, schema)
        except (TypeError, ValueError) as error:
            raise ProjectConfigError(
                f"Invalid CLI parameter provenance for {schema.param}: {error}"
            ) from error
    return overrides

