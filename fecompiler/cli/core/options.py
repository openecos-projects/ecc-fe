from __future__ import annotations

from typing import Annotated

import typer

WorkspaceOption = Annotated[
    str | None,
    typer.Option(
        "--workspace", help="Use this directory as a direct workspace, without a project"
    ),
]
ProjectOption = Annotated[
    str | None,
    typer.Option(
        "--project", help="ECC-FE project directory (default: current directory)"
    ),
]
RunIdOption = Annotated[
    str | None,
    typer.Option("--run-id", help="Project run id (default: flow.run or default)"),
]
SavedRunOption = Annotated[
    str | None,
    typer.Option("--run-id", help="Use a saved run's settings (default: preview the next run)"),
]
JsonOption = Annotated[
    bool, typer.Option("--json", help="Emit one JSON records envelope")
]
JsonlOption = Annotated[
    bool, typer.Option("--jsonl", help="Emit one JSON object per line")
]
PlainOption = Annotated[
    bool, typer.Option("--plain", help="Emit stable key=value records")
]
