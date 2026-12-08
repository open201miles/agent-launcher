import subprocess
import sys
from types import SimpleNamespace

from agent_launcher import cli
from agent_launcher.control import OperatorControl


def test_module_invocation_exposes_cli_help():
    result = subprocess.run(
        [sys.executable, "-m", "agent_launcher", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "agent-launcher" in result.stdout


def test_console_host_start_contract_is_accepted(tmp_path, monkeypatch):
    prompt = tmp_path / "Rolle ä.md"
    prompt.write_text("Prüfe.", encoding="utf-8")
    captured = {}

    class FakeLauncher:
        def start(self, name, **kwargs):
            captured.update(name=name, **kwargs)
            return SimpleNamespace(ok=True, notices=(), message="started")

    monkeypatch.setattr(cli, "_launcher", lambda args: FakeLauncher())
    code = cli.main(
        [
            "start",
            "module-reviewer",
            "--provider",
            "codex",
            "--prompt-file",
            str(prompt),
            "--request",
            "Run this role.",
            "--cwd",
            str(tmp_path),
            "--model",
            "gpt-test",
            "--effort",
            "high",
            "--command-start-timeout",
            "12",
            "--visible",
        ]
    )
    assert code == 0
    assert captured["name"] == "module-reviewer"
    assert captured["provider"] == "codex"
    assert captured["prompt_file"] == prompt
    assert captured["headless"] is False
    assert captured["command_start_timeout"] == 12.0


def test_start_requires_exactly_one_instruction_source(tmp_path):
    assert cli.main(["start", "missing"]) == 2
    prompt = tmp_path / "role.md"
    prompt.write_text("role", encoding="utf-8")
    assert cli.main(["start", "double", str(prompt), "--prompt-file", str(prompt)]) == 2


def test_checkpoint_cli_roundtrip(tmp_path):
    work_root = tmp_path / "work"
    shared = ["--work-root", str(work_root), "--registry-dir", str(tmp_path / "registry")]
    assert cli.main([*shared, "checkpoint", "reviewer", "safe state"]) == 0
    checkpoint = OperatorControl(work_root / "agent_reviewer").read_checkpoint()
    assert checkpoint is not None
    assert checkpoint["message"] == "safe state"
    assert cli.main([*shared, "checkpoint", "reviewer", "--clear"]) == 0


def test_control_cli_rejects_path_traversal_before_writing(tmp_path, capsys):
    work_root = tmp_path / "work"
    shared = ["--work-root", str(work_root), "--registry-dir", str(tmp_path / "registry")]
    assert cli.main([*shared, "steer", "x/../../target", "message"]) == 2
    assert "Invalid agent name" in capsys.readouterr().err
    assert not (tmp_path / "target").exists()
