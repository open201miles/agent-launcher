import os
import json
import pytest

from agent_launcher.registry import AgentProcessRegistry
from agent_launcher import registry as registry_module


def test_register_and_is_running(tmp_path):
    reg = AgentProcessRegistry(tmp_path)
    reg.register("alice", os.getpid(), {"model": "sonnet"})
    assert reg.is_running("alice") == os.getpid()


def test_is_running_false_for_unknown_agent(tmp_path):
    reg = AgentProcessRegistry(tmp_path)
    assert reg.is_running("nobody") == 0


def test_probe_running_is_read_only_for_live_and_stale_records(tmp_path, monkeypatch):
    reg = AgentProcessRegistry(tmp_path)
    path = tmp_path / "reused.pid"
    class OwnedProcess:
        def create_time(self):
            return 10.0

        def is_running(self):
            return True

    monkeypatch.setattr(registry_module.psutil, "Process", lambda pid: OwnedProcess())
    path.write_text(json.dumps({"pid": 4242, "name": "reused", "process_create_time": 10.0, "process_identity": "old"}), encoding="utf-8")
    monkeypatch.setattr(registry_module, "_is_process_running", lambda pid: True)
    monkeypatch.setattr(registry_module, "_process_identity", lambda pid: "new")
    assert reg.probe_running("reused") == 0
    assert path.exists()
    path.write_text(json.dumps({"pid": 4242, "name": "reused", "process_create_time": 10.0, "process_identity": "new"}), encoding="utf-8")
    assert reg.probe_running("reused") == 4242
    assert path.exists()


def test_probe_running_preserves_invalid_records(tmp_path):
    reg = AgentProcessRegistry(tmp_path)
    path = tmp_path / "broken.pid"
    path.write_text("not json", encoding="utf-8")
    assert reg.probe_running("broken") == 0
    assert path.exists()


def test_status_readers_preserve_ambiguous_pid_evidence(tmp_path):
    reg = AgentProcessRegistry(tmp_path)
    path = tmp_path / "broken.pid"
    path.write_text("not json", encoding="utf-8")
    assert reg.is_running("broken") == 0
    assert reg.list_all() == []
    assert path.read_text(encoding="utf-8") == "not json"


def test_is_running_preserves_dead_pid_for_recertification(tmp_path):
    reg = AgentProcessRegistry(tmp_path)
    # A PID essentially guaranteed not to be running.
    fake_pid = 999999
    reg.register("ghost", fake_pid)
    assert reg.is_running("ghost") == 0
    assert (tmp_path / "ghost.pid").exists()


def test_unregister(tmp_path):
    reg = AgentProcessRegistry(tmp_path)
    reg.register("bob", os.getpid())
    assert reg.unregister("bob") is True
    assert reg.unregister("bob") is False
    assert reg.is_running("bob") == 0


@pytest.mark.parametrize("state,birth", [
    ("active", 10.0),
    ("pending", None),
    ("pending", float("nan")),
])
def test_finished_pending_recovery_preserves_uncertified_records(
    tmp_path, monkeypatch, state, birth,
):
    reg = AgentProcessRegistry(tmp_path)
    path = reg._pid_path("alice")
    path.write_text(json.dumps({
        "name": "alice", "pid": 4242, "process_create_time": birth,
        "launch_state": state,
    }), encoding="utf-8")
    monkeypatch.setattr(
        registry_module.psutil, "Process",
        lambda pid: (_ for _ in ()).throw(registry_module.psutil.NoSuchProcess(pid)),
    )
    assert not reg.recover_finished_pending("alice")
    assert path.exists()


def test_pending_recovery_requires_terminal_or_different_birth(tmp_path, monkeypatch):
    reg = AgentProcessRegistry(tmp_path)
    path = reg._pid_path("alice")
    receipt = {
        "name": "alice", "pid": 4242, "process_create_time": 10.0,
        "launch_state": "pending",
    }
    path.write_text(json.dumps(receipt), encoding="utf-8")

    class Process:
        def __init__(self, birth, running=True):
            self.birth = birth
            self.running = running

        def create_time(self):
            return self.birth

        def is_running(self):
            return self.running

    monkeypatch.setattr(registry_module.psutil, "Process", lambda _pid: Process(10.0))
    assert not reg.recover_finished_pending("alice")
    assert path.exists()
    monkeypatch.setattr(
        registry_module.psutil, "Process",
        lambda pid: (_ for _ in ()).throw(registry_module.psutil.AccessDenied(pid)),
    )
    assert not reg.recover_finished_pending("alice")
    assert path.exists()
    monkeypatch.setattr(registry_module.psutil, "Process", lambda _pid: Process(11.0))
    assert reg.recover_finished_pending("alice")
    assert not path.exists()


def test_list_all_returns_live_agents_only(tmp_path):
    reg = AgentProcessRegistry(tmp_path)
    reg.register("alive", os.getpid(), {"model": "opus"})
    reg.register("dead", 999999, {"model": "sonnet"})

    records = reg.list_all()

    names = {r.name for r in records}
    assert names == {"alive"}
    assert (tmp_path / "dead.pid").exists()


def test_load_metadata_roundtrip(tmp_path):
    reg = AgentProcessRegistry(tmp_path)
    reg.register("carol", os.getpid(), {"model": "haiku", "display_name": "Carol"})
    data = reg.load_metadata("carol")
    assert data["model"] == "haiku"
    assert data["display_name"] == "Carol"
    assert data["pid"] == os.getpid()


def test_load_metadata_missing_returns_empty(tmp_path):
    reg = AgentProcessRegistry(tmp_path)
    assert reg.load_metadata("nobody") == {}


def test_corrupt_pid_file_is_treated_as_not_running(tmp_path):
    (tmp_path / "broken.pid").write_text("not json", encoding="utf-8")
    reg = AgentProcessRegistry(tmp_path)
    assert reg.is_running("broken") == 0
    assert (tmp_path / "broken.pid").exists()


def test_reused_pid_identity_is_not_treated_as_owned_process(tmp_path, monkeypatch):
    path = tmp_path / "reused.pid"
    path.write_text(
        json.dumps(
            {
                "name": "reused",
                "pid": 4242,
                "process_identity": "old-process",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(registry_module, "_is_process_running", lambda _pid: True)
    monkeypatch.setattr(registry_module, "_process_identity", lambda _pid: "new-process")
    reg = AgentProcessRegistry(tmp_path)
    assert reg.is_running("reused") == 0
    assert path.exists()


def test_unreadable_identity_fails_closed_for_owned_record(tmp_path, monkeypatch):
    path = tmp_path / "unreadable.pid"
    path.write_text(
        json.dumps(
            {
                "name": "unreadable",
                "pid": 4242,
                "process_identity": "known-process",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(registry_module, "_is_process_running", lambda _pid: True)
    monkeypatch.setattr(registry_module, "_process_identity", lambda _pid: None)
    reg = AgentProcessRegistry(tmp_path)
    assert reg.is_running("unreadable") == 0
    assert path.exists()
