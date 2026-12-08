"""The additional `workspace-write` permission mode: write inside the work tree only.

Contract per runtime (argv evidence: `codex --help` 0.172.0 and the Codex config docs for
`sandbox_workspace_write`; `claude --help` 2.1.332 and the Claude Code settings reference):
  codex  -> --sandbox workspace-write, --ask-for-approval never, network off, no extra writable roots
  claude -> acceptEdits with file tools only; no Bash/WebFetch/WebSearch (Claude's Bash sandbox does not
            exist on native Windows, so a shell cannot be offered without widening access)
  agy/kimi -> fail-closed: no verified mapping
Default (`restricted`) and `full` stay exactly as before. Nothing here starts a real CLI.
"""

from __future__ import annotations

import pytest

from agent_launcher import cli, providers
from agent_launcher.providers import ProviderError, build_provider_plan
from test_launcher import _make_launcher


def _plan(tmp_path, provider, **kwargs):
    if provider == "codex" and kwargs.get("workspace_write") and "mcp_servers" not in kwargs:
        kwargs["mcp_servers"] = ()
    prompt = tmp_path / "role.md"
    prompt.write_text("role", encoding="utf-8")
    return build_provider_plan(provider, prompt_file=prompt, request="go", cwd=tmp_path,
                               executable=f"/bin/{provider}", **kwargs)


def _argv(plan):
    return list(plan.commands[0])


def test_codex_maps_to_workspace_write_sandbox_without_network(tmp_path):
    argv = _argv(_plan(tmp_path, "codex", workspace_write=True))
    assert argv[argv.index("--sandbox") + 1] == "workspace-write"
    assert argv[argv.index("--ask-for-approval") + 1] == "never"
    configs = [argv[i + 1] for i, a in enumerate(argv) if a == "--config"]
    assert "sandbox_workspace_write.network_access=false" in configs
    assert "sandbox_workspace_write.writable_roots=[]" in configs
    assert "danger-full-access" not in argv and "--dangerously-bypass-approvals-and-sandbox" not in argv
    assert argv[argv.index("--cd") + 1] == str(tmp_path.resolve())


def test_claude_maps_to_accept_edits_without_bypass(tmp_path):
    argv = _argv(_plan(tmp_path, "claude", workspace_write=True))
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "--dangerously-skip-permissions" not in argv


@pytest.mark.parametrize("provider", ["agy", "kimi"])
def test_runtimes_without_a_verified_mapping_fail_closed(tmp_path, provider):
    with pytest.raises(ProviderError, match="no verified workspace-write mapping"):
        _plan(tmp_path, provider, workspace_write=True, allow_unverified=True)


def test_workspace_write_and_trusted_exclude_each_other(tmp_path):
    with pytest.raises(ProviderError, match="exclusive"):
        _plan(tmp_path, "codex", workspace_write=True, trusted=True)


def test_workspace_write_never_goes_through_coma(tmp_path, monkeypatch):
    def coma_must_not_run(*args, **kwargs):
        raise AssertionError("COMA has no contract for workspace-write")

    monkeypatch.setattr(providers, "_coma_build_session_plan", coma_must_not_run)
    plan = _plan(tmp_path, "codex", workspace_write=True)
    assert plan.backend == "builtin"
    assert any("workspace-write" in notice for notice in plan.notices)


def test_default_and_full_argv_are_unchanged(tmp_path):
    restricted = _argv(_plan(tmp_path, "codex"))
    assert "--sandbox" not in restricted and "--ask-for-approval" not in restricted
    full = _argv(_plan(tmp_path, "codex", trusted=True))
    assert full[full.index("--sandbox") + 1] == "danger-full-access"
    assert "workspace-write" not in full
    claude_full = _argv(_plan(tmp_path, "claude", trusted=True))
    assert "--dangerously-skip-permissions" in claude_full and "--permission-mode" not in claude_full
    claude_default = _argv(_plan(tmp_path, "claude"))
    assert "--permission-mode" not in claude_default


def _start(tmp_path, monkeypatch, **kwargs):
    launcher = _make_launcher(tmp_path, monkeypatch)
    captured = []

    def capture_spawn(_name, _label, commands, _work_dir, _headless, _launch_cwd, **kw):
        captured.extend(commands)
        assert kw["on_spawn"](4242, None, 10.0)
        return 4242, None

    monkeypatch.setattr(launcher, "_spawn", capture_spawn)
    result = launcher.start("alice", "x", **kwargs)
    return launcher, result, captured


def test_start_claude_workspace_write_allows_file_tools_and_denies_shell_and_network(tmp_path, monkeypatch):
    launcher, result, captured = _start(tmp_path, monkeypatch, permission_mode="workspace-write")
    assert result.ok, result.message
    argv = captured[0]
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert argv[argv.index("--allowedTools") + 1] == "Read,Grep,Glob,Edit,Write"
    assert argv[argv.index("--disallowedTools") + 1] == "Bash,PowerShell,WebFetch,WebSearch"
    meta = launcher.registry.load_metadata("alice")
    assert meta["permission_mode"] == "workspace-write"
    assert meta["allowed_tools"] == "Read,Grep,Glob,Edit,Write"


@pytest.mark.parametrize("tools", ["Read,Bash", "Edit,WebFetch", "Write WebSearch", "Bash(git *),Edit"])
def test_workspace_write_rejects_shell_and_network_tools_in_the_allowlist(tmp_path, monkeypatch, tools):
    _, result, captured = _start(tmp_path, monkeypatch, permission_mode="workspace-write", allowed_tools=tools)
    assert result.ok is False
    assert all(name in result.message for name in ("Bash", "WebFetch", "WebSearch"))
    assert captured == []
    # the full allowlist contract (PowerShell, unknown names, narrowing) lives in test_workspace_write_allowlist.py


def test_start_codex_workspace_write_has_no_claude_tool_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(providers, "find_provider_cli", lambda provider, configured="", **kw: f"/bin/{provider}")
    monkeypatch.setattr("agent_launcher.launcher.find_provider_cli",
                        lambda provider, configured="", **kw: f"/bin/{provider}")
    monkeypatch.setattr("agent_launcher.launcher.list_codex_mcp_servers", lambda cli, cwd: ())
    _, result, captured = _start(tmp_path, monkeypatch, provider="codex", permission_mode="workspace-write")
    assert result.ok, result.message
    argv = captured[0]
    assert "--allowedTools" not in argv and "--disallowedTools" not in argv
    assert argv[argv.index("--sandbox") + 1] == "workspace-write"


def test_start_agy_workspace_write_is_refused_not_widened(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_launcher.launcher.find_provider_cli",
                        lambda provider, configured="", **kw: f"/bin/{provider}")
    _, result, captured = _start(tmp_path, monkeypatch, provider="agy", permission_mode="workspace-write")
    assert result.ok is False and "no verified workspace-write mapping" in result.message
    assert captured == []


def test_invalid_mode_message_lists_the_new_mode(tmp_path, monkeypatch):
    launcher = _make_launcher(tmp_path, monkeypatch)
    result = launcher.start("alice", "x", permission_mode="godmode")
    assert result.ok is False and "workspace-write" in result.message


def test_cli_flag_selects_the_mode_and_excludes_full(tmp_path, monkeypatch):
    prompt = tmp_path / "role.md"
    prompt.write_text("role", encoding="utf-8")
    captured = {}

    class FakeLauncher:
        def start(self, name, **kwargs):
            captured.update(kwargs)
            return type("R", (), {"ok": True, "notices": (), "message": "started"})()

    monkeypatch.setattr(cli, "_launcher", lambda args: FakeLauncher())
    assert cli.main(["start", "w", "--prompt-file", str(prompt), "--workspace-write"]) == 0
    assert captured["permission_mode"] == "workspace-write"
    assert cli.main(["start", "w", "--prompt-file", str(prompt)]) == 0
    assert captured["permission_mode"] == "restricted"
    assert cli.main(["start", "w", "--prompt-file", str(prompt), "--full"]) == 0
    assert captured["permission_mode"] == "full"
    with pytest.raises(SystemExit):
        cli.main(["start", "w", "--prompt-file", str(prompt), "--full", "--workspace-write"])
