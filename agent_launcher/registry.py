# SPDX-License-Identifier: MIT
"""
AgentProcessRegistry -- tracks named, independently-running agent processes.

Generalized from the PID-file handling in BACH's ``agent_launcher.py``
(``_is_agent_running``, ``_load_pid_data``, the status-listing loop). Each
named agent gets one JSON file (``<name>.pid``) in a registry directory,
holding its PID plus whatever metadata the caller wants to remember
(model, mode, start time, working directory, ...). Unlike
``claude_bridge.singleton.ProcessLock`` (one OS-level exclusive lock for a
single daemon), this tracks *many* independently named, independently
running processes side by side. Read-only registry probes do not take a claim;
the AgentLauncher serializes named start/stop with a native FileLock. Direct
generic-spawn callers need an equivalent named claim and a durable registry
callback before release; liveness alone is not enough to prevent two starts.
"""

from __future__ import annotations

import json
import math
import os
import psutil
import re
import subprocess
import sys
import ctypes
from ctypes import POINTER, byref, wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class AgentRecord:
    """One entry in the registry: a named agent's last-known metadata."""

    name: str
    pid: int
    metadata: dict = field(default_factory=dict)

    @property
    def display_name(self) -> Optional[str]:
        return self.metadata.get("display_name")

    @property
    def model(self) -> Optional[str]:
        return self.metadata.get("model")

    @property
    def started_at(self) -> Optional[str]:
        return self.metadata.get("started")


def _is_process_running(pid: int) -> bool:
    if not pid:
        return False
    if sys.platform == "win32":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            return str(pid) in (result.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just not signalable by us
    except OSError:
        return False


def _process_identity(pid: int) -> Optional[str]:
    """Return a process-birth identity when the host exposes one safely."""
    if not pid:
        return None
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                POINTER(wintypes.FILETIME),
                POINTER(wintypes.FILETIME),
                POINTER(wintypes.FILETIME),
                POINTER(wintypes.FILETIME),
            ]
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                created = wintypes.FILETIME()
                exited = wintypes.FILETIME()
                kernel = wintypes.FILETIME()
                user = wintypes.FILETIME()
                if not kernel32.GetProcessTimes(
                    handle, byref(created), byref(exited), byref(kernel), byref(user)
                ):
                    return None
                ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
                return f"windows-filetime:{ticks}"
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return None
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8")
        tail = raw[raw.rfind(")") + 2 :].split()
        return f"proc-starttime:{tail[19]}"
    except (OSError, IndexError, ValueError):
        return None


def _matches_registered_identity(data: dict, pid: int) -> bool:
    expected = data.get("process_identity")
    if not expected:
        return True
    return _process_identity(pid) == expected


class AgentProcessIdentityError(RuntimeError):
    """A registry record cannot prove ownership of the current OS process."""


def validate_agent_name(name: str) -> str:
    """Keep every public named path within its caller-supplied root."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
        raise ValueError("Agent name must be a safe filename")
    return name


class AgentProcessRegistry:
    """Directory of ``<name>.pid`` JSON files, one per tracked agent."""

    def __init__(self, registry_dir: Path):
        self.registry_dir = Path(registry_dir)

    def _pid_path(self, name: str) -> Path:
        return self.registry_dir / f"{validate_agent_name(name)}.pid"

    def owned_process(self, name: str, metadata: dict):
        """Bind a stop operation to PID plus birth time, or refuse it."""
        if not isinstance(metadata, dict) or metadata.get("name") != name:
            raise AgentProcessIdentityError("Agent record identity is invalid")
        pid = metadata.get("pid")
        created = metadata.get("process_create_time")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise AgentProcessIdentityError("Agent PID is invalid")
        if not isinstance(created, (int, float)) or isinstance(created, bool):
            raise AgentProcessIdentityError("Agent process identity is missing")
        try:
            process = psutil.Process(pid)
            if process.create_time() != float(created):
                raise AgentProcessIdentityError("Agent process identity differs from record")
            if metadata.get("process_identity") and not _matches_registered_identity(metadata, pid):
                raise AgentProcessIdentityError("Agent process identity differs from record")
            if not process.is_running():
                raise AgentProcessIdentityError("Agent process is not running")
            return process
        except psutil.NoSuchProcess as exc:
            raise AgentProcessIdentityError("Agent process no longer exists") from exc
        except (psutil.Error, OSError, ValueError) as exc:
            raise AgentProcessIdentityError("Agent process identity is unreadable") from exc

    def probe_running(self, name: str) -> int:
        """Read-only identity-bound liveness probe; never removes evidence."""
        data = self.load_metadata(name)
        try:
            self.owned_process(name, data)
            return data["pid"]
        except AgentProcessIdentityError:
            return 0

    def is_running(self, name: str) -> int:
        """Compatibility alias for the read-only identity-bound probe."""
        return self.probe_running(name)

    def load_metadata(self, name: str) -> dict:
        """Raw JSON payload for ``name``, or ``{}`` if absent/corrupt."""
        path = self._pid_path(name)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError, ValueError):
            return {}

    def register(self, name: str, pid: int, metadata: Optional[dict] = None) -> None:
        """Records a newly-started process under ``name``."""
        self.registry_dir.mkdir(parents=True, exist_ok=True)
        payload = dict(metadata or {})
        payload["pid"] = pid
        payload["name"] = name
        identity = _process_identity(pid)
        if identity:
            payload["process_identity"] = identity
        try:
            payload["process_create_time"] = psutil.Process(pid).create_time()
        except (psutil.Error, OSError, ValueError):
            payload["process_create_time"] = None
        self._pid_path(name).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def recover_finished_pending(self, name: str) -> bool:
        """Clear only our certified, still-pending receipt after its host ended.

        Callers hold the per-name launch claim. Missing birth anchors, corrupt
        records, unreadable process identity, and active receipts are retained.
        """
        data = self.load_metadata(name)
        pid = data.get("pid")
        created = data.get("process_create_time")
        if (
            data.get("name") != name
            or data.get("launch_state") != "pending"
            or not isinstance(pid, int)
            or isinstance(pid, bool)
            or pid <= 0
            or not isinstance(created, (int, float))
            or isinstance(created, bool)
            or not math.isfinite(created)
            or created <= 0
        ):
            return False
        try:
            process = psutil.Process(pid)
            if process.create_time() == float(created) and process.is_running():
                return False
        except psutil.NoSuchProcess:
            pass
        except (psutil.Error, OSError, ValueError):
            return False
        # A different birth at this PID is not the registered process. The
        # per-name claim excludes another well-behaved launcher concurrently.
        if self.load_metadata(name) != data:
            return False
        try:
            return self.unregister(name)
        except OSError:
            return False

    def mark_launch_active(self, name: str, pid: int, created: float) -> bool:
        """Finalize a matching pending receipt without recapturing its birth."""
        data = self.load_metadata(name)
        if (
            data.get("name") != name
            or data.get("launch_state") != "pending"
            or data.get("pid") != pid
            or data.get("process_create_time") != created
        ):
            return False
        data["launch_state"] = "active"
        try:
            self._pid_path(name).write_text(
                json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            return False
        return True

    def unregister(self, name: str) -> bool:
        """Removes the registry entry for ``name``. Returns whether one existed."""
        path = self._pid_path(name)
        existed = path.exists()
        path.unlink(missing_ok=True)
        return existed

    def list_all(self) -> list:
        """Read-only list of verifiably owned live agents."""
        records = []
        for path in sorted(self.registry_dir.glob("*.pid")):
            try:
                data = self.load_metadata(path.stem)
            except ValueError:
                continue
            try:
                self.owned_process(path.stem, data)
            except AgentProcessIdentityError:
                continue
            records.append(AgentRecord(name=path.stem, pid=data["pid"], metadata=data))
        return records
