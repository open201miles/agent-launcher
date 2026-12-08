# Contributing to agent-launcher

Thank you for helping improve `agent-launcher`. Its runtime dependency
[`claude-bridge`](https://github.com/open201miles/claude-bridge) is pinned by
commit SHA in `pyproject.toml`.

## Prerequisites

- Git with network access to `open201miles/agent-launcher` and
  `open201miles/claude-bridge`.
- A supported Python version (3.10 through 3.12).
- A virtual environment dedicated to this checkout.
- The Claude Code CLI only for live launcher use. Process tests use controlled fixture programs
  with bounded cleanup and do not require or start a working provider CLI.

Confirm dependency reachability before creating the environment:

```bash
git ls-remote https://github.com/open201miles/claude-bridge.git HEAD
```

Do not put a token in the URL, a requirements file, or a committed Git configuration. If the
readback fails, verify network access to GitHub. Do not vendor, stub, or make the dependency
optional as an onboarding workaround; dependency strategy changes are a separate project decision.

## Development setup

Clone the repository, enter the checkout, and create a clean virtual environment:

```bash
python -m venv .venv
```

Activate it on Windows PowerShell:

```powershell
.\.venv\Scripts\Activate.ps1
```

On Linux or macOS, activate it with:

```bash
. .venv/bin/activate
```

Then install the package, its pinned Git dependency (`claude-bridge`), and all development tools:

```bash
python -m pip install -e ".[dev]"
```

The editable install is required before test collection because `agent_launcher.launcher` imports
`claude_bridge.cli_session`. An offline environment without cached wheels cannot fetch the
pinned Git dependency unless `claude-bridge` is already installed in the virtual environment.

## Required checks

Run these commands from the repository root before opening a pull request:

```bash
python -m pytest -q
python -m ruff check tests/test_contributing.py
python -m ruff format --check tests/test_contributing.py
git diff --check
```

Pass every Python file changed by your contribution to both Ruff commands. The concrete path above
keeps the documentation check itself directly executable. To apply Ruff's formatter to that file,
run:

```bash
python -m ruff format tests/test_contributing.py
```

The historical source tree does not yet claim a clean project-wide Ruff baseline; do not report a
repository-wide lint or format pass from these scoped commands. Establishing a hosted, full-matrix
quality gate is separate CI work.

The test suite selects the matching spawn-path test for the current operating system. Windows
tests use only pre-resolved local fixture programs, including `.cmd` and `.bat` shims, and bounded
tree cleanup. A pass on Windows does not prove a real POSIX process lifecycle, and a pass on Linux
or macOS does not prove a real Windows console lifecycle. Record the host OS and the skipped
platform test in the pull request. Do not turn fixture evidence into a live provider claim.

`agent-launcher doctor` is a runtime diagnostic, not part of the unit-test gate. It checks for a
real Claude Code CLI and a writable registry directory and may return a non-zero status on a
development machine where only the unit tests are intended to run.

## Scope boundaries

Keep changes inside the extraction boundary documented in [README.md](README.md): named-process
start/stop/status, PID registry handling, generic process spawning, cooperative
steer/pause/resume/checkpoint control, and the launcher preflight.

The following remain out of scope unless a separately approved architecture task says otherwise:

- BACH agent or expert discovery through `agents/`, `agents/_experts/`, or `SKILL.md` scanning.
- BACH persona/display-name lookup through `bach_agents`, `bach_experts`, or another BACH database.
- BACH `BaseHandler`, translation, or `bach agent ...` CLI integration.
- BACH-specific generated `CLAUDE.md` content.
- Repository visibility, release, or pinned-dependency strategy changes.
- Claims of a real multi-agent host integration or real cross-platform lifecycle without recorded
  end-to-end evidence.

Callers supply instructions directly and own permission-mode decisions. Review the trust
boundaries in [SECURITY.md](SECURITY.md) before changing command construction, process spawning,
PID handling, generated files, or the cooperative control channel.

## Contribution workflow

1. Start from the current `main` branch and create a focused branch.
2. Keep one concern per change and preserve the extraction and security boundaries above.
3. Add or update tests for behavior changes and update user-facing documentation when contracts
   change.
4. Run every required check and record the Python version, operating system, results, and expected
   skip in the pull request.
5. Use a concise commit subject consistent with the repository history, such as
   `fix: handle stale registry entry` or `docs: clarify setup steps`.
6. Open a pull request against `main`; include the motivation, exact scope, verification evidence,
   and any remaining platform limitation. Do not push a release or merge without review.

For suspected vulnerabilities, do not open a public issue or paste credentials into a report.
Follow the private reporting guidance in [SECURITY.md](SECURITY.md).
