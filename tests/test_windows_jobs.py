"""Native providerless Job Object receipt, never a real agent or model."""

import gc
import json
import os
import subprocess
import sys
import time
import uuid
from types import SimpleNamespace

import psutil
import pytest

from agent_launcher.process import spawn_named_process
from agent_launcher.windows_jobs import JobFenceError, WindowsJob
from agent_launcher import launcher as launcher_module
from agent_launcher.launcher import AgentLauncher


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object host only")
def test_runner_holds_job_after_launching_parent_closes_handle():
    name = "Local\\agent-launcher-" + uuid.uuid4().hex
    parent_job = WindowsJob.create(name)
    proc = None
    try:
        parent_job.inheritable(True)
        startup = subprocess.STARTUPINFO()
        startup.lpAttributeList = {"handle_list": [parent_job.handle]}
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            startupinfo=startup,
            close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        parent_job.inheritable(False)
        parent_job.assign_handle(int(proc._handle))
        parent_job.require_member(proc.pid)
        assert parent_job.active_processes() == 1
        parent_job.close()
        assert proc.poll() is None
        with WindowsJob.open(name) as stop_job:
            stop_job.require_member(proc.pid)
            stop_job.terminate_and_confirm_empty()
            assert stop_job.active_processes() == 0
        proc.wait(timeout=5)
    finally:
        parent_job.close()
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object host only")
def test_job_creation_refuses_existing_name_instead_of_reusing_foreign_job():
    name = "Local\\agent-launcher-" + uuid.uuid4().hex
    with WindowsJob.create(name):
        with pytest.raises(JobFenceError, match="already existed"):
            WindowsJob.create(name)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object host only")
def test_last_job_handle_close_kills_child_after_runner_exit(tmp_path):
    """A lost holder cannot strand a CreateProcess child outside a Job handle."""
    import msvcrt

    name = "Local\\agent-launcher-" + uuid.uuid4().hex
    parent_job = WindowsJob.create(name)
    read_fd, write_fd = os.pipe()
    child_receipt = tmp_path / "child.json"
    proc = None
    child_pid = child_birth = None
    holder_code = (
        "import ctypes,json,msvcrt,os,subprocess,sys;"
        "from pathlib import Path;"
        "gate=msvcrt.open_osfhandle(int(sys.argv[2]),os.O_RDONLY|os.O_BINARY);"
        "released=os.read(gate,1);os.close(gate);"
        "assert released==b'G';"
        "assert ctypes.windll.kernel32.SetHandleInformation(int(sys.argv[1]),1,0);"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(20)'],"
        "close_fds=True,creationflags=subprocess.CREATE_NO_WINDOW);"
        "Path(sys.argv[3]).write_text(json.dumps({'pid':child.pid}),encoding='utf-8')"
    )
    try:
        gate_handle = msvcrt.get_osfhandle(read_fd)
        os.set_handle_inheritable(gate_handle, True)
        parent_job.inheritable(True)
        startup = subprocess.STARTUPINFO()
        startup.lpAttributeList = {"handle_list": [parent_job.handle, gate_handle]}
        proc = subprocess.Popen(
            [sys.executable, "-c", holder_code, str(parent_job.handle),
             str(gate_handle), str(child_receipt)],
            startupinfo=startup, close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        parent_job.inheritable(False)
        os.set_handle_inheritable(gate_handle, False)
        os.close(read_fd)
        read_fd = -1
        parent_job.assign_handle(int(proc._handle))
        os.write(write_fd, b"G")
        os.close(write_fd)
        write_fd = -1
        assert proc.wait(timeout=5) == 0
        child_pid = json.loads(child_receipt.read_text(encoding="utf-8"))["pid"]
        child_birth = psutil.Process(child_pid).create_time()
        proc = None
        gc.collect()  # release the parent's held Popen process handle
        assert parent_job.active_processes() >= 1
        parent_job.require_member(child_pid)
        parent_job.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                candidate = psutil.Process(child_pid)
                if candidate.create_time() != child_birth or not candidate.is_running():
                    break
            except psutil.NoSuchProcess:
                break
            time.sleep(.02)
        else:
            pytest.fail("last Job handle closed but its child remained live")
        with pytest.raises(JobFenceError, match="OpenJobObjectW failed"):
            WindowsJob.open(name)
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        if read_fd >= 0:
            os.close(read_fd)
        parent_job.close()
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if child_pid is not None and child_birth is not None:
            try:
                child = psutil.Process(child_pid)
                if child.create_time() == child_birth and child.is_running():
                    child.kill()
                    child.wait(timeout=5)
            except psutil.NoSuchProcess:
                pass


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object host only")
def test_providerless_spawn_registers_held_job_before_go(tmp_path):
    """Run only a harmless Python sleeper through the real gated runner."""
    observed = []

    def registered(pid, _title, created, fence):
        observed.append((pid, created, dict(fence)))
        return isinstance(created, float) and fence["kind"] == "windows-job"

    try:
        pid, _ = spawn_named_process(
            "job-probe", "Job probe",
            [[sys.executable, "-c", "import time; time.sleep(15)"]],
            tmp_path, headless=True,
            windows_fence=True, on_spawn_fenced=registered,
        )
        assert observed and observed[0][0] == pid
        with WindowsJob.open(observed[0][2]["name"]) as job:
            job.require_member(pid)
            assert job.active_processes() >= 1
            job.terminate_and_confirm_empty()
    finally:
        if observed:
            try:
                with WindowsJob.open(observed[0][2]["name"]) as cleanup:
                    cleanup.terminate_and_confirm_empty()
            except Exception:
                pass


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object host only")
def test_explicit_createprocess_breakaway_cannot_escape_fresh_job(tmp_path):
    """No BREAKAWAY_OK limit: a Python provider cannot escape with the flag."""
    observed = []
    child_pid = child_birth = None
    outcome_path = tmp_path / "breakaway.json"
    provider_code = "\n".join([
        "import json, subprocess, sys, time",
        "from pathlib import Path",
        "try:",
        "    child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(15)'],",
        "                             creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB,",
        "                             close_fds=True)",
        "    outcome = {'pid': child.pid}",
        "except OSError as exc:",
        "    outcome = {'winerror': exc.winerror}",
        f"Path({str(outcome_path)!r}).write_text(json.dumps(outcome), encoding='utf-8')",
        "time.sleep(15)",
    ])

    def registered(pid, _title, created, fence):
        observed.append((pid, created, dict(fence)))
        return isinstance(created, float)

    try:
        spawn_named_process(
            "breakaway-probe", "Breakaway probe",
            [[sys.executable, "-c", provider_code]], tmp_path,
            headless=True, windows_fence=True, on_spawn_fenced=registered,
        )
        deadline = time.monotonic() + 5
        while not outcome_path.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert outcome_path.exists(), "provider did not record breakaway outcome"
        outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
        assert observed
        with WindowsJob.open(observed[0][2]["name"]) as job:
            if "pid" in outcome:
                child_pid = outcome["pid"]
                child_birth = psutil.Process(child_pid).create_time()
                job.require_member(child_pid)
            else:
                assert outcome["winerror"] == 5
            job.terminate_and_confirm_empty()
    finally:
        if observed:
            try:
                with WindowsJob.open(observed[0][2]["name"]) as cleanup:
                    cleanup.terminate_and_confirm_empty()
            except Exception:
                pass
        if child_pid is not None and child_birth is not None:
            try:
                child = psutil.Process(child_pid)
                if child.create_time() == child_birth and child.is_running():
                    child.kill()
                    child.wait(timeout=5)
            except psutil.NoSuchProcess:
                pass


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object host only")
def test_real_launcher_job_stop_closes_provider_child_tree(tmp_path, monkeypatch):
    """The fake provider is Python sleep; no CLI agent or model is launched."""
    provider_code = (
        "import subprocess,sys,time;"
        "time.sleep(.3);"
        "subprocess.Popen([sys.executable,'-c','import time;time.sleep(15)']);"
        "time.sleep(15)"
    )
    monkeypatch.setattr(launcher_module, "find_provider_cli", lambda *_args: sys.executable)
    monkeypatch.setattr(
        launcher_module, "build_provider_plan",
        lambda *_args, **_kwargs: SimpleNamespace(
            commands=[[sys.executable, "-c", provider_code]],
            backend="python-sleeper", notices=(),
        ),
    )
    launcher = AgentLauncher(tmp_path / "registry", tmp_path / "work", sys.executable)
    record = {}
    try:
        result = launcher.start(
            "job-probe", "Only a providerless sleep test.", provider="codex", headless=True,
        )
        record = launcher.registry.load_metadata("job-probe")
        assert result.ok, result.message
        assert record["fence"]["kind"] == "windows-job"
        with WindowsJob.open(record["fence"]["name"]) as job:
            deadline = time.monotonic() + 5
            while job.active_processes() < 3 and time.monotonic() < deadline:
                time.sleep(.02)
            assert job.active_processes() >= 3
        stopped = launcher.stop("job-probe")
        assert stopped.ok, stopped.message
        assert not launcher.registry._pid_path("job-probe").exists()
    finally:
        if isinstance(record.get("fence"), dict):
            try:
                with WindowsJob.open(record["fence"]["name"]) as cleanup:
                    cleanup.terminate_and_confirm_empty()
            except Exception:
                pass


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object host only")
def test_real_launcher_holder_exit_kills_child_but_retains_stale_record(
    tmp_path, monkeypatch,
):
    """No orphan and no positive stop claim after the host holder is gone."""
    child_path = tmp_path / "natural-exit-child.json"
    provider_code = "\n".join([
        "import json, subprocess, sys, time",
        "from pathlib import Path",
        "child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(15)'])",
        f"Path({str(child_path)!r}).write_text(json.dumps({{'pid': child.pid}}), encoding='utf-8')",
        "time.sleep(4)",
    ])
    monkeypatch.setattr(launcher_module, "find_provider_cli", lambda *_args: sys.executable)
    monkeypatch.setattr(
        launcher_module, "build_provider_plan",
        lambda *_args, **_kwargs: SimpleNamespace(
            commands=[[sys.executable, "-c", provider_code]],
            backend="python-natural-exit", notices=(),
        ),
    )
    launcher = AgentLauncher(tmp_path / "registry", tmp_path / "work", sys.executable)
    record = {}
    child_pid = child_birth = None
    try:
        started = launcher.start(
            "natural-exit", "Only a providerless sleep test.", provider="codex",
            headless=True,
        )
        record = launcher.registry.load_metadata("natural-exit")
        assert started.ok, started.message
        deadline = time.monotonic() + 5
        while not child_path.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert child_path.exists()
        child_pid = json.loads(child_path.read_text(encoding="utf-8"))["pid"]
        child_birth = psutil.Process(child_pid).create_time()
        psutil.Process(started.pid).wait(timeout=8)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                candidate = psutil.Process(child_pid)
                if candidate.create_time() != child_birth or not candidate.is_running():
                    break
            except psutil.NoSuchProcess:
                break
            time.sleep(.02)
        else:
            pytest.fail("provider host exited but its Job child remained live")
        stopped = launcher.stop("natural-exit")
        assert not stopped.ok
        assert launcher.registry._pid_path("natural-exit").exists()
    finally:
        if isinstance(record.get("fence"), dict):
            try:
                with WindowsJob.open(record["fence"]["name"]) as cleanup:
                    cleanup.terminate_and_confirm_empty()
            except Exception:
                pass
        if child_pid is not None and child_birth is not None:
            try:
                child = psutil.Process(child_pid)
                if child.create_time() == child_birth and child.is_running():
                    child.kill()
                    child.wait(timeout=5)
            except psutil.NoSuchProcess:
                pass
