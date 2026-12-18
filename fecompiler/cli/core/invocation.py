from __future__ import annotations

import os
import sys
import traceback
from collections.abc import Callable
from pathlib import Path

import typer

from fecompiler.cli.core.inputs import CommandInput
from fecompiler.cli.core.records import error_record, failure_record
from fecompiler.cli.core.types import CommandContext, CommandResult
from fecompiler.cli.project.config import ProjectConfigError, handoff_run_id, load_project_config
from fecompiler.cli.project.layout import (
    RUN_ID_RULE,
    is_valid_run_id,
    is_workspace,
    resolve_run_dir,
    template_dir,
)
from fecompiler.cli.project.relocate import relocate_project, relocate_workspace
from fecompiler.cli.rendering.render import render_result
from fecompiler.utility.program import program_name

DEBUG_ENV = "ECC_FE_DEBUG"


def debug_enabled() -> bool:
    return os.environ.get(DEBUG_ENV, "").strip().lower() not in {"", "0", "false", "no"}


CommandHandler = Callable[[CommandInput, CommandContext], CommandResult]


def execute_command(
    command: str,
    command_input: CommandInput,
    handler: CommandHandler,
) -> None:
    workspace = command_input.workspace
    project = command_input.project
    if workspace is not None and (
        project is not None or command_input.run_id is not None
    ):
        context = CommandContext(
            workspace_dir=str(Path(workspace).expanduser().resolve()),
            output_mode=command_input.output_mode,
            project_dir=str(Path(project or workspace).expanduser().resolve()),
            config_dir=str(Path(project or workspace).expanduser().resolve()),
            project=project,
        )
        result = CommandResult.err(
            [error_record("project_workspace_conflict")], exit_code=2
        )
        render_result(command, result, context.output_mode)
        raise typer.Exit(code=result.exit_code)

    project_dir = os.path.abspath(os.path.expanduser(project or "."))
    if command_input.run_id and not is_valid_run_id(command_input.run_id):
        result = CommandResult.err(
            [
                error_record(
                    "invalid_run_id", run=command_input.run_id, reason=RUN_ID_RULE
                )
            ],
            exit_code=2,
        )
        render_result(command, result, command_input.output_mode)
        raise typer.Exit(code=result.exit_code)
    workspace_mode = workspace is not None
    selected_run_id = command_input.run_id
    config_dir = project_dir
    selected_template: str | None = None
    if workspace is not None:
        workspace_dir = str(Path(workspace).expanduser().resolve())
        project_dir = workspace_dir
        config_dir = workspace_dir
    else:
        configured = None
        try:
            if command == "handoff":
                configured = handoff_run_id(project_dir)
            else:
                config = load_project_config(project_dir)
                if config is not None and config.uses_project_layout:
                    configured = config.run_id
        except ProjectConfigError as error:
            # Never guess runs/default when the configured run cannot be determined.
            # Explicit run ids and commands unrelated to this project need no selection.
            if (
                selected_run_id is None
                and command != "init"
                and not command.startswith(("resource.", "catalog.", "soc."))
                and (project is not None or (Path(project_dir) / ".ecc-fe" / "template").is_dir())
            ):
                result = CommandResult.err([error_record("invalid_project_config", reason=str(error))])
                render_result(command, result, command_input.output_mode)
                raise typer.Exit(code=result.exit_code) from error
        project_layout = bool(
            command_input.run_id is not None
            or configured is not None
            or (Path(project_dir) / ".ecc-fe" / "template").is_dir()
        )
        if is_workspace(project_dir) and not project_layout:
            workspace_dir = project_dir
            workspace_mode = True
        elif project_layout or project is not None:
            if selected_run_id is None:
                selected_run_id = None if configured == "default" else configured
            workspace_dir, selected_run_id = resolve_run_dir(
                project_dir, selected_run_id
            )
            selected_template = template_dir(project_dir)
            moved = relocate_project(project_dir)
            if moved is not None:
                print(
                    f"{program_name()}: project moved from {moved['from']}; "
                    f"updated its paths in {len(moved['workspaces'])} workspace(s)",
                    file=sys.stderr,
                )
        else:
            workspace_dir = project_dir
            workspace_mode = True
    resolved_workspace_dir = (
        str(Path(workspace_dir).expanduser().resolve())
        if workspace_mode
        else os.path.abspath(os.path.expanduser(workspace_dir))
    )
    if workspace_mode:
        # A project is relocated as a whole; a direct workspace on its own.
        moved = relocate_workspace(resolved_workspace_dir)
        if moved is not None:
            print(
                f"{program_name()}: workspace moved from {moved['from']}; updated its paths",
                file=sys.stderr,
            )
    context = CommandContext(
        workspace_dir=resolved_workspace_dir,
        output_mode=command_input.output_mode,
        project_dir=project_dir,
        config_dir=config_dir,
        project=project,
        run_id=selected_run_id,
        workspace_mode=workspace_mode,
        template_dir=selected_template,
    )
    try:
        result = handler(command_input, context)
    except Exception as error:  # noqa: BLE001 - command boundaries return stable error records.
        debug = debug_enabled()
        if debug:
            traceback.print_exc(file=sys.stderr)
        result = CommandResult.err(
            [
                failure_record(
                    "internal_error",
                    error,
                    command=command,
                    exception=type(error).__name__,
                    hint=None if debug else f"set {DEBUG_ENV}=1 or pass --debug for a traceback",
                )
            ]
        )
    if not result.rendered:
        render_result(command, result, context.output_mode)
    raise typer.Exit(code=result.exit_code)
