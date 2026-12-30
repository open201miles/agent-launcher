# SPDX-License-Identifier: MIT
"""
spawn_named_process -- generic, platform-aware named-process spawn.

Extracted from ``AgentLauncher._spawn`` (2026-08-19), now a public, reusable
primitive instead of a private method bound to launching ``claude`` specifically.
OC-B added a providerless spawn gate and identity receipt; this is no longer an
identical-behaviour pure refactor. ``AgentLauncher.start()`` builds a
provider command chain and delegates spawning here; a second caller that needs to
start and PID-track an ARBITRARY named command (not a Claude Code agent) can
use this directly together with :class:`agent_launcher.registry.
AgentProcessRegistry` -- without re-solving the Windows PID-stability trick
this module already carries (see ``README.md`` "Extraction Boundary": a bare
``start``-launched process only exposes the short-lived launcher PID, not the
real one, unless routed through a stable, tree-owning process host).

The process primitive remains provider-agnostic. Provider argv and instruction
files live in :mod:`agent_launcher.providers` and :mod:`agent_launcher.launcher`;
a caller starting a different kind of process (a web server, a daemon) still
only needs "run this argv under this name, tracked, cross-platform."
"""

from __future__ import annotations

import errno
import json
import math
import os
import re
import secrets
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path, PureWindowsPath
from typing import Callable, Mapping, Optional

import psutil

from .windows_jobs import WindowsJob

STARTUP_CONFIRM_TIMEOUT = 1.0 if sys.platform == "win32" else 0.5
_CHILD_CONFIRM_TIMEOUT = 0.2
_SINGLE_COMMAND_START_TIMEOUT = 5.0
_CHAIN_COMMAND_START_TIMEOUT = 900.0
_MIN_COMMAND_START_TIMEOUT = 0.1
_MAX_COMMAND_START_TIMEOUT = 3600.0


class ProcessStartError(RuntimeError):
    """The owned process host ended before it could represent a live session."""

    def __init__(self, pid: int, returncode: int):
        self.pid = pid
        self.returncode = returncode
        super().__init__(f"Process {pid} exited during startup with Exit {returncode}.")


class ProcessIdentityError(RuntimeError):
    """A providerless starter could not be anchored before release."""

    def __init__(self, pid: int, reason: str):
        self.pid = pid
        super().__init__(f"Process identity for PID {pid} not certified: {reason}.")


_POSIX_GATE = '''import json
import os
import select
import struct
import subprocess
import sys
import time

fd = int(sys.argv[1])
ack_fd = int(sys.argv[2])
deadline = time.monotonic() + 16

def read_exact(count):
    data = bytearray()
    while len(data) < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise SystemExit(86)
        chunk = os.read(fd, count - len(data))
        if not chunk:
            raise SystemExit(86)
        data.extend(chunk)
    return bytes(data)

size = struct.unpack("!I", read_exact(4))[0]
if not 0 < size <= 4 * 1024 * 1024:
    raise SystemExit(86)
payload = json.loads(read_exact(size).decode("utf-8"))
commands = payload["commands"]
if not commands or not all(commands):
    raise SystemExit(86)
try:
    if os.write(ack_fd, b"A") != 1:
        raise SystemExit(86)
    os.set_inheritable(ack_fd, False)  # EOF proves a successful final exec.
except OSError:
    raise SystemExit(86)
if read_exact(1) != b"G":
    raise SystemExit(86)
os.close(fd)
for command in commands[:-1]:
    if subprocess.run(command, check=False).returncode != 0:
        os.write(ack_fd, b"E")
        raise SystemExit(86)
try:
    os.execvp(commands[-1][0], commands[-1])
except OSError:
    os.write(ack_fd, b"E")
    raise SystemExit(86)
'''


_WINDOWS_RUNNER = r'''from __future__ import annotations
import ctypes
import json
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
import struct
import sys
import tempfile
import time
from datetime import datetime, timezone


_BATCH_SUFFIXES = {".bat", ".cmd"}
_BATCH_ENV_PREFIX = "AGENT_LAUNCHER_BATCH_ARG_"


def _cmd_environment_token(value: str) -> str:
    """Quote one argv token for expansion from a fixed ``cmd.exe`` wrapper.

    The wrapper contains only trusted environment-variable names.  Quotes are
    doubled for cmd, while backslash runs before quotes (and before the closing
    quote) are doubled for the Windows C argv parser used by the target CLI.
    Percent and exclamation marks arrive through one non-recursive environment
    expansion with delayed expansion disabled, so neither is reinterpreted.
    """
    result = ['"']
    backslashes = 0
    for char in value:
        if char == "\\":
            backslashes += 1
            continue
        if char == '"':
            result.append("\\" * (backslashes * 2))
            result.append('""')
        else:
            result.append("\\" * backslashes)
            result.append(char)
        backslashes = 0
    result.append("\\" * (backslashes * 2))
    result.append('"')
    return "".join(result)


def _resolved_command(command: list[str]) -> list[str]:
    executable = command[0]
    candidate = Path(executable)
    if candidate.is_file():
        resolved = str(candidate.resolve())
    else:
        resolved = shutil.which(executable) or executable
    return [resolved, *command[1:]]


def _write_event(fd: int, value: dict) -> None:
    data = json.dumps(value, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    if not 0 < len(data) <= 65536:
        raise ValueError("provider event is outside the frame limit")
    frame = struct.pack("!I", len(data)) + data
    offset = 0
    while offset < len(frame):
        offset += os.write(fd, frame[offset:])


def _process_create_time(pid: int) -> float:
    """Read the child's kernel creation FILETIME without site-package imports."""
    class FILETIME(ctypes.Structure):
        _fields_ = [("low", ctypes.c_ulong), ("high", ctypes.c_ulong)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetProcessTimes.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
    ]
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise OSError(ctypes.get_last_error(), "OpenProcess failed")
    try:
        created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(exited),
            ctypes.byref(kernel), ctypes.byref(user),
        ):
            raise OSError(ctypes.get_last_error(), "GetProcessTimes failed")
        ticks = (created.high << 32) | created.low
        return ticks / 10_000_000 - 11_644_473_600
    finally:
        kernel32.CloseHandle(handle)


def _batch_invocation(command: list[str], root: Path, index: int, nonce: str):
    """Build a data-free cmd adapter for a batch provider command."""
    if any("\n" in value or "\r" in value for value in command):
        # cmd cuts a %VAR% expansion at the first line break: never start with a cut argument.
        raise ValueError("argument contains a line break; refusing to pass it through cmd.exe")
    env = os.environ.copy()
    for key in tuple(env):
        if key == "AGENT_LAUNCHER_BATCH_TARGET" or key.startswith(_BATCH_ENV_PREFIX):
            del env[key]
    env["AGENT_LAUNCHER_BATCH_TARGET"] = _cmd_environment_token(command[0])
    names = []
    for arg_index, value in enumerate(command[1:]):
        name = f"{_BATCH_ENV_PREFIX}{arg_index:04d}"
        env[name] = _cmd_environment_token(value)
        names.append(name)
    wrapper = root / f"invoke_command_{nonce}_{index:04d}.cmd"
    expansion = " ".join(f"%{name}%" for name in names)
    wrapper.write_text(
        "@echo off\n"
        "setlocal DisableDelayedExpansion\n"
        f"%AGENT_LAUNCHER_BATCH_TARGET% {expansion}\n",
        encoding="utf-8",
    )
    comspec = os.environ.get("COMSPEC") or "cmd.exe"
    return [comspec, "/d", "/v:off", "/s", "/c", str(wrapper)], env

def _read_payload_from_parent() -> tuple[dict, int]:
    handle = int(sys.argv[1])
    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    ack_fd = msvcrt.open_osfhandle(int(sys.argv[2]), os.O_WRONLY | os.O_BINARY)
    kernel32 = ctypes.windll.kernel32
    kernel32.PeekNamedPipe.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
    ]
    kernel32.PeekNamedPipe.restype = ctypes.c_int
    deadline = time.monotonic() + 16

    def read_exact(count):
        data = bytearray()
        while len(data) < count:
            if time.monotonic() >= deadline:
                raise RuntimeError("parent gate timed out")
            available = ctypes.c_ulong()
            if not kernel32.PeekNamedPipe(
                ctypes.c_void_p(handle), None, 0, None, ctypes.byref(available), None,
            ):
                raise RuntimeError("parent gate closed")
            if not available.value:
                time.sleep(0.02)
                continue
            chunk = os.read(fd, min(count - len(data), available.value))
            if not chunk:
                raise RuntimeError("parent gate EOF")
            data.extend(chunk)
        return bytes(data)

    ready = False
    try:
        size = struct.unpack("!I", read_exact(4))[0]
        if not 0 < size <= 4 * 1024 * 1024:
            raise RuntimeError("invalid parent frame")
        payload = json.loads(read_exact(size).decode("utf-8"))
        if not payload["commands"] or not all(payload["commands"]):
            raise RuntimeError("empty command chain")
        if os.write(ack_fd, b"A") != 1:
            raise RuntimeError("parent ack failed")
        if read_exact(1) != b"G":
            raise RuntimeError("parent go unavailable")
        os.set_handle_inheritable(msvcrt.get_osfhandle(ack_fd), False)
        ready = True
        return payload, ack_fd
    finally:
        os.close(fd)
        if not ready:
            os.close(ack_fd)


def main() -> int:
    try:
        payload, start_fd = _read_payload_from_parent()
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError):
        return 86
    if payload.get("job_handle"):
        # This host keeps the inherited Job handle for its lifetime; provider
        # children inherit Job membership, not the holder handle itself.
        if not ctypes.windll.kernel32.SetHandleInformation(
            ctypes.c_void_p(int(payload["job_handle"])), 1, 0,
        ):
            os.close(start_fd)
            return 87
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleTitleW(payload["title"])
    except (AttributeError, OSError):
        pass
    print(f"=== Agent: {payload['label']} ({payload['name']}) ===", flush=True)
    returncode = 0
    try:
        with tempfile.TemporaryDirectory(prefix="agent-launcher-batch-") as batch_dir:
            root = Path(batch_dir)
            for index, command in enumerate(payload["commands"]):
                command = _resolved_command(command)
                child_env = None
                if Path(command[0]).suffix.lower() in _BATCH_SUFFIXES:
                    try:
                        command, child_env = _batch_invocation(command, root, index, payload["gate_token"])
                    except ValueError as exc:
                        print(f"agent-launcher: {exc}", file=sys.stderr, flush=True)
                        try:
                            os.write(start_fd, b"E")
                        except OSError:
                            pass
                        returncode = 88
                        break
                try:
                    child = subprocess.Popen(
                        command,
                        cwd=payload["cwd"],
                        env=child_env,
                        shell=False,
                    )
                except OSError:
                    if index == len(payload["commands"]) - 1:
                        os.write(start_fd, b"E")
                    raise
                if index == len(payload["commands"]) - 1:
                    try:
                        os.write(start_fd, b"S")
                    except OSError:
                        # The child may already be running. Keep this host
                        # attached to it; the parent will fail without S.
                        pass
                    if not payload.get("track_provider"):
                        os.close(start_fd)
                        start_fd = -1
                    if payload.get("track_provider"):
                        try:
                            started = {
                                "kind": "provider-start.v1",
                                "attempt_id": payload["attempt_id"],
                                "gate_pid": payload["gate_pid"],
                                "gate_create_time": payload["gate_create_time"],
                                "provider_pid": child.pid,
                                "provider_create_time": _process_create_time(child.pid),
                                "provider_parent_pid": payload["gate_pid"],
                                "provider_cwd": str(Path(payload["cwd"]).resolve(strict=True)),
                                "provider_exe": str(Path(command[0]).resolve(strict=True)),
                                "fence": payload.get("fence"),
                            }
                            _write_event(start_fd, started)
                        except Exception as exc:
                            # The command may already be live. Omit its receipt and
                            # retain the caller's pending attempt for reconciliation.
                            print(f"agent-launcher: provider identity unavailable: {type(exc).__name__}",
                                  file=sys.stderr, flush=True)
                            break
                try:
                    returncode = child.wait(timeout=payload["child_confirm_timeout"])
                except subprocess.TimeoutExpired:
                    returncode = child.wait()
                if index == len(payload["commands"]) - 1 and payload.get("track_provider"):
                    try:
                        _write_event(start_fd, {
                            "kind": "provider-completion.v1",
                            "attempt_id": payload["attempt_id"],
                            "gate_pid": payload["gate_pid"],
                            "provider_pid": child.pid,
                            "provider_create_time": started["provider_create_time"],
                            "provider_cwd": started["provider_cwd"],
                            "provider_exe": started["provider_exe"],
                            "exit_code": int(returncode),
                            "completed_at": datetime.now(timezone.utc).isoformat(),
                        })
                    except (OSError, ValueError, KeyError):
                        pass
                if returncode != 0:
                    break
                if index == len(payload["commands"]) - 1:
                    break
    finally:
        if start_fd >= 0:
            os.close(start_fd)
    if payload["pause_after_exit"] and not os.environ.get("AGENT_LAUNCHER_AUTO"):
        try:
            input("Press Enter to close . . .")
        except EOFError:
            pass
    return int(returncode)

if __name__ == "__main__":
    raise SystemExit(main())
'''


class MultilineBatchArgumentError(ValueError):
    """A line break would be cut off by a Windows batch shim; the start is refused."""


_BATCH_SHIM_SUFFIXES = (".bat", ".cmd")
# The tail of the shim npm generates: ... "%_prog%"  "%dp0%\<entry>.js" %*
_NPM_SHIM_ENTRY = re.compile(
    r'"%_prog%"\s+"%dp0%\\([^"%\r\n]+\.[cm]?js)"\s+%\*', re.IGNORECASE,
)


def _has_line_break(args) -> bool:
    return any("\n" in arg or "\r" in arg for arg in args)


def _resolve_executable(executable: str) -> Path:
    """Same lookup as the runner's ``_resolved_command``: a file as given, else PATH."""
    candidate = Path(executable)
    return candidate if candidate.is_file() else Path(shutil.which(executable) or executable)


def _npm_shim_direct(shim: Path, args: list[str]) -> list[str] | None:
    """Rewrite an npm ``.cmd`` shim call to ``node <entry.js> args`` (None if not recognised).

    The entry must stay inside the shim's own folder (a ``..`` or absolute entry is never
    rewritten) and node must be a real ``.exe``, as the shim itself runs ``node``/``node.exe``.
    """
    try:
        match = _NPM_SHIM_ENTRY.search(shim.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    if not match:
        return None
    relative = PureWindowsPath(match.group(1))
    if relative.drive or relative.root or ".." in relative.parts:
        return None
    entry = shim.parent.joinpath(*relative.parts)
    if not entry.is_file() or not entry.resolve().is_relative_to(shim.parent.resolve()):
        return None
    local_node = shim.parent / "node.exe"
    node = str(local_node) if local_node.is_file() else shutil.which("node")
    if not node or Path(node).suffix.lower() != ".exe":
        return None
    return [node, str(entry), *args]


def _prepare_batch_commands(commands: list[list[str]]) -> list[list[str]]:
    """cmd.exe (and the shim's own ``%*``) cut an argument at its first line break.

    A command through a ``.cmd``/``.bat`` target that carries a line break therefore
    either starts the Node entry point of a recognised npm shim directly (no cmd, no
    loss) or is refused. Single-line commands and native executables are untouched.
    A bare name such as ``codex`` is resolved on PATH first, like the runner does.
    """
    prepared = []
    for command in commands:
        shim = _resolve_executable(command[0])
        if shim.suffix.lower() in _BATCH_SHIM_SUFFIXES and _has_line_break(command[1:]):
            command = _npm_shim_direct(shim, command[1:])
            if command is None:
                raise MultilineBatchArgumentError(
                    "Refusing to start: an argument contains a line break and the target is a "
                    "Windows batch shim that cannot be bypassed; cmd.exe would silently cut the "
                    "argument at its first line. Use a single-line request or a native executable."
                )
        prepared.append(command)
    return prepared


def _command_chain(cmd) -> list[list[str]]:
    if not cmd:
        raise ValueError("At least one command is required.")
    if isinstance(cmd[0], str):
        return [list(cmd)]
    commands = [list(command) for command in cmd]
    if not all(commands):
        raise ValueError("Commands must not be empty.")
    return commands


def _send_parent_frame(fd: int, payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if not 0 < len(data) <= 4 * 1024 * 1024:
        raise ValueError("Parent gate payload exceeds the bounded frame.")
    frame = struct.pack("!I", len(data)) + data
    # A stalled/unresponsive gate must never keep the caller's named claim
    # indefinitely. PIPE_NOWAIT also works with Windows anonymous pipes on
    # supported Python versions that predate os.set_blocking(pipe) support.
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        mode = ctypes.c_ulong(1)  # PIPE_NOWAIT
        if not kernel32.SetNamedPipeHandleState(
            ctypes.c_void_p(msvcrt.get_osfhandle(fd)), ctypes.byref(mode), None, None
        ):
            raise OSError(ctypes.get_last_error(), "Cannot bound gate pipe writes")
    else:
        os.set_blocking(fd, False)
    deadline = time.monotonic() + 5.0
    while frame:
        if time.monotonic() >= deadline:
            raise TimeoutError("Parent gate write did not complete before deadline.")
        try:
            count = os.write(fd, frame)
        except BlockingIOError:
            count = 0
        except OSError as exc:
            # Windows Python 3.10 can report ENOSPC for a full PIPE_NOWAIT pipe.
            # This handle was verified as a nonblocking pipe above; retain
            # the same deadline and propagate every other write failure.
            if sys.platform != "win32" or exc.errno != errno.ENOSPC:
                raise
            count = 0
        if count == 0:
            time.sleep(0.005)
            continue
        if count < 0:
            raise OSError("Parent gate write did not progress.")
        frame = frame[count:]


def _wait_parent_ack(fd: int, proc, timeout: float = 5.0) -> None:
    """Require a byte from the inherited runner-only pipe before final GO."""
    deadline = time.monotonic() + timeout
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.PeekNamedPipe.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        kernel32.PeekNamedPipe.restype = ctypes.c_int
        handle = msvcrt.get_osfhandle(fd)
    else:
        import select

    while True:
        if proc.poll() is not None:
            raise ProcessIdentityError(proc.pid, "runner exited before ack")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProcessIdentityError(proc.pid, "runner ack deadline exceeded")
        if sys.platform == "win32":
            available = ctypes.c_ulong()
            if not kernel32.PeekNamedPipe(
                ctypes.c_void_p(handle), None, 0, None,
                ctypes.byref(available), None,
            ):
                raise ProcessIdentityError(proc.pid, "runner ack pipe closed")
            if not available.value:
                time.sleep(min(0.02, remaining))
                continue
        elif not select.select([fd], [], [], min(remaining, 0.05))[0]:
            continue
        if os.read(fd, 1) != b"A":
            raise ProcessIdentityError(proc.pid, "runner ack missing or invalid")
        if proc.poll() is not None:
            raise ProcessIdentityError(proc.pid, "runner exited after ack")
        return


def _wait_command_start(fd: int, proc, timeout: float = 5.0, *, tracked: bool = False) -> None:
    """Require the inherited runner's final-command receipt after GO.

    Windows sends S only after Popen created the last child. POSIX closes
    this non-inheritable writer on successful final exec; E reports failure.

    A short command may have finished before the parent reads the receipt. The
    receipt stays in the pipe, so read it; _confirm_running then reports the exit
    code. Only an exited runner without a receipt is refused here.
    """
    deadline = time.monotonic() + timeout
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.PeekNamedPipe.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        kernel32.PeekNamedPipe.restype = ctypes.c_int
        handle = msvcrt.get_osfhandle(fd)
    else:
        import select

    while True:
        # Sample before looking at the pipe: a receipt written before exit is then visible.
        exited = not tracked and proc.poll() is not None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProcessIdentityError(proc.pid, "last command receipt deadline exceeded")
        if sys.platform == "win32":
            available = ctypes.c_ulong()
            if not kernel32.PeekNamedPipe(
                ctypes.c_void_p(handle), None, 0, None,
                ctypes.byref(available), None,
            ):
                if tracked:
                    signal = os.read(fd, 1)
                    if signal != b"S":
                        raise ProcessIdentityError(proc.pid, "tracked provider start receipt missing")
                    return
                raise ProcessIdentityError(proc.pid, "last command receipt pipe closed")
            if not available.value:
                if exited:
                    raise ProcessIdentityError(proc.pid, "runner exited before last command receipt")
                time.sleep(min(0.02, remaining))
                continue
        elif not select.select([fd], [], [], min(remaining, 0.05))[0]:
            if exited:
                raise ProcessIdentityError(proc.pid, "runner exited before last command receipt")
            continue
        signal = os.read(fd, 1)
        if sys.platform == "win32":
            if signal != b"S":
                raise ProcessIdentityError(proc.pid, "last command start missing or invalid")
        elif signal == b"E":
            raise ProcessIdentityError(proc.pid, "last command exec failed")
        elif signal != b"":
            raise ProcessIdentityError(proc.pid, "last command exec receipt invalid")
        return


def _read_provider_frame(fd: int, *, timeout: float | None) -> dict:
    """Read one bounded structured event from the runner-only anonymous pipe."""
    deadline = None if timeout is None else time.monotonic() + timeout
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.PeekNamedPipe.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        kernel32.PeekNamedPipe.restype = ctypes.c_int
        handle = msvcrt.get_osfhandle(fd)
    else:
        import select

    def read_exact(count: int) -> bytes:
        result = bytearray()
        while len(result) < count:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise TimeoutError("provider event receipt deadline exceeded")
            if sys.platform == "win32":
                available = ctypes.c_ulong()
                if not kernel32.PeekNamedPipe(
                    ctypes.c_void_p(handle), None, 0, None, ctypes.byref(available), None,
                ):
                    try:
                        chunk = os.read(fd, count - len(result))
                    except OSError as exc:
                        raise OSError("provider event pipe closed") from exc
                    if not chunk:
                        raise OSError("provider event pipe reached EOF")
                    result.extend(chunk)
                    continue
                if not available.value:
                    time.sleep(0.01 if remaining is None else min(0.01, remaining))
                    continue
                chunk = os.read(fd, min(count - len(result), available.value))
            else:
                if not select.select([fd], [], [], 0.05 if remaining is None else min(0.05, remaining))[0]:
                    continue
                chunk = os.read(fd, count - len(result))
            if not chunk:
                raise OSError("provider event pipe reached EOF")
            result.extend(chunk)
        return bytes(result)

    size = struct.unpack("!I", read_exact(4))[0]
    if not 0 < size <= 65536:
        raise ValueError("provider event frame is outside the size limit")
    value = json.loads(read_exact(size).decode("utf-8"))
    if not isinstance(value, dict):
        raise TypeError("provider event payload is not an object")
    return value


def _monitor_provider_completion(fd: int, on_complete, on_error) -> None:
    def run() -> None:
        try:
            event = _read_provider_frame(fd, timeout=None)
            if event.get("kind") != "provider-completion.v1" or not on_complete(event):
                raise ProcessIdentityError(0, "provider completion receipt rejected")
        except Exception as exc:
            if on_error is not None:
                try:
                    on_error(exc)
                except Exception:
                    pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    threading.Thread(target=run, name="agent-launcher-provider-completion", daemon=True).start()


def _send_parent_go(fd: int) -> None:
    """The release pipe is already nonblocking after the bounded frame write."""
    deadline = time.monotonic() + 5.0
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("Parent GO write did not complete before deadline.")
        try:
            count = os.write(fd, b"G")
        except BlockingIOError:
            count = 0
        if count == 1:
            return
        if count != 0:
            raise OSError("Parent GO write did not progress.")
        time.sleep(0.005)


def spawn_named_process(
    name: str,
    label: str,
    cmd,
    work_dir: Path,
    headless: bool = False,
    *,
    launch_cwd: Optional[Path] = None,
    env: Mapping[str, str] | None = None,
    on_spawn: Callable[[int, str | None, float | None], bool] | None = None,
    on_spawn_fenced: Callable[[int, str | None, float | None, dict], bool] | None = None,
    windows_fence: bool = False,
    command_start_timeout: float | None = None,
    track_provider: bool = False,
    attempt_id: str | None = None,
    on_provider_start: Callable[[dict], bool] | None = None,
    on_provider_release_possible: Callable[[str, int, float], bool] | None = None,
    on_provider_complete: Callable[[dict], bool] | None = None,
    on_provider_error: Callable[[Exception], None] | None = None,
) -> tuple:
    """Starts ``cmd`` under a stable, trackable PID. Returns ``(pid, window_title)``
    (``window_title`` is ``None`` on POSIX, where there is no console title).

    ``work_dir`` stores per-attempt launcher evidence. ``launch_cwd`` becomes
    the process cwd and defaults to ``work_dir``. A provider may supply a short
    command chain, for example Kimi's one-time boot followed by ``--continue``.
    ``on_spawn`` may persist an external registry receipt before provider
    release; it must return true only after that receipt is verified.
    ``on_spawn_fenced`` receives the kernel-backed fence receipt directly from
    this parent, not from mutable work-dir artifacts.  On Windows the receipt
    is a Job; on POSIX it is the fresh session/process-group identity.  The
    fenced callback is opt-in for non-AgentLauncher callers until their
    registry can store and enforce the receipt.
    """
    if type(track_provider) is not bool:
        raise ValueError("track_provider must be a bool")
    if track_provider:
        if sys.platform != "win32":
            raise NotImplementedError("provider attempt receipts are currently supported on Windows only")
        if (not windows_fence or on_provider_start is None
                or on_provider_release_possible is None or on_provider_complete is None):
            raise ValueError("provider tracking requires a Windows Job and all receipt callbacks")
    elif any(callback is not None for callback in (
            on_provider_start, on_provider_release_possible, on_provider_complete, on_provider_error)):
        raise ValueError("provider callbacks require track_provider=True")

    commands = _command_chain(cmd)
    if sys.platform == "win32":
        commands = _prepare_batch_commands(commands)
        if track_provider and any(Path(command[0]).suffix.lower() in _BATCH_SHIM_SUFFIXES
                                  for command in commands):
            raise ValueError("provider receipts refuse opaque Windows batch shims")
    if command_start_timeout is None:
        command_start_timeout = (
            _CHAIN_COMMAND_START_TIMEOUT if len(commands) > 1
            else _SINGLE_COMMAND_START_TIMEOUT
        )
    else:
        if isinstance(command_start_timeout, bool):
            raise ValueError("command_start_timeout must be between 0.1 and 3600 seconds")
        command_start_timeout = float(command_start_timeout)
        if (
            not math.isfinite(command_start_timeout)
            or not _MIN_COMMAND_START_TIMEOUT <= command_start_timeout <= _MAX_COMMAND_START_TIMEOUT
        ):
            raise ValueError("command_start_timeout must be between 0.1 and 3600 seconds")
    actual_cwd = Path(launch_cwd or work_dir)
    child_env = dict(env) if env is not None else None
    gate_token = attempt_id or secrets.token_hex(16)
    if not isinstance(gate_token, str) or not re.fullmatch(r"[0-9a-f]{32}", gate_token):
        raise ValueError("attempt_id must be 32 lowercase hexadecimal characters")
    gate_path = work_dir / f".spawn-gate-{gate_token}"
    if sys.platform == "win32":
        # A Python host keeps one stable, tree-owning PID. Native executables
        # receive structured argv. Batch shims use the host's fixed, data-free
        # adapter so caller tokens never become wrapper source text.
        replacements = str.maketrans({char: "_" for char in "\r\n"})
        safe_label = str(label).translate(replacements)
        safe_name = str(name).translate(replacements)
        title = f"agent-launcher: {safe_label}"
        runner = work_dir / f"start_runner_{gate_token}.py"
        manifest = work_dir / f"start_commands_{gate_token}.json"
        runner.write_text(_WINDOWS_RUNNER, encoding="utf-8", newline="\n")
        payload = {
            "name": safe_name,
            "label": safe_label,
            "title": title,
            "cwd": str(actual_cwd),
            "commands": commands,
            "child_confirm_timeout": _CHILD_CONFIRM_TIMEOUT,
            "pause_after_exit": not headless,
            "gate_token": gate_token,
            "gate_path": str(gate_path),
            "track_provider": track_provider,
        }
        manifest.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

        creation_flags = subprocess.CREATE_NO_WINDOW if headless else subprocess.CREATE_NEW_CONSOLE
        python = sys.executable
        if track_provider and sys.prefix != sys.base_prefix:
            # The Windows venv redirector adds an intermediate PID. Launch
            # the real interpreter directly so the recorded gate is the
            # provider's parent, preserving venv configuration as CPython
            # multiprocessing does in popen_spawn_win32.
            python = sys._base_executable
            child_env = os.environ.copy() if child_env is None else child_env
            child_env["__PYVENV_LAUNCHER__"] = sys.executable
        executable = str(Path(python).resolve())
        import msvcrt
        job = WindowsJob.create(f"Local\\agent-launcher-{gate_token}") if windows_fence else None
        fence_receipt = (
            {"kind": "windows-job", "name": job.name, "attempt": gate_token}
            if job else None
        )
        read_fd, write_fd = os.pipe()
        ack_read_fd = ack_write_fd = -1
        try:
            ack_read_fd, ack_write_fd = os.pipe()
            read_handle = msvcrt.get_osfhandle(read_fd)
            ack_handle = msvcrt.get_osfhandle(ack_write_fd)
            os.set_handle_inheritable(read_handle, True)
            os.set_handle_inheritable(ack_handle, True)
            startup = subprocess.STARTUPINFO()
            inherited = [read_handle, ack_handle]
            if job:
                job.inheritable(True)
                inherited.append(job.handle)
            startup.lpAttributeList = {"handle_list": inherited}
            proc = subprocess.Popen(
                [executable, "-c", _WINDOWS_RUNNER, str(read_handle), str(ack_handle)],
                cwd=str(work_dir),
                env=child_env,
                creationflags=creation_flags,
                startupinfo=startup,
                close_fds=True,
            )
            os.set_handle_inheritable(read_handle, False)
            os.set_handle_inheritable(ack_handle, False)
            if job:
                job.inheritable(False)
                try:
                    # subprocess holds the original Windows CreateProcess
                    # handle. Reopening by PID here could bind a reused PID.
                    job.assign_handle(getattr(proc, "_handle", None))
                except Exception:
                    # Popen has the original Windows process handle. No
                    # provider command can start before this parent sends GO.
                    if proc.poll() is None:
                        proc.terminate()
                    proc.wait(timeout=5)
                    raise
                payload["job_handle"] = job.handle
            os.close(read_fd)
            read_fd = -1
            os.close(ack_write_fd)
            ack_write_fd = -1
            return _certify_and_release(
                proc, name, work_dir, gate_token, gate_path, title, on_spawn,
                write_fd, ack_read_fd, payload, command_start_timeout,
                fence_receipt=fence_receipt, on_spawn_fenced=on_spawn_fenced,
                track_provider=track_provider,
                on_provider_start=on_provider_start,
                on_provider_release_possible=on_provider_release_possible,
                on_provider_complete=on_provider_complete,
                on_provider_error=on_provider_error,
            )
        finally:
            if job:
                job.close()
            os.close(write_fd)
            if read_fd >= 0:
                os.close(read_fd)
            if ack_read_fd >= 0 and not payload.get("_event_pipe_transferred"):
                os.close(ack_read_fd)
            if ack_write_fd >= 0:
                os.close(ack_write_fd)

    if len(commands) > 1:
        start_sh = work_dir / f"start_{gate_token}.sh"
        lines = ["#!/usr/bin/env sh", "set -eu"]
        lines.extend(shlex.join(item) for item in commands[:-1])
        lines.append(f"exec {shlex.join(commands[-1])}")
        start_sh.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        start_sh.chmod(start_sh.stat().st_mode | stat.S_IXUSR)
    gate_runner = work_dir / f"start_gate_{gate_token}.py"
    gate_runner.write_text(_POSIX_GATE, encoding="utf-8", newline="\n")
    read_fd, write_fd = os.pipe()
    ack_read_fd = ack_write_fd = -1
    try:
        ack_read_fd, ack_write_fd = os.pipe()
        proc = subprocess.Popen(
            [sys.executable, "-c", _POSIX_GATE, str(read_fd), str(ack_write_fd)],
            cwd=str(actual_cwd),
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=(read_fd, ack_write_fd),
        )
        os.close(read_fd)
        read_fd = -1
        os.close(ack_write_fd)
        ack_write_fd = -1
        fence_receipt = None
        if on_spawn_fenced is not None:
            try:
                process_group_id = os.getpgid(proc.pid)
                session_id = os.getsid(proc.pid)
            except (OSError, ValueError) as exc:
                raise ProcessIdentityError(
                    proc.pid, "POSIX session/process-group fence is unavailable"
                ) from exc
            if process_group_id != proc.pid or session_id != proc.pid:
                raise ProcessIdentityError(
                    proc.pid, "POSIX starter is not its own session/process-group leader"
                )
            fence_receipt = {
                "kind": "posix-process-group",
                "pgid": process_group_id,
                "sid": session_id,
            }
        return _certify_and_release(
            proc, name, work_dir, gate_token, gate_path, None, on_spawn,
            write_fd, ack_read_fd, {"commands": commands}, command_start_timeout,
            fence_receipt=fence_receipt, on_spawn_fenced=on_spawn_fenced,
        )
    finally:
        os.close(write_fd)
        if read_fd >= 0:
            os.close(read_fd)
        if ack_read_fd >= 0:
            os.close(ack_read_fd)
        if ack_write_fd >= 0:
            os.close(ack_write_fd)


def _certify_and_release(
    proc, name: str, work_dir: Path, token: str, gate_path: Path,
    title: str | None, on_spawn: Callable[[int, str | None, float | None], bool] | None,
    write_fd: int, ack_read_fd: int, payload: dict,
    command_start_timeout: float,
    *,
    fence_receipt: dict | None = None,
    on_spawn_fenced: Callable[[int, str | None, float | None, dict], bool] | None = None,
    track_provider: bool = False,
    on_provider_start: Callable[[dict], bool] | None = None,
    on_provider_release_possible: Callable[[str, int, float], bool] | None = None,
    on_provider_complete: Callable[[dict], bool] | None = None,
    on_provider_error: Callable[[Exception], None] | None = None,
) -> tuple:
    """Persist identity and caller's registry receipt before any provider command."""
    _confirm_running(proc)
    created = None
    # Popen.poll() observes the original child (a held handle on Windows,
    # waitpid for our child on POSIX). A fresh psutil PID lookup does not.
    if proc.poll() is None:
        try:
            created = psutil.Process(proc.pid).create_time()
        except (psutil.Error, OSError, ValueError):
            pass
        if proc.poll() is not None:
            created = None
    if (
        isinstance(created, bool) or not isinstance(created, (int, float))
        or not math.isfinite(created) or created <= 0
    ):
        created = None
    receipt = work_dir / f"spawn_record_{token}.json"
    if track_provider:
        payload.update({"attempt_id": token, "gate_pid": proc.pid,
                        "gate_create_time": created, "fence": fence_receipt})
    try:
        receipt.write_text(
            json.dumps({"name": name, "pid": proc.pid, "process_create_time": created,
                        "gate_path": str(gate_path), "fence": fence_receipt,
                        "stage": "pending"}, indent=2),
            encoding="utf-8",
        )
        # The callback may preserve an unverified registry receipt even when
        # birth capture failed; its approval cannot waive the birth gate.
        if on_spawn_fenced and fence_receipt:
            certified = bool(on_spawn_fenced(proc.pid, title, created, fence_receipt))
        else:
            certified = bool(on_spawn(proc.pid, title, created)) if on_spawn else True
        if created is None or not certified:
            raise ProcessIdentityError(proc.pid, "birth or registry receipt unavailable")
        if proc.poll() is not None:
            raise ProcessIdentityError(proc.pid, "providerless gate expired before release")
        _send_parent_frame(write_fd, payload)
        _wait_parent_ack(ack_read_fd, proc)
        if track_provider and not on_provider_release_possible(token, proc.pid, created):
            raise ProcessIdentityError(proc.pid, "provider attempt could not be durably reserved")
        _send_parent_go(write_fd)
    except Exception:
        # Only Windows Popen has a held process handle for a safe immediate
        # abort. On POSIX, neither Popen.terminate nor a psutil birth check
        # closes the PID-reuse signal race; the providerless gate self-exits.
        if sys.platform == "win32":
            try:
                if proc.poll() is None:
                    proc.terminate()
            except (OSError, ValueError):
                pass
        try:
            proc.wait(timeout=5 if sys.platform == "win32" else 11)
        except (subprocess.TimeoutExpired, OSError):
            pass
        raise
    # After GO, command execution may already have begun. Missing receipts
    # fail closed but do not enter the providerless Popen-abort path.
    if track_provider:
        _wait_command_start(ack_read_fd, proc, timeout=command_start_timeout, tracked=True)
    else:
        _wait_command_start(ack_read_fd, proc, timeout=command_start_timeout)
    provider_receipt = None
    if track_provider:
        provider_receipt = _read_provider_frame(ack_read_fd, timeout=command_start_timeout)
        if (provider_receipt.get("kind") != "provider-start.v1"
                or provider_receipt.get("attempt_id") != token
                or provider_receipt.get("gate_pid") != proc.pid
                or provider_receipt.get("gate_create_time") != created
                or not on_provider_start(provider_receipt)):
            raise ProcessIdentityError(proc.pid, "provider start receipt was rejected")
        _monitor_provider_completion(
            ack_read_fd, on_provider_complete, on_provider_error,
        )
        payload["_event_pipe_transferred"] = True
    # Nach Freigabe die alte Immediate-Exit-Prüfung erhalten. Der Provider
    # kann jetzt tatsächlich laufen; Fehler dürfen ihn nicht als providerlosen
    # Starter behandeln und blind terminieren.
    if not track_provider:
        _confirm_running(proc)
        return proc.pid, title
    return proc.pid, title, provider_receipt


def _confirm_running(process, timeout: float = STARTUP_CONFIRM_TIMEOUT) -> None:
    """Require the owned process host to remain alive through a bounded gate."""
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return
    raise ProcessStartError(process.pid, int(returncode))
