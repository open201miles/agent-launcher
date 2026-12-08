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
import os
import re
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional
from filelock import FileLock, Timeout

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
from .registry import AgentProcessRegistry, AgentProcessIdentityError, validate_agent_name
from . import registry as registry_module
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
class StartResult:
    ok: bool
    message: str
    name: str
    pid: Optional[int] = None
    work_dir: Optional[Path] = None
    already_running: bool = False
    notices: tuple[str, ...] = ()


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
    ) -> StartResult:
        """Starts a new named agent process, or reports it is already running."""
        if self.registry._pid_path(name).exists():
            metadata = self.registry.load_metadata(name)
            if metadata.get("launch_state") == "pending":
                if not self.registry.recover_finished_pending(name):
                    return StartResult(
                        ok=False, name=name,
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
                    message=f"Agent '{name}' is already running (PID {existing_pid}).",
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

        def certify_spawn(
            pid: int, title: str | None, created: float | None,
            fence: dict | None = None,
        ) -> bool:
            metadata["window_title"] = title
            metadata["fence"] = dict(fence) if fence else None
            self.registry.register(name, pid, metadata)
            receipt = self.registry.load_metadata(name)
            birth = receipt.get("process_create_time")
            return (
                receipt.get("pid") == pid
                and receipt.get("fence") == metadata["fence"]
                and isinstance(birth, (int, float))
                and not isinstance(birth, bool)
                and (created is None or birth == created)
            )

        try:
            pid, window_title = self._spawn(
                name, label, commands, work_dir, headless, launch_cwd,
                on_spawn=certify_spawn,
                on_spawn_fenced=certify_spawn,
                windows_fence=sys.platform == "win32",
                command_start_timeout=command_start_timeout,
            )
        except FileNotFoundError:
            return StartResult(
                ok=False,
                name=name,
                notices=plan.notices,
                message=f"'{provider_name}' CLI not found. Is the provider CLI installed?",
            )
        except Exception as exc:
            return StartResult(
                ok=False,
                name=name,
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
                ok=False, name=name, pid=pid, work_dir=work_dir, notices=plan.notices,
                message="Agent process spawned, but launch receipt changed; recertification required.",
            )

        return StartResult(
            ok=True,
            name=name,
            pid=pid,
            work_dir=work_dir,
            notices=plan.notices,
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
        )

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
            return self._stop_unlocked(name)
        finally:
            claim.release()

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
