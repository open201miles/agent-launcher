<img src="assets/banner.png" width="100%" alt="agent-launcher banner">
<!-- alternate banner: assets/banner-b.png (swap on occasion) -->

# agent-launcher

[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-local%20suite%20with%20stop%20XFAIL-yellow.svg)]()
[![Providers](https://img.shields.io/badge/providers-Claude%20%7C%20Codex%20%7C%20agy%20%7C%20Kimi-purple.svg)]()
[![Architecture](https://img.shields.io/badge/architecture-provider--neutral-informational.svg)]()

Spawn, track, and cooperatively steer named Claude Code, Codex, agy, and Kimi
CLI agent processes -- reusable, BACH-independent primitives extracted from
BACH's Agent Launcher and generalized around COMA's session contract.

[Deutsche Version: README_de.md](README_de.md) · [Notice](NOTICE) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Third-Party Licenses](THIRD_PARTY_LICENSES.md) · [Agent Skill](SKILL.md) · [LLM Context](llms.txt)

## Origin and scope

This module is extracted from BACH's Agent Launcher
(`system/hub/agent_launcher.py`, 2637 lines), which manages BACH's
persistent "boss agent"/"expert" processes: `bach agent start/stop/status`
plus a cooperative operator-control protocol (steer/pause/resume/checkpoint).

**In scope (ported, generalized):**

| Module | What it does | Ported from |
|---|---|---|
| `registry.py` | Tracks named processes in PID JSON files with psutil birth-time anchors; `probe_running`, `is_running` and `list_all` are read-only and preserve ambiguous records | `_is_agent_running`/`_load_pid_data`/status-listing loop |
| `launcher.py` | Starts a named provider process under a native per-name claim, writes instructions and a PID record; Windows stop requires a matching held Job receipt, POSIX stop requires a matching session/process-group receipt | `_start_agent`/`_stop_agent` |
| `windows_jobs.py` | Creates a fresh named Windows Job, verifies host membership, terminates the Job and confirms zero active members | New OC-B fence |
| `providers.py` | Uses COMA's interactive session argv when available and exposes a visible, contract-tested built-in fallback; maps providers to CLI detection and instruction files | E01 provider-neutral extension |
| `control.py` | File-based cooperative control channel: steering notes, pause requests, checkpoint acknowledgements -- an autonomous long-running agent cannot be safely interrupted like an API call, but it *can* be asked to check a few files at its own safe checkpoints | `_read_operator_notes`/`_write_pause_request`/`_write_checkpoint`/the steer/pause/resume/checkpoint/clear-steer handlers |
| `doctor.py` | Preflight: is the selected provider CLI reachable, is the registry directory writable | `_doctor_agent`/`_check_claude_cli`/`_check_runtime_dir` |

OC-B safety gate: start and stop are serialized per name on the same local
registry filesystem. Stop preserves legacy or mismatched records instead of
signalling a bare PID. A providerless host now waits on a parent-held anonymous
pipe, not a file marker. `spawn_named_process()` writes a per-attempt
`spawn_record_<nonce>.json` with PID and birth time, then
calls optional `on_spawn(pid, title, birth)` before releasing the provider.
On Windows, `AgentLauncher` also creates a fresh Job, assigns its gated runner
before GO, and passes the kernel fence receipt directly to
`on_spawn_fenced(pid, title, birth, fence)` for named registry persistence.
The runner inherits and holds the Job handle after this parent exits; provider
children inherit Job membership, not that inheritable handle. A pre-existing
Job name is refused. `AgentLauncher` uses this callback to persist and verify its named registry
record before release. Generic tracked callers should provide their own durable
registry callback; the built-in spawn receipt alone does not register their
external registry. The birth anchor is mandatory even when a generic callback
reports success: missing, zero, non-finite or boolean birth values cannot
release the command frame. On an uncertifiable birth or callback, no frame is
sent. Birth capture is bracketed by checks on the original `Popen` child;
if it exited, a new process at the same PID cannot become its birth receipt.
The runner now acknowledges a validated parent frame on a second inherited
anonymous pipe and waits for a final parent GO byte before executing any
command. The parent requires that ACK and a live original host before GO;
missing ACK or GO fails closed. The ACK proves frame consumption, not that a
provider has started, finished, or can be safely stopped.
After GO, the same inherited runner pipe carries a separate last-command
receipt. Windows sends S only after `Popen` creates the final command child;
POSIX sets Close-on-Exec on the writer, so EOF plus a surviving original host
proves the final `exec` succeeded, while E reports an exec failure. A missing
receipt refuses a successful `start()` result without entering the providerless
abort path: the command may already be running and its registry stays pending.
This proves a native final OS-command start, not provider readiness; on Windows
a `.cmd`/`.bat` adapter first starts `cmd.exe`, so the actual target behind the
shim still needs its own host receipt before production opt-in.
`cmd.exe` cuts an argument at its first line break, so a multi-line argument never goes
through a batch adapter: a recognised npm shim (`"%_prog%" "%dp0%\<entry>.js" %*`, e.g.
`codex.cmd`) is started directly as `node <entry>.js args`, any other `.cmd`/`.bat` target
is refused with `MultilineBatchArgumentError` before anything starts. Single-line commands
and native executables are not affected.
The shim entry must stay inside the shim's folder and node must be a real `.exe`; otherwise it is refused too.
The final receipt wait is bounded: five seconds for a single command, 900
seconds for a supported multi-command chain such as Kimi boot then continue.
Library callers and the CLI can set a bounded 0.1-to-3600-second
`command_start_timeout` / `--command-start-timeout` for their measured boot
path. Expiry is an uncertain start, not evidence that the runner or final
command stopped; do not blindly retry the same named launch.
An immediate abort uses only the Windows `Popen` process handle. On POSIX the
providerless gate exits at its own bounded timeout instead of receiving a
PID-based signal. No released provider is stopped by this abort path.
Unclear evidence is retained. Status
probes and lists do not delete PID evidence on an uncertain identity.
A named receipt stays pending until the launcher returns a certified start.
After a failed providerless release, a later named start may recover only its
own pending receipt with a valid birth anchor when the recorded host has
definitely ended or that PID has a different birth time. Recovery runs under
the per-name claim and sends no process signal. Active, malformed, missing-
birth and unreadable-identity receipts remain for manual recertification.
Runner, command manifest and spawn receipt filenames are unique per attempt;
new starts do not overwrite a prior attempt's evidence. The runner copy and
manifest in the work directory are evidence only: the executed Python code is
passed by the parent with `-c`, and the verified command frame travels only
through an inherited Windows pipe handle or POSIX `pass_fds`. The old
`gate_path` receipt field is retained for forensics but is ignored for release.
A writer limited to this work directory cannot release the provider by
creating that file or replacing the generated runner/manifest. This does not
protect mutable instructions, registry files or provider executables, nor a
process that can tamper with the parent or its OS handles. A provider-ready
acknowledgment for Windows batch targets and live host use is still missing.
On Windows, `stop()` reopens only the receipt-matched Job, checks the live
birth-bound host is a member, terminates its Job, and requires zero active
members before removing the PID record or reporting success. A legacy,
missing, invalid or inaccessible Job receipt remains for recertification.
Harmless native Windows tests cover inherited Job lifetime and a real
runner/provider/child tree. The Job sets and reads back KILL_ON_JOB_CLOSE
without breakaway limits. On Windows, an explicit CreateProcess breakaway
returned Win32 error 5; when the final holder exited, an ordinary Job child
was killed. A later `stop()` retained the stale record rather than claiming
success. This is not yet provider or target-host approval: Win32_Process.Create
does not inherit this Job, and nested jobs, mutable registry writers, native
target-host lifecycle and host parity remain release gates.
Do not enable this branch in production.
On POSIX, `AgentLauncher` records the fresh session/process-group identity
before releasing the provider. `stop()` verifies that the birth-bound host is
still that session leader, signals the whole group with SIGTERM and, when
needed, SIGKILL, and requires `killpg(..., 0)` to report an empty group before
removing the PID record. Missing, legacy or changed group receipts fail
closed and retain the record. This closes late descendants that remain in the
launcher session; a provider that calls `setsid()` or daemonizes out of that
session remains a separate provider-escape gate and is not claimed stopped.

### Optional Windows provider attempt receipts

`AgentLauncher.start(..., track_provider=True)` opts a caller into a separate
Windows-only provider-start contract. The default remains the legacy start
result. In tracked mode, the caller receives an attempt ID and a provider
receipt containing the provider PID/birth, exact resolved CWD/executable, the
stable runner identity and its Job name. The parent checks the live child and
both Job memberships before accepting this receipt. `wait_for_completion(name,
attempt_id, timeout=...)` returns a matching terminal exit receipt, returns
`None` only on caller timeout, or raises `ProviderCompletionUnavailable` when
the completion observer records a terminal evidence failure. If the runner
has ended while a valid completion frame is still being persisted, the call
keeps polling until that write finishes or the caller's timeout expires. A
same-attempt retry reads an already stored terminal result; a start whose
release may have happened but lacks a start receipt stays pending and is not
restarted. After a tracked attempt is stopped with its Windows Job verified
empty, a durable tombstone prevents that attempt ID from launching again,
including from a new launcher instance. A new attempt ID may reuse the stopped
name. The completion producer PID and birth time are saved before release. A
wait from another launcher instance detects an ended or replaced producer,
records `unavailable` under the named claim, and raises instead of waiting
forever or reporting a caller timeout as if persistence were still active.

This opt-in refuses POSIX before spawning and refuses opaque `.cmd`/`.bat`
targets. Receipts establish process identity and exit, not provider readiness,
task completion, or permission to write external state. Existing callers that
omit `track_provider` keep the previous behavior.

Claude detection still uses [`claude-bridge`](https://github.com/open201miles/claude-bridge)'s
`find_claude_cli()`. Codex, agy, and Kimi use their executable names. [COMA 0.3](https://github.com/open201miles/coma)'s
session planner is the preferred argv authority; the bundled fallback is used
only when COMA is unavailable or lacks the required API and prints `[FALLBACK]`.
Kimi remains disabled unless `--allow-unverified` is explicit because only its
help contract has been checked.

### Explicitly out of scope (left in BACH, not ported)

- **Agent discovery from BACH's folder convention** (`_scan_agents`) --
  scanning `agents/` and `agents/_experts/` for `SKILL.md` files. Callers
  of this module supply instructions text directly; they own how they
  find/store it.
- **Persona/display-name resolution against BACH's database**
  (`_get_persona_info`, `_resolve_to_technical_name`, `_rename_agent`) --
  reads BACH's `bach_agents`/`bach_experts` SQLite tables. A generic
  `display_name` parameter replaces it.
- **BaseHandler/i18n integration** -- BACH's own CLI-framework glue
  (`bach agent ...` subcommand wiring, translated strings via `t()`).
- **The BACH-flavored `CLAUDE.md` content** ("You are the BACH Agent...",
  "BACH System-Path: ...") -- callers supply their own instructions text;
  this module only adds the operator-control block on top.

### Also checked and confirmed *not* overlapping (2026-08-18)

Before building this module, two similarly-named things in the module
catalog were checked and ruled out as covering the same ground:

- Read-only module-overview web UI routers (whose docstring explicitly states *"kein Modul wird gestartet"*). No process management at all.
- Parallel swarm runner primitives (e.g. `ClaudeRunner`) -- launches many short-lived, parallel `claude` calls for swarm/consensus experiments. Different shape (parallel one-shot calls, not a persistent named process you start once and check in on later).

## Architecture & Cooperative Lifecycle

### Component Architecture

```mermaid
flowchart TD
    Operator["Operator / Calling Application"] -->|"CLI / Python API"| Launcher["AgentLauncher"]
    Launcher -->|"tracks PIDs"| Registry["AgentProcessRegistry\n(JSON PID Records)"]
    Launcher -->|"resolves argv"| Providers["ProviderPlan\n(COMA Contract / Fallbacks)"]
    Launcher -->|"manages out-of-band state"| Control["OperatorControl\n(File-based Cooperative Control)"]
    Launcher -->|"spawns & supervises"| Host["Process Host\n(Console / Headless)"]

    subgraph SupportedProviders["Supported Provider CLIs"]
        P1["Claude Code (CLAUDE.md)"]
        P2["Codex (AGENTS.md)"]
        P3["Gemini / agy (GEMINI.md)"]
        P4["Kimi (AGENTS.md)"]
    end

    Host --> SupportedProviders
    Control -.->|"steer / pause / checkpoint"| SupportedProviders
```

### Cooperative Control Sequence

```mermaid
sequenceDiagram
    actor Op as Operator
    participant L as AgentLauncher
    participant R as Registry
    participant C as Control Files
    participant A as Agent Process
    participant J as Windows Job

    Op->>L: start(name, provider, request)
    L->>C: write instructions + control channel
    L->>A: spawn providerless host (structured argv)
    L->>R: record PID & process birth before release
    L->>A: send verified command frame through inherited pipe
    A-->>L: frame ACK, then final command start receipt after GO
    L-->>Op: StartResult(PID, status)

    loop Autonomous Execution
        A->>A: execute tasks & tool calls
        opt Cooperative Steer or Pause
            Op->>C: add_note() or request_pause()
            A->>C: check safe checkpoint (notes / pause)
            A->>C: acknowledge checkpoint
        end
    end

    Op->>L: stop(name)
    alt Windows: matching Job receipt and live host
        L->>J: reopen, verify host, terminate, query empty
        J-->>L: zero active members
        L->>R: unregister PID
        L-->>Op: stopped with empty Job receipt
    else POSIX: matching session/process-group receipt
        L->>A: signal the launcher process group
        A-->>L: empty-group confirmation
        L->>R: unregister PID
        L-->>Op: stopped with empty-group receipt
    end
```

## Install

```bash
pip install -e ".[dev]"
```

## Usage

```python
from pathlib import Path
from agent_launcher import AgentLauncher

launcher = AgentLauncher(
    registry_dir=Path.home() / ".agent-launcher" / "registry",
    work_root=Path.home() / ".agent-launcher" / "work",
)

result = launcher.start(
    "researcher",
    prompt_file=Path("AGENTS.md"),
    request="Review the current change.",
    provider="codex",
    display_name="Researcher",
    cwd=Path.cwd(),
)
print(result.message)  # "Agent 'Researcher' (researcher) started, PID 12345."

# From another process, later:
launcher.control_for("researcher").add_note("Focus on the 2024-2026 sources first.")
launcher.stop("researcher")
```

```bash
agent-launcher doctor --provider codex
python -m agent_launcher --help
agent-launcher start researcher --provider codex --prompt-file AGENTS.md \
  --request "Review the current change." --cwd . --visible
agent-launcher status
agent-launcher steer researcher "check the logs before continuing"
agent-launcher pause researcher "waiting for user input"
agent-launcher resume researcher
agent-launcher checkpoint researcher
agent-launcher stop researcher
```

Provider instruction files are `CLAUDE.md` for Claude, `AGENTS.md` for Codex
and Kimi, and `GEMINI.md` for agy. The launcher copies the supplied role into
the named session work directory and injects the unchanged cooperative control
block. The requested project cwd is recorded separately and used for the
provider process. Existing Claude calls using positional `instructions_file`,
`--model`, permission modes, max turns, visible/headless spawn, and the PID
registry remain supported.

## Permission modes

| Mode | CLI | Claude | Codex | agy / kimi |
|---|---|---|---|---|
| `restricted` (default) | none | `--allowedTools Read,Grep,Glob`, request after `--` | plain interactive run | as before |
| `workspace-write` | `--workspace-write` | `--permission-mode acceptEdits --restricted --strict-mcp-config`, `--tools`/`--allowedTools Read,Grep,Glob,Edit,Write`, `--disallowedTools Bash,PowerShell,WebFetch,WebSearch`, request after `--` | `--sandbox workspace-write --ask-for-approval never`, `sandbox_workspace_write.network_access=false`, `writable_roots=[]`, `web_search="disabled"`, `--disable apps plugins remote_plugin browser_use browser_use_external browser_use_full_cdp_access in_app_browser computer_use`, every enumerated MCP server `enabled=false` | refused (no verified mapping) |
| `full` | `--full` | `--dangerously-skip-permissions` | `--sandbox danger-full-access --ask-for-approval never` | as before |

`workspace-write` is the additional middle mode for agents that must change files but must not reach out:
writes stay in the session work tree (the `--cd`/working directory), the network is off, and no approval prompt
can hang a headless start. It never goes through COMA (no contract there; a notice says so). Claude gets file
tools only from a fixed allowlist (`Read,Grep,Glob,Edit,Write`): a caller-supplied `allowed_tools` list may only
narrow it; any other name (Bash, PowerShell, WebFetch, WebSearch, Task/Agent, MCP tools, unknown names) refuses the
start, because Claude's Bash sandbox is not available on native Windows. A runtime without a verified mapping fails closed instead of running
wider. `--workspace-write` and `--full` exclude each other; the default is unchanged.

Hardening details (second review, checked against `claude --help` 2.1.332 and `codex --help`/`codex features list`
0.172.0):

- `--allowedTools`, `--disallowedTools` and `--tools` are variadic in Claude; the request therefore always follows a
  `--` separator in `restricted` and `workspace-write` (without it the CLI reads the request as a tool name and
  never starts the session). `full` has none of these flags and is unchanged.
- Claude `workspace-write` additionally uses `--restricted` (no command-running tools, no WebFetch, file tools
  confined to the working directories, user/project settings ignored) and `--strict-mcp-config` without
  `--mcp-config` (no MCP servers, which would ask for approval nobody can give); `--tools` limits the built-in set
  itself, `--allowedTools` only pre-approves. `--restricted` removes the code-running tools "unless --tools names
  them" and `--tools` follows the allowlist, so the allowlist is fixed (a denylist let `PowerShell` back in: a file
  outside the work tree was written in a live test).
- A headless Claude session cannot answer the workspace-trust dialog of the new agent folder and would hang.
  `claude --help` documents that `-p/--print` skips this dialog, so headless `workspace-write` runs Claude in print
  mode (one run, then the process exits). A visible session stays interactive: you confirm the dialog yourself. Only
  use the mode in folders you trust.
- The Codex sandbox covers model-generated shell commands only. In `workspace-write` the launcher therefore also
  switches off apps, plugins, browser and computer use and web search, and disables **every** MCP server that
  `codex mcp list --json` reports for the launch directory (with the same `--disable` flags; `-c mcp_servers={}`
  would merge, not clear). If that list cannot be read the start is refused.
- Not covered: MCP servers or tools that appear after the start, Codex's own `request_user_input` tool (a session
  that calls it waits for an answer), and the trust dialog a *visible* (interactive) Claude session shows in a new directory.

## Testing

```bash
pip install -e ".[dev]"
pytest
```

Run inside a venv where the package (and its `claude-bridge` dependency)
is actually installed -- against a bare/global Python without
`pip install -e .` first, 3 tests fail to collect because `claude_bridge`
is not importable. Process tests use only controlled fixture programs and
perform bounded tree cleanup; no provider CLI or model is started.

## License

MIT, see [LICENSE](LICENSE).
