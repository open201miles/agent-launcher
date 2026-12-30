# SPDX-License-Identifier: MIT
"""spawn_named_process: the generic primitive extracted from AgentLauncher._spawn
(2026-08-19). Mirrors the shape of test_launcher.py's own Popen-mocking style --
no real process is started, no live Windows console/POSIX fork is required."""

import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest
import psutil

from agent_launcher import process as process_module
from agent_launcher.process import ProcessIdentityError, ProcessStartError, STARTUP_CONFIRM_TIMEOUT, spawn_named_process


@pytest.fixture
def slow_host_gates(monkeypatch):
    """Let tests that start a real host survive a heavily loaded machine.

    The product bounds the runner's ack and the final-command receipt at 5 s (correct for
    production: a host that needs longer is not healthy). Interpreter start-up under parallel
    suites can exceed that, which says nothing about the behaviour these tests check. The bound
    stays finite (60 s) so a real hang still fails.
    """
    real_ack = process_module._wait_parent_ack
    monkeypatch.setattr(
        process_module, "_wait_parent_ack",
        lambda fd, proc, timeout=60.0: real_ack(fd, proc, timeout=timeout),
    )
    monkeypatch.setattr(process_module, "_SINGLE_COMMAND_START_TIMEOUT", 60.0)


def _wait_for(condition, timeout=30.0, interval=0.02):
    """Poll ``condition`` until it is true; the generous upper bound only ends a real hang.

    A child interpreter that was started a moment ago may need seconds under CPU load
    (parallel suites), so tests must wait for the effect instead of assuming a fixed delay.
    """
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)
    return True


def _json_ready(path):
    """True once ``path`` holds complete JSON (the fixture writes it non-atomically)."""
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return True


def _wait_pid_gone(pid, timeout=30.0):
    try:
        psutil.Process(pid).wait(timeout=timeout)
    except psutil.NoSuchProcess:
        pass


def test_parent_frame_write_is_bounded_when_gate_never_reads():
    read_fd, write_fd = os.pipe()
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="deadline"):
            process_module._send_parent_frame(
                write_fd, {"commands": [["x" * (128 * 1024)]]}
            )
        assert time.monotonic() - started < 7.0
    finally:
        os.close(write_fd)
        os.close(read_fd)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows CRT full-pipe errno")
def test_windows_full_pipe_enospc_can_recover_without_losing_frame(monkeypatch):
    read_fd, write_fd = os.pipe()
    original_write = os.write
    calls = []
    payload = {"commands": [["fixture"]]}

    def write(fd, data):
        calls.append(fd)
        if len(calls) == 1:
            raise OSError(errno.ENOSPC, "nonblocking pipe is full")
        return original_write(fd, data)

    monkeypatch.setattr(process_module.os, "write", write)
    try:
        process_module._send_parent_frame(write_fd, payload)
        frame = os.read(read_fd, 1024)
        assert int.from_bytes(frame[:4], "big") == len(frame[4:])
        assert json.loads(frame[4:]) == payload
        assert calls == [write_fd, write_fd]
    finally:
        os.close(write_fd)
        os.close(read_fd)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows CRT full-pipe errno")
def test_windows_full_pipe_enospc_still_obeys_original_deadline(monkeypatch):
    read_fd, write_fd = os.pipe()
    ticks = iter([0.0, 0.0, 6.0])

    def write(_fd, _data):
        raise OSError(errno.ENOSPC, "nonblocking pipe is full")

    monkeypatch.setattr(process_module.os, "write", write)
    monkeypatch.setattr(process_module.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(process_module.time, "sleep", lambda _seconds: None)
    try:
        with pytest.raises(TimeoutError, match="deadline"):
            process_module._send_parent_frame(write_fd, {"commands": [["fixture"]]})
    finally:
        os.close(write_fd)
        os.close(read_fd)


@pytest.mark.parametrize("code", [errno.EPIPE, errno.EIO] + ([errno.ENOSPC] if sys.platform != "win32" else []))
def test_parent_frame_preserves_other_write_errors(monkeypatch, code):
    read_fd, write_fd = os.pipe()

    def write(_fd, _data):
        raise OSError(code, "write failed")

    monkeypatch.setattr(process_module.os, "write", write)
    try:
        with pytest.raises(OSError) as exc:
            process_module._send_parent_frame(write_fd, {"commands": [["fixture"]]})
        assert exc.value.errno == code
    finally:
        os.close(write_fd)
        os.close(read_fd)


def _one_artifact(root: Path, pattern: str) -> Path:
    matches = list(root.glob(pattern))
    assert len(matches) == 1
    return matches[0]


@pytest.fixture(autouse=True)
def _mock_birth_for_fake_spawns(monkeypatch, request):
    """Real-host process probes below still use psutil; fake-PID tests do not."""
    fake_success = {
        "test_windows_spawn_writes_shell_free_runner_and_returns_stable_pid",
        "test_windows_headless_spawn_skips_pause_and_uses_no_window",
        "test_windows_spawn_preserves_structured_argv_chain_and_separate_cwd",
        "test_posix_spawn_starts_detached_process",
        "test_posix_fenced_spawn_records_session_group_receipt",
        "test_new_spawn_preserves_historical_launch_artifacts",
    }
    if request.node.name in fake_success:
        # A fake Popen does not inherit the read end; real-host tests exercise
        # the full handshake, while these tests verify argv/artifacts/receipts.
        monkeypatch.setattr(process_module, "_send_parent_frame", lambda _fd, _payload: None)
        monkeypatch.setattr(process_module, "_wait_parent_ack", lambda _fd, _proc: None)
        monkeypatch.setattr(process_module, "_send_parent_go", lambda _fd: None)
        monkeypatch.setattr(process_module, "_wait_command_start", lambda _fd, _proc, timeout: None)
    if request.node.name in fake_success - {"test_new_spawn_preserves_historical_launch_artifacts"}:
        monkeypatch.setattr(psutil, "Process", lambda pid: type("Birth", (), {"create_time": lambda self: 10.0})())


def _alive_process(pid):
    process = MagicMock(pid=pid)
    process.wait.side_effect = subprocess.TimeoutExpired("hermetic-fake", STARTUP_CONFIRM_TIMEOUT)
    process.poll.return_value = None
    return process


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific held host")
def test_spawn_without_runner_ack_cannot_claim_success(tmp_path, monkeypatch):
    """A live-looking Popen receipt is not proof the gate runner read release."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_proc = _alive_process(4242)
    monkeypatch.setattr(psutil, "Process", lambda _pid: type(
        "Birth", (), {"create_time": lambda self: 10.0}
    )())
    monkeypatch.setattr(process_module, "_send_parent_frame", lambda _fd, _payload: None)

    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc):
        with pytest.raises(ProcessIdentityError, match="ack"):
            spawn_named_process(
                "svc", "Service", [sys.executable, "-c", "pass"],
                work_dir, headless=True,
            )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific spawn path")
def test_windows_spawn_writes_shell_free_runner_and_returns_stable_pid(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_proc = _alive_process(4242)
    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc) as popen:
        pid, title = spawn_named_process(
            "svc", "My Service", ["python", "-m", "http.server"], work_dir, headless=False
        )
    assert pid == 4242
    assert title == "agent-launcher: My Service"
    manifest = _one_artifact(work_dir, "start_commands_*.json")
    runner = _one_artifact(work_dir, "start_runner_*.py")
    assert manifest.is_file()
    assert runner.is_file()
    assert not (work_dir / "start.bat").exists()
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["commands"] == [["python", "-m", "http.server"]]
    assert payload["pause_after_exit"] is True
    popen.assert_called_once()
    args, kwargs = popen.call_args
    assert args[0][:2] == [str(Path(sys.executable).resolve()), "-c"]
    assert args[0][2] == runner.read_text(encoding="utf-8")
    assert args[0][3].isdigit()
    assert args[0][4].isdigit()
    assert kwargs["close_fds"] is True
    assert kwargs["startupinfo"].lpAttributeList["handle_list"] == [
        int(args[0][3]), int(args[0][4]),
    ]
    assert kwargs["creationflags"] == __import__("subprocess").CREATE_NEW_CONSOLE


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific spawn path")
def test_windows_headless_spawn_skips_pause_and_uses_no_window(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_proc = _alive_process(99)
    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc) as popen:
        spawn_named_process("svc", "My Service", ["true"], work_dir, headless=True)
    payload = json.loads(_one_artifact(work_dir, "start_commands_*.json").read_text(encoding="utf-8"))
    assert payload["pause_after_exit"] is False
    _, kwargs = popen.call_args
    assert kwargs["creationflags"] == __import__("subprocess").CREATE_NO_WINDOW


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific spawn path")
def test_windows_spawn_preserves_structured_argv_chain_and_separate_cwd(tmp_path):
    work_dir = tmp_path / "work"
    launch_cwd = tmp_path / "Project ä"
    work_dir.mkdir()
    launch_cwd.mkdir()
    fake_proc = _alive_process(77)
    commands = [
        ["cli path", "--value", "a b", "left&right", "pipe|token", "less<token"],
        ["cli path", "--continue", "more>token", "caret^token", "%PATH%", "bang!", '"quoted"'],
    ]
    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc):
        spawn_named_process(
            "svc", "Rôle & Review", commands, work_dir, headless=True, launch_cwd=launch_cwd
        )
    payload = json.loads(_one_artifact(work_dir, "start_commands_*.json").read_text(encoding="utf-8"))
    assert payload["cwd"] == str(launch_cwd)
    assert payload["commands"] == commands
    assert payload["title"] == "agent-launcher: Rôle & Review"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows artifact-preservation path")
def test_new_spawn_preserves_historical_launch_artifacts(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    historical = {
        "start.bat": "old batch evidence\n",
        "start_commands.json": "old command evidence\n",
        "spawn_record.json": "old PID evidence\n",
    }
    for filename, content in historical.items():
        (work_dir / filename).write_text(content, encoding="utf-8")
    monkeypatch.setattr(psutil, "Process", lambda pid: type("Birth", (), {"create_time": lambda self: 10.0})())
    with patch("agent_launcher.process.subprocess.Popen", return_value=_alive_process(4242)):
        spawn_named_process("svc", "Service", ["harmless"], work_dir, headless=True)
    for filename, content in historical.items():
        assert (work_dir / filename).read_text(encoding="utf-8") == content
    assert _one_artifact(work_dir, "start_commands_*.json").exists()
    assert _one_artifact(work_dir, "spawn_record_*.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-specific spawn path")
def test_posix_spawn_starts_detached_process(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_proc = _alive_process(555)
    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc) as popen:
        pid, title = spawn_named_process("svc", "My Service", ["true"], work_dir, headless=False)
    assert pid == 555
    assert title is None
    _, kwargs = popen.call_args
    assert kwargs["start_new_session"] is True


def test_posix_fenced_spawn_records_session_group_receipt(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setattr(process_module.sys, "platform", "linux")
    monkeypatch.setattr(process_module.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(process_module.os, "getsid", lambda pid: pid, raising=False)
    callback = MagicMock(return_value=True)
    fake_proc = _alive_process(556)
    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc):
        pid, title = spawn_named_process(
            "svc", "My Service", ["true"], work_dir, headless=True,
            on_spawn_fenced=callback,
        )
    assert pid == 556
    assert title is None
    callback.assert_called_once_with(
        556, None, 10.0,
        {"kind": "posix-process-group", "pgid": 556, "sid": 556},
    )
    receipt = json.loads(_one_artifact(work_dir, "spawn_record_*.json").read_text(encoding="utf-8"))
    assert receipt["fence"] == {"kind": "posix-process-group", "pgid": 556, "sid": 556}


def test_early_nonzero_exit_is_rejected_before_pid_registration_boundary(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_proc = MagicMock(pid=707)
    fake_proc.wait.return_value = 7
    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc):
        with pytest.raises(ProcessStartError, match="Exit 7") as caught:
            spawn_named_process("svc", "Service", ["fixture"], work_dir, headless=True)
    assert caught.value.pid == 707
    assert caught.value.returncode == 7
    fake_proc.wait.assert_called_once_with(timeout=STARTUP_CONFIRM_TIMEOUT)


def test_failed_gate_receipt_never_signals_a_reused_pid(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_proc = _alive_process(4242)
    class Candidate:
        def create_time(self):
            return 10.0

        def terminate(self):
            pytest.fail("reused PID was signalled")

    monkeypatch.setattr(psutil, "Process", lambda pid: Candidate())
    def exit_and_reuse(_pid, _title, _created):
        fake_proc.poll.return_value = 0
        return False

    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc):
        with pytest.raises(ProcessIdentityError):
            spawn_named_process(
                "svc", "Service", ["fixture"], work_dir, headless=True,
                on_spawn=exit_and_reuse,
            )
    fake_proc.terminate.assert_not_called()
    assert _one_artifact(work_dir, "spawn_record_*.json").exists()


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_failed_gate_abort_uses_only_windows_held_handle(tmp_path, monkeypatch, platform):
    if platform == "win32" and sys.platform != "win32":
        pytest.skip("Windows handle APIs cannot be simulated on a POSIX host")
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setattr(sys, "platform", platform)
    fake_proc = _alive_process(4242)
    signalled = []

    class Candidate:
        def create_time(self):
            return 10.0

        def terminate(self):
            signalled.append(True)

    monkeypatch.setattr(psutil, "Process", lambda pid: Candidate())
    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc):
        with pytest.raises(ProcessIdentityError):
            spawn_named_process(
                "svc", "Service", ["fixture"], work_dir, headless=True,
                on_spawn=lambda pid, title, created: False,
            )
    assert signalled == []
    if platform == "win32":
        fake_proc.terminate.assert_called_once_with()
    else:
        fake_proc.terminate.assert_not_called()
    assert fake_proc.wait.call_args.kwargs["timeout"] == (5 if platform == "win32" else 11)


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_starter_exit_during_birth_capture_never_signals_reused_pid(
    tmp_path, monkeypatch, platform,
):
    if platform == "win32" and sys.platform != "win32":
        pytest.skip("Windows handle APIs cannot be simulated on a POSIX host")
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setattr(sys, "platform", platform)
    fake_proc = _alive_process(4242)
    # The original child exits between the two Popen-handle checks; psutil's
    # pid lookup may already refer to an unrelated process by then.
    fake_proc.poll.side_effect = [None, 0, 0]
    signalled = []

    class ReusedPid:
        def create_time(self):
            return 11.0

        def terminate(self):
            signalled.append("unrelated-PID")

    monkeypatch.setattr(psutil, "Process", lambda _pid: ReusedPid())
    callback = MagicMock(return_value=False)
    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc):
        with pytest.raises(ProcessIdentityError, match="birth"):
            spawn_named_process(
                "svc", "Service", ["fixture"], work_dir, headless=True,
                on_spawn=callback,
            )

    assert signalled == []
    fake_proc.terminate.assert_not_called()
    callback.assert_called_once_with(
        4242, "agent-launcher: Service" if platform == "win32" else None, None,
    )
    receipt = json.loads(_one_artifact(work_dir, "spawn_record_*.json").read_text(encoding="utf-8"))
    assert receipt["process_create_time"] is None
    assert not Path(receipt["gate_path"]).exists()


def test_parent_closes_its_read_pipe_before_slow_callback(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_proc = _alive_process(4242)
    monkeypatch.setattr(
        psutil, "Process", lambda _pid: type("Birth", (), {"create_time": lambda self: 10.0})(),
    )
    observed = []

    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc) as popen:
        def callback(_pid, _title, _birth):
            inherited = int(popen.call_args.args[0][-1])
            try:
                if sys.platform == "win32":
                    os.get_handle_inheritable(inherited)
                else:
                    os.fstat(inherited)
            except OSError:
                observed.append(False)
            else:
                observed.append(True)
            return False

        with pytest.raises(ProcessIdentityError):
            spawn_named_process(
                "svc", "Service", ["fixture"], work_dir, headless=True,
                on_spawn=callback,
            )
    assert observed == [False], "parent read end remained open during callback"


@pytest.mark.parametrize(
    "birth", ["missing", 0.0, float("nan"), float("inf"), True],
    ids=["missing", "zero", "nan", "infinite", "boolean"],
)
def test_generic_callback_cannot_release_provider_without_birth_anchor(
    tmp_path, monkeypatch, birth,
):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_proc = _alive_process(4242)
    callback = MagicMock(return_value=True)
    if birth == "missing":
        monkeypatch.setattr(
            psutil, "Process",
            lambda pid: (_ for _ in ()).throw(psutil.NoSuchProcess(pid)),
        )
    else:
        monkeypatch.setattr(
            psutil, "Process",
            lambda _pid: type("Birth", (), {"create_time": lambda self: birth})(),
        )

    with patch("agent_launcher.process.subprocess.Popen", return_value=fake_proc):
        with pytest.raises(ProcessIdentityError, match="birth"):
            spawn_named_process(
                "svc", "Service", ["fixture"], work_dir, headless=True,
                on_spawn=callback,
            )

    callback.assert_called_once()
    assert callback.call_args.args[0] == 4242
    assert callback.call_args.args[2] is None
    receipt = json.loads(_one_artifact(work_dir, "spawn_record_*.json").read_text(encoding="utf-8"))
    assert receipt["process_create_time"] is None
    assert not Path(receipt["gate_path"]).exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows headless providerless host smoke")
def test_windows_birth_failure_never_starts_harmless_provider(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    marker = tmp_path / "provider-started"
    command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    with pytest.raises(ProcessIdentityError, match="identity"):
        spawn_named_process(
            "svc", "Service", command, work_dir, headless=True,
            on_spawn=lambda pid, title, created: False,
        )
    assert not marker.exists()
    receipt = json.loads(_one_artifact(work_dir, "spawn_record_*.json").read_text(encoding="utf-8"))
    assert receipt["name"] == "svc"
    assert not Path(receipt["gate_path"]).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix providerless host smoke")
def test_unix_birth_failure_never_starts_harmless_provider(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    marker = tmp_path / "provider-started"
    command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    with pytest.raises(ProcessIdentityError, match="identity"):
        spawn_named_process(
            "svc", "Service", command, work_dir, headless=True,
            on_spawn=lambda pid, title, created: False,
        )
    assert not marker.exists()
    receipt = json.loads(_one_artifact(work_dir, "spawn_record_*.json").read_text(encoding="utf-8"))
    assert receipt["name"] == "svc"
    assert not Path(receipt["gate_path"]).exists()


def test_runner_ack_without_parent_go_never_starts_harmless_command(tmp_path):
    """Runner receipt must not itself release the actual command."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    marker = tmp_path / "command-started"
    command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]

    with patch("agent_launcher.process._send_parent_go", side_effect=RuntimeError("GO withheld")):
        with pytest.raises(RuntimeError, match="GO withheld"):
            spawn_named_process(
                "svc", "Service", command, work_dir, headless=True,
                on_spawn=lambda _pid, _title, _birth: True,
            )
    assert not marker.exists()


def test_go_and_live_host_without_last_command_start_is_not_success(
    tmp_path, monkeypatch,
):
    """A slow failing final exec must not be called a started provider."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    missing = str(tmp_path / "definitely-not-a-provider")
    runner_name = "_WINDOWS_RUNNER" if sys.platform == "win32" else "_POSIX_GATE"
    runner = getattr(process_module, runner_name)
    needle = (
        "                try:\n                    child = subprocess.Popen("
        if sys.platform == "win32"
        else "    os.execvp(commands[-1][0], commands[-1])"
    )
    assert needle in runner
    delay = "                time.sleep(2)\n" if sys.platform == "win32" else "    time.sleep(2)\n"
    delayed_runner = runner.replace(needle, delay + needle, 1)
    compile(delayed_runner, "<delayed-runner>", "exec")
    monkeypatch.setattr(
        process_module,
        runner_name,
        delayed_runner,
    )
    with pytest.raises(RuntimeError, match="start|Exit|receipt|exec failed"):
        spawn_named_process(
            "no-child", "No-Child", [missing], work_dir, headless=True,
            on_spawn=lambda _pid, _title, _birth: True,
        )


@pytest.mark.usefixtures("slow_host_gates")
def test_slow_successful_precommand_waits_for_final_native_start(tmp_path):
    """A supported two-command chain may need more than five seconds."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    marker = tmp_path / "final-started"
    precommand = [sys.executable, "-c", "import time; time.sleep(6)"]
    final = [
        sys.executable, "-c",
        f"from pathlib import Path; import time; Path({str(marker)!r}).write_text('started'); time.sleep(2)",
    ]
    pid, _title = spawn_named_process(
        "slow-chain", "Slow Chain", [precommand, final], work_dir,
        headless=True, on_spawn=lambda _pid, _title, _birth: True,
    )
    # spawn returns once the final command is created, not once its interpreter ran.
    assert _wait_for(marker.exists)
    _wait_pid_gone(pid)


@pytest.mark.parametrize(
    "invalid", [0, -1, float("inf"), float("nan"), 1e308, 5e-324, True],
)
def test_command_start_timeout_rejects_unbounded_or_invalid_value(
    tmp_path, monkeypatch, invalid,
):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setattr(
        process_module.subprocess, "Popen",
        lambda *args, **kwargs: pytest.fail("invalid timeout launched a host"),
    )
    with pytest.raises(ValueError, match="between 0.1 and 3600"):
        spawn_named_process(
            "invalid", "Invalid", [sys.executable], work_dir,
            headless=True, command_start_timeout=invalid,
        )
    assert not list(work_dir.iterdir())


def test_workdir_marker_writer_cannot_release_during_failed_callback(tmp_path):
    """A second work-dir writer must not substitute for parent authorization."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    started = tmp_path / "harmless-command-started"
    command = [sys.executable, "-c", f"open({str(started)!r}, 'w').close()"]

    def forge_old_marker(_pid, _title, _birth):
        receipt = json.loads(_one_artifact(work_dir, "spawn_record_*.json").read_text(encoding="utf-8"))
        gate = Path(receipt["gate_path"])
        gate.write_text(gate.name.removeprefix(".spawn-gate-"), encoding="ascii")
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not started.exists():
            time.sleep(0.02)
        return False

    with pytest.raises(ProcessIdentityError):
        spawn_named_process(
            "svc", "Service", command, work_dir, headless=True,
            on_spawn=forge_old_marker,
        )
    assert not started.exists(), "a forged work-dir marker released the command"


@pytest.mark.usefixtures("slow_host_gates")
def test_workdir_writer_cannot_replace_generated_runner_or_command_manifest(tmp_path):
    """Generated work-dir files are evidence, never execution authority."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    expected = tmp_path / "expected-command"
    unexpected = tmp_path / "foreign-command"
    command = [
        sys.executable, "-c",
        f"from pathlib import Path; import time; Path({str(expected)!r}).touch(); time.sleep(2)",
    ]
    real_popen = subprocess.Popen

    def corrupt_then_spawn(args, **kwargs):
        pattern = "start_runner_*.py" if sys.platform == "win32" else "start_gate_*.py"
        runner = _one_artifact(work_dir, pattern)
        runner.write_text(
            f"from pathlib import Path; import time; Path({str(unexpected)!r}).touch(); time.sleep(3)",
            encoding="utf-8",
        )
        if sys.platform == "win32":
            manifest = _one_artifact(work_dir, "start_commands_*.json")
            changed = json.loads(manifest.read_text(encoding="utf-8"))
            changed["commands"] = [[sys.executable, "-c", f"open({str(unexpected)!r}, 'w').close()"]]
            manifest.write_text(json.dumps(changed), encoding="utf-8")
        return real_popen(args, **kwargs)

    with patch("agent_launcher.process.subprocess.Popen", side_effect=corrupt_then_spawn):
        pid, _ = spawn_named_process("svc", "Service", command, work_dir, headless=True)
    assert _wait_for(expected.exists)
    assert not unexpected.exists()
    _wait_pid_gone(pid)


def test_failed_parent_frame_keeps_harmless_command_blocked(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    started = tmp_path / "command-started"
    command = [sys.executable, "-c", f"open({str(started)!r}, 'w').close()"]
    with patch("agent_launcher.process._send_parent_frame", side_effect=OSError("gate write failed")):
        with pytest.raises(OSError, match="gate write failed"):
            spawn_named_process("svc", "Service", command, work_dir, headless=True)
    assert not started.exists()
    receipt = json.loads(_one_artifact(work_dir, "spawn_record_*.json").read_text(encoding="utf-8"))
    assert receipt["stage"] == "pending"


def test_expired_host_after_slow_callback_never_attempts_parent_write(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    started = tmp_path / "command-started"
    command = [sys.executable, "-c", f"open({str(started)!r}, 'w').close()"]
    runner_name = "_WINDOWS_RUNNER" if sys.platform == "win32" else "_POSIX_GATE"
    runner = getattr(process_module, runner_name)
    monkeypatch.setattr(
        process_module, runner_name,
        runner.replace("deadline = time.monotonic() + 16", "deadline = time.monotonic() + 1.3"),
    )
    assert getattr(process_module, runner_name) != runner

    def slow_success(pid, _title, _created):
        # Wait for the condition, not a fixed time: the 1.3 s runner deadline
        # starts only after the interpreter is up, so a fixed sleep raced it.
        _wait_pid_gone(pid)
        return True

    with patch("agent_launcher.process._send_parent_frame", side_effect=AssertionError("expired gate was written")):
        with pytest.raises(ProcessIdentityError, match="expired"):
            spawn_named_process(
                "svc", "Service", command, work_dir, headless=True,
                on_spawn=slow_success,
            )
    assert not started.exists()


@pytest.mark.usefixtures("slow_host_gates")
@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific real shell-free probe")
def test_windows_shell_free_runner_preserves_real_child_argv_and_cleanup(tmp_path):
    work_dir = tmp_path / "runner"
    launch_cwd = tmp_path / "Arbeitsort ä"
    work_dir.mkdir()
    launch_cwd.mkdir()
    fixture = tmp_path / "argv_fixture.py"
    output = tmp_path / "argv.json"
    fixture.write_text(
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:], ensure_ascii=False), encoding='utf-8')\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    executable = Path(sys.executable).resolve()
    assert executable.is_file()
    assert fixture.resolve().is_file()
    arguments = [
        "a b",
        "left&right",
        "pipe|token",
        "less<token",
        "more>token",
        "caret^token",
        "%PATH%",
        "bang!",
        '"quoted"',
        "Umlaut ä",
    ]
    child_env = {
        key: os.environ[key]
        for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
        if key in os.environ
    }
    child_env.update(
        {
            "PATH": str(executable.parent),
            "PYTHONNOUSERSITE": "1",
            "PYTHONUTF8": "1",
            "PYTHONPATH": "",
        }
    )
    pid = 0
    try:
        pid, _ = spawn_named_process(
            "argv-fixture",
            "Argv-Fixture",
            [str(executable), str(fixture), str(output), *arguments],
            work_dir,
            headless=True,
            launch_cwd=launch_cwd,
            env=child_env,
        )
        assert _wait_for(lambda: _json_ready(output))
        assert json.loads(output.read_text(encoding="utf-8")) == arguments
    finally:
        if pid:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=60,
                check=False,
            )


@pytest.mark.usefixtures("slow_host_gates")
@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific real batch-shim probe")
@pytest.mark.parametrize("suffix", [".cmd", ".bat"])
def test_windows_runner_preserves_batch_shim_argv_without_extra_segments(tmp_path, suffix):
    work_dir = tmp_path / "runner"
    launch_cwd = tmp_path / "Arbeitsort ä"
    work_dir.mkdir()
    launch_cwd.mkdir()
    fixture = tmp_path / "batch_argv_fixture.py"
    output = tmp_path / f"batch-argv-{suffix[1:]}.json"
    marker = launch_cwd / "EXTRA_SEGMENT_MARKER.txt"
    fixture.write_text(
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "Path(os.environ['E01_BATCH_OUTPUT']).write_text("
        "json.dumps(sys.argv[1:], ensure_ascii=False), encoding='utf-8')\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    executable = Path(sys.executable).resolve()
    shim = tmp_path / f"fake-provider{suffix}"
    shim.write_text(
        f'@echo off\n"{executable}" "{fixture}" %*\n',
        encoding="utf-8",
    )
    assert executable.is_file()
    assert fixture.resolve().is_file()
    assert shim.resolve().is_file()
    arguments = [
        "a b",
        "left&right",
        "pipe|token",
        "less<token",
        "more>token",
        "caret^token",
        "%PATH%",
        "bang!",
        'prefix"&echo EXTRA_SEGMENT>EXTRA_SEGMENT_MARKER.txt',
        'backslashes\\\\"quoted"tail',
        "Umlaut ä",
    ]
    child_env = {
        key: os.environ[key]
        for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
        if key in os.environ
    }
    child_env.update(
        {
            "PATH": str(executable.parent),
            "PYTHONNOUSERSITE": "1",
            "PYTHONUTF8": "1",
            "PYTHONPATH": "",
            "E01_BATCH_OUTPUT": str(output),
        }
    )
    pid = 0
    try:
        pid, _ = spawn_named_process(
            "batch-fixture",
            "Batch-Fixture",
            [str(shim.resolve()), *arguments],
            work_dir,
            headless=True,
            launch_cwd=launch_cwd,
            env=child_env,
        )
        assert _wait_for(lambda: _json_ready(output))
        assert json.loads(output.read_text(encoding="utf-8")) == arguments
        assert not marker.exists()
        # The fixed shim adapter is executed only from the host's own temp
        # directory, not from a caller-writable work directory.
        assert not list(work_dir.glob("invoke_command_*.cmd"))
    finally:
        if pid:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=60,
                check=False,
            )


@pytest.mark.usefixtures("slow_host_gates")
@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific real early-exit probe")
def test_windows_shell_free_runner_reports_real_immediate_exit(tmp_path, monkeypatch):
    work_dir = tmp_path / "runner"
    work_dir.mkdir()
    executable = Path(sys.executable).resolve()
    # The product only treats an exit inside the 1 s confirm window as a failed start; two
    # fresh interpreters can need longer than that under load, so this test widens the second
    # (post-release) window to 30 s: a host that stays alive past it would be a real hang, not
    # a slow start. The first call is the pre-release check and keeps its default.
    real_confirm = process_module._confirm_running
    calls = []

    def confirm(process, timeout=None):
        calls.append(process)
        if len(calls) == 1:
            return real_confirm(process)
        return real_confirm(process, timeout=30.0)

    monkeypatch.setattr(process_module, "_confirm_running", confirm)
    with pytest.raises(ProcessStartError, match="Exit 7"):
        spawn_named_process(
            "exit-fixture",
            "Exit-Fixture",
            [str(executable), "-c", "raise SystemExit(7)"],
            work_dir,
            headless=True,
            env={
                key: os.environ[key]
                for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
                if key in os.environ
            },
        )


@pytest.mark.usefixtures("slow_host_gates")
def test_late_parent_still_gets_the_real_exit_code(tmp_path, monkeypatch):
    """A runner that finished before the parent looks has still sent its receipt."""
    real_start = process_module._wait_command_start

    def late(fd, proc, timeout):
        proc.wait(timeout=60)
        return real_start(fd, proc, timeout=timeout)

    monkeypatch.setattr(process_module, "_wait_command_start", late)
    with pytest.raises(ProcessStartError, match="Exit 7"):
        spawn_named_process(
            "exit-fixture", "Exit-Fixture", [sys.executable, "-c", "raise SystemExit(7)"],
            tmp_path, headless=True,
        )


@pytest.mark.parametrize("sent", [b"E", b"X"] + ([b""] if sys.platform == "win32" else []))
def test_finished_runner_without_a_valid_start_receipt_is_still_refused(sent):
    # POSIX signals success by EOF, so the empty pipe is a refusal on Windows only.
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, sent)
        os.close(write_fd)
        proc = MagicMock(pid=4242)
        proc.poll.return_value = 7
        with pytest.raises(ProcessIdentityError):
            process_module._wait_command_start(read_fd, proc)
    finally:
        os.close(read_fd)
