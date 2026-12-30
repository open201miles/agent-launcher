"""Tests for AgentLauncher. Mocks subprocess.Popen/run entirely -- no real
``claude`` binary or Windows console is required to run this suite."""

import json
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest
from filelock import FileLock

from agent_launcher import launcher as launcher_module
from agent_launcher import process as process_module
from agent_launcher import registry as registry_module
from agent_launcher.launcher import AgentLauncher

POSIX_SIGKILL = getattr(signal, "SIGKILL", 9)


class _FakePopen:
    def __init__(self, pid=4242):
        self.pid = pid
        self._handle = 1002
        self.terminated = False

    def terminate(self):
        self.terminated = True

    def poll(self):
        return 86 if self.terminated else None

    def wait(self, *, timeout):
        if self.terminated:
            return 86
        raise subprocess.TimeoutExpired("hermetic-fake", timeout)


class _FakeOwnedProcess:
    def __init__(self, created=10.0, children=()):
        self.created = created
        self.descendants = list(children)
        self.killed = 0
        self.terminated = 0

    def create_time(self):
        return self.created

    def is_running(self):
        return True

    def children(self, recursive=False):
        assert recursive
        return self.descendants

    def kill(self):
        self.killed += 1

    def terminate(self):
        self.terminated += 1

    def wait(self, *, timeout):
        return 0


class _FakeWindowsJob:
    """Hermetic holder; native membership is tested separately."""

    def __init__(self, name):
        self.name = name
        self.handle = 1001
        self.pid = None
        self.empty = False

    @classmethod
    def create(cls, name):
        return cls(name)

    @classmethod
    def open(cls, name):
        return cls(name)

    def inheritable(self, _enabled):
        pass

    def assign_handle(self, _handle):
        pass

    def require_member(self, pid):
        self.pid = pid

    def active_processes(self):
        return 0 if self.empty else 1

    def terminate_and_confirm_empty(self):
        parent = registry_module.psutil.Process(self.pid)
        seen = set()
        while True:
            pending = [child for child in parent.children(recursive=True) if id(child) not in seen]
            if not pending:
                break
            for child in pending:
                seen.add(id(child))
                child.kill()
        parent.kill()
        self.empty = True

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _fake_tasklist_run(cmd, **kwargs):
    """Stand-in for subprocess.run(['tasklist', '/FI', 'PID eq <n>']) that
    reports our one fake PID (4242) as alive, everything else as dead --
    matches how registry._is_process_running() greps tasklist's stdout."""
    pid_str = "4242" if "4242" in " ".join(cmd) else ""
    return SimpleNamespace(stdout=pid_str, stderr="")


def _fake_posix_fence(monkeypatch):
    """Hermetic POSIX fence: the fake Popen pid (4242) is no real process, so
    getpgid/getsid would raise ProcessLookupError and never certify; killpg
    must never reach a real process group. Every group reads as empty."""
    monkeypatch.setattr(launcher_module.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(launcher_module.os, "getsid", lambda pid: pid, raising=False)

    def empty_group(_pgid, sig):
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(launcher_module.os, "killpg", empty_group, raising=False)


def _make_launcher(tmp_path, monkeypatch, popen_factory=None):
    if popen_factory is None:

        def popen_factory(*args, **kwargs):
            return _FakePopen()

    monkeypatch.setattr(process_module.subprocess, "Popen", popen_factory)
    monkeypatch.setattr(process_module, "WindowsJob", _FakeWindowsJob)
    monkeypatch.setattr(launcher_module, "WindowsJob", _FakeWindowsJob)
    # The fake Popen never inherits a pipe reader; real-host process tests
    # exercise the full handshake. These tests check higher contracts.
    monkeypatch.setattr(process_module, "_send_parent_frame", lambda _fd, _payload: None)
    monkeypatch.setattr(process_module, "_wait_parent_ack", lambda _fd, _proc: None)
    monkeypatch.setattr(process_module, "_send_parent_go", lambda _fd: None)
    monkeypatch.setattr(process_module, "_wait_command_start", lambda _fd, _proc, timeout: None)
    monkeypatch.setattr(process_module.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(registry_module.subprocess, "run", _fake_tasklist_run)
    monkeypatch.setattr(registry_module.psutil, "Process", lambda pid: _FakeOwnedProcess())
    if sys.platform != "win32":
        _fake_posix_fence(monkeypatch)
    return AgentLauncher(
        registry_dir=tmp_path / "registry",
        work_root=tmp_path / "work",
        cli_path="fake-claude",
    )


def test_start_success(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    result = launcher.start("alice", "Do the thing.")

    assert result.ok is True
    assert result.pid == 4242
    assert result.work_dir == launcher.work_dir_for("alice")
    claude_md = (result.work_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert "Do the thing." in claude_md
    assert "Operator Notes" in claude_md
    assert launcher.registry.is_running("alice") == 4242


@pytest.mark.skipif(sys.platform != "win32", reason="Windows held Popen handle only")
def test_windows_job_assignment_uses_original_popen_handle_not_numeric_pid(
    tmp_path, monkeypatch,
):
    observed = []
    original = _FakePopen()
    original._handle = 7777
    launcher = _make_launcher(tmp_path, monkeypatch, popen_factory=lambda *_a, **_k: original)

    class RecordingJob(_FakeWindowsJob):
        def assign(self, _pid):
            pytest.fail("numeric PID was reopened during pre-GO Job assignment")

        def assign_handle(self, handle):
            observed.append(handle)

    monkeypatch.setattr(process_module, "WindowsJob", RecordingJob)
    result = launcher.start("alice", "x")
    assert result.ok, result.message
    assert observed == [7777]


def test_start_already_running_is_reported_not_error_state(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    launcher.start("alice", "first instructions")
    result = launcher.start("alice", "second instructions")

    assert result.ok is False
    assert result.already_running is True
    assert result.pid == 4242


def test_start_does_not_spawn_while_named_claim_is_held(tmp_path, monkeypatch):
    spawned = []
    launcher = _make_launcher(
        tmp_path,
        monkeypatch,
        popen_factory=lambda *a, **k: spawned.append(True) or _FakePopen(),
    )
    claim = FileLock(str(launcher.registry_dir / "alice.launch.lock"))
    launcher.registry_dir.mkdir(parents=True)
    with claim:
        result = launcher.start("alice", "x")
    assert not result.ok
    assert spawned == []


def test_stop_does_not_signal_while_named_claim_is_held(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    launcher.start("alice", "x")
    process = _FakeOwnedProcess()
    monkeypatch.setattr(registry_module.psutil, "Process", lambda pid: process)
    claim = FileLock(str(launcher.registry_dir / "alice.launch.lock"))
    with claim:
        result = launcher.stop("alice")
    assert not result.ok and "claim unavailable" in result.message.lower()
    assert process.killed == process.terminated == 0
    assert (launcher.registry_dir / "alice.pid").exists()


def test_named_paths_reject_traversal_for_control_and_registry(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="safe filename"):
        launcher.work_dir_for("x/../../target")
    with pytest.raises(ValueError, match="safe filename"):
        launcher.registry._pid_path("../target")


def test_failed_birth_capture_is_not_reported_as_controllable_start(tmp_path, monkeypatch):
    fake_proc = _FakePopen()
    launcher = _make_launcher(tmp_path, monkeypatch, popen_factory=lambda *a, **k: fake_proc)
    monkeypatch.setattr(
        registry_module.psutil,
        "Process",
        lambda pid: (_ for _ in ()).throw(registry_module.psutil.NoSuchProcess(pid)),
    )
    result = launcher.start("alice", "x")
    assert not result.ok
    assert "identity" in result.message.lower()
    # Windows aborts through the held Popen handle; POSIX lets the providerless
    # gate expire instead of sending a potentially reused PID a signal.
    assert fake_proc.terminated is (sys.platform == "win32")
    assert launcher.registry.load_metadata("alice")["process_create_time"] is None
    spawn_receipt = next(launcher.work_dir_for("alice").glob("spawn_record_*.json"))
    assert json.loads(spawn_receipt.read_text(encoding="utf-8"))["process_create_time"] is None
    monkeypatch.setattr(process_module.subprocess, "Popen", lambda *a, **k: pytest.fail("unsafe second spawn"))
    second = launcher.start("alice", "x")
    assert not second.ok and "recertification" in second.message


def test_finished_providerless_ack_abort_does_not_block_next_named_start(
    tmp_path, monkeypatch,
):
    class AckAbortPopen(_FakePopen):
        def __init__(self):
            super().__init__()
            self.wait_calls = 0

        def wait(self, *, timeout):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise subprocess.TimeoutExpired("hermetic-fake", timeout)
            return 86

        def poll(self):
            return 86 if self.wait_calls >= 2 else None

    first_host = AckAbortPopen()
    second_host = _FakePopen()
    second_host.pid = 4343
    hosts = iter((first_host, second_host))
    launcher = _make_launcher(tmp_path, monkeypatch, popen_factory=lambda *a, **k: next(hosts))
    live = {4242, 4343}

    def process_for(pid):
        if pid not in live:
            raise registry_module.psutil.NoSuchProcess(pid)
        return _FakeOwnedProcess()

    monkeypatch.setattr(registry_module.psutil, "Process", process_for)
    monkeypatch.setattr(
        process_module,
        "_wait_parent_ack",
        lambda _fd, _proc: (_ for _ in ()).throw(RuntimeError("missing runner ACK")),
    )
    first = launcher.start("alice", "x")
    assert not first.ok and "missing runner ACK" in first.message
    assert first_host.poll() == 86
    assert launcher.registry.load_metadata("alice")["process_create_time"] == 10.0

    live.remove(4242)
    monkeypatch.setattr(process_module, "_wait_parent_ack", lambda _fd, _proc: None)
    second = launcher.start("alice", "x")
    assert second.ok and second.pid == 4343


def test_missing_last_command_receipt_after_go_preserves_host(tmp_path, monkeypatch):
    fake_host = _FakePopen()
    launcher = _make_launcher(
        tmp_path, monkeypatch, popen_factory=lambda *a, **k: fake_host,
    )
    monkeypatch.setattr(
        process_module, "_wait_command_start",
        lambda _fd, _proc, timeout: (_ for _ in ()).throw(RuntimeError("start receipt missing")),
    )
    result = launcher.start("alice", "x")
    assert not result.ok and "start receipt missing" in result.message
    assert not fake_host.terminated
    assert launcher.registry.load_metadata("alice")["launch_state"] == "pending"


def test_registry_receipt_exists_before_provider_gate_release(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    real_send = process_module._send_parent_frame
    sent = []

    def verified_release(fd, payload):
        registry_receipt = launcher.registry.load_metadata("alice")
        assert registry_receipt["pid"] == 4242
        assert registry_receipt["process_create_time"] == 10.0
        spawn_receipt = next(launcher.work_dir_for("alice").glob("spawn_record_*.json"))
        raw_spawn = json.loads(spawn_receipt.read_text(encoding="utf-8"))
        assert raw_spawn["pid"] == 4242
        if sys.platform == "win32":
            assert registry_receipt["fence"] == raw_spawn["fence"]
            assert payload["job_handle"] == 1001
        sent.append(payload)
        return real_send(fd, payload)

    monkeypatch.setattr(process_module, "_send_parent_frame", verified_release)
    result = launcher.start("alice", "x")
    assert result.ok
    assert len(sent) == 1


def test_start_invalid_permission_mode(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    result = launcher.start("alice", "x", permission_mode="godmode")
    assert result.ok is False
    assert "Invalid permission_mode" in result.message


def test_start_restricted_mode_requires_allowed_tools(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    result = launcher.start("alice", "x", permission_mode="restricted", allowed_tools="")
    assert result.ok is False
    assert "allowed_tools must not be empty" in result.message


def test_start_restricted_mode_defaults_to_local_read_only_tools(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    captured = []

    def capture_spawn(_name, _label, commands, _work_dir, _headless, _launch_cwd, **kwargs):
        captured.extend(commands)
        assert kwargs["on_spawn"](4242, None, 10.0)
        return 4242, None

    monkeypatch.setattr(launcher, "_spawn", capture_spawn)
    result = launcher.start("alice", "x")

    assert result.ok
    argv = captured[0]
    allowed_tools = argv[argv.index("--allowedTools") + 1]
    assert allowed_tools == "Read,Grep,Glob"
    assert {"Bash", "WebFetch", "WebSearch"}.isdisjoint(allowed_tools.split(","))


def test_start_queued_steering_notes_are_injected(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    launcher.control_for("alice").add_note("read this before you start")
    result = launcher.start("alice", "instructions")
    claude_md = (result.work_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert "read this before you start" in claude_md


def test_start_cli_not_found(tmp_path, monkeypatch):
    def raise_not_found(*a, **kw):
        raise FileNotFoundError()

    launcher = _make_launcher(tmp_path, monkeypatch, popen_factory=raise_not_found)
    result = launcher.start("alice", "x")
    assert result.ok is False
    assert "not found" in result.message.lower()


def test_stop_running_agent(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    launcher.start("alice", "x")
    result = launcher.stop("alice")
    assert result.ok is True
    assert result.pid == 4242
    assert launcher.registry.is_running("alice") == 0


def test_stop_not_running_agent(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    result = launcher.stop("nobody")
    assert result.ok is False
    assert "not running" in result.message


def test_stop_refuses_legacy_record_without_birth_anchor(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    path = launcher.registry_dir / "legacy.pid"
    path.parent.mkdir(parents=True)
    path.write_text('{"pid": 4242, "name": "legacy"}', encoding="utf-8")
    calls = []
    monkeypatch.setattr(process_module.subprocess, "run", lambda *a, **kw: calls.append(a))
    monkeypatch.setattr(registry_module, "_is_process_running", lambda pid: True)
    result = launcher.stop("legacy")
    assert not result.ok
    assert "identity" in result.message.lower()
    assert calls == []
    assert path.exists()


def test_stop_refuses_reused_pid_without_signalling(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    path = launcher.registry_dir / "reused.pid"
    path.parent.mkdir(parents=True)
    path.write_text('{"pid": 4242, "name": "reused", "process_create_time": 10.0}', encoding="utf-8")
    candidate = _FakeOwnedProcess(created=11.0)
    monkeypatch.setattr(registry_module.psutil, "Process", lambda pid: candidate)
    result = launcher.stop("reused")
    assert not result.ok and "differs" in result.message
    assert candidate.killed == candidate.terminated == 0
    assert path.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows fence receipt only")
def test_windows_stop_refuses_unfenced_live_legacy_record(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    path = launcher.registry_dir / "legacy-live.pid"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"pid": 4242, "name": "legacy-live", "process_create_time": 10.0}',
        encoding="utf-8",
    )
    parent = _FakeOwnedProcess()
    monkeypatch.setattr(registry_module.psutil, "Process", lambda _pid: parent)
    result = launcher.stop("legacy-live")
    assert not result.ok and "fence receipt is missing" in result.message
    assert parent.killed == parent.terminated == 0
    assert path.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows fence receipt only")
def test_windows_stop_retains_record_when_job_member_check_fails(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    assert launcher.start("owned", "x").ok
    parent = _FakeOwnedProcess()
    monkeypatch.setattr(registry_module.psutil, "Process", lambda _pid: parent)

    class RefusingJob(_FakeWindowsJob):
        def require_member(self, _pid):
            raise launcher_module.JobFenceError("host not in receipt-matched job")

    monkeypatch.setattr(launcher_module, "WindowsJob", RefusingJob)
    result = launcher.stop("owned")
    assert not result.ok and "host not in receipt-matched job" in result.message
    assert parent.killed == parent.terminated == 0
    assert launcher.registry._pid_path("owned").exists()


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="psutil tree kill is the Windows Job path; POSIX stops via the process-group fence "
    "(see test_posix_stop_signals_late_descendant_through_process_group)",
)
def test_stop_uses_bound_process_and_descendants(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    launcher.start("owned", "x")
    child = _FakeOwnedProcess()
    parent = _FakeOwnedProcess(children=[child])
    monkeypatch.setattr(registry_module.psutil, "Process", lambda pid: parent)
    result = launcher.stop("owned")
    assert result.ok
    assert child.killed == 1
    assert parent.killed + parent.terminated == 1
    assert not (launcher.registry_dir / "owned.pid").exists()


def _emulate_posix_fence(monkeypatch):
    monkeypatch.setattr(launcher_module.sys, "platform", "linux")
    monkeypatch.setattr(launcher_module.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(launcher_module.os, "getsid", lambda pid: pid, raising=False)

    def empty_group(_pgid, sig):
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(launcher_module.os, "killpg", empty_group, raising=False)


def test_posix_stop_signals_late_descendant_through_process_group(
    tmp_path, monkeypatch,
):
    """A descendant born after a tree snapshot is still inside the group fence."""
    _emulate_posix_fence(monkeypatch)
    launcher = _make_launcher(tmp_path, monkeypatch)
    launcher.start("owned", "x")
    late = _FakeOwnedProcess()
    parent = _FakeOwnedProcess()
    signals = []

    def killpg(_pgid, sig):
        signals.append(sig)
        if sig == signal.SIGTERM:
            late.killed += 1
        elif sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(launcher_module.os, "killpg", killpg, raising=False)
    monkeypatch.setattr(registry_module.psutil, "Process", lambda pid: parent)
    result = launcher.stop("owned")
    assert result.ok
    assert late.killed == 1
    assert signals == [signal.SIGTERM, 0]
    assert not (launcher.registry_dir / "owned.pid").exists()


def test_posix_stop_refuses_legacy_record_without_group_fence(tmp_path, monkeypatch):
    _emulate_posix_fence(monkeypatch)
    launcher = _make_launcher(tmp_path, monkeypatch)
    path = launcher.registry_dir / "legacy.pid"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"pid": 4242, "name": "legacy", "process_create_time": 10.0}',
        encoding="utf-8",
    )
    parent = _FakeOwnedProcess()
    monkeypatch.setattr(registry_module.psutil, "Process", lambda pid: parent)
    result = launcher.stop("legacy")
    assert not result.ok
    assert "fence receipt is missing" in result.message
    assert parent.killed == parent.terminated == 0
    assert path.exists()


def test_posix_stop_escalates_after_sigterm_timeout(tmp_path, monkeypatch):
    _emulate_posix_fence(monkeypatch)
    launcher = _make_launcher(tmp_path, monkeypatch)
    launcher.start("owned", "x")
    parent = _FakeOwnedProcess()
    waits = iter((registry_module.psutil.TimeoutExpired(3, pid=4242), 0))

    def wait(*, timeout):
        outcome = next(waits)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    parent.wait = wait
    group_alive = [True]
    signals = []

    def killpg(_pgid, sig):
        if sig == 0:
            if group_alive[0]:
                return
            raise ProcessLookupError
        signals.append(sig)
        if sig == POSIX_SIGKILL:
            group_alive[0] = False

    monkeypatch.setattr(launcher_module.os, "killpg", killpg, raising=False)
    monkeypatch.setattr(registry_module.psutil, "Process", lambda pid: parent)
    result = launcher.stop("owned")
    assert result.ok
    assert signals == [signal.SIGTERM, POSIX_SIGKILL]
    assert not (launcher.registry_dir / "owned.pid").exists()


def test_posix_stop_preserves_record_when_sigkill_completion_is_unverified(
    tmp_path, monkeypatch
):
    _emulate_posix_fence(monkeypatch)
    launcher = _make_launcher(tmp_path, monkeypatch)
    launcher.start("owned", "x")
    parent = _FakeOwnedProcess()

    def wait(*, timeout):
        raise registry_module.psutil.TimeoutExpired(timeout, pid=4242)

    parent.wait = wait
    monkeypatch.setattr(launcher_module, "_POSIX_TERM_GRACE", 0.0)
    monkeypatch.setattr(launcher_module, "_POSIX_GROUP_CONFIRM_TIMEOUT", 0.0)
    signals = []

    def killpg(_pgid, sig):
        if sig == 0:
            return
        signals.append(sig)

    monkeypatch.setattr(launcher_module.os, "killpg", killpg, raising=False)
    monkeypatch.setattr(registry_module.psutil, "Process", lambda pid: parent)
    result = launcher.stop("owned")
    assert not result.ok
    assert signals == [signal.SIGTERM, POSIX_SIGKILL]
    assert (launcher.registry_dir / "owned.pid").exists()


def test_metadata_records_model_and_permission_mode(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    launcher.start("alice", "x", model="opus", permission_mode="full")
    meta = launcher.registry.load_metadata("alice")
    assert meta["model"] == "opus"
    assert meta["permission_mode"] == "full"
    assert meta["allowed_tools"] is None


@pytest.mark.parametrize(
    ("provider", "instruction_file"),
    [("claude", "CLAUDE.md"), ("codex", "AGENTS.md"), ("agy", "GEMINI.md")],
)
def test_provider_start_writes_matching_instruction_file_and_metadata(
    tmp_path, monkeypatch, provider, instruction_file
):
    launcher = _make_launcher(tmp_path, monkeypatch)
    source = tmp_path / "Rolle ä.md"
    source.write_text("Prüfe vollständig.", encoding="utf-8")
    result = launcher.start(
        provider,
        provider=provider,
        prompt_file=source,
        request="Run this role.",
        model="model-x",
        effort="high",
        cwd=tmp_path,
    )
    assert result.ok is True
    generated = result.work_dir / instruction_file
    assert generated.is_file()
    assert "Prüfe vollständig." in generated.read_text(encoding="utf-8")
    metadata = launcher.registry.load_metadata(provider)
    assert metadata["provider"] == provider
    assert metadata["instruction_file"] == str(generated)
    assert metadata["cwd"] == str(tmp_path.resolve())


def test_kimi_start_is_fail_closed(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    result = launcher.start("kimi", "instructions", provider="kimi")
    assert result.ok is False
    assert "allow-unverified" in result.message


def test_coma_fallback_is_visible_to_library_caller(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    # Exercise the real fallback planner while keeping the patch local to its authority module.
    from agent_launcher import providers

    monkeypatch.setattr(providers, "_coma_build_session_plan", None)
    monkeypatch.setattr(launcher_module, "build_provider_plan", providers.build_provider_plan)
    result = launcher.start("fallback", "instructions")
    assert result.ok is True
    assert result.notices == (
        "[FALLBACK] COMA session contract unavailable; using frozen built-in argv.",
    )


def test_start_rejects_immediate_nonzero_exit_without_registry_entry(tmp_path, monkeypatch):
    class _EarlyExitPopen:
        pid = 7007

        @staticmethod
        def wait(*, timeout):
            return 7

    launcher = _make_launcher(
        tmp_path,
        monkeypatch,
        popen_factory=lambda *args, **kwargs: _EarlyExitPopen(),
    )
    result = launcher.start("early-exit", "instructions")
    assert result.ok is False
    assert result.pid is None
    assert "Exit 7" in result.message
    assert launcher.registry.load_metadata("early-exit") == {}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows provider identity and Job receipt")
def test_tracked_provider_start_and_completion_are_bound_to_one_attempt(tmp_path, monkeypatch):
    """Use a controlled Python child; never invoke an installed provider or model."""
    from pathlib import Path

    executable = str(Path(sys.executable).resolve())
    project = tmp_path / "project"
    project.mkdir()
    launcher = AgentLauncher(
        registry_dir=tmp_path / "registry", work_root=tmp_path / "work",
    )
    monkeypatch.setattr(launcher_module, "find_provider_cli", lambda *_args: executable)
    monkeypatch.setattr(
        launcher_module,
        "build_provider_plan",
        lambda *_args, **_kwargs: SimpleNamespace(
            commands=((executable, "-c", "import time; time.sleep(0.5); raise SystemExit(7)"),),
            backend="controlled-test-stub", notices=(),
        ),
    )
    attempt = "a" * 32

    started = launcher.start(
        "tracked-stub", "controlled test only", provider="codex",
        permission_mode="full", headless=True, cwd=project,
        track_provider=True, attempt_id=attempt, command_start_timeout=30,
    )

    assert started.ok is True, started.message
    assert started.attempt_id == attempt
    assert started.provider_start is not None
    assert started.provider_start.attempt_id == attempt
    assert started.provider_start.gate_pid == started.pid
    assert started.provider_start.pid != started.pid
    assert started.provider_start.cwd == project.resolve()
    assert started.provider_start.executable == Path(executable)

    completed = launcher.wait_for_completion("tracked-stub", attempt, timeout=30)
    assert completed is not None
    assert completed.attempt_id == attempt
    assert completed.pid == started.provider_start.pid
    assert completed.exit_code == 7
    stored = launcher.registry.load_metadata("tracked-stub")
    altered = dict(stored)
    altered["provider_completion_receipt"] = dict(stored["provider_completion_receipt"])
    altered["provider_completion_receipt"]["provider_pid"] += 1
    assert launcher_module._provider_completion_from_metadata(
        altered, started.provider_start,
    ) is None

    # Retry of the same completed attempt is an idempotent read, not a second spawn.
    retried = launcher.start(
        "tracked-stub", "controlled test only", provider="codex",
        permission_mode="full", headless=True, cwd=project,
        track_provider=True, attempt_id=attempt,
    )
    assert retried.ok is True
    assert retried.provider_start == started.provider_start
    assert retried.provider_completion == completed

@pytest.mark.skipif(sys.platform != "win32", reason="Windows venv uses a Python redirector")
def test_tracked_provider_uses_direct_job_gate_from_windows_venv(tmp_path):
    from pathlib import Path
    from venv import EnvBuilder

    environment = tmp_path / "venv"
    EnvBuilder(with_pip=False).create(environment)
    interpreter = environment / "Scripts" / "python.exe"
    locations = (
        Path(launcher_module.__file__).resolve().parents[1],
        Path(registry_module.psutil.__file__).resolve().parents[1],
        Path(sys.modules["filelock"].__file__).resolve().parents[1],
    )
    child = r"""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

root = Path(sys.argv[1])
sys.path[:0] = sys.argv[2:]
from agent_launcher import AgentLauncher, launcher as backend

assert sys.prefix != sys.base_prefix
project = root / "project"
project.mkdir()
release = project / "allow-stub-exit"
executable = str(Path(sys._base_executable).resolve())
stub = ("from pathlib import Path; import time\n"
        "for _ in range(600):\n"
        "    if Path('allow-stub-exit').exists(): raise SystemExit(7)\n"
        "    time.sleep(0.05)\n"
        "raise SystemExit(43)\n")
plan = SimpleNamespace(commands=((executable, "-c", stub),),
                       backend="local-venv-stub", notices=())
launcher = AgentLauncher(registry_dir=root / "registry", work_root=root / "work")
attempt = "d" * 32
with patch.object(backend, "find_provider_cli", return_value=executable), \
        patch.object(backend, "build_provider_plan", return_value=plan):
    try:
        started = launcher.start(
            "venv-stub", "test fixture", provider="codex", headless=True,
            cwd=project, track_provider=True, attempt_id=attempt,
            command_start_timeout=24,
        )
        assert started.ok, started.message
        assert started.provider_start.gate_pid == started.pid
        assert started.provider_start.pid != started.pid
        assert started.provider_start.cwd == project
    finally:
        release.touch()
completed = launcher.wait_for_completion("venv-stub", attempt, timeout=24)
assert completed.pid == started.provider_start.pid
assert completed.attempt_id == attempt
assert completed.exit_code == 7
"""
    result = subprocess.run(
        [str(interpreter), "-I", "-B", "-X", "utf8", "-c", child,
         str(tmp_path), *(str(location) for location in locations)],
        capture_output=True, encoding="utf-8", timeout=65,
    )
    assert result.returncode == 0, result.stderr



@pytest.mark.skipif(sys.platform != "win32", reason="Windows provider release recovery")
def test_tracked_missing_provider_receipt_never_retries_possible_attempt(tmp_path, monkeypatch):
    """An exec failure after durable release reservation stays ambiguous and non-replayable."""
    from pathlib import Path

    executable = str(Path(sys.executable).resolve())
    project = tmp_path / "project"
    project.mkdir()
    launcher = AgentLauncher(
        registry_dir=tmp_path / "registry", work_root=tmp_path / "work",
    )
    monkeypatch.setattr(launcher_module, "find_provider_cli", lambda *_args: executable)
    missing = str(tmp_path / "absent-provider.exe")
    monkeypatch.setattr(
        launcher_module,
        "build_provider_plan",
        lambda *_args, **_kwargs: SimpleNamespace(
            commands=((missing, "--controlled-stub"),),
            backend="controlled-missing-stub", notices=(),
        ),
    )
    attempt = "b" * 32

    failed = launcher.start(
        "ambiguous-stub", "controlled test only", provider="codex",
        permission_mode="full", headless=True, cwd=project,
        track_provider=True, attempt_id=attempt, command_start_timeout=30,
    )
    assert failed.ok is False
    metadata = launcher.registry.load_metadata("ambiguous-stub")
    assert metadata["attempt_id"] == attempt
    assert metadata["provider_start_possible"] is True
    assert metadata.get("provider_start_receipt") is None

    retried = launcher.start(
        "ambiguous-stub", "controlled test only", provider="codex",
        permission_mode="full", headless=True, cwd=project,
        track_provider=True, attempt_id=attempt,
    )
    assert retried.ok is False
    assert "recertification" in retried.message.lower()
    assert launcher.registry.load_metadata("ambiguous-stub")["attempt_id"] == attempt


@pytest.mark.skipif(sys.platform != "win32", reason="Windows provider stop tombstone")
def test_tracked_stop_preserves_attempt_tombstone_across_launcher_instances(tmp_path, monkeypatch):
    from pathlib import Path

    executable = str(Path(sys.executable).resolve())
    project = tmp_path / "project"
    project.mkdir()
    registry_dir, work_root = tmp_path / "registry", tmp_path / "work"
    launcher = AgentLauncher(registry_dir=registry_dir, work_root=work_root)
    monkeypatch.setattr(launcher_module, "find_provider_cli", lambda *_args: executable)
    monkeypatch.setattr(
        launcher_module,
        "build_provider_plan",
        lambda *_args, **_kwargs: SimpleNamespace(
            commands=((executable, "-c", "import time; time.sleep(20)"),),
            backend="controlled-stop-stub", notices=(),
        ),
    )
    attempt = "c" * 32
    started = launcher.start(
        "stopped-stub", "controlled test only", provider="codex",
        permission_mode="full", headless=True, cwd=project,
        track_provider=True, attempt_id=attempt, command_start_timeout=30,
    )
    assert started.ok is True, started.message

    stopped = launcher.stop("stopped-stub")
    assert stopped.ok is True, stopped.message
    assert launcher.registry.load_metadata("stopped-stub") == {}
    assert launcher.registry.attempt_was_stopped("stopped-stub", attempt)

    restarted_launcher = AgentLauncher(registry_dir=registry_dir, work_root=work_root)
    replay = restarted_launcher.start(
        "stopped-stub", "controlled test only", provider="codex",
        permission_mode="full", headless=True, cwd=project,
        track_provider=True, attempt_id=attempt,
    )
    assert replay.ok is False
    assert "already stopped" in replay.message.lower()
    untracked_replay = restarted_launcher.start(
        "stopped-stub", "controlled test only", provider="codex",
        permission_mode="full", headless=True, cwd=project,
        track_provider=False, attempt_id=attempt,
    )
    assert untracked_replay.ok is False
    assert "requires track_provider" in untracked_replay.message

    # A new attempt ID remains usable after the verified stop.
    next_attempt = "d" * 32
    next_start = restarted_launcher.start(
        "stopped-stub", "controlled test only", provider="codex",
        permission_mode="full", headless=True, cwd=project,
        track_provider=True, attempt_id=next_attempt, command_start_timeout=30,
    )
    assert next_start.ok is True, next_start.message
    assert next_start.attempt_id == next_attempt
    assert restarted_launcher.stop("stopped-stub").ok is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows provider completion persistence race")
def test_wait_for_completion_waits_for_inflight_terminal_persistence(tmp_path, monkeypatch):
    import threading
    import time
    from pathlib import Path

    executable = str(Path(sys.executable).resolve())
    project = tmp_path / "project"
    project.mkdir()
    launcher = AgentLauncher(
        registry_dir=tmp_path / "registry", work_root=tmp_path / "work",
    )
    monkeypatch.setattr(launcher_module, "find_provider_cli", lambda *_args: executable)
    monkeypatch.setattr(
        launcher_module,
        "build_provider_plan",
        lambda *_args, **_kwargs: SimpleNamespace(
            commands=((executable, "-c", "import time; time.sleep(1); raise SystemExit(4)"),),
            backend="controlled-completion-race-stub", notices=(),
        ),
    )
    attempt = "e" * 32
    entered_persist = threading.Event()
    release_persist = threading.Event()
    original_update = launcher.registry.update_attempt

    def delayed_completion_write(*args, **kwargs):
        values = kwargs.get("values", {})
        if values.get("provider_completion_state") == "complete":
            entered_persist.set()
            if not release_persist.wait(15):
                return False
        return original_update(*args, **kwargs)

    monkeypatch.setattr(launcher.registry, "update_attempt", delayed_completion_write)
    started = launcher.start(
        "completion-race", "controlled test only", provider="codex",
        permission_mode="full", headless=True, cwd=project,
        track_provider=True, attempt_id=attempt, command_start_timeout=30,
    )
    assert started.ok is True, started.message
    assert entered_persist.wait(15), "completion monitor did not reach persistence"
    gate_ended = False
    gate_deadline = time.monotonic() + 10
    while time.monotonic() < gate_deadline:
        try:
            launcher.registry.owned_process(
                "completion-race", launcher.registry.load_metadata("completion-race"),
            )
        except registry_module.AgentProcessIdentityError:
            gate_ended = True
            break
        time.sleep(0.02)
    assert gate_ended, "runner should have ended while persistence is paused"

    result = {}
    waiter = threading.Thread(
        target=lambda: result.setdefault(
            "receipt", launcher.wait_for_completion("completion-race", attempt, timeout=15),
        ),
        daemon=True,
    )
    waiter.start()
    time.sleep(0.1)
    assert waiter.is_alive(), "wait returned before the in-flight receipt was persisted"
    release_persist.set()
    waiter.join(timeout=15)
    assert not waiter.is_alive()
    assert result["receipt"].exit_code == 4


@pytest.mark.skipif(sys.platform != "win32", reason="Windows completion producer lifetime")
def test_new_launcher_reports_completion_producer_loss_after_gate_exit(tmp_path):
    import os
    import time
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    project.mkdir()
    registry_dir, work_root = tmp_path / "registry", tmp_path / "work"
    attempt = "f" * 32
    script = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "from agent_launcher import launcher as launcher_module\n"
        "from agent_launcher.launcher import AgentLauncher\n"
        "executable = sys.executable\n"
        "launcher_module.find_provider_cli = lambda *_args: executable\n"
        "launcher_module.build_provider_plan = lambda *_args, **_kwargs: SimpleNamespace(\n"
        "    commands=((executable, '-c', 'import time; time.sleep(2); raise SystemExit(3)'),),\n"
        "    backend='controlled-producer-loss-stub', notices=(),\n"
        ")\n"
        "launcher = AgentLauncher(Path(sys.argv[1]), Path(sys.argv[2]))\n"
        "result = launcher.start(\n"
        "    'producer-loss', 'controlled test only', provider='codex',\n"
        "    permission_mode='full', headless=True, cwd=Path(sys.argv[3]),\n"
        f"    track_provider=True, attempt_id='{attempt}', command_start_timeout=30,\n"
        ")\n"
        "if not result.ok:\n"
        "    print(result.message, file=sys.stderr, flush=True)\n"
        "    sys.exit(9)\n"
        "os._exit(0)\n"
    )
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = str(repo_root)
    child = subprocess.run(
        [sys.executable, "-c", script, str(registry_dir), str(work_root), str(project)],
        cwd=repo_root, env=child_env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert child.returncode == 0, child.stderr

    observer = AgentLauncher(registry_dir=registry_dir, work_root=work_root)
    metadata = observer.registry.load_metadata("producer-loss")
    assert metadata["provider_completion_state"] == "pending"
    assert not launcher_module._completion_producer_alive(
        metadata["provider_completion_producer"],
    )

    # Wait until the controlled provider and its runner have both ended, so
    # this exercises a lost writer rather than merely an in-flight child.
    gate_ended = False
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            observer.registry.owned_process("producer-loss", observer.registry.load_metadata("producer-loss"))
        except registry_module.AgentProcessIdentityError:
            gate_ended = True
            break
        time.sleep(0.02)
    assert gate_ended, "controlled provider runner did not exit"

    with pytest.raises(launcher_module.ProviderCompletionUnavailable, match="producer"):
        observer.wait_for_completion("producer-loss", attempt, timeout=15)
    final = observer.registry.load_metadata("producer-loss")
    assert final["provider_completion_state"] == "unavailable"
    assert final.get("provider_completion_receipt") is None


def test_start_without_tracking_adds_nothing(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    spawn, seen = launcher._spawn, {}

    def capture(*args, **kwargs):
        seen.update(kwargs)
        return spawn(*args, **kwargs)

    monkeypatch.setattr(launcher, "_spawn", capture)
    result = launcher.start("alice", "x")

    assert result.ok is True
    assert (result.attempt_id, result.provider_start, result.provider_completion) == (None, None, None)
    assert set(seen) == {"on_spawn", "on_spawn_fenced", "windows_fence", "command_start_timeout"}
    added = {"attempt_id", "provider_start_possible", "provider_state",
             "provider_completion_state", "provider_completion_producer"}
    assert not added & set(launcher.registry.load_metadata("alice"))
