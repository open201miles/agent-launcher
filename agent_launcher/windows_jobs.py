"""Windows Job Object primitives for an OS-held process-tree fence.

No provider process is released by this module.  The caller must assign its
held runner process to the job before releasing the provider command gate.
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes


JOB_OBJECT_QUERY = 0x0004
JOB_OBJECT_TERMINATE = 0x0008
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
HANDLE_FLAG_INHERIT = 0x0001
JobObjectBasicAccountingInformation = 1
JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000


class JobFenceError(RuntimeError):
    """Native job receipt is unavailable or cannot be verified."""


class _BasicAccounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32():
    if sys.platform != "win32":
        raise JobFenceError("Windows Job Objects require a Windows host")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, ctypes.c_wchar_p]
    kernel.OpenJobObjectW.restype = ctypes.c_void_p
    kernel.SetHandleInformation.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    kernel.SetHandleInformation.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL)]
    kernel.IsProcessInJob.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = [ctypes.c_void_p, wintypes.UINT]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p, wintypes.INT, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.QueryInformationJobObject.restype = wintypes.BOOL
    kernel.SetInformationJobObject.argtypes = [
        ctypes.c_void_p, wintypes.INT, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


def _require(ok, operation: str):
    if not ok:
        raise JobFenceError(f"{operation} failed (Win32 {ctypes.get_last_error()})")


class WindowsJob:
    """Owns one Job handle; name, membership and accounting stay kernel-backed."""

    def __init__(self, handle: int, name: str):
        self.handle = int(handle)
        self.name = name
        self._kernel = _kernel32()

    @classmethod
    def create(cls, name: str) -> "WindowsJob":
        if not name.startswith("Local\\agent-launcher-"):
            raise ValueError("Job name must be a fresh local agent-launcher name")
        kernel = _kernel32()
        handle = kernel.CreateJobObjectW(None, name)
        _require(handle, "CreateJobObjectW")
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel.CloseHandle(handle)
            raise JobFenceError("Named Job already existed; fresh fence claim refused")
        job = cls(handle, name)
        try:
            job._enable_kill_on_close()
        except Exception:
            job.close()
            raise
        return job

    @classmethod
    def open(cls, name: str) -> "WindowsJob":
        if not name.startswith("Local\\agent-launcher-"):
            raise ValueError("Job name is outside agent-launcher namespace")
        kernel = _kernel32()
        handle = kernel.OpenJobObjectW(JOB_OBJECT_QUERY | JOB_OBJECT_TERMINATE, False, name)
        _require(handle, "OpenJobObjectW")
        return cls(handle, name)

    def inheritable(self, enabled: bool) -> None:
        _require(
            self._kernel.SetHandleInformation(self.handle, HANDLE_FLAG_INHERIT,
                                              HANDLE_FLAG_INHERIT if enabled else 0),
            "SetHandleInformation",
        )

    def _enable_kill_on_close(self) -> None:
        limits = _ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _require(
            self._kernel.SetInformationJobObject(
                self.handle, JobObjectExtendedLimitInformation,
                ctypes.byref(limits), ctypes.sizeof(limits),
            ), "SetInformationJobObject",
        )
        received = _ExtendedLimit()
        size = wintypes.DWORD()
        _require(
            self._kernel.QueryInformationJobObject(
                self.handle, JobObjectExtendedLimitInformation,
                ctypes.byref(received), ctypes.sizeof(received), ctypes.byref(size),
            ), "QueryInformationJobObject(extended limits)",
        )
        if (
            size.value != ctypes.sizeof(received)
            or not received.BasicLimitInformation.LimitFlags & JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            or received.BasicLimitInformation.LimitFlags & (
                JOB_OBJECT_LIMIT_BREAKAWAY_OK | JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK
            )
        ):
            raise JobFenceError("Job kill-on-close/breakaway limit receipt is inconsistent")

    def _process_handle(self, pid: int):
        handle = self._kernel.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION,
            False, pid,
        )
        _require(handle, "OpenProcess")
        return handle

    def assign_handle(self, process: int) -> None:
        """Assign the original Popen-owned process handle, never a fresh PID."""
        if not isinstance(process, int) or process <= 0:
            raise JobFenceError("Original process handle is unavailable")
        _require(self._kernel.AssignProcessToJobObject(self.handle, process),
                 "AssignProcessToJobObject")
        self._member_handle(process)

    def _member_handle(self, process: int) -> None:
        member = wintypes.BOOL()
        _require(self._kernel.IsProcessInJob(process, self.handle, ctypes.byref(member)),
                 "IsProcessInJob")
        if not member.value:
            raise JobFenceError("Host is not a member of the named Job")

    def require_member(self, pid: int) -> None:
        process = self._process_handle(pid)
        try:
            self._member_handle(process)
        finally:
            self._kernel.CloseHandle(process)

    def active_processes(self) -> int:
        info = _BasicAccounting()
        size = wintypes.DWORD()
        _require(
            self._kernel.QueryInformationJobObject(
                self.handle, JobObjectBasicAccountingInformation,
                ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(size),
            ), "QueryInformationJobObject",
        )
        if size.value != ctypes.sizeof(info):
            raise JobFenceError("Job accounting structure size is inconsistent")
        return int(info.ActiveProcesses)

    def terminate_and_confirm_empty(self, timeout: float = 5.0) -> None:
        _require(self._kernel.TerminateJobObject(self.handle, 0), "TerminateJobObject")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.active_processes() == 0:
                return
            time.sleep(0.02)
        raise JobFenceError("Job still has active processes after termination")

    def close(self) -> None:
        if self.handle:
            self._kernel.CloseHandle(self.handle)
            self.handle = 0

    def __enter__(self) -> "WindowsJob":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
