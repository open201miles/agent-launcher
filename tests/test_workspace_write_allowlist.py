"""workspace-write (Claude): a fixed tool allowlist that a caller can only narrow, never widen.

`claude --restricted` removes the code-running tools "unless --tools names them", and the launcher derives
`--tools` from `allowed_tools`; a denylist therefore let `PowerShell` back in (live-proven: a file was written
outside the work tree). Headless Claude additionally must skip the interactive workspace-trust dialog, which
`claude --help` 2.1.332 documents for `-p/--print` only.
"""

from __future__ import annotations

import pytest

from test_launcher import _make_launcher

FILE_TOOLS = {"Read", "Grep", "Glob", "Edit", "Write"}


def _start(tmp_path, monkeypatch, headless=False, **kwargs):
    launcher = _make_launcher(tmp_path, monkeypatch)
    captured = []

    def capture_spawn(_name, _label, commands, _work_dir, _headless, _launch_cwd, **kw):
        captured.extend(commands)
        assert kw["on_spawn"](4242, None, 10.0)
        return 4242, None

    monkeypatch.setattr(launcher, "_spawn", capture_spawn)
    result = launcher.start("alice", "x", request="the request sentence", headless=headless, **kwargs)
    return result, captured


@pytest.mark.parametrize(
    "tools",
    [
        "Read,PowerShell",
        "PowerShell",
        "Read,Edit,Write,PowerShell",
        "default",
        "Read,BashOutput",
        "KillShell,Read",
        "Task,Read",
        "Agent",
        "Read,mcp__filecommander__fc_write_file",
        "Read,SomethingUnknown",
        "Bash(git *),Edit",
        "Write WebSearch",
        "powershell,Read",
    ],
)
def test_workspace_write_refuses_anything_outside_the_file_tools(tmp_path, monkeypatch, tools):
    result, captured = _start(tmp_path, monkeypatch, permission_mode="workspace-write", allowed_tools=tools)
    assert result.ok is False and captured == []
    assert "Read, Grep, Glob, Edit, Write" in result.message


@pytest.mark.parametrize("tools", ["Read", "Read,Grep", "Edit,Write", "Read,Edit(src/*),Write"])
def test_workspace_write_may_narrow_the_allowlist(tmp_path, monkeypatch, tools):
    result, captured = _start(tmp_path, monkeypatch, permission_mode="workspace-write", allowed_tools=tools)
    assert result.ok, result.message
    argv = captured[0]
    given = argv[argv.index("--tools") + 1].split(",")
    assert given and set(given) <= FILE_TOOLS
    assert argv[argv.index("--allowedTools") + 1] == tools


def test_workspace_write_default_is_the_full_fixed_set_and_denies_shells_explicitly(tmp_path, monkeypatch):
    result, captured = _start(tmp_path, monkeypatch, permission_mode="workspace-write")
    argv = captured[0]
    assert result.ok
    assert set(argv[argv.index("--tools") + 1].split(",")) == FILE_TOOLS
    denied = set(argv[argv.index("--disallowedTools") + 1].split(","))
    assert {"Bash", "PowerShell", "WebFetch", "WebSearch"} <= denied
    assert not denied & FILE_TOOLS


def test_headless_claude_workspace_write_runs_in_print_mode_to_skip_the_trust_dialog(tmp_path, monkeypatch):
    result, captured = _start(tmp_path, monkeypatch, headless=True, permission_mode="workspace-write")
    argv = captured[0]
    assert result.ok and argv[1] == "-p"
    assert argv[-2] == "--" and "the request sentence" in argv[-1]


@pytest.mark.parametrize("mode", ["restricted", "full"])
def test_print_mode_is_only_for_headless_workspace_write(tmp_path, monkeypatch, mode):
    result, captured = _start(tmp_path, monkeypatch, headless=True, permission_mode=mode)
    assert result.ok and "-p" not in captured[0] and "--print" not in captured[0]


def test_visible_claude_workspace_write_stays_interactive(tmp_path, monkeypatch):
    result, captured = _start(tmp_path, monkeypatch, headless=False, permission_mode="workspace-write")
    assert result.ok and "-p" not in captured[0]
