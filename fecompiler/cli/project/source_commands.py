"""CLI changes use the same ordered selection and conflict checks as Studio."""

from pathlib import Path
from typing import Annotated

import typer

from fecompiler.cli.core.inputs import output_mode
from fecompiler.cli.core.options import JsonOption, ProjectOption, WorkspaceOption
from fecompiler.cli.core.records import error_record
from fecompiler.cli.core.types import CommandResult
from fecompiler.cli.project.inspect import inspect_project
from fecompiler.cli.project.sources import update_sources
from fecompiler.cli.rendering.render import render_result
from fecompiler.data.project_files import source_folder
from fecompiler.utility.workspace_lock import WorkspaceBusyError


def register_source_commands(app: typer.Typer) -> None:
    def change(action, files, project, workspace, json_output, *, position=None, create=None, replacement=None):
        mode = output_mode(json_output=json_output, jsonl=False, plain=False)
        try:
            if project is not None and workspace is not None:
                raise ValueError("Choose either --project or --workspace.")
            report = inspect_project(workspace or project or ".")
            selection = report.get("selection", {})
            if not selection.get("revision"):
                raise ValueError(selection.get("reason", "Only generic RTL inputs can be edited."))
            paths = list(selection["paths"])
            root = report["root"]
            for file in files:
                path = str(Path(file).expanduser().resolve())
                if action == "add":
                    paths.append(path)
                    continue
                if path not in paths:
                    raise ValueError(f"Not a selected RTL input: {file}")
                if replacement is not None:
                    paths[paths.index(path)] = str(Path(replacement).expanduser().resolve())
                    continue
                paths.remove(path)
                if position is not None:
                    if not 1 <= position <= len(paths) + 1:
                        raise ValueError("Position must be within the source list, starting at 1.")
                    paths.insert(position - 1, path)
            if create:
                paths.extend(str(Path(root) / source_folder(Path(name)) / name) for name in create)
            updated = update_sources(root, selection["revision"], paths, create or {})
            result = CommandResult.ok([updated])
        except (OSError, TypeError, ValueError, WorkspaceBusyError) as error:
            result = CommandResult.err([error_record("source_update_failed", reason=str(error))])
        render_result("project.inspect", result, mode)
        raise typer.Exit(code=result.exit_code)

    @app.command("add", help="Append existing RTL files to an explicit selection.")
    def add(files: list[str], project: ProjectOption = None, workspace: WorkspaceOption = None,
            json_output: JsonOption = False):
        change("add", files, project, workspace, json_output)

    @app.command("remove", help="Remove references only. Keep original files on disk.")
    def remove(files: list[str], project: ProjectOption = None, workspace: WorkspaceOption = None,
               json_output: JsonOption = False):
        change("remove", files, project, workspace, json_output)

    @app.command("move", help="Change an input's position in the selection, starting at 1.")
    def move(file: str, position: Annotated[int, typer.Option("--to")],
             project: ProjectOption = None, workspace: WorkspaceOption = None,
             json_output: JsonOption = False):
        change("move", [file], project, workspace, json_output, position=position)

    @app.command("replace", help="Relink a source in place, keeping its position.")
    def replace(file: str, replacement: str, project: ProjectOption = None,
                workspace: WorkspaceOption = None, json_output: JsonOption = False):
        change("replace", [file], project, workspace, json_output, replacement=replacement)

    @app.command("new", help="Create an empty source in rtl/ or a header in include/.")
    def new(name: str, project: ProjectOption = None, workspace: WorkspaceOption = None,
            json_output: JsonOption = False):
        change("new", [], project, workspace, json_output, create={name: ""})
