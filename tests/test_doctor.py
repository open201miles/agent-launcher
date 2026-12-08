from types import SimpleNamespace

from agent_launcher import doctor as doctor_module
from agent_launcher.doctor import run_doctor


def test_doctor_ready_when_cli_found_and_dir_writable(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor_module, "find_provider_cli", lambda provider, configured_path="": "fake-claude")
    monkeypatch.setattr(
        doctor_module.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout="2.0.0 (Claude Code)", stderr="", returncode=0),
    )
    report = run_doctor(tmp_path / "registry")
    assert report.ready is True
    assert report.overall_status == "ok"
    assert any(c.name == "claude_cli" and c.status == "ok" for c in report.checks)


def test_doctor_error_when_cli_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor_module, "find_provider_cli", lambda provider, configured_path="": None)
    report = run_doctor(tmp_path / "registry")
    assert report.ready is False
    assert report.overall_status == "error"


def test_doctor_warns_on_empty_version_output(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor_module, "find_provider_cli", lambda provider, configured_path="": "fake-claude")
    monkeypatch.setattr(
        doctor_module.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout="", stderr="", returncode=1),
    )
    report = run_doctor(tmp_path / "registry")
    assert report.ready is True  # warn does not block readiness
    assert report.overall_status == "warn"


def test_doctor_reports_unwritable_registry_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor_module, "find_provider_cli", lambda provider, configured_path="": "fake-claude")
    monkeypatch.setattr(
        doctor_module.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout="2.0.0", stderr="", returncode=0),
    )

    # A file where a directory is expected makes mkdir()/writing fail underneath it.
    blocker = tmp_path / "blocked"
    blocker.write_text("occupied", encoding="utf-8")

    report = run_doctor(blocker / "registry")
    assert report.ready is False
    assert any(c.name == "registry_dir" and c.status == "error" for c in report.checks)


def test_doctor_checks_selected_provider(tmp_path, monkeypatch):
    monkeypatch.setattr(
        doctor_module, "find_provider_cli", lambda provider, configured_path="": "fake-codex"
    )
    monkeypatch.setattr(
        doctor_module.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout="codex-cli 1.0", stderr="", returncode=0),
    )
    report = run_doctor(tmp_path / "registry", provider="codex")
    assert report.ready is True
    assert any(check.name == "codex_cli" for check in report.checks)
