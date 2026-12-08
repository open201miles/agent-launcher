# SKILL — agent-launcher

**Type:** Library & CLI Module (Python, MIT)
**Ecosystem:** open201miles
**Version:** 0.2.0
**Status:** Active

## What This Module Does

`agent-launcher` spawns, tracks, stops, and cooperatively steers named CLI agent processes across providers (`claude`, `codex`, `agy`, `kimi`):

- `AgentLauncher`: starts/stops named processes with per-name claim locks, Windows Job Object containment (`KILL_ON_JOB_CLOSE`), POSIX session/process-group receipts, and inherited anonymous pipe release gates.
- `AgentProcessRegistry`: JSON PID registry with `psutil` process-birth anchoring to guard against PID reuse.
- `OperatorControl`: file-based cooperative control channel (`add_note`, `request_pause`, `clear_pause_request`, `acknowledge_checkpoint`, `read_checkpoint`, `clear_checkpoint`).
- `run_doctor`: preflight diagnostics for CLI availability and writable registry directories.
- Permission modes: `restricted` (default), `workspace-write` (Claude/Codex work-tree confinement), `full` (explicit opt-in).

## Prerequisites & Installation

- Python 3.10+
- Runtime dependencies: `claude-bridge` (pinned in `pyproject.toml`), `psutil>=7.0.0`, `filelock>=3.16.0`.

```bash
pip install -e .
agent-launcher doctor --provider codex
```

## CLI Entry Points

```bash
agent-launcher doctor --provider claude
agent-launcher start <name> --prompt-file <path> --provider codex --request "<task>" --cwd . --headless
agent-launcher status --json
agent-launcher steer <name> "<note>"
agent-launcher pause <name> "<reason>"
agent-launcher resume <name>
agent-launcher checkpoint <name>
agent-launcher stop <name>
```

Also runnable as `python -m agent_launcher ...`.

## Python API Entry Points

```python
from pathlib import Path
from agent_launcher import AgentLauncher, AgentProcessRegistry, OperatorControl, run_doctor

launcher = AgentLauncher(
    registry_dir=Path.home() / ".agent-launcher" / "registry",
    work_root=Path.home() / ".agent-launcher" / "work",
)
result = launcher.start(
    "researcher",
    prompt_file=Path("AGENTS.md"),
    request="Review the current change.",
    provider="codex",
    cwd=Path.cwd(),
)
```

## Safety & Trust Boundaries

- Zero telemetry / zero outbound network requests from the launcher itself.
- Runs unprivileged in user space (`RunAsInvoker`).
- `workspace-write` confines writes to the session working tree for supported providers (`claude`, `codex`) and refuses unsupported providers (`agy`, `kimi`) fail-closed.
- `OperatorControl` is cooperative; a compromised agent process is not forced to obey notes.
- For confidential vulnerability reports, see [SECURITY.md](SECURITY.md).

## Verification

```bash
python -m pytest -q
python -m ruff check tests/test_contributing.py
python -m ruff format --check tests/test_contributing.py
git diff --check
```

## Documentation Links

- [README.md](README.md) (English) · [README_de.md](README_de.md) (Deutsch)
- [llms.txt](llms.txt) (canonical LLM summary) · [llm.txt](llm.txt) (compatibility pointer)
- [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)
