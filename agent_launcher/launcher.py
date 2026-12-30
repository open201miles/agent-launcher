# SPDX-License-Identifier: MIT
"""
AgentLauncher -- start/stop named, long-running CLI agent sessions.

Generalized from BACH's ``_start_agent``/``_stop_agent`` (system/hub/
agent_launcher.py). Given a name and a block of instructions, this spawns
the selected provider CLI as its own OS process (a visible console window on
Windows by default, or headless), writes the provider's per-agent instruction
file combining the caller's instructions with the current operator-control state
(``OperatorControl``), and tracks the resulting PID in an
``AgentProcessRegistry`` so it can be found and stopped again by name
later -- including from a different invocation of this launcher.

Differs from ``claude_bridge.ClaudeCliSession`` on purpose: that class
drives ONE non-interactive ``claude -p`` call/session synchronously and
returns its output; this one starts an independent, long-running,
interactive-capable process that the caller does not wait on, and that
survives after this call returns (BACH's use case: a persistent named
"boss agent" or "expert" the operator checks in on later).

No BACH dependency: the caller supplies the instructions text directly
(no SKILL.md-folder scanning, no persona database) and the registry/
working-tree roots.
"""

from __future__ import annotations

import errno
import math
import os
import re
import secrets
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from filelock import FileLock, Timeout

from . import registry as registry_module
from .control import OperatorControl
from .process import spawn_named_process
from .providers import (
    ProviderError,
    build_provider_plan,
    find_provider_cli,
    instruction_filename,
    list_codex_mcp_servers,
    normalize_provider,
)
from .registry import AgentProcessIdentityError, AgentProcessRegistry, validate_agent_name
from .windows_jobs import JobFenceError, WindowsJob


def _tool_names(allowed_tools: str) -> list[str]:
    """Base tool names of an allow-list (patterns like `Bash(git *)` reduce to `Bash`), order kept, unique."""
    names: list[str] = []
    for tool in re.split(r"[,\s]+", allowed_tools):
        base = tool.split("(", 1)[0].strip()
        if base and base not in names:
            names.append(base)
    return names


VALID_PERMISSION_MODES = {"restricted", "workspace-write", "full"}
DEFAULT_ALLOWED_TOOLS = "Read,Grep,Glob"
# workspace-write (Claude): a fixed allowlist of file tools. Shell and network tools are the way out of the work
# tree (Claude's Bash sandbox does not exist on native Windows). `claude --restricted` removes the code-running
# tools "unless --tools names them" and --tools is derived from allowed_tools, so a caller-supplied list may
# only NARROW this set, never widen it. The deny list is belt and braces for the shell-like tools.
WORKSPACE_WRITE_TOOLS = "Read,Grep,Glob,Edit,Write"
WORKSPACE_WRITE_ALLOWED_NAMES = frozenset(WORKSPACE_WRITE_TOOLS.split(","))
WORKSPACE_WRITE_DENIED_TOOLS = ("Bash", "PowerShell", "WebFetch", "WebSearch")
_POSIX_GROUP_CONFIRM_TIMEOUT = 3.0
_POSIX_GROUP_POLL_INTERVAL = 0.05
_POSIX_TERM_GRACE = 0.2
_POSIX_SIGTERM = getattr(signal, "SIGTERM", 15)
_POSIX_SIGKILL = getattr(signal, "SIGKILL", 9)


def _posix_group_empty(pgid: int) -> bool:
    """Return whether no signalable process remains in ``pgid``."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return True
        raise
    return False


def _wait_posix_group_empty(pgid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if _posix_group_empty(pgid):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_POSIX_GROUP_POLL_INTERVAL, remaining))


def _signal_posix_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        # The group may have completed between the identity check and the
        # signal. The final empty-group receipt remains the authority.
        return
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return
        raise


def _stop_posix_group(process, pid: int, fence: dict) -> None:
    """Terminate and confirm a launcher-owned POSIX session/process group."""
    pgid = fence["pgid"]
    sid = fence["sid"]
    try:
        current_pgid = os.getpgid(pid)
        current_sid = os.getsid(pid)
    except (OSError, ValueError) as exc:
        raise RuntimeError("POSIX session/process-group identity is unreadable") from exc
    if current_pgid != pgid or current_sid != sid:
        raise RuntimeError("POSIX session/process-group identity differs from receipt")

    _signal_posix_group(pgid, _POSIX_SIGTERM)
    try:
        process.wait(timeout=_POSIX_GROUP_CONFIRM_TIMEOUT)
    except registry_module.psutil.NoSuchProcess:
        pass
    except registry_module.psutil.TimeoutExpired:
        pass

    if not _wait_posix_group_empty(pgid, _POSIX_TERM_GRACE):
        _signal_posix_group(pgid, _POSIX_SIGKILL)
        try:
            process.wait(timeout=_POSIX_GROUP_CONFIRM_TIMEOUT)
        except registry_module.psutil.NoSuchProcess:
            pass
        except registry_module.psutil.TimeoutExpired:
            pass
        if not _wait_posix_group_empty(pgid, _POSIX_GROUP_CONFIRM_TIMEOUT):
            raise RuntimeError("POSIX process group did not become empty")


@dataclass
class ProviderStartReceipt:
    """Native identity for the provider child, distinct from the gate PID."""

    attempt_id: str
    pid: int
    process_create_time: float
    cwd: Path
    executable: Path
    gate_pid: int
    gate_create_time: float
    job_name: str


@dataclass
class ProviderCompletionReceipt:
    """Terminal exit evidence bound to one verified provider start attempt."""

    attempt_id: str
    pid: int
    process_create_time: float
    cwd: Path
    executable: Path
    exit_code: int
    completed_at: datetime


class ProviderCompletionUnavailable(RuntimeError):
    """The provider attempt started but no trustworthy terminal receipt exists."""


@dataclass
class StartResult:
    ok: bool
    message: str
    name: str
    pid: Optional[int] = None
    work_dir: Optional[Path] = None
    already_running: bool = False
    notices: tuple[str, ...] = ()
    attempt_id: Optional[str] = None
    provider_start: Optional[ProviderStartReceipt] = None
    provider_completion: Optional[ProviderCompletionReceipt] = None


def _provider_start_from_metadata(metadata: dict) -> ProviderStartReceipt | None:
    raw = metadata.get("provider_start_receipt")
    if not isinstance(raw, dict) or raw.get("kind") != "provider-start.v1":
        return None
    attempt = raw.get("attempt_id")
    pid, gate_pid = raw.get("provider_pid"), raw.get("gate_pid")
    birth, gate_birth = raw.get("provider_create_time"), raw.get("gate_create_time")
    cwd, executable, fence = raw.get("provider_cwd"), raw.get("provider_exe"), raw.get("fence")
    if (not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt)
            or metadata.get("attempt_id") != attempt
            or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
            or not isinstance(gate_pid, int) or isinstance(gate_pid, bool) or gate_pid <= 0
            or pid == gate_pid
            or not isinstance(birth, (int, float)) or isinstance(birth, bool)
            or not math.isfinite(birth) or birth <= 0
            or not isinstance(gate_birth, (int, float)) or isinstance(gate_birth, bool)
            or not math.isfinite(gate_birth) or gate_birth <= 0
            or not isinstance(cwd, str) or not Path(cwd).is_absolute()
            or not isinstance(executable, str) or not Path(executable).is_absolute()
            or not isinstance(fence, dict) or fence.get("kind") != "windows-job"
            or fence.get("attempt") != attempt
            or fence.get("name") != f"Local\\agent-launcher-{attempt}"):
        return None
    return ProviderStartReceipt(
        attempt_id=attempt, pid=pid, process_create_time=float(birth),
        cwd=Path(cwd), executable=Path(executable), gate_pid=gate_pid,
        gate_create_time=float(gate_birth), job_name=fence["name"],
    )


def _provider_completion_from_metadata(
    metadata: dict, started: ProviderStartReceipt | None,
) -> ProviderCompletionReceipt | None:
    raw = metadata.get("provider_completion_receipt")
    if not isinstance(raw, dict) or raw.get("kind") != "provider-completion.v1" or started is None:
        return None
    exit_code, completed_at = raw.get("exit_code"), raw.get("completed_at")
    if (raw.get("attempt_id") != started.attempt_id
            or raw.get("gate_pid") != started.gate_pid
            or raw.get("provider_pid") != started.pid
            or raw.get("provider_create_time") != started.process_create_time
            or raw.get("provider_cwd") != str(started.cwd)
            or raw.get("provider_exe") != str(started.executable)
            or not isinstance(exit_code, int) or isinstance(exit_code, bool)
            or not -(2 ** 31) <= exit_code <= (2 ** 32 - 1)
            or not isinstance(completed_at, str)):
        return None
    try:
        stamp = datetime.fromisoformat(completed_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None or stamp.utcoffset() != timezone.utc.utcoffset(stamp):
        return None
    return ProviderCompletionReceipt(
        attempt_id=started.attempt_id, pid=started.pid,
        process_create_time=started.process_create_time,
        cwd=started.cwd, executable=started.executable,
        exit_code=exit_code, completed_at=stamp,
    )


def _completion_producer_alive(raw: object) -> bool:
    """Verify the bound process that owns the completion persistence thread."""
    if not isinstance(raw, dict):
        return False
    pid, created = raw.get("pid"), raw.get("process_create_time")
    if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
            or not isinstance(created, (int, float)) or isinstance(created, bool)
            or not math.isfinite(created) or created <= 0):
        return False
    try:
        process = registry_module.psutil.Process(pid)
        return (
            process.is_running()
            and math.isclose(
                process.create_time(), float(created), rel_tol=0.0, abs_tol=0.00001,
            )
        )
    except (registry_module.psutil.Error, OSError, ValueError):
        return False


@dataclass
class AgentLauncher:
    """Spawns and tracks named agent processes under ``work_root``."""

    registry_dir: Path
    work_root: Path
    cli_path: str = ""

    def __post_init__(self) -> None:
        self.registry_dir = Path(self.registry_dir)
        self.work_root = Path(self.work_root)
        self.registry = AgentProcessRegistry(self.registry_dir)
        self._completion_events: dict[tuple[str, str], threading.Event] = {}
        self._completion_errors: dict[tuple[str, str], Exception] = {}

    def work_dir_for(self, name: str) -> Path:
        return self.work_root / f"agent_{validate_agent_name(name)}"

    def control_for(self, name: str) -> OperatorControl:
        return OperatorControl(self.work_dir_for(name))

    def _claim_file(self, name: str) -> Path:
        return self.registry_dir / f"{validate_agent_name(name)}.launch.lock"

    def start(
        self,
        name: str,
        instructions: Optional[str] = None,
        *,
        display_name: Optional[str] = None,
        provider: str = "claude",
        prompt_file: Optional[Path] = None,
        request: str = "",
        model: Optional[str] = None,
        effort: str = "",
        permission_mode: str = "restricted",
        allowed_tools: str = DEFAULT_ALLOWED_TOOLS,
        max_turns: Optional[int] = None,
        plan_mode: bool = False,
        headless: bool = False,
        cwd: Optional[Path] = None,
        allow_unverified: bool = False,
        extra_metadata: Optional[dict] = None,
        command_start_timeout: float | None = None,
        track_provider: bool = False,
        attempt_id: str | None = None,
    ) -> StartResult:
        """Serialize the full named launch, including PID registration."""
        try:
            claim_file = self._claim_file(name)
            self.registry_dir.mkdir(parents=True, exist_ok=True)
            claim = FileLock(str(claim_file))
            claim.acquire(timeout=0)
        except (Timeout, OSError, ValueError) as exc:
            return StartResult(ok=False, name=name, message=f"Launch claim unavailable: {exc}")
        try:
            return self._start_unlocked(
                name,
                instructions,
                display_name=display_name,
                provider=provider,
                prompt_file=prompt_file,
                request=request,
                model=model,
                effort=effort,
                permission_mode=permission_mode,
                allowed_tools=allowed_tools,
                max_turns=max_turns,
                plan_mode=plan_mode,
                headless=headless,
                cwd=cwd,
                allow_unverified=allow_unverified,
                extra_metadata=extra_metadata,
                command_start_timeout=command_start_timeout,
                track_provider=track_provider,
                attempt_id=attempt_id,
            )
        finally:
            claim.release()

    def _start_unlocked(
        self,
        name: str,
        instructions: Optional[str] = None,
        *,
        display_name: Optional[str] = None,
        provider: str = "claude",
        prompt_file: Optional[Path] = None,
        request: str = "",
        model: Optional[str] = None,
        effort: str = "",
        permission_mode: str = "restricted",
        allowed_tools: str = DEFAULT_ALLOWED_TOOLS,
        max_turns: Optional[int] = None,
        plan_mode: bool = False,
        headless: bool = False,
        cwd: Optional[Path] = None,
        allow_unverified: bool = False,
        extra_metadata: Optional[dict] = None,
        command_start_timeout: float | None = None,
        track_provider: bool = False,
        attempt_id: str | None = None,
    ) -> StartResult:
        """Starts a new named agent process, or reports it is already running."""
        if type(track_provider) is not bool:
            return StartResult(ok=False, name=name, message="track_provider must be a bool")
        if track_provider and sys.platform != "win32":
            return StartResult(ok=False, name=name,
                               message="Provider attempt receipts are currently supported on Windows only.")
        if attempt_id is not None and (not isinstance(attempt_id, str)
                                       or not re.fullmatch(r"[0-9a-f]{32}", attempt_id)):
            return StartResult(ok=False, name=name,
                               message="attempt_id must be 32 lowercase hexadecimal characters")
        if attempt_id is not None and not track_provider:
            return StartResult(
                ok=False, name=name,
                message="attempt_id requires track_provider=True",
            )
        completion_producer = None
        if track_provider:
            try:
                producer_pid = os.getpid()
                producer_birth = registry_module.psutil.Process(producer_pid).create_time()
                if (not math.isfinite(producer_birth) or producer_birth <= 0):
                    raise ValueError("completion producer birth time is invalid")
                completion_producer = {
                    "pid": producer_pid,
                    "process_create_time": float(producer_birth),
                }
            except (registry_module.psutil.Error, OSError, ValueError) as exc:
                return StartResult(
                    ok=False, name=name,
                    message=f"Provider tracking refused: completion producer identity unavailable ({exc}).",
                )
        if self.registry._pid_path(name).exists():
            metadata = self.registry.load_metadata(name)
            prior_attempt = metadata.get("attempt_id")
            if attempt_id is not None and prior_attempt != attempt_id:
                return StartResult(ok=False, name=name, pid=metadata.get("pid"),
                                   attempt_id=prior_attempt,
                                   message="A different named launch attempt already exists; refusing a second start.")
            prior_start = _provider_start_from_metadata(metadata)
            prior_completion = _provider_completion_from_metadata(metadata, prior_start)
            if track_provider and prior_completion is not None:
                return StartResult(
                    ok=True, name=name, pid=metadata.get("pid"),
                    work_dir=Path(metadata["work_dir"]) if isinstance(metadata.get("work_dir"), str) else None,
                    attempt_id=prior_attempt, provider_start=prior_start,
                    provider_completion=prior_completion,
                    message=f"Attempt {prior_attempt} already completed; no new process was started.",
                )
            if metadata.get("launch_state") == "pending":
                if not self.registry.recover_finished_pending(name):
                    return StartResult(
                        ok=False, name=name, pid=metadata.get("pid"), attempt_id=prior_attempt,
                        provider_start=prior_start,
                        message="Start refused: pending launch receipt needs recertification.",
                    )
            else:
                try:
                    self.registry.owned_process(name, metadata)
                except AgentProcessIdentityError as exc:
                    return StartResult(
                        ok=False,
                        name=name,
                        message=f"Start refused: existing PID record needs recertification ({exc}).",
                    )
                existing_pid = metadata["pid"]
                return StartResult(
                    ok=False,
                    name=name,
                    pid=existing_pid,
                    already_running=True,
                    attempt_id=prior_attempt,
                    provider_start=prior_start,
                    message=f"Agent '{name}' is already running (PID {existing_pid}).",
                )

        if track_provider:
            attempt_id = attempt_id or secrets.token_hex(16)
            try:
                if self.registry.attempt_was_stopped(name, attempt_id):
                    return StartResult(
                        ok=False, name=name, attempt_id=attempt_id,
                        message="Start refused: this provider attempt was already stopped.",
                    )
            except (OSError, ValueError) as exc:
                return StartResult(
                    ok=False, name=name, attempt_id=attempt_id,
                    message=f"Start refused: attempt history is unreadable ({exc}).",
                )

        if permission_mode not in VALID_PERMISSION_MODES:
            return StartResult(
                ok=False,
                name=name,
                message=f"Invalid permission_mode: {permission_mode!r} "
                f"(expected one of {sorted(VALID_PERMISSION_MODES)}).",
            )
        if permission_mode != "full" and not allowed_tools:
            return StartResult(
                ok=False, name=name, message="allowed_tools must not be empty in restricted mode."
            )
        if permission_mode == "workspace-write":
            if allowed_tools == DEFAULT_ALLOWED_TOOLS:
                allowed_tools = WORKSPACE_WRITE_TOOLS
            requested = _tool_names(allowed_tools)
            outside = [tool for tool in requested if tool not in WORKSPACE_WRITE_ALLOWED_NAMES]
            if outside or not requested:
                return StartResult(
                    ok=False,
                    name=name,
                    message="workspace-write allows only a subset of "
                    f"{WORKSPACE_WRITE_TOOLS.replace(',', ', ')} "
                    f"(not allowed: {', '.join(outside) or 'empty list'}; "
                    f"shell and network tools such as {', '.join(WORKSPACE_WRITE_DENIED_TOOLS)} stay off).",
                )

        try:
            provider_name = normalize_provider(provider)
        except ProviderError as exc:
            return StartResult(ok=False, name=name, message=str(exc))
        if provider_name != "claude" and (max_turns is not None or plan_mode):
            return StartResult(
                ok=False,
                name=name,
                message="max_turns and plan_mode are Claude-only compatibility options.",
            )

        source_path = Path(prompt_file).expanduser().resolve() if prompt_file else None
        if source_path:
            try:
                instruction_text = source_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                return StartResult(
                    ok=False, name=name, message=f"Could not read instruction file: {exc}"
                )
        else:
            instruction_text = instructions or ""
        if not instruction_text.strip():
            return StartResult(ok=False, name=name, message="Instructions must not be empty.")

        selected_cli = find_provider_cli(provider_name, self.cli_path)
        if not selected_cli:
            return StartResult(
                ok=False,
                name=name,
                message=f"'{provider_name}' CLI not found. Is the provider CLI installed?",
            )

        work_dir = self.work_dir_for(name)
        work_dir.mkdir(parents=True, exist_ok=True)
        self.registry_dir.mkdir(parents=True, exist_ok=True)

        launch_cwd = Path(cwd).expanduser().resolve() if cwd else work_dir.resolve()
        if not launch_cwd.is_dir():
            return StartResult(
                ok=False, name=name, message=f"Working directory not found: {launch_cwd}"
            )

        control = OperatorControl(work_dir)
        provider_prompt = work_dir / instruction_filename(provider_name)
        label = display_name or name
        content = (
            f"# Agent: {name}\n\n"
            f'You are the agent "{label}". Follow the instructions below.\n'
            f"{control.render_startup_block()}"
            f"---\n\n"
            f"{instruction_text}"
        )
        try:
            provider_prompt.write_text(content, encoding="utf-8")
        except Exception as exc:
            return StartResult(
                ok=False,
                name=name,
                message=f"Could not write {provider_prompt.name}: {exc}",
            )

        control.clear_pause_request()
        control.clear_checkpoint()

        selected_model = (
            model if model is not None else ("sonnet" if provider_name == "claude" else "")
        )
        actual_request = request.strip() or "Start the named agent session."
        mcp_servers = None
        if permission_mode == "workspace-write" and provider_name == "codex":
            try:
                mcp_servers = list_codex_mcp_servers(selected_cli, launch_cwd)
            except ProviderError as exc:
                return StartResult(ok=False, name=name, message=str(exc))
        try:
            plan = build_provider_plan(
                provider_name,
                prompt_file=provider_prompt,
                request=actual_request,
                cwd=launch_cwd,
                model=selected_model,
                effort=effort,
                session_name=name,
                executable=selected_cli,
                trusted=permission_mode == "full",
                workspace_write=permission_mode == "workspace-write",
                mcp_servers=mcp_servers,
                allow_unverified=allow_unverified,
            )
        except ProviderError as exc:
            return StartResult(ok=False, name=name, message=str(exc))

        commands = [list(command) for command in plan.commands]
        if provider_name == "claude" and permission_mode != "full":
            commands[0][-1:-1] = ["--allowedTools", allowed_tools]
        if provider_name == "claude" and permission_mode == "workspace-write":
            commands[0][-1:-1] = ["--disallowedTools", ",".join(WORKSPACE_WRITE_DENIED_TOOLS)]
            # --tools limits the built-in set itself (allowedTools only pre-approves).
            commands[0][-1:-1] = ["--tools", ",".join(_tool_names(allowed_tools))]
        if provider_name == "claude" and max_turns is not None:
            commands[0][-1:-1] = ["--max-turns", str(max_turns)]
        if provider_name == "claude" and plan_mode:
            commands[0][-1:-1] = ["--plan-mode", "plan"]
        if provider_name == "claude" and permission_mode == "workspace-write" and headless:
            # A headless session cannot answer the interactive workspace-trust dialog of the new agent folder
            # and would hang; `claude --help` documents that -p/--print skips it (print mode: one run, then exit).
            commands[0][1:1] = ["-p"]
        if provider_name == "claude" and permission_mode != "full":
            # --allowedTools/--disallowedTools/--tools are variadic: without `--` the CLI reads the request
            # as one more tool name and never starts the session.
            commands[0][-1:-1] = ["--"]

        metadata = {
            "display_name": display_name,
            "provider": provider_name,
            "model": selected_model,
            "effort": effort,
            "permission_mode": permission_mode,
            "allowed_tools": (
                allowed_tools if provider_name == "claude" and permission_mode != "full" else None
            ),
            "max_turns": max_turns,
            "started": datetime.now().isoformat(),
            "work_dir": str(work_dir),
            "cwd": str(launch_cwd),
            "instruction_file": str(provider_prompt),
            "source_prompt_file": str(source_path) if source_path else None,
            "argv_backend": plan.backend,
            "window_title": None,
            "command_start_timeout": command_start_timeout,
        }
        metadata.update(extra_metadata or {})
        metadata["launch_state"] = "pending"
        if track_provider:
            metadata["attempt_id"] = attempt_id
            metadata["provider_start_possible"] = False
            metadata["provider_state"] = "not-released"
            metadata["provider_completion_state"] = "pending"
            metadata["provider_completion_producer"] = completion_producer

        def certify_spawn(
            pid: int, title: str | None, created: float | None,
            fence: dict | None = None,
        ) -> bool:
            metadata["window_title"] = title
            metadata["fence"] = dict(fence) if fence else None
            self.registry.register(name, pid, metadata)
            receipt = self.registry.load_metadata(name)
            if track_provider:
                metadata["pid"] = receipt.get("pid")
                metadata["process_create_time"] = receipt.get("process_create_time")
            birth = receipt.get("process_create_time")
            return (
                receipt.get("pid") == pid
                and receipt.get("fence") == metadata["fence"]
                and isinstance(birth, (int, float))
                and not isinstance(birth, bool)
                and (created is None or birth == created)
            )

        provider_start_holder: list[ProviderStartReceipt | None] = [None]
        completion_event = threading.Event() if track_provider else None
        if track_provider:
            self._completion_events[(name, attempt_id)] = completion_event

        def reserve_provider_attempt(token: str, gate_pid: int, gate_created: float) -> bool:
            return self.registry.update_attempt(
                name, gate_pid=gate_pid, gate_create_time=gate_created, attempt_id=token,
                values={"provider_start_possible": True, "provider_state": "possible"},
            )

        def certify_provider_start(raw: dict) -> bool:
            try:
                provider_pid = raw.get("provider_pid")
                provider_birth = raw.get("provider_create_time")
                if (raw.get("kind") != "provider-start.v1"
                        or raw.get("attempt_id") != attempt_id
                        or raw.get("gate_pid") != metadata.get("pid")
                        or raw.get("gate_create_time") != metadata.get("process_create_time")
                        or raw.get("provider_parent_pid") != raw.get("gate_pid")
                        or not isinstance(provider_pid, int) or isinstance(provider_pid, bool)
                        or provider_pid <= 0 or provider_pid == raw.get("gate_pid")
                        or not isinstance(provider_birth, (int, float)) or isinstance(provider_birth, bool)
                        or not math.isfinite(provider_birth) or provider_birth <= 0
                        or raw.get("fence") != metadata.get("fence")):
                    return False
                expected_cwd = launch_cwd.resolve(strict=True)
                reported_cwd = Path(raw["provider_cwd"]).resolve(strict=True)
                reported_exe = Path(raw["provider_exe"]).resolve(strict=True)
                process = registry_module.psutil.Process(provider_pid)
                observed_cwd = Path(process.cwd()).resolve(strict=True)
                observed_exe = Path(process.exe()).resolve(strict=True)
                if (reported_cwd != expected_cwd or observed_cwd != expected_cwd
                        or reported_exe != observed_exe
                        or not math.isclose(
                            process.create_time(), float(provider_birth),
                            rel_tol=0.0, abs_tol=0.00001,
                        )
                        or process.ppid() != raw["gate_pid"]):
                    return False
                fence = raw["fence"]
                if (not isinstance(fence, dict) or fence.get("kind") != "windows-job"
                        or fence.get("attempt") != attempt_id
                        or fence.get("name") != f"Local\\agent-launcher-{attempt_id}"):
                    return False
                with WindowsJob.open(fence["name"]) as job:
                    job.require_member(raw["gate_pid"])
                    job.require_member(provider_pid)
                stored = dict(raw)
                stored["provider_cwd"] = str(reported_cwd)
                stored["provider_exe"] = str(reported_exe)
                if not self.registry.update_attempt(
                    name, gate_pid=raw["gate_pid"], gate_create_time=raw["gate_create_time"],
                    attempt_id=attempt_id,
                    values={"provider_start_possible": True, "provider_state": "started",
                            "provider_start_receipt": stored},
                ):
                    return False
                provider_start_holder[0] = _provider_start_from_metadata(
                    self.registry.load_metadata(name))
                return provider_start_holder[0] is not None
            except (
                KeyError, OSError, RuntimeError, TypeError, ValueError,
                registry_module.psutil.Error,
            ):
                return False

        def persist_provider_completion(raw: dict) -> bool:
            try:
                start = provider_start_holder[0] or _provider_start_from_metadata(
                    self.registry.load_metadata(name))
                if start is None:
                    return False
                completed = _provider_completion_from_metadata(
                    {"attempt_id": attempt_id, "provider_completion_receipt": raw}, start)
                if (completed is None or raw.get("gate_pid") != start.gate_pid
                        or completed.completed_at.timestamp() < start.process_create_time):
                    return False
                claim = FileLock(str(self._claim_file(name)))
                claim.acquire(timeout=30)
                try:
                    current = self.registry.load_metadata(name)
                    if (current.get("attempt_id") != attempt_id
                            or current.get("provider_completion_state") != "pending"):
                        return current.get("provider_completion_state") == "complete"
                    saved = self.registry.update_attempt(
                        name, gate_pid=start.gate_pid, gate_create_time=start.gate_create_time,
                        attempt_id=attempt_id,
                    values={"provider_state": "completed",
                            "provider_completion_state": "complete",
                                "provider_completion_receipt": raw},
                    )
                finally:
                    claim.release()
                if saved and completion_event is not None:
                    completion_event.set()
                return saved
            except (OSError, RuntimeError, ValueError, Timeout):
                return False

        def provider_event_error(exc: Exception) -> None:
            self._completion_errors[(name, attempt_id)] = exc
            start = provider_start_holder[0]
            if start is not None:
                try:
                    claim = FileLock(str(self._claim_file(name)))
                    claim.acquire(timeout=30)
                    try:
                        current = self.registry.load_metadata(name)
                        if (current.get("attempt_id") == attempt_id
                                and current.get("provider_completion_state") == "pending"):
                            self.registry.update_attempt(
                                name, gate_pid=start.gate_pid,
                                gate_create_time=start.gate_create_time, attempt_id=attempt_id,
                                values={
                                    "provider_completion_state": "unavailable",
                                    "provider_completion_error": type(exc).__name__,
                                },
                            )
                    finally:
                        claim.release()
                except (OSError, Timeout, ValueError):
                    pass
            if completion_event is not None:
                completion_event.set()

        try:
            spawn_options = {
                "on_spawn": certify_spawn,
                "on_spawn_fenced": certify_spawn,
                "windows_fence": sys.platform == "win32",
                "command_start_timeout": command_start_timeout,
            }
            if track_provider:
                spawn_options.update({
                    "track_provider": True,
                    "attempt_id": attempt_id,
                    "on_provider_start": certify_provider_start,
                    "on_provider_release_possible": reserve_provider_attempt,
                    "on_provider_complete": persist_provider_completion,
                    "on_provider_error": provider_event_error,
                })
            spawn_result = self._spawn(
                name, label, commands, work_dir, headless, launch_cwd, **spawn_options,
            )
            if track_provider:
                pid, window_title, _raw_provider = spawn_result
            else:
                pid, window_title = spawn_result
        except FileNotFoundError:
            return StartResult(
                ok=False,
                name=name,
                attempt_id=attempt_id,
                provider_start=provider_start_holder[0],
                notices=plan.notices,
                message=f"'{provider_name}' CLI not found. Is the provider CLI installed?",
            )
        except Exception as exc:
            return StartResult(
                ok=False,
                name=name,
                attempt_id=attempt_id,
                provider_start=provider_start_holder[0],
                notices=plan.notices,
                message=f"Start failed: {exc}",
            )

        registered = self.registry.load_metadata(name)
        if registered.get("process_create_time") is None:
            return StartResult(
                ok=False,
                name=name,
                pid=pid,
                work_dir=work_dir,
                attempt_id=attempt_id,
                provider_start=provider_start_holder[0],
                notices=plan.notices,
                message=(
                    f"Agent process spawned (PID {pid}), but process identity could not be "
                    "captured; PID record retained for recertification."
                ),
            )

        if not self.registry.mark_launch_active(
            name, pid, registered["process_create_time"],
        ):
            return StartResult(
                ok=False, name=name, pid=pid, work_dir=work_dir, attempt_id=attempt_id,
                provider_start=provider_start_holder[0], notices=plan.notices,
                message="Agent process spawned, but launch receipt changed; recertification required.",
            )

        return StartResult(
            ok=True,
            name=name,
            pid=pid,
            work_dir=work_dir,
            notices=plan.notices,
            attempt_id=attempt_id,
            provider_start=provider_start_holder[0],
            message=f"Agent '{label}' ({name}) started with {provider_name}, PID {pid}.",
        )

    def _spawn(
        self,
        name: str,
        label: str,
        commands: list[list[str]],
        work_dir: Path,
        headless: bool,
        launch_cwd: Path,
        *,
        on_spawn=None,
        on_spawn_fenced=None,
        windows_fence: bool = False,
        command_start_timeout: float | None = None,
        track_provider: bool = False,
        attempt_id: str | None = None,
        on_provider_start=None,
        on_provider_release_possible=None,
        on_provider_complete=None,
        on_provider_error=None,
    ):
        """Platform-specific process spawn. Returns (pid, window_title).

        Delegates to :func:`agent_launcher.process.spawn_named_process`.
        A Windows named launch opts into the pre-GO Job fence; the generic
        primitive remains reusable by other callers with their own receipt
        callback and explicit fence choice."""
        return spawn_named_process(
            name, label, commands, work_dir, headless,
            launch_cwd=launch_cwd, on_spawn=on_spawn,
            on_spawn_fenced=on_spawn_fenced, windows_fence=windows_fence,
            command_start_timeout=command_start_timeout,
            track_provider=track_provider, attempt_id=attempt_id,
            on_provider_start=on_provider_start,
            on_provider_release_possible=on_provider_release_possible,
            on_provider_complete=on_provider_complete,
            on_provider_error=on_provider_error,
        )

    def wait_for_completion(
        self, name: str, attempt_id: str, *, timeout: float | None = None,
    ) -> ProviderCompletionReceipt | None:
        """Wait for a Windows provider completion receipt for one exact attempt.

        Returns ``None`` on caller timeout. An ended or changed attempt without
        a valid terminal receipt raises :class:`ProviderCompletionUnavailable`.
        """
        if not isinstance(attempt_id, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt_id):
            raise ValueError("attempt_id must be 32 lowercase hexadecimal characters")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be a non-negative number of seconds or None")
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        while True:
            metadata = self.registry.load_metadata(name)
            if not metadata or metadata.get("attempt_id") != attempt_id:
                raise ValueError("named launch attempt changed or is unavailable")
            started = _provider_start_from_metadata(metadata)
            completed = _provider_completion_from_metadata(metadata, started)
            if completed is not None:
                return completed
            if started is None:
                raise ProviderCompletionUnavailable(
                    f"Provider attempt {attempt_id} has no verified start receipt"
                )
            if metadata.get("provider_completion_state") == "unavailable":
                reason = metadata.get("provider_completion_error", "completion receipt rejected")
                raise ProviderCompletionUnavailable(
                    f"Provider attempt {attempt_id} has no verified terminal receipt: {reason}"
                )
            if not _completion_producer_alive(metadata.get("provider_completion_producer")):
                outcome, observed = self._mark_lost_completion_producer(
                    name, attempt_id, started,
                )
                if observed is not None:
                    return observed
                if outcome == "unavailable":
                    raise ProviderCompletionUnavailable(
                        f"Provider attempt {attempt_id} has no terminal receipt; "
                        "its bound completion producer has ended or changed identity."
                    )
                if outcome == "unpersisted":
                    raise ProviderCompletionUnavailable(
                        f"Provider attempt {attempt_id} has no terminal receipt; "
                        "the producer is gone and the unavailable state could not be persisted."
                    )
                if outcome == "changed":
                    raise ValueError("named launch attempt changed or is unavailable")
                if (outcome == "retry" and deadline is not None
                        and time.monotonic() >= deadline):
                    raise ProviderCompletionUnavailable(
                        f"Provider attempt {attempt_id} has no terminal receipt; "
                        "its completion producer is gone."
                    )
            error = self._completion_errors.get((name, attempt_id))
            if error is not None:
                raise ProviderCompletionUnavailable(
                    f"Provider attempt {attempt_id} has no verified terminal receipt: {error}"
                ) from error
            try:
                self.registry.owned_process(name, metadata)
            except AgentProcessIdentityError:
                # The runner may have exited after writing its completion frame
                # while the monitor is still validating and persisting it.
                # Keep observing the attempt through the caller's deadline;
                # the monitor records an explicit unavailable state on failure.
                pass
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                if not _completion_producer_alive(metadata.get("provider_completion_producer")):
                    raise ProviderCompletionUnavailable(
                        f"Provider attempt {attempt_id} has no terminal receipt; "
                        "its completion producer is gone."
                    )
                return None
            event = self._completion_events.get((name, attempt_id))
            if event is not None:
                event.wait(0.05 if remaining is None else min(0.05, remaining))
            else:
                time.sleep(0.05 if remaining is None else min(0.05, remaining))

    def _mark_lost_completion_producer(
        self, name: str, attempt_id: str, started: ProviderStartReceipt,
    ) -> tuple[str, ProviderCompletionReceipt | None]:
        """Record producer loss under the same claim used by completion commits."""
        claim = FileLock(str(self._claim_file(name)))
        try:
            claim.acquire(timeout=0)
        except (Timeout, OSError, ValueError):
            return "retry", None
        try:
            metadata = self.registry.load_metadata(name)
            if not metadata or metadata.get("attempt_id") != attempt_id:
                return "changed", None
            current_start = _provider_start_from_metadata(metadata)
            if current_start != started:
                return "changed", None
            completed = _provider_completion_from_metadata(metadata, current_start)
            if completed is not None:
                return "complete", completed
            if metadata.get("provider_completion_state") == "unavailable":
                return "unavailable", None
            if _completion_producer_alive(metadata.get("provider_completion_producer")):
                return "retry", None
            updated = self.registry.update_attempt(
                name, gate_pid=started.gate_pid,
                gate_create_time=started.gate_create_time, attempt_id=attempt_id,
                values={
                    "provider_completion_state": "unavailable",
                    "provider_completion_error": "completion producer exited or changed identity",
                },
            )
            return ("unavailable" if updated else "unpersisted"), None
        except (OSError, ValueError, TypeError):
            return "unpersisted", None
        finally:
            claim.release()

    def stop(self, name: str) -> StartResult:
        """Serialize stop with launch for the same registry name."""
        try:
            claim_file = self._claim_file(name)
            self.registry_dir.mkdir(parents=True, exist_ok=True)
            claim = FileLock(str(claim_file))
            claim.acquire(timeout=0)
        except (Timeout, OSError, ValueError) as exc:
            return StartResult(ok=False, name=name, message=f"Stop claim unavailable: {exc}")
        try:
            result = self._stop_unlocked(name)
        finally:
            claim.release()
        if result.ok:
            # A completion monitor takes this claim once the stopped provider's pipe closes.
            # Wait for it, so that the name is free when stop() returns.
            for key, event in list(self._completion_events.items()):
                if key[0] == name:
                    event.wait(5)
                    del self._completion_events[key]
        return result

    def _stop_unlocked(self, name: str) -> StartResult:
        """Stops a running named agent. Idempotent: stopping an agent that
        is not running is reported, not treated as an error the caller
        must guard against."""
        if not self.registry._pid_path(name).exists():
            return StartResult(
                ok=False, name=name, message=f"Agent '{name}' is not running (nothing to stop)."
            )
        metadata = self.registry.load_metadata(name)
        pid = metadata.get("pid") if isinstance(metadata, dict) else None
        try:
            process = self.registry.owned_process(name, metadata)
        except AgentProcessIdentityError as exc:
            return StartResult(ok=False, name=name, pid=pid, message=f"Stop refused: {exc}")

        if sys.platform == "win32":
            fence = metadata.get("fence")
            if not isinstance(fence, dict) or fence.get("kind") != "windows-job":
                return StartResult(
                    ok=False, name=name, pid=pid,
                    message="Stop refused: OS-held Windows Job fence receipt is missing.",
                )
            attempt = fence.get("attempt")
            if (
                not isinstance(attempt, str) or len(attempt) != 32
                or any(char not in "0123456789abcdef" for char in attempt)
                or fence.get("name") != f"Local\\agent-launcher-{attempt}"
            ):
                return StartResult(
                    ok=False, name=name, pid=pid,
                    message="Stop refused: Windows Job fence identity is invalid.",
                )
            try:
                with WindowsJob.open(fence["name"]) as job:
                    job.require_member(pid)
                    if job.active_processes() < 1:
                        raise JobFenceError("Job lacks a live host membership receipt")
                    job.terminate_and_confirm_empty()
            except (JobFenceError, OSError, ValueError) as exc:
                return StartResult(
                    ok=False, name=name, pid=pid,
                    message=f"Stop refused: Windows Job tree completion unverified ({exc}).",
                )
            if metadata.get("provider_start_possible") is True:
                try:
                    tombstoned = self.registry.record_stopped_attempt(metadata)
                except (OSError, ValueError, TypeError):
                    tombstoned = False
                if not tombstoned:
                    return StartResult(
                        ok=False, name=name, pid=pid,
                        message=(
                            "Job empty, but the provider attempt tombstone could not be "
                            "verified; registry record retained."
                        ),
                    )
            try:
                self.registry.unregister(name)
                self.control_for(name).clear_pause_request()
            except OSError as exc:
                return StartResult(
                    ok=False, name=name, pid=pid,
                    message=f"Job empty but registry cleanup failed: {exc}",
                )
            return StartResult(
                ok=True, name=name, pid=pid,
                message=f"Agent '{name}' (PID {pid}) stopped; Windows Job empty.",
            )

        fence = metadata.get("fence")
        if not isinstance(fence, dict) or fence.get("kind") != "posix-process-group":
            return StartResult(
                ok=False, name=name, pid=pid,
                message=(
                    "Stop refused: kernel-backed POSIX session/process-group fence "
                    "receipt is missing."
                ),
            )
        pgid = fence.get("pgid")
        sid = fence.get("sid")
        if (
            isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 0
            or isinstance(sid, bool) or not isinstance(sid, int) or sid <= 0
            or pgid != pid or sid != pid
        ):
            return StartResult(
                ok=False, name=name, pid=pid,
                message="Stop refused: POSIX session/process-group fence identity is invalid.",
            )
        try:
            _stop_posix_group(process, pid, fence)
        except Exception as exc:
            return StartResult(
                ok=False, name=name, pid=pid,
                message=f"Stop refused: POSIX process-group completion unverified ({exc}).",
            )

        self.registry.unregister(name)
        self.control_for(name).clear_pause_request()
        return StartResult(
            ok=True, name=name, pid=pid,
            message=f"Agent '{name}' (PID {pid}) stopped; POSIX process group empty.",
        )
