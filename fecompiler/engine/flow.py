"""Flow engine: step ordering, state, provenance, and stale-result handling."""

from __future__ import annotations

import logging
import signal
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from fecompiler.allflow.profile import flow_steps
from fecompiler.tools.common.process import stop_step_sessions
from fecompiler.tools.common.tool_config import tool_config
from fecompiler.allflow.steps import step_directory_name
from fecompiler.analysis import (
    clear_step_qor,
    step_qor_source_revision,
    write_step_qor,
)
from fecompiler.data import workspace as workspace_data
from fecompiler.data.step import StateEnum
from fecompiler.data.workspace import WorkspaceStep
from fecompiler.engine.provenance import (
    build_step_provenance,
    matches_step_provenance,
    output_fingerprint,
)
from fecompiler.engine.resource_usage import StepUsage
from fecompiler.tools.common.rtl_inputs import workspace_input_fingerprint
from fecompiler.tools.fe import builder


class EngineFlow:
    def __init__(self, workspace: dict[str, Any]) -> None:
        self.workspace = workspace
        self.workspace_steps: list[WorkspaceStep] = []
        self.flow = workspace_data.load_flow(Path(self.workspace["flow_path"]))
        self._sync_flow_steps()
        self._flow_logger = _build_flow_logger(workspace["directory"])

    def has_init(self) -> bool:
        return len(self.flow.get("steps", [])) > 0

    def _sync_flow_steps(self) -> None:
        """Make flow.json compatible with the workspace's frontend profile.

        Preserves state/runtime/info for matched steps and appends any newly added
        default steps with Unstart state.
        """
        existing = self.flow.get("steps", [])
        if not existing:
            return

        index = {(s.get("name"), s.get("tool")): s for s in existing}
        synced: list[dict[str, Any]] = []
        changed = False

        expected_steps = flow_steps(tool_config(self.workspace))
        for name, tool in expected_steps:
            matched = index.pop((name, tool), None)
            if matched is None:
                changed = True
                synced.append(_new_flow_step(name, tool))
                continue
            synced.append(matched)

        # Drop steps outside the selected profile.
        if index:
            changed = True

        if [(s.get("name"), s.get("tool")) for s in existing] != [
            (s.get("name"), s.get("tool")) for s in synced
        ]:
            changed = True

        if changed:
            self.flow["steps"] = synced
            self.save()

    def init_default_steps(self) -> None:
        self.flow["steps"] = [
            _new_flow_step(name, tool)
            for name, tool in flow_steps(tool_config(self.workspace))
        ]
        self.save()

    def load(self) -> None:
        self.flow = workspace_data.load_flow(Path(self.workspace["flow_path"]))
        self._rebuild_workspace_steps()

    def save(self) -> None:
        workspace_data.save_flow(Path(self.workspace["flow_path"]), self.flow)

    def clear_states(self) -> None:
        steps = self.flow.get("steps", [])
        for step in steps:
            step["state"] = StateEnum.Unstart.value
            _forget_result(step)
            step["info"] = {}
        self.save()
        self._clear_invalidated_outputs(steps)

    def refresh_stale_states(self) -> bool:
        """Invalidate successful steps whose inputs, config, tools, or upstream changed."""
        invalidated = []
        for step, reason, stale_from in stale_steps(
            self.workspace, self.flow.get("steps", [])
        ):
            if self._mark_step_stale(step, reason, stale_from):
                invalidated.append(step)
        if invalidated:
            self.save()
            self._clear_invalidated_outputs(invalidated)
        return bool(invalidated)

    def clear_stale_ongoing_states(self) -> bool:
        changed = False
        for step in self.flow.get("steps", []):
            if step.get("state") != StateEnum.Ongoing.value:
                continue
            self.recover_interrupted_step(step)
            changed = True
        if changed:
            self.save()
        return changed

    def recover_interrupted_step(self, step: dict[str, Any]) -> None:
        """Recover one stale step after the caller has excluded live owners."""
        directory = self._step_directory(step)
        stop_step_sessions(directory)
        step["state"] = StateEnum.Incomplete.value
        _forget_result(step)
        info = step.get("info")
        if isinstance(info, dict):
            info.pop("runtime_operation", None)
        clear_step_qor(directory)

    def get_step(self, name: str, tool: str) -> dict[str, Any] | None:
        for step in self.flow.get("steps", []):
            if step.get("name") == name and step.get("tool") == tool:
                return step
        return None

    def set_state(
        self,
        *,
        name: str,
        tool: str,
        state: StateEnum,
        runtime: str | None = None,
        peak_memory: float | None = None,
        clear_runtime_operation: bool = False,
        runtime_seconds: float | None = None,
    ) -> bool:
        step = self.get_step(name, tool)
        if step is None:
            return False
        step["state"] = state.value
        if state == StateEnum.Incomplete:
            step.pop("provenance", None)
        if runtime is not None:
            step["runtime"] = runtime
        if runtime_seconds is not None:
            # "runtime" is whole seconds; this keeps the exact duration.
            step["runtime_s"] = runtime_seconds
        if peak_memory is not None:
            step["peak memory (mb)"] = peak_memory
        if clear_runtime_operation:
            info = step.get("info")
            if isinstance(info, dict):
                info.pop("runtime_operation", None)
        self.save()
        return True

    def _start_step(self, step: WorkspaceStep, observer: Any | None, started_at: float) -> None:
        flow_step = self.get_step(step.name, step.tool)
        if flow_step is None:
            raise RuntimeError(f"cannot persist runtime operation marker for {step.name}({step.tool})")
        marker = getattr(observer, "runtime_operation", None)
        flow_step["state"] = StateEnum.Ongoing.value
        _forget_result(flow_step)
        info = flow_step.get("info")
        if not isinstance(info, dict):
            info = {}
            flow_step["info"] = info
        info.pop("io_error", None)
        if marker:
            info["runtime_operation"] = {
                **marker,
                "started_at": started_at,
            }
        else:
            info.pop("runtime_operation", None)
        self.save()

    def is_flow_success(self) -> bool:
        return all(x.get("state") == StateEnum.Success.value for x in self.flow.get("steps", []))

    def create_step_workspaces(self) -> list[dict[str, str]]:
        """Build step workspace dirs on disk and return a summary list."""
        self._rebuild_workspace_steps()
        for ws_step in self.workspace_steps:
            builder.build_step_space(ws_step)
            builder.build_step_config(ws_step)
        return [
            {
                "step": ws_step["name"],
                "tool": ws_step["tool"],
                "directory": ws_step["directory"],
            }
            for ws_step in self.workspace_steps
        ]

    def _rebuild_workspace_steps(self) -> None:
        """Reconstruct workspace_steps from flow + workspace (no disk writes).
        Called on load() so workspace_steps survives a server restart.
        """
        self.workspace_steps = [
            builder.build_step(
                workspace=self.workspace,
                step_name=flow_step["name"],
                tool=flow_step["tool"],
            )
            for flow_step in self.flow.get("steps", [])
        ]

    def get_workspace_step(self, name: str) -> dict[str, Any] | None:
        for step in self.workspace_steps:
            if step["name"] == name:
                return step
        return None

    def run_all(self, rerun: bool = False) -> tuple[bool, list[dict[str, str]]]:
        if rerun:
            self.clear_states()
        reports: list[dict[str, str]] = []
        for ws_step in self.workspace_steps:
            state = self.run_step(ws_step["name"], rerun=rerun)
            reports.append(
                {
                    "step": ws_step["name"],
                    "tool": ws_step["tool"],
                    "state": state.value,
                    "log_file": ws_step["log"]["file"],
                },
            )
            if state != StateEnum.Success:
                return False, reports
        return True, reports

    def run_step(
        self,
        step_name: str,
        rerun: bool = False,
        *,
        observer: Any | None = None,
        rerun_suffix: bool = False,
    ) -> StateEnum:
        ws_step = self.get_workspace_step(step_name)
        if ws_step is None:
            return StateEnum.Invalid

        flow_step = self.get_step(ws_step["name"], ws_step["tool"])
        if flow_step is None:
            return StateEnum.Invalid

        if self.workspace.get("rtl_project_root"):
            from fecompiler.data.rtl_project import check_binding
            check_binding(self.workspace, step_name)
        self.refresh_stale_states()
        if not rerun and flow_step.get("state") == StateEnum.Success.value:
            on_reused = getattr(observer, "on_step_reused", None)
            if callable(on_reused):
                on_reused(ws_step)
            return StateEnum.Success

        upstream = self._upstream_provenance(step_name)
        provenance = build_step_provenance(self.workspace, ws_step.name, ws_step.tool, upstream)
        provenance["started_at"] = _utc_now()
        # A forced single step can reproduce its previously verified result.
        # Keep candidates in memory only. A crash must never publish them as current.
        previous = flow_step.get("provenance")
        candidates: dict[str, dict[str, Any]] = {}
        if previous and flow_step["state"] == StateEnum.Success.value and not rerun_suffix:
            steps = self.flow["steps"]
            for step in steps[steps.index(flow_step) + 1:]:
                if step["state"] != StateEnum.Success.value:
                    break
                candidates[step["name"]] = deepcopy(step)
        self._clear_step_stale(flow_step)
        _remember_success(flow_step)
        downstream = self._mark_downstream_stale(step_name, "upstream step was restarted")
        start = time.time()
        # Persist the whole invalidation before removing any old reports.
        # Even the first unlink can fail or be interrupted.
        self._start_step(ws_step, observer, start)
        try:
            self._clear_invalidated_outputs([s for s in downstream if s["name"] not in candidates])
            clear_step_qor(ws_step.directory)
            initial_qor_source_revision = step_qor_source_revision(ws_step)
        except BaseException as error:
            if isinstance(error, OSError):
                flow_step["info"]["io_error"] = str(error)
            self.set_state(
                name=ws_step.name,
                tool=ws_step.tool,
                state=StateEnum.Incomplete,
                clear_runtime_operation=True,
            )
            raise
        self._step_usage = StepUsage()
        self._flow_logger.info("[START]   %-20s  tool=%s", step_name, ws_step.tool)
        restore_signal_handlers = _install_interruption_handlers()
        from fecompiler.runtime.subflow_events import subflow_observer

        pending_steps = self.flow["steps"]
        try:
            with subflow_observer(observer):
                self._run_single_step(ws_step)
            success = self._check_step_result(ws_step)
            runtime = _format_runtime(time.time() - start)
            self._write_step_qor(ws_step, success)
            if success:
                provenance["finished_at"] = _utc_now()
                provenance["output_fingerprint"] = step_output_fingerprint(ws_step)
                flow_step["provenance"] = provenance
                if candidates:
                    self.flow["steps"] = self._verified_steps(flow_step, previous, candidates)
                self._finish_step(ws_step, StateEnum.Success, runtime)
                self._flow_logger.info("[SUCCESS] %-20s  elapsed=%s", step_name, runtime)
                return StateEnum.Success
            self._finish_step(ws_step, StateEnum.Incomplete, runtime)
            self._flow_logger.warning("[FAILED]  %-20s  elapsed=%s", step_name, runtime)
            return StateEnum.Incomplete
        except Exception as error:
            self.flow["steps"] = pending_steps
            runtime = _format_runtime(time.time() - start)
            if isinstance(error, OSError):
                flow_step["info"]["io_error"] = str(error)
            logger.exception("step %r failed unexpectedly", step_name)
            _append_step_log(ws_step, f"[ERROR] {type(error).__name__}: {error}")
            if step_qor_source_revision(ws_step) == initial_qor_source_revision:
                clear_step_qor(ws_step.directory)
            else:
                try:
                    self._write_step_qor(ws_step, False)
                except Exception:
                    logger.exception("failed to write failure QoR artifacts for step %r", step_name)
                    clear_step_qor(ws_step.directory)
            self._finish_step(ws_step, StateEnum.Incomplete, runtime)
            self._flow_logger.error("[ERROR]   %-20s  elapsed=%s", step_name, runtime)
            return StateEnum.Incomplete
        except BaseException as exc:
            self.flow["steps"] = pending_steps
            runtime = _format_runtime(time.time() - start)
            clear_step_qor(ws_step.directory)
            self._finish_step(ws_step, StateEnum.Incomplete, runtime)
            if _is_interruption(exc):
                self._flow_logger.warning("[CANCEL]  %-20s  elapsed=%s", step_name, runtime)
            else:
                self._flow_logger.error("[ABORT]   %-20s  elapsed=%s", step_name, runtime)
            raise
        finally:
            self._step_usage.stop()
            restore_signal_handlers()

    def _finish_step(self, step: WorkspaceStep, state: StateEnum, runtime: str) -> None:
        usage = getattr(self, "_step_usage", None)
        seconds, peak_memory = usage.stop() if usage is not None else (None, 0.0)
        self.set_state(
            name=step.name,
            tool=step.tool,
            state=state,
            runtime=runtime,
            peak_memory=peak_memory,
            clear_runtime_operation=True,
            runtime_seconds=seconds,
        )

    def _run_single_step(self, step: WorkspaceStep) -> None:
        from fecompiler.tools.fe import get_step_registry

        handler = get_step_registry().get(step.name)
        if handler is None:
            raise RuntimeError(f"no step handler registered for: {step.name}")
        handler.run(step, self.workspace)

    def _check_step_result(self, step: WorkspaceStep) -> bool:
        from fecompiler.tools.fe import get_step_registry

        handler = get_step_registry().get(step.name)
        if handler is None:
            return False
        return handler.check_result(step)

    def _write_step_qor(self, step: WorkspaceStep, success: bool) -> None:
        write_step_qor(step, self.workspace, success)

    def _upstream_provenance(self, step_name: str) -> dict[str, Any] | None:
        upstream: dict[str, Any] | None = None
        for step in self.flow.get("steps", []):
            if step.get("name") == step_name:
                break
            if step.get("state") == StateEnum.Success.value and isinstance(step.get("provenance"), dict):
                upstream = step["provenance"]
            else:
                upstream = None
        return upstream

    def _verified_steps(
        self,
        step: dict[str, Any],
        previous: dict[str, Any],
        candidates: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Check the entire proposed chain before publishing any restored results."""
        current = step["provenance"]
        steps = self.flow["steps"]
        if (
            previous["signature"] == current["signature"]
            and previous["output_fingerprint"] == current["output_fingerprint"]
        ):
            proposed = [candidates.get(s["name"], s) for s in steps]
            # Validate against the just-finished step, not its in-progress marker.
            proposed[steps.index(step)] = dict(step, state=StateEnum.Success.value, info={})
            invalid = {s["name"] for s, _, _ in stale_steps(self.workspace, proposed)}
        else:
            invalid = set(candidates)
        discarded = [s for s in steps if s["name"] in candidates and s["name"] in invalid]
        self._clear_invalidated_outputs(discarded)
        return [s if s["name"] in invalid else candidates.get(s["name"], s) for s in steps]

    def _mark_downstream_stale(self, step_name: str, reason: str) -> list[dict[str, Any]]:
        found = False
        invalidated = []
        for step in self.flow.get("steps", []):
            if step.get("name") == step_name:
                found = True
                continue
            if found and self._mark_step_stale(step, reason, step_name):
                invalidated.append(step)
        return invalidated

    def _mark_step_stale(
        self, step: dict[str, Any], reason: str, stale_from: str
    ) -> bool:
        if step.get("state") == StateEnum.Ongoing.value:
            return False
        info = step.get("info") if isinstance(step.get("info"), dict) else {}
        if (
            step.get("state") == StateEnum.Unstart.value
            and "provenance" not in step
            and info.get("stale") is not True
        ):
            return False
        already_stale = (
            step.get("state") == StateEnum.Unstart.value
            and info.get("stale") is True
            and info.get("stale_reason") == reason
            and info.get("stale_from") == stale_from
            and "provenance" not in step
        )
        if already_stale:
            return False
        _remember_success(step)
        step["state"] = StateEnum.Unstart.value
        _forget_result(step)
        info.update({"stale": True, "stale_reason": reason, "stale_from": stale_from})
        step["info"] = info
        return True

    def _step_directory(self, step: dict[str, Any]) -> Path:
        return Path(self.workspace["directory"]) / step_directory_name(
            step["name"], step["tool"]
        )

    def _clear_invalidated_outputs(self, steps: list[dict[str, Any]]) -> None:
        for step in steps:
            directory = self._step_directory(step)
            clear_step_qor(directory)
            builder.reset_step_config(directory)

    @staticmethod
    def _clear_step_stale(step: dict[str, Any]) -> None:
        info = step.get("info") if isinstance(step.get("info"), dict) else {}
        for key in ("stale", "stale_reason", "stale_from"):
            info.pop(key, None)
        step["info"] = info


def _remember_success(step: dict[str, Any]) -> None:
    """Keep the last completion time for display only, never as proof of success."""
    proof = step.get("provenance")
    info = step.get("info")
    if step.get("state") == StateEnum.Success.value and isinstance(proof, dict) and isinstance(info, dict):
        finished = proof.get("finished_at")
        if isinstance(finished, str) and finished:
            info["previous_success_at"] = finished


def _forget_result(step: dict[str, Any]) -> None:
    step["runtime"] = ""
    step.pop("runtime_s", None)
    step["peak memory (mb)"] = 0
    step.pop("provenance", None)


def stale_steps(
    workspace: dict[str, Any], steps: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], str, str]]:
    """Find the steps whose recorded result no longer matches the workspace.

    Returns ``(step, reason, stale_from)`` in flow order: the first successful
    step whose inputs, configuration, tools, or outputs changed, then every step after
    it. Nothing is modified, so inspection commands can call this too.
    """
    found: list[tuple[dict[str, Any], str, str]] = []
    upstream: dict[str, Any] | None = None
    stale_from = ""
    source: dict[str, Any] | None = None
    for step in steps:
        name = str(step.get("name", ""))
        provenance = step.get("provenance") if isinstance(step.get("provenance"), dict) else None
        if stale_from:
            found.append((step, f"upstream step {stale_from} is stale", stale_from))
            continue

        if str(step.get("state", "")) != StateEnum.Success.value:
            upstream = None
            continue

        info = step.get("info", {})
        if (
            not isinstance(info, dict) or info.get("stale")
            or "io_error" in info or "runtime_operation" in info
        ):
            stale_from = name
            found.append((step, "step metadata conflicts with success", stale_from))
            continue
        if provenance is None:
            stale_from = name
            found.append((step, "step result has no provenance", stale_from))
            continue
        if source is None:
            source = workspace_input_fingerprint(workspace)
        expected = build_step_provenance(
            workspace, name, str(step.get("tool", "")), upstream, source=source
        )
        if not matches_step_provenance(provenance, expected):
            stale_from = name
            found.append((step, _provenance_change_reason(provenance, expected), stale_from))
            continue
        if "coverage_sources" in provenance and provenance["coverage_sources"] != expected.get("coverage_sources"):
            stale_from = name
            found.append((step, "RTL or header version differs from simulation", stale_from))
            continue
        built = builder.build_step(workspace=workspace, step_name=name, tool=step["tool"])
        if provenance.get("output_fingerprint") != step_output_fingerprint(built):
            stale_from = name
            found.append((step, "step outputs changed or lack hashes", stale_from))
            continue
        upstream = provenance
    return found


def _new_flow_step(name: str, tool: str) -> dict[str, Any]:
    return {
        "name": name,
        "tool": tool,
        "state": StateEnum.Unstart.value,
        "runtime": "",
        "peak memory (mb)": 0,
        "info": {},
    }


def step_output_fingerprint(step: WorkspaceStep) -> str:
    paths = [
        step.output.get("json", ""),
        step.report.get("step", ""),
        step.analysis.get("metrics", ""),
        step.analysis.get("qor_metrics", ""),
        step.analysis.get("qor_summary", ""),
        step.analysis.get("qor_hotspots", ""),
        step.subflow.get("path", ""),
    ]
    if step.name == "sim":
        report = Path(step.report["dir"])
        paths.extend(str(report / name) for name in ("cases.json", "coverage.json"))
    return output_fingerprint(paths)


def _provenance_change_reason(previous: dict[str, Any], current: dict[str, Any]) -> str:
    changed: list[str] = []
    for key, label in (
        ("input_fingerprint", "inputs"),
        ("config_fingerprint", "configuration"),
        ("tool_fingerprint", "tools or resources"),
    ):
        if str(previous.get(key, "")) != str(current.get(key, "")):
            changed.append(label)
    return f"step {'/'.join(changed) if changed else 'provenance'} changed"


def _append_step_log(step: WorkspaceStep, line: str) -> None:
    """Record why a step stopped in its own log, where users look first."""
    try:
        with Path(step.log["file"]).open("a", encoding="utf-8") as stream:
            stream.write(line.rstrip("\n") + "\n")
    except (OSError, KeyError, TypeError):
        pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_runtime(seconds: float) -> str:
    sec = int(max(seconds, 0))
    hh = sec // 3600
    mm = (sec % 3600) // 60
    ss = sec % 60
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def _build_flow_logger(workspace_dir: str) -> logging.Logger:
    """Return a logger that writes to <workspace>/log/log.txt."""
    import logging.handlers

    log_path = Path(workspace_dir) / "log" / "log.txt"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    log = logging.getLogger(f"fecompiler.flow.{Path(workspace_dir).name}")
    log.setLevel(logging.DEBUG)
    log.propagate = False

    # avoid adding duplicate handlers if EngineFlow is recreated
    if not log.handlers:
        handler = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s  %(levelname)-8s  %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        ))
        log.addHandler(handler)

    return log


def _is_interruption(exc: BaseException) -> bool:
    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return True
    return isinstance(exc, OSError) and getattr(exc, "errno", None) in {
        getattr(signal, "SIGINT", 2),
        getattr(signal, "SIGTERM", 15),
    }


def _install_interruption_handlers():
    previous: dict[int, Any] = {}

    def handle_interruption(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, handle_interruption)
        except (ValueError, OSError):
            continue

    def restore() -> None:
        for signum, handler in previous.items():
            try:
                signal.signal(signum, handler)
            except (ValueError, OSError):
                continue

    return restore
