# SPDX-License-Identifier: MIT
"""Multi-line arguments must never be silently truncated by a Windows batch shim.

cmd.exe ends a %VAR% expansion (and the shim's own %*) at the first line break, so a
multi-line request reached a provider as its first line only (T-20261129-953607913).
The launcher now either starts the Node entry point of a recognised npm shim directly
(lossless) or refuses to start (fail closed). Never a silent cut."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from agent_launcher import process as process_module
from agent_launcher.process import MultilineBatchArgumentError, spawn_named_process

def _shim_text(entry: str) -> str:
    """The tail npm generates for a global shim (entry is written with backslashes)."""
    return (
        "@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\nSETLOCAL\r\n"
        "CALL :find_dp0\r\n\r\nIF EXIST \"%dp0%\\node.exe\" (\r\n  SET \"_prog=%dp0%\\node.exe\"\r\n) ELSE (\r\n"
        "  SET \"_prog=node\"\r\n  SET PATHEXT=%PATHEXT:;.JS;=;%\r\n)\r\n\r\n"
        "endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & \"%_prog%\"  "
        f"\"%dp0%\\{entry}\" %*\r\n"
    )


NPM_SHIM = _shim_text("node_modules\\fake\\bin\\fake.js")
REQUEST = "First line with spaces\nsecond line: boundary \"quoted\"\r\nthird & last %PATH% !x!"


def _npm_shim(tmp_path: Path, *, with_script: bool = True, local_node: bool = True) -> Path:
    shim_dir = tmp_path / "npm"
    script = shim_dir / "node_modules" / "fake" / "bin" / "fake.js"
    script.parent.mkdir(parents=True)
    if with_script:
        script.write_text("// fixture\n", encoding="utf-8")
    if local_node:
        (shim_dir / "node.exe").write_bytes(b"")
    shim = shim_dir / "fake.cmd"
    shim.write_bytes(NPM_SHIM.encode("ascii"))
    return shim


def test_single_line_batch_command_is_untouched(tmp_path):
    shim = _npm_shim(tmp_path)
    commands = [[str(shim), "--flag", "one line only"]]
    assert process_module._prepare_batch_commands(commands) == commands


def test_non_batch_command_with_newline_is_untouched(tmp_path):
    commands = [[sys.executable, "-c", "pass", "a\nb"]]
    assert process_module._prepare_batch_commands(commands) == commands


def test_multiline_npm_shim_is_started_directly_via_node(tmp_path):
    shim = _npm_shim(tmp_path)
    [command] = process_module._prepare_batch_commands([[str(shim), "--flag", REQUEST]])
    assert Path(command[0]) == shim.parent / "node.exe"
    assert Path(command[1]) == shim.parent / "node_modules" / "fake" / "bin" / "fake.js"
    assert command[2:] == ["--flag", REQUEST]


def test_multiline_npm_shim_falls_back_to_node_on_path(tmp_path, monkeypatch):
    shim = _npm_shim(tmp_path, local_node=False)
    fake_node = tmp_path / "bin" / "node.exe"
    fake_node.parent.mkdir()
    fake_node.write_bytes(b"")
    monkeypatch.setattr(
        process_module.shutil, "which",
        lambda name: str(fake_node) if name == "node" else None,
    )
    [command] = process_module._prepare_batch_commands([[str(shim), REQUEST]])
    assert Path(command[0]) == fake_node


@pytest.mark.parametrize("newline", ["\n", "\r"])
def test_multiline_unrecognised_batch_is_refused(tmp_path, newline):
    shim = tmp_path / "plain.cmd"
    shim.write_text("@echo off\r\npython x.py %*\r\n", encoding="ascii")
    with pytest.raises(MultilineBatchArgumentError, match="line break"):
        process_module._prepare_batch_commands([[str(shim), f"a{newline}b"]])


def test_multiline_npm_shim_without_script_or_node_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(process_module.shutil, "which", lambda name: None)
    missing_script = _npm_shim(tmp_path / "a", with_script=False)
    with pytest.raises(MultilineBatchArgumentError):
        process_module._prepare_batch_commands([[str(missing_script), REQUEST]])
    no_node = _npm_shim(tmp_path / "b", local_node=False)
    with pytest.raises(MultilineBatchArgumentError):
        process_module._prepare_batch_commands([[str(no_node), REQUEST]])


def test_only_the_offending_command_of_a_chain_is_rewritten(tmp_path):
    shim = _npm_shim(tmp_path)
    boot = [str(shim), "-p", "one line"]
    follow = [str(shim), "--continue", REQUEST]
    prepared = process_module._prepare_batch_commands([boot, follow])
    assert prepared[0] == boot
    assert Path(prepared[1][0]) == shim.parent / "node.exe"
    assert prepared[1][2:] == ["--continue", REQUEST]


def _custom_shim(tmp_path: Path, entry: str) -> Path:
    shim_dir = tmp_path / "npm"
    (shim_dir / "node_modules" / "fake" / "bin").mkdir(parents=True)
    (shim_dir / "node_modules" / "fake" / "bin" / "fake.js").write_text("//\n", encoding="utf-8")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "evil.js").write_text("//\n", encoding="utf-8")
    (shim_dir / "node.exe").write_bytes(b"")
    shim = shim_dir / "fake.cmd"
    shim.write_bytes(_shim_text(entry).encode("ascii"))
    return shim


@pytest.mark.parametrize(
    "entry",
    ["..\\outside\\evil.js", "node_modules\\..\\..\\outside\\evil.js", "C:\\outside\\evil.js", "\\outside\\evil.js"],
)
def test_entry_outside_the_shim_folder_is_never_rewritten(tmp_path, entry):
    shim = _custom_shim(tmp_path, entry)
    with pytest.raises(MultilineBatchArgumentError):
        process_module._prepare_batch_commands([[str(shim), REQUEST]])


def test_node_must_be_a_real_exe(tmp_path, monkeypatch):
    shim = _npm_shim(tmp_path, local_node=False)
    fake_node = tmp_path / "bin" / "node.cmd"
    fake_node.parent.mkdir()
    fake_node.write_bytes(b"")
    monkeypatch.setattr(
        process_module.shutil, "which",
        lambda name: str(fake_node) if name == "node" else None,
    )
    with pytest.raises(MultilineBatchArgumentError):
        process_module._prepare_batch_commands([[str(shim), REQUEST]])


def test_bare_shim_name_is_resolved_on_path_like_the_runner_does(tmp_path, monkeypatch):
    shim = _npm_shim(tmp_path)
    monkeypatch.setattr(
        process_module.shutil, "which",
        lambda name: str(shim) if name == "fake" else None,
    )
    [command] = process_module._prepare_batch_commands([["fake", REQUEST]])
    assert Path(command[0]) == shim.parent / "node.exe"
    assert command[2:] == [REQUEST]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch runner")
def test_windows_runner_batch_adapter_refuses_line_breaks():
    namespace = {"__name__": "runner_under_test"}
    exec(compile(process_module._WINDOWS_RUNNER, "<runner>", "exec"), namespace)
    with pytest.raises(ValueError, match="line break"):
        namespace["_batch_invocation"](["x.cmd", "a\nb"], Path("."), 0, "n")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch shim")
def test_windows_spawn_refuses_multiline_for_unrecognised_shim_before_any_start(tmp_path):
    work_dir = tmp_path / "runner"
    work_dir.mkdir()
    marker = tmp_path / "ran.txt"
    shim = tmp_path / "plain.cmd"
    shim.write_text(f'@echo off\r\necho x> "{marker}"\r\n', encoding="ascii")
    with pytest.raises(MultilineBatchArgumentError):
        spawn_named_process(
            "ml-refuse", "ML-Refuse", [str(shim), "a\nb"], work_dir, headless=True,
        )
    time.sleep(0.3)
    assert not marker.exists()
    assert not list(work_dir.iterdir())  # refused before any runner/manifest was written


@pytest.mark.skipif(sys.platform != "win32" or shutil.which("node") is None, reason="needs Windows + node")
def test_windows_multiline_request_arrives_complete_through_npm_shim(tmp_path, monkeypatch):
    # The product bounds the runner ack and the start receipt at 5 s; that is not what this test checks.
    real_ack = process_module._wait_parent_ack
    monkeypatch.setattr(process_module, "_wait_parent_ack",
                        lambda fd, proc, timeout=60.0: real_ack(fd, proc, timeout=timeout))
    monkeypatch.setattr(process_module, "_SINGLE_COMMAND_START_TIMEOUT", 60.0)
    work_dir = tmp_path / "runner"
    work_dir.mkdir()
    shim_dir = tmp_path / "npm"
    script = shim_dir / "node_modules" / "fake" / "bin" / "fake.js"
    script.parent.mkdir(parents=True)
    output = tmp_path / "argv.json"
    script.write_text(
        "require('fs').writeFileSync(process.env.ML_OUTPUT,"
        " JSON.stringify(process.argv.slice(2)));\n"
        "setTimeout(() => {}, 10000);\n",
        encoding="utf-8",
    )
    shim = shim_dir / "fake.cmd"
    shim.write_bytes(NPM_SHIM.encode("ascii"))
    arguments = ["--flag", "plain", REQUEST]
    child_env = {
        key: os.environ[key]
        for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "PATH")
        if key in os.environ
    }
    child_env.update({"PYTHONUTF8": "1", "ML_OUTPUT": str(output)})
    pid = 0
    try:
        pid, _ = spawn_named_process(
            "ml-npm", "ML-Npm", [str(shim), *arguments], work_dir,
            headless=True, launch_cwd=tmp_path, env=child_env,
        )
        # Wait for the effect (complete JSON), not for a fixed delay: a fresh node/python host can
        # need seconds under load. 30 s only ends a real hang.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                json.loads(output.read_text(encoding="utf-8"))
                break
            except (OSError, ValueError):
                time.sleep(0.05)
        assert json.loads(output.read_text(encoding="utf-8")) == arguments
    finally:
        if pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=60, check=False)
