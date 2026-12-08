from __future__ import annotations

from pathlib import Path
import builtins
import types

import pytest

from agent_launcher import providers
from agent_launcher.providers import (
    ProviderError,
    build_provider_plan,
    find_provider_cli,
    instruction_filename,
)


def test_non_claude_provider_does_not_import_private_bridge(monkeypatch):
    original = builtins.__import__

    def deny_bridge(name, *args, **kwargs):
        if name.startswith("claude_bridge"):
            raise AssertionError("non-Claude provider must not load claude-bridge")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny_bridge)
    assert find_provider_cli("codex", which=lambda name: f"/tools/{name}") == "/tools/codex"


def test_claude_discovery_falls_back_when_bridge_unavailable(monkeypatch):
    original = builtins.__import__

    def missing_bridge(name, *args, **kwargs):
        if name.startswith("claude_bridge"):
            raise ModuleNotFoundError("No module named 'claude_bridge'", name="claude_bridge")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_bridge)
    assert find_provider_cli("claude", which=lambda name: f"/tools/{name}") == "/tools/claude"


def test_claude_discovery_uses_installed_bridge(monkeypatch):
    original = builtins.__import__

    def installed_bridge(name, *args, **kwargs):
        if name == "claude_bridge.cli_session":
            return types.SimpleNamespace(find_claude_cli=lambda: "/bridge/claude")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", installed_bridge)
    assert find_provider_cli("claude", which=lambda name: "/tools/claude") == "/bridge/claude"


@pytest.mark.parametrize(
    "failure",
    [
        ImportError("broken bridge export"),
        ModuleNotFoundError("internal dep missing", name="internal_bridge_dep"),
        ModuleNotFoundError("bridge cli_session missing", name="claude_bridge.cli_session"),
    ],
)
def test_claude_discovery_does_not_hide_broken_bridge(monkeypatch, failure):
    original = builtins.__import__

    def broken_bridge(name, *args, **kwargs):
        if name == "claude_bridge.cli_session":
            raise failure
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", broken_bridge)
    with pytest.raises(type(failure), match=str(failure)):
        find_provider_cli("claude", which=lambda name: "/tools/claude")


@pytest.fixture
def prompt(tmp_path: Path) -> Path:
    path = tmp_path / "Rôle ä.md"
    path.write_text("Follow this role.", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("provider", "filename", "marker"),
    [
        ("claude", "CLAUDE.md", "--append-system-prompt-file"),
        ("codex", "AGENTS.md", "developer_instructions="),
        ("agy", "GEMINI.md", "--prompt-interactive"),
        ("kimi", "AGENTS.md", "--continue"),
    ],
)
def test_frozen_builtin_contract_covers_four_providers(
    prompt, tmp_path, provider, filename, marker
):
    plan = build_provider_plan(
        provider,
        prompt_file=prompt,
        request="Do the work.",
        cwd=tmp_path,
        model="model-x",
        effort="high",
        session_name="named",
        executable=f"{provider}-test",
        allow_unverified=True,
        prefer_coma=False,
    )
    assert instruction_filename(provider) == filename
    assert plan.backend == "builtin"
    assert plan.notices and plan.notices[0].startswith("[FALLBACK]")
    assert marker in " ".join(part for command in plan.commands for part in command)


@pytest.mark.skipif(
    providers._coma_build_session_plan is None,
    reason="COMA session contract is not installed in this test environment",
)
@pytest.mark.parametrize("provider", ["claude", "codex", "agy", "kimi"])
def test_frozen_fallback_matches_current_coma_contract(prompt, tmp_path, provider):
    arguments = dict(
        prompt_file=prompt,
        request="Do the work.",
        cwd=tmp_path,
        model="model-x",
        effort="high" if provider != "kimi" else "",
        session_name="named",
        executable=f"{provider}-test",
        allow_unverified=True,
    )
    coma_plan = build_provider_plan(provider, **arguments)
    builtin_plan = build_provider_plan(provider, prefer_coma=False, **arguments)
    assert coma_plan.backend == "coma"
    assert builtin_plan.commands == coma_plan.commands


def test_kimi_remains_fail_closed_without_explicit_opt_in(prompt, tmp_path):
    with pytest.raises(ProviderError, match="allow-unverified"):
        build_provider_plan(
            "kimi",
            prompt_file=prompt,
            request="Do the work.",
            cwd=tmp_path,
            executable="kimi-test",
        )
