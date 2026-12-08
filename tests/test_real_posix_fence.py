"""Real (unmocked) POSIX process-group fence against real child processes.

The other launcher tests use a fake Popen (PID 4242) with hermetic fence fakes;
these two exercise the kernel-backed fence end to end."""

import os
import signal
import sys
import time

import psutil
import pytest

from agent_launcher import launcher as launcher_module
from agent_launcher.process import spawn_named_process

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group fence")


def _spawn_fenced(tmp_path, name, code):
    work_dir = tmp_path / name
    work_dir.mkdir()
    fences = []
    pid, _ = spawn_named_process(
        name, name, [sys.executable, "-c", code], work_dir, headless=True,
        on_spawn_fenced=lambda p, t, b, f: fences.append((p, f)) or True,
    )
    return pid, fences


def test_real_child_is_its_own_session_and_group_leader(tmp_path):
    pid, fences = _spawn_fenced(tmp_path, "fence", "import time; time.sleep(30)")
    try:
        assert fences == [(pid, {"kind": "posix-process-group", "pgid": pid, "sid": pid})]
        assert os.getpgid(pid) == pid and os.getsid(pid) == pid  # kernel view, not the receipt
        assert os.getpgid(pid) != os.getpgid(0)  # not the test runner's group
    finally:
        os.killpg(pid, signal.SIGKILL)
        try:
            # Reap first: killpg(pid, 0) on a zombie-only group is EPERM on macOS.
            psutil.Process(pid).wait(timeout=10)
        except psutil.NoSuchProcess:
            pass


def test_real_stop_empties_the_real_process_group(tmp_path):
    code = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
    )
    pid, fences = _spawn_fenced(tmp_path, "fence-stop", code)
    deadline = time.monotonic() + 10
    while not psutil.Process(pid).children(recursive=True) and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        members = [pid] + [c.pid for c in psutil.Process(pid).children(recursive=True)]
        assert len(members) == 2 and all(os.getpgid(m) == pid for m in members)
        launcher_module._stop_posix_group(psutil.Process(pid), pid, fences[0][1])
        assert launcher_module._posix_group_empty(pid)
    finally:  # no leak if an assertion above fails; no-op once the group is gone
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
