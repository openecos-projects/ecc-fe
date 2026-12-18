from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from pathlib import Path

from fecompiler.allflow.steps import step_definitions
from fecompiler.cli.workspace_access import load_existing_workspace, workspace_markers
from fecompiler.tools.common.process import stop_step_sessions

TEMPLATE_RELATIVE = Path(".ecc-fe") / "template"
_STAGING_MARK = ".staging-"
_RETIRED_MARK = ".retired-"

# A run id names one directory directly below runs/. It is never a path, and it
# cannot start with a dot, so it cannot collide with the hidden lock, staging,
# and retired entries that live beside the runs.
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
RUN_ID_RULE = (
    "a run id is a plain name of 1-64 letters, digits, '.', '_' or '-' that "
    "starts with a letter or digit"
)


def is_valid_run_id(run_id: str) -> bool:
    """Report whether *run_id* is a plain name that can sit under ``runs/``."""
    return _RUN_ID.fullmatch(run_id) is not None


def resolve_run_dir(
    project_dir: str, run_id: str | None = None
) -> tuple[str, str | None]:
    """Return the directory of one project run; it is always ``runs/<run-id>``.

    ``None`` and the empty string select the ``default`` run. Raises
    ``ValueError`` for anything that is not a plain run name.
    """
    runs = Path(project_dir) / "runs"
    if not run_id:
        return str(runs / "default"), run_id
    if not is_valid_run_id(run_id):
        raise ValueError(f"invalid run id {run_id!r}: {RUN_ID_RULE}")
    return str(runs / run_id), run_id


def enclosing_project(workspace_dir: str) -> str | None:
    """Return the project a workspace belongs to as one of its runs, if any."""
    path = Path(workspace_dir).expanduser().resolve()
    if path.parent.name != "runs":
        return None
    project = path.parent.parent
    if (project / TEMPLATE_RELATIVE).is_dir() and (project / "ecc-fe.toml").is_file():
        return str(project)
    return None


def template_dir(project_dir: str) -> str:
    return str(Path(project_dir) / TEMPLATE_RELATIVE)


def is_workspace(directory: str) -> bool:
    return all(path.is_file() for path in workspace_markers(directory))


def clone_workspace_template(source: str, destination: str) -> None:
    destination_path = Path(destination).expanduser().resolve()
    _clone_template(source, destination_path, published_path=destination_path)


def stage_workspace_replacement(source: str, destination: str) -> str:
    """Build the replacement for an existing run beside it, leaving it intact.

    The staged workspace already records *destination* as its own location, so
    :func:`publish_workspace_replacement` only has to rename it into place.
    """
    destination_path = Path(destination).expanduser().resolve()
    for leftover in _replacement_leftovers(destination_path):
        shutil.rmtree(leftover, ignore_errors=True)
    staging = destination_path.with_name(
        f".{destination_path.name}{_STAGING_MARK}{uuid.uuid4().hex[:8]}"
    )
    _clone_template(source, staging, published_path=destination_path)
    return str(staging)


def stop_run_sessions(run_dir: Path) -> None:
    """Under the run lock, stop abandoned tools while their original paths still exist."""
    # Use registered locations even when flow.json is stale or incomplete.
    for step in step_definitions():
        stop_step_sessions(step.directory(run_dir))


def publish_workspace_replacement(staging: str, destination: str) -> None:
    """Swap a staged workspace in for the run it replaces.

    The previous run is deleted only after the new one is in place, and is
    restored if the swap fails.
    """
    destination_path = Path(destination).expanduser().resolve()
    retired = destination_path.with_name(
        f".{destination_path.name}{_RETIRED_MARK}{uuid.uuid4().hex[:8]}"
    )
    stop_run_sessions(destination_path)
    os.rename(destination_path, retired)
    try:
        os.rename(staging, destination_path)
    except BaseException:
        os.rename(retired, destination_path)
        raise
    shutil.rmtree(retired, ignore_errors=True)


def _replacement_leftovers(destination: Path) -> list[Path]:
    """Staging and retired directories abandoned by an interrupted overwrite."""
    pattern = re.compile(
        rf"\.{re.escape(destination.name)}"
        rf"(?:{re.escape(_STAGING_MARK)}|{re.escape(_RETIRED_MARK)})[0-9a-f]{{8}}"
    )
    return [
        path
        for path in destination.parent.iterdir()
        if pattern.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
    ]


def _clone_template(source: str, destination: Path, *, published_path: Path) -> None:
    source_path = Path(source).expanduser().resolve()
    if load_existing_workspace(str(source_path)) is None:
        raise ValueError(f"Project workspace template is invalid: {source_path}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.mkdir()
    try:
        for name in ("origin", "home"):
            shutil.copytree(source_path / name, destination / name)
        _rewrite_origin_paths(destination / "origin", source_path, published_path)
        _rewrite_home_paths(destination / "home", source_path, published_path)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def is_safe_run_directory(path: str) -> bool:
    target = Path(path)
    if not target.is_dir() or target.is_symlink():
        return False
    try:
        if not any(target.iterdir()):
            return True
    except OSError:
        return False
    home = target / "home"
    if home.is_symlink():
        return False
    return all(
        not marker.is_symlink() and marker.is_file()
        for marker in workspace_markers(path)
    )


def resolves_as_spelled(path: str, project_dir: str) -> bool:
    spelled = os.path.normpath(path)
    anchor = os.path.normpath(project_dir)
    if spelled == anchor:
        return os.path.realpath(path) == os.path.realpath(anchor)
    if spelled.startswith(anchor + os.sep):
        tail = spelled[len(anchor) + 1 :]
        return os.path.realpath(path) == os.path.join(os.path.realpath(anchor), tail)
    return os.path.realpath(path) == spelled


def is_protected_run_target(path: str, project_dir: str) -> bool:
    spelled = Path(os.path.abspath(os.path.normpath(path)))
    project = Path(os.path.abspath(os.path.normpath(project_dir)))
    runs = project / "runs"
    template = project / TEMPLATE_RELATIVE

    real = Path(os.path.realpath(path))
    real_project = Path(os.path.realpath(project_dir))
    real_runs = real_project / "runs"
    real_template = real_project / TEMPLATE_RELATIVE

    return (
        _contains(spelled, project)
        or spelled == runs
        or _contains(spelled, template)
        or _contains(template, spelled)
        or _contains(real, real_project)
        or real == real_runs
        or _contains(real, real_template)
        or _contains(real_template, real)
    )


def _contains(directory: Path, candidate: Path) -> bool:
    return candidate == directory or candidate.is_relative_to(directory)


def _rewrite_home_paths(home: Path, source: Path, destination: Path) -> None:
    for path in home.glob("*.json"):
        with path.open(encoding="utf-8") as stream:
            payload = json.load(stream)
        rewritten = _replace_path_prefix(payload, str(source), str(destination))
        path.write_text(
            json.dumps(rewritten, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


def _rewrite_origin_paths(origin: Path, source: Path, destination: Path) -> None:
    for path in origin.iterdir():
        if not path.is_file() or path.suffix.lower() not in {
            ".f",
            ".fl",
            ".filelist",
        }:
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        path.write_text(
            content.replace(str(source) + os.sep, str(destination) + os.sep),
            encoding="utf-8",
        )


def _replace_path_prefix(value: object, source: str, destination: str) -> object:
    if isinstance(value, str):
        if value == source:
            return destination
        if value.startswith(source + os.sep):
            return destination + value[len(source) :]
        return value
    if isinstance(value, list):
        return [_replace_path_prefix(item, source, destination) for item in value]
    if isinstance(value, dict):
        return {
            key: _replace_path_prefix(item, source, destination)
            for key, item in value.items()
        }
    return value
