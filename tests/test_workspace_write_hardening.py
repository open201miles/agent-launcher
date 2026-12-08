"""Second-review hardening: variadic flags, Codex apps/MCP off, Claude strict mode (argv only, fake CLIs)."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from agent_launcher import launcher as launcher_module
from agent_launcher import providers
from agent_launcher.providers import ProviderError, build_provider_plan, list_codex_mcp_servers
from test_launcher import _make_launcher

VARIADIC = {"--allowedTools", "--disallowedTools", "--tools"}  # `<tools...>` in `claude --help` 2.1.332


def _start(tmp_path, monkeypatch, **kwargs):
    launcher = _make_launcher(tmp_path, monkeypatch)
    captured = []

    def capture_spawn(_name, _label, commands, _work_dir, _headless, _launch_cwd, **kw):
        captured.extend(commands)
        assert kw["on_spawn"](4242, None, 10.0)
        return 4242, None

    monkeypatch.setattr(launcher, "_spawn", capture_spawn)
    return launcher.start("alice", "x", request="the request sentence", **kwargs), captured


def _request_is_a_positional(argv, request="the request sentence"):
    """Model of the CLI's option parser: a variadic option swallows every following token up to the next
    option or `--`; the request must end up outside of all of them."""
    swallowed_by = None
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--":
            return argv[i + 1:] == [argv[-1]] and request in argv[-1]
        if token.startswith("-"):
            swallowed_by = token if token in VARIADIC else None
        elif swallowed_by is None and request in token:
            return True
        i += 1
    return False


def test_claude_request_is_never_read_as_a_tool_in_restricted_mode(tmp_path, monkeypatch):
    result, captured = _start(tmp_path, monkeypatch)
    argv = captured[0]
    assert result.ok and argv[-2] == "--" and "the request sentence" in argv[-1]
    assert _request_is_a_positional(argv)


def test_claude_request_is_never_read_as_a_tool_in_workspace_write(tmp_path, monkeypatch):
    result, captured = _start(tmp_path, monkeypatch, permission_mode="workspace-write")
    argv = captured[0]
    assert result.ok and argv[-2] == "--" and _request_is_a_positional(argv)
    # the old argv shape (variadic option directly before the request) is rejected by the model
    assert not _request_is_a_positional(argv[:-2] + argv[-1:])


def test_full_mode_argv_is_unchanged_no_separator(tmp_path, monkeypatch):
    result, captured = _start(tmp_path, monkeypatch, permission_mode="full")
    assert result.ok and "--" not in captured[0]


def test_claude_workspace_write_is_strict_about_tools_and_mcp(tmp_path, monkeypatch):
    result, captured = _start(tmp_path, monkeypatch, permission_mode="workspace-write")
    argv = captured[0]
    assert result.ok
    assert "--restricted" in argv and "--strict-mcp-config" in argv
    assert "--mcp-config" not in argv
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob,Edit,Write"
    assert argv[argv.index("--allowedTools") + 1] == "Read,Grep,Glob,Edit,Write"
    assert argv[argv.index("--disallowedTools") + 1] == "Bash,PowerShell,WebFetch,WebSearch"


def test_claude_restricted_and_full_do_not_get_the_strict_flags(tmp_path, monkeypatch):
    for mode in ("restricted", "full"):
        (tmp_path / mode).mkdir()
        result, captured = _start(tmp_path / mode, monkeypatch, permission_mode=mode)
        assert result.ok
        argv = captured[0]
        assert "--restricted" not in argv and "--strict-mcp-config" not in argv and "--tools" not in argv


# ---- Codex -------------------------------------------------------------------------------------

def _codex(tmp_path, **kwargs):
    prompt = tmp_path / "role.md"
    prompt.write_text("role", encoding="utf-8")
    return list(build_provider_plan("codex", prompt_file=prompt, request="go", cwd=tmp_path,
                                    executable="/bin/codex", workspace_write=True, **kwargs).commands[0])


def test_codex_workspace_write_switches_off_apps_browser_computer_plugins_and_web_search(tmp_path):
    argv = _codex(tmp_path, mcp_servers=())
    disabled = [argv[i + 1] for i, a in enumerate(argv) if a == "--disable"]
    assert set(disabled) == set(providers.CODEX_WORKSPACE_DISABLED_FEATURES)
    for feature in ("apps", "plugins", "browser_use", "browser_use_external", "computer_use"):
        assert feature in disabled
    configs = [argv[i + 1] for i, a in enumerate(argv) if a == "--config"]
    assert 'web_search="disabled"' in configs


def test_codex_workspace_write_disables_every_enumerated_mcp_server(tmp_path):
    argv = _codex(tmp_path, mcp_servers=("filecommander-mcp", "open-compute", "odd.name", "node_repl"))
    configs = [argv[i + 1] for i, a in enumerate(argv) if a == "--config"]
    assert "mcp_servers.filecommander-mcp.enabled=false" in configs
    assert "mcp_servers.open-compute.enabled=false" in configs
    assert "mcp_servers.node_repl.enabled=false" in configs
    assert 'mcp_servers."odd.name".enabled=false' in configs  # dots are quoted, never a nested key
    assert "mcp_servers={}" not in configs  # a bare empty table would merge, not clear


def test_codex_workspace_write_without_an_mcp_list_refuses(tmp_path):
    prompt = tmp_path / "role.md"
    prompt.write_text("role", encoding="utf-8")
    with pytest.raises(ProviderError, match="enumerated MCP server list"):
        build_provider_plan("codex", prompt_file=prompt, request="go", cwd=tmp_path,
                            executable="/bin/codex", workspace_write=True)


def test_other_codex_modes_argv_has_no_workspace_write_flags(tmp_path):
    prompt = tmp_path / "role.md"
    prompt.write_text("role", encoding="utf-8")
    for trusted in (False, True):
        argv = list(build_provider_plan("codex", prompt_file=prompt, request="go", cwd=tmp_path,
                                        executable="/bin/codex", trusted=trusted).commands[0])
        assert "--disable" not in argv and not any("mcp_servers" in a or "web_search" in a for a in argv)


def _fake_run(stdout="[]", returncode=0, raises=None, seen=None):
    def run(command, **kwargs):
        if seen is not None:
            seen.append((command, kwargs))
        if raises:
            raise raises
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")
    return run


def test_enumeration_uses_the_same_disable_flags_and_the_launch_cwd(tmp_path):
    seen = []
    rows = [{"name": "filecommander-mcp", "enabled": True}, {"name": "markitdown", "enabled": False}]
    names = list_codex_mcp_servers("/bin/codex", tmp_path, run=_fake_run(json.dumps(rows), seen=seen))
    assert names == ("filecommander-mcp", "markitdown")
    command, kwargs = seen[0]
    assert command[0] == "/bin/codex" and command[-3:] == ["mcp", "list", "--json"]
    assert [command[i + 1] for i, a in enumerate(command) if a == "--disable"] == list(
        providers.CODEX_WORKSPACE_DISABLED_FEATURES)
    assert kwargs["cwd"] == str(tmp_path)


@pytest.mark.parametrize("run", [
    _fake_run(returncode=1), _fake_run(stdout="not json"), _fake_run(stdout="{}"),
    _fake_run(stdout=json.dumps([{"name": 3}])), _fake_run(stdout=json.dumps([{"nom": "x"}])),
    _fake_run(raises=OSError("no codex")), _fake_run(raises=subprocess.TimeoutExpired("codex", 60)),
])
def test_unreadable_enumeration_fails_closed(tmp_path, run):
    with pytest.raises(ProviderError, match="Cannot enumerate Codex MCP servers"):
        list_codex_mcp_servers("/bin/codex", tmp_path, run=run)


def test_start_codex_workspace_write_wires_the_enumeration_into_the_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher_module, "find_provider_cli", lambda provider, configured="", **kw: f"/bin/{provider}")
    monkeypatch.setattr(launcher_module, "list_codex_mcp_servers", lambda cli, cwd: ("open-compute",))
    result, captured = _start(tmp_path, monkeypatch, provider="codex", permission_mode="workspace-write")
    assert result.ok, result.message
    argv = captured[0]
    assert "mcp_servers.open-compute.enabled=false" in argv and "--disable" in argv


def test_start_codex_workspace_write_is_refused_when_the_enumeration_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher_module, "find_provider_cli", lambda provider, configured="", **kw: f"/bin/{provider}")

    def broken(cli, cwd):
        raise ProviderError("Cannot enumerate Codex MCP servers (boom); workspace-write refuses to start.")

    monkeypatch.setattr(launcher_module, "list_codex_mcp_servers", broken)
    result, captured = _start(tmp_path, monkeypatch, provider="codex", permission_mode="workspace-write")
    assert result.ok is False and "Cannot enumerate" in result.message and captured == []
