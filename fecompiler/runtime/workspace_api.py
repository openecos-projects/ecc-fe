from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

from fecompiler.application.workspace_service import (
    CliResult,
    WorkspaceApplicationService,
    workspace_application,
)
from fecompiler.runtime.sessions import (
    WorkspaceSession,
    WorkspaceSessionNotFound,
    WorkspaceSessionRegistry,
)

_T = TypeVar("_T")
RuntimeEventSink = Callable[[dict[str, Any]], None]


class RuntimeApiError(RuntimeError):
    def __init__(self, code: str, message: str, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or {}


class WorkspaceRuntimeApi:
    def __init__(
        self,
        application: WorkspaceApplicationService | None = None,
        sessions: WorkspaceSessionRegistry | None = None,
        *,
        event_sink: RuntimeEventSink | None = None,
    ) -> None:
        self.application = application or workspace_application
        self.sessions = sessions or WorkspaceSessionRegistry()
        self.event_sink = event_sink
        self.runtime_instance_id = f"runtime-{uuid4().hex}"
        self.active_operation_ids: set[str] = set()

    def set_event_sink(self, sink: RuntimeEventSink | None) -> None:
        self.event_sink = sink

    def rtl_version(self, params: dict[str, Any]) -> Any:
        from fecompiler.application import rtl_restore
        ws = Path(_required_text(params, "directory")).resolve()
        revision = _required_text(params, "revision")
        action = _required_text(params, "action")
        if action == "files":
            return rtl_restore.revision_files(ws, revision)
        if action == "read":
            return rtl_restore.revision_text(ws, revision, _required_text(params, "path"))
        if action == "export":
            return rtl_restore.export_revision(ws, revision, Path(_required_text(params, "path")))
        if action == "plan":
            return rtl_restore.restore_plan(ws, revision)
        if action == "restore":
            return rtl_restore.restore_revision(ws, revision, _required_text(params, "digest"))
        raise RuntimeApiError("invalid_request", "Unknown RTL version action")

    def rtl_state(self, params: dict[str, Any]) -> dict | None:
        from fecompiler.application.rtl_versions import project_state
        return project_state(Path(_required_text(params, "directory")).resolve())

    def rtl_history(self, params: dict[str, Any]) -> list[dict]:
        from fecompiler.application.rtl_versions import history
        return history(Path(_required_text(params, "directory")).resolve())

    def rtl_commit(self, params: dict[str, Any]) -> dict:
        from fecompiler.application.rtl_versions import commit
        return commit(Path(_required_text(params, "directory")).resolve(),
                      _required_text(params, "message"), params.get("expected_head"), params.get("approved"))

    def project_inspect(self, params: dict[str, Any]) -> dict[str, Any]:
        from fecompiler.cli.project.inspect import ExternalListRequired, inspect_project

        approved = params.get("approved", [])
        if not isinstance(approved, list) or not all(isinstance(path, str) for path in approved):
            raise RuntimeApiError("invalid_request", "Expected approved filelist paths")
        try:
            return inspect_project(
                _required_text(params, "directory"), approved=set(approved),
                discover_ports=_optional_bool(params, "discover_ports"),
            )
        except ExternalListRequired as error:
            return {"requires_filelist": str(error.path)}
        except (OSError, TypeError, ValueError) as error:
            raise RuntimeApiError("command_failed", str(error)) from error

    def project_update_sources(self, params: dict[str, Any]) -> dict[str, Any]:
        from fecompiler.cli.project.sources import update_sources
        from fecompiler.utility.workspace_lock import WorkspaceBusyError

        try:
            return update_sources(
                _required_text(params, "directory"), _required_text(params, "revision"),
                params.get("paths"), params.get("create", {}),
            )
        except (OSError, TypeError, ValueError, WorkspaceBusyError) as error:
            raise RuntimeApiError("command_failed", str(error)) from error

    def catalog_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        return self._result_data(self.application.execute_payload("catalog-list"))

    def validate_config(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._result_data(
            self.application.execute_payload("validate-config", params),
            allow_failed=True,
        )

    def create_workspace(self, params: dict[str, Any]) -> dict[str, Any]:
        directory = _required_text(params, "directory")
        result = self.application.execute_payload("create", params)
        data = self._result_data(result)
        resolved_directory = str(data.get("directory") or directory)
        session = self.sessions.create_session(resolved_directory)
        return _session_result(session)

    def open_workspace(self, params: dict[str, Any]) -> dict[str, Any]:
        directory = _required_text(params, "directory")
        result = self.application.execute_payload(
            "load",
            {"directory": directory, "recover_stale_ongoing": False},
        )
        data = self._result_data(result)
        resolved_directory = str(data.get("directory") or directory)
        session = self.sessions.open_session(resolved_directory)
        return _session_result(session)

    def recover_interrupted(self, params: dict[str, Any]) -> dict[str, Any]:
        operation_id = _optional_text(params, "operation_id")

        def recover(session: WorkspaceSession) -> dict[str, Any]:
            from fecompiler.runtime.recovery import recover_interrupted_operations

            return recover_interrupted_operations(
                session.directory,
                active_operation_ids=set(self.active_operation_ids),
                operation_id=operation_id,
            )

        return self._with_session(params, recover)

    def close_workspace(self, params: dict[str, Any]) -> dict[str, Any]:
        workspace_id = _required_text(params, "workspace_id")
        try:
            self.sessions.close_session(workspace_id)
        except WorkspaceSessionNotFound as exc:
            raise self._session_not_found(workspace_id) from exc
        return {"ok": True}

    def workspace_home(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._with_session(
            params,
            lambda session: self._result_data(
                self.application.execute_payload(
                    "get-home",
                    {"directory": str(session.directory)},
                ),
            ),
        )

    def workspace_info(self, params: dict[str, Any]) -> dict[str, Any]:
        step = _required_text(params, "step")
        info_id = _required_text(params, "info_id")
        return self._with_session(
            params,
            lambda session: self._result_data(
                self.application.execute_payload(
                    "get-info",
                    {
                        "directory": str(session.directory),
                        "id": info_id,
                        "step": step,
                    },
                ),
            ),
        )

    def refresh_config(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._with_session(
            params,
            lambda session: self._result_data(
                self.application.execute_payload(
                    "refresh-config",
                    {"directory": str(session.directory)},
                ),
            ),
        )

    def sync_config(self, params: dict[str, Any]) -> dict[str, Any]:
        config_path = _required_text(params, "config_path")
        return self._with_session(
            params,
            lambda session: self._result_data(
                self.application.execute_payload(
                    "sync-config",
                    {
                        "config_path": config_path,
                        "directory": str(session.directory),
                    },
                ),
            ),
        )

    def reset_flow(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._with_session(
            params,
            lambda session: self._result_data(
                self.application.execute_payload(
                    "reset-flow",
                    {"directory": str(session.directory)},
                ),
            ),
        )

    def flow_run(self, params: dict[str, Any]) -> dict[str, Any]:
        rerun = _optional_bool(params, "rerun")
        operation_id = _optional_text(params, "operation_id")
        return self._with_session(
            params,
            lambda session: self._execute_for_session(
                session,
                "run-flow",
                {"rerun": rerun},
                operation_id=operation_id,
            ),
        )

    def flow_run_step(self, params: dict[str, Any]) -> dict[str, Any]:
        step = _required_text(params, "step")
        rerun = _optional_bool(params, "rerun")
        operation_id = _optional_text(params, "operation_id")
        options = {
            key: value
            for key, value in params.items()
            if key not in {"workspace_id", "step", "rerun", "operation_id"}
        }
        return self._with_session(
            params,
            lambda session: self._execute_for_session(
                session,
                "run-step",
                {"step": step, "rerun": rerun, **options},
                operation_id=operation_id,
            ),
        )

    def _execute_for_session(
        self,
        session: WorkspaceSession,
        command: str,
        payload: dict[str, Any],
        *,
        operation_id: str = "",
    ) -> dict[str, Any]:
        def emit(event: dict[str, Any]) -> None:
            if self.event_sink is None:
                return
            data = dict(event.get("data") or {})
            data.setdefault("directory", str(session.directory))
            data["workspaceId"] = session.workspace_id
            self.event_sink({**event, "data": data})

        marker = (
            {
                "schema": 1,
                "operation_id": operation_id,
                "runtime_instance_id": self.runtime_instance_id,
            }
            if operation_id
            else None
        )
        if operation_id:
            self.active_operation_ids.add(operation_id)
        try:
            result = self.application.execute_payload(
                command,
                {"directory": str(session.directory), **payload},
                event_sink=emit,
                runtime_operation=marker,
            )
        finally:
            if operation_id:
                self.active_operation_ids.discard(operation_id)
        return self._result_data(result)

    def _with_session(
        self,
        params: dict[str, Any],
        operation: Callable[[WorkspaceSession], _T],
    ) -> _T:
        workspace_id = _required_text(params, "workspace_id")
        try:
            session = self.sessions.get_session(workspace_id)
        except WorkspaceSessionNotFound as exc:
            raise self._session_not_found(workspace_id) from exc
        with session.mutation_lock:
            return operation(session)

    @staticmethod
    def _result_data(result: CliResult, *, allow_failed: bool = False) -> dict[str, Any]:
        if result.response in {"success", "warning"} or allow_failed:
            return {
                **result.data,
                "message": list(result.message),
                "response": result.response,
            }
        message = result.message[0] if result.message else f"{result.cmd} failed"
        raise RuntimeApiError(
            "command_failed",
            message,
            {
                "cmd": result.cmd,
                "data": result.data,
                "message": result.message,
                "response": result.response,
            },
        )

    @staticmethod
    def _session_not_found(workspace_id: str) -> RuntimeApiError:
        return RuntimeApiError(
            "workspace_session_not_found",
            f"workspace session not found: {workspace_id}",
        )


def _session_result(session: WorkspaceSession) -> dict[str, Any]:
    return {
        "directory": str(session.directory),
        "workspaceId": session.workspace_id,
    }


def _required_text(params: dict[str, Any], field: str) -> str:
    value = params.get(field)
    if not isinstance(value, str) or not value.strip():
        raise RuntimeApiError("invalid_request", f"missing required field: {field}")
    return value.strip()


def _optional_bool(params: dict[str, Any], field: str) -> bool:
    value = params.get(field, False)
    if not isinstance(value, bool):
        raise RuntimeApiError("invalid_request", f"{field} must be a boolean")
    return value


def _optional_text(params: dict[str, Any], field: str) -> str:
    value = params.get(field, "")
    if not isinstance(value, str):
        raise RuntimeApiError("invalid_request", f"{field} must be a string")
    return value.strip()
