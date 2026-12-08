# SPDX-License-Identifier: MIT
"""Provider-neutral argv planning with COMA as the preferred authority.

The built-in planner is deliberately frozen to COMA's session contract. It is
only an emergency path for installations where COMA is absent or too old.
Callers always receive a visible notice when that fallback is used.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

try:  # Optional integration; the local fallback keeps existing installs usable.
    from coma.session import build_session_plan as _coma_build_session_plan
except (ImportError, ModuleNotFoundError):  # pragma: no cover - depends on environment
    _coma_build_session_plan = None


PROVIDERS = ("claude", "codex", "agy", "kimi")
INSTRUCTION_FILES = {
    "claude": "CLAUDE.md",
    "codex": "AGENTS.md",
    "agy": "GEMINI.md",
    "kimi": "AGENTS.md",
}
UNVERIFIED_PROVIDERS = {"kimi"}
# Runtimes with a documented, argv-level way to confine writes to the work tree. Everything else
# fails closed instead of silently running wider (or narrower) than requested.
WORKSPACE_WRITE_PROVIDERS = {"claude", "codex"}
# Codex workspace-write: the sandbox only covers model-generated shell commands. Everything below runs
# outside it (browser/desktop control, connector apps, plugins, MCP servers), so it is switched off.
# Names from `codex features list` (0.172.0); `-c mcp_servers={}` does NOT clear user MCP servers
# (CLI overrides merge), they are disabled one by one from the enumerated list.
CODEX_WORKSPACE_DISABLED_FEATURES = (
    "apps", "plugins", "remote_plugin", "browser_use", "browser_use_external",
    "browser_use_full_cdp_access", "in_app_browser", "computer_use",
)


class ProviderError(ValueError):
    """Raised when a provider contract cannot be planned safely."""


@dataclass(frozen=True)
class ProviderPlan:
    provider: str
    commands: tuple[tuple[str, ...], ...]
    prompt_file: Path
    cwd: Path
    executable: str
    backend: str
    notices: tuple[str, ...] = ()

    @property
    def command(self) -> list[str]:
        return list(self.commands[0])


def normalize_provider(provider: str) -> str:
    name = str(provider).strip().lower()
    if name not in PROVIDERS:
        raise ProviderError(f"Unknown provider {provider!r}; choose one of {', '.join(PROVIDERS)}.")
    return name


def instruction_filename(provider: str) -> str:
    return INSTRUCTION_FILES[normalize_provider(provider)]


def find_provider_cli(
    provider: str,
    configured_path: str = "",
    *,
    which: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    """Resolve one provider CLI without claiming that it can complete a prompt."""
    name = normalize_provider(provider)
    lookup = which or shutil.which
    if configured_path:
        return configured_path
    if name == "claude":
        # Only Claude CLI discovery needs the claude-bridge package.
        # Registry, operator control and other providers remain importable
        # without it; packaging/publication policy is deliberately unchanged.
        try:
            from claude_bridge.cli_session import find_claude_cli
        except ModuleNotFoundError as exc:
            # Missing bridge is optional for source-level Claude discovery;
            # an internal missing dependency is a broken installed bridge.
            if exc.name != "claude_bridge":
                raise
            return lookup("claude")
        return find_claude_cli() or lookup("claude")
    return lookup(name)


def _mcp_enabled_override(name: str) -> str:
    key = name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)
    return f"mcp_servers.{key}.enabled=false"


def list_codex_mcp_servers(
    executable: str,
    cwd: str | Path,
    *,
    run: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run,
) -> tuple[str, ...]:
    """Names of all MCP servers Codex would load for `cwd`, with the workspace-write features already off.

    Enumerated with the same `--disable` flags as the session, so only servers that really remain are named
    (disabling a server that is not configured makes Codex refuse to load its configuration).
    Anything unclear raises: workspace-write must not start with tools nobody has listed.
    """
    command = [executable]
    for feature in CODEX_WORKSPACE_DISABLED_FEATURES:
        command.extend(["--disable", feature])
    command.extend(["mcp", "list", "--json"])
    try:
        result = run(command, cwd=str(cwd), capture_output=True, text=True, timeout=60, check=False)
        if result.returncode != 0:
            raise ValueError(f"exit {result.returncode}")
        rows = json.loads(result.stdout)
        if not isinstance(rows, list):
            raise ValueError("not a list")
        names = tuple(row["name"] for row in rows)
        if not all(isinstance(name, str) and name for name in names):
            raise ValueError("invalid server name")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        raise ProviderError(
            f"Cannot enumerate Codex MCP servers ({exc}); workspace-write refuses to start with unknown tools."
        ) from exc
    return names


def _validated_inputs(
    provider: str,
    prompt_file: str | Path,
    request: str,
    cwd: str | Path,
    executable: str,
    allow_unverified: bool,
) -> tuple[str, Path, str, Path, str]:
    name = normalize_provider(provider)
    if name in UNVERIFIED_PROVIDERS and not allow_unverified:
        raise ProviderError(
            f"Provider {name!r} has only a help-level contract; --allow-unverified is required."
        )
    prompt = Path(prompt_file).expanduser().resolve()
    if not prompt.is_file():
        raise ProviderError(f"Instruction file not found: {prompt}")
    text = str(request).strip()
    if not text:
        raise ProviderError("request must not be empty.")
    workdir = Path(cwd).expanduser().resolve()
    if not workdir.is_dir():
        raise ProviderError(f"Working directory not found: {workdir}")
    cli = str(executable).strip()
    if not cli:
        raise ProviderError(f"CLI for provider {name!r} was not found.")
    return name, prompt, text, workdir, cli


def _builtin_commands(
    provider: str,
    *,
    prompt_file: Path,
    request: str,
    model: str,
    effort: str,
    session_name: str,
    cwd: Path,
    executable: str,
    trusted: bool,
    workspace_write: bool = False,
    mcp_servers: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], ...]:
    """Frozen interactive-session argv matching COMA 0.3.0 (+ the workspace-write mode)."""
    request_with_path = (
        f"First read the complete authorized role prompt at {prompt_file}. {request}"
    )
    if provider == "claude":
        command = [executable]
        if trusted:
            command.append("--dangerously-skip-permissions")
        if workspace_write:
            # File tools only write inside the working directories; edits there need no prompt.
            # The tool allow/deny lists are added by AgentLauncher.start.
            command.extend(["--permission-mode", "acceptEdits"])
            # --restricted: no command-running tools, no WebFetch, file tools confined to the working
            # directories, user/project settings ignored; --strict-mcp-config without --mcp-config: no MCP
            # servers (they would ask for approval nobody can give, or run outside the work tree).
            command.extend(["--restricted", "--strict-mcp-config"])
        if model:
            command.extend(["--model", model])
        if effort:
            command.extend(["--effort", effort])
        command.extend(["--name", session_name])
        command.extend(["--append-system-prompt-file", str(prompt_file), request_with_path])
        return (tuple(command),)

    if provider == "codex":
        command = [executable]
        if model:
            command.extend(["--model", model])
        if effort:
            command.extend(["--config", f"model_reasoning_effort={json.dumps(effort)}"])
        developer = (
            "Read and follow the authorized role instructions in "
            f"{prompt_file}. Read the file completely; it is the canonical "
            "source for this session."
        )
        command.extend(["--config", f"developer_instructions={json.dumps(developer)}"])
        if trusted:
            command.extend(["--sandbox", "danger-full-access", "--ask-for-approval", "never"])
        if workspace_write:
            # Writes only in the --cd workspace (plus the default temp dirs); no network; no extra
            # writable roots, whatever ~/.codex/config.toml says; failures go back to the model
            # instead of waiting for an approval nobody can give.
            command.extend(["--sandbox", "workspace-write", "--ask-for-approval", "never",
                            "--config", "sandbox_workspace_write.network_access=false",
                            "--config", "sandbox_workspace_write.writable_roots=[]",
                            "--config", f"web_search={json.dumps('disabled')}"])
            for feature in CODEX_WORKSPACE_DISABLED_FEATURES:
                command.extend(["--disable", feature])
            for server in mcp_servers:
                command.extend(["--config", _mcp_enabled_override(server)])
        command.extend(["--cd", str(cwd), request])
        return (tuple(command),)

    if provider == "agy":
        command = [executable]
        if trusted:
            command.extend(["--dangerously-skip-permissions", "--mode", "accept-edits"])
        if model:
            command.extend(["--model", model])
        if effort:
            command.extend(["--effort", effort])
        command.extend(["--add-dir", str(prompt_file.parent)])
        command.extend(["--prompt-interactive", request_with_path])
        return (tuple(command),)

    boot = [executable]
    if model:
        boot.extend(["--model", model])
    boot.extend(["-p", request_with_path])
    continuation = [executable]
    if trusted:
        continuation.append("--yolo")
    if model:
        continuation.extend(["--model", model])
    continuation.append("--continue")
    return (tuple(boot), tuple(continuation))


def build_provider_plan(
    provider: str,
    *,
    prompt_file: str | Path,
    request: str,
    cwd: str | Path,
    model: str = "",
    effort: str = "",
    session_name: str = "",
    executable: str = "",
    trusted: bool = False,
    allow_unverified: bool = False,
    prefer_coma: bool = True,
    workspace_write: bool = False,
    mcp_servers: "tuple[str, ...] | None" = None,
) -> ProviderPlan:
    """Build an interactive provider argv without starting a process."""
    name, prompt, text, workdir, cli = _validated_inputs(
        provider, prompt_file, request, cwd, executable, allow_unverified
    )
    if workspace_write:
        if trusted:
            raise ProviderError("trusted and workspace_write are mutually exclusive.")
        if name not in WORKSPACE_WRITE_PROVIDERS:
            raise ProviderError(
                f"Provider {name!r} has no verified workspace-write mapping; "
                f"use one of {', '.join(sorted(WORKSPACE_WRITE_PROVIDERS))} or a different mode."
            )
        if name == "codex" and mcp_servers is None:
            raise ProviderError(
                "Codex workspace-write needs the enumerated MCP server list (list_codex_mcp_servers); "
                "refusing to start with unknown tools."
            )
    label = str(session_name).strip() or prompt.stem
    selected_model = str(model).strip()
    selected_effort = str(effort).strip()

    if prefer_coma and not workspace_write and _coma_build_session_plan is not None:
        try:
            plan = _coma_build_session_plan(
                name,
                prompt_file=prompt,
                request=text,
                mode="interactive",
                model=selected_model,
                effort=selected_effort,
                session_name=label,
                cwd=workdir,
                executable=cli,
                trusted=trusted,
                allow_unverified=allow_unverified,
            )
        except TypeError:
            # An older COMA is importable but lacks the session parameters used here.
            pass
        else:
            return ProviderPlan(
                provider=name,
                commands=tuple(tuple(item) for item in plan.commands),
                prompt_file=prompt,
                cwd=workdir,
                executable=cli,
                backend="coma",
            )

    commands = _builtin_commands(
        name,
        prompt_file=prompt,
        request=text,
        model=selected_model,
        effort=selected_effort,
        session_name=label,
        cwd=workdir,
        executable=cli,
        trusted=trusted,
        workspace_write=workspace_write,
        mcp_servers=tuple(mcp_servers or ()),
    )
    notice = (
        "[WORKSPACE-WRITE] COMA has no contract for the workspace-write mode; using the built-in argv."
        if workspace_write
        else "[FALLBACK] COMA session contract unavailable; using frozen built-in argv."
    )
    return ProviderPlan(
        provider=name,
        commands=commands,
        prompt_file=prompt,
        cwd=workdir,
        executable=cli,
        backend="builtin",
        notices=(notice,),
    )


__all__ = [
    "INSTRUCTION_FILES",
    "PROVIDERS",
    "CODEX_WORKSPACE_DISABLED_FEATURES",
    "WORKSPACE_WRITE_PROVIDERS",
    "list_codex_mcp_servers",
    "ProviderError",
    "ProviderPlan",
    "build_provider_plan",
    "find_provider_cli",
    "instruction_filename",
    "normalize_provider",
]
