# Changelog

## [Unreleased]
- Fix: a command that finished before the parent read the start receipt was reported as an identity error
  ("runner exited before last command receipt"). It is now reported with its real exit code.
- Add opt-in Windows provider-attempt receipts (`AgentLauncher.start(track_provider=True)`): bind an attempt ID to the
  live provider PID/birth, exact resolved CWD/executable, runner birth and Job, then expose a matching terminal exit
  receipt through `wait_for_completion`. Legacy callers are unchanged; POSIX and opaque batch targets refuse before
  start. Attempts whose release may have happened but lack a verified receipt remain pending and cannot be replayed.
  A verified tracked stop persists an attempt tombstone before removing the active PID record. Completion waits keep
  observing a runner-ended attempt while its terminal frame is being persisted, through the caller's timeout.
  The completion writer's PID/birth is persisted before provider release; a later launcher marks the result unavailable
  when that exact producer has exited or changed identity.
  These receipts prove process identity/exit only, not provider readiness or task completion.
- Fix: multi-line requests were silently cut after the first line on Windows when the provider starts through a
  `.cmd`/`.bat` shim (npm `codex.cmd`; T-20261129-953607913): `cmd.exe` ends a `%VAR%` expansion, and the shim's own
  `%*`, at the first line break. `spawn_named_process` now starts the Node entry point of a recognised npm shim
  directly (`node <entry>.js args`, no cmd, lossless) and otherwise refuses with `MultilineBatchArgumentError`
  (fail closed); the Windows runner's batch adapter rejects line breaks as a second guard (exit 88). Single-line
  commands and native executables (claude, agy, kimi) are unchanged.
  The shim entry must stay inside the shim's folder (`..`/absolute entries are refused), node must be a real
  `.exe`, and a bare shim name (`codex`) is resolved on PATH first, like the runner does.
- CI: `process-gate.yml` now runs the full test suite on the POSIX matrix entries (ubuntu/macos); Windows keeps the four
  gate files (`test_process`, `test_multiline_batch`, `test_contributing`, `test_contract`). Previously `tests/test_launcher.py` and others ran on no CI, so the POSIX failures above went unnoticed.
- Tests: add `tests/test_real_posix_fence.py` (POSIX only): the spawn fence on a real child (own session and group leader,
  kernel view) and a real stop that empties the real process group including a grandchild.
- Tests: fix 16 failures of `tests/test_launcher.py` on macOS/POSIX (T-20261129-130885591). Root cause was test-side: the fake
  Popen reports PID 4242, which is no real process, so the product's `os.getpgid`/`os.getsid` fence certification
  (`process.py`, fail-closed, unchanged) raised `ProcessIdentityError`. `_make_launcher` now installs the same hermetic
  fence fakes on non-Windows hosts that the `_emulate_posix_fence` tests already used (also keeps `killpg` away from real
  groups). `test_stop_uses_bound_process_and_descendants` (psutil tree kill = Windows Job path) is skipped on POSIX with
  a reason; the POSIX equivalent is `test_posix_stop_signals_late_descendant_through_process_group`.
- Add the additional permission mode `workspace-write` (`start --workspace-write`; T-20261128-249630570): writes only in
  the session work tree, no network. Codex: `--sandbox workspace-write --ask-for-approval never` with
  `sandbox_workspace_write.network_access=false` and no extra writable roots. Claude: `--permission-mode acceptEdits`,
  file tools only (fixed allowlist `Read,Grep,Glob,Edit,Write`, a caller list may only narrow it; no Bash sandbox on
  native Windows). agy/kimi are refused (no verified mapping). Never routed through COMA. `restricted` stays
  the default, `full`/`danger-full-access` is untouched; `--full` and `--workspace-write` are mutually exclusive.
- Hardening after the second review: the Claude request now follows `--` whenever `--allowedTools`/`--disallowedTools`/
  `--tools` are passed (variadic options swallowed the request; this also fixes `restricted` on main); Claude
  `workspace-write` adds `--restricted`, `--strict-mcp-config` and `--tools`; Codex `workspace-write` disables apps,
  plugins, browser/computer use, web search and every MCP server reported by `codex mcp list --json` (start refused if
  the list cannot be read). `full` argv is unchanged.
- Third review: Claude `workspace-write` uses a fixed allowlist instead of a denylist (`--restricted` re-enables
  PowerShell when `--tools` names it, and `--tools` follows `allowed_tools`; a list with PowerShell, unknown names,
  MCP tools etc. now refuses the start; `PowerShell` added to `--disallowedTools`). Headless `workspace-write` runs
  Claude with `-p` (documented to skip the workspace-trust dialog that would hang a headless start); visible stays
  interactive.
- Pin `claude-bridge` to commit `91963484c955c003e1154ee54e7fbc8cb0124b0b` (`open201miles/claude-bridge`) instead of the moving default branch.
- Restrict the default Claude tool allowlist to local read-only tools
  (`Read,Grep,Glob`). Shell and network tools now require explicit caller
  opt-in instead of being pre-authorized by the default restricted mode.
- Audit 2026-10-01 (`[AI_MODULES_CARE]`):
  - Pass 10/10 release gates verified via canonical `final_gate_check.py` (10 PASS, 0 FAIL, 0 WARN).
  - Add PEP 561 typing marker `agent_launcher/py.typed` and configure package-data in `pyproject.toml`.
  - Add `NOTICE` attribution file and Level 1 SBOM transparency inventory (`THIRD_PARTY_LICENSES.md` & `THIRD_PARTY_LICENSES.txt`) covering `psutil` (BSD-3-Clause), `filelock` (The Unlicense), and `claude-bridge` (MIT).
  - Integrate vulnerability remediation SLA (`INV-SLA-10`) into `SECURITY.md` (48h acknowledgement, 5 business days triage, 30 calendar days remediation SLA).
  - Declare PEP 639 `license-files` and extended project URLs in `pyproject.toml`.
  - Documented 10-gate verification status reflecting 136 passed automated tests and active module status.
  - Expand contract test suite (`tests/test_contract.py`) to verify PEP 561 `py.typed`, PEP 639 license files, Level 1 SBOM, and release gate compliance.
- Support the standard `python -m agent_launcher` CLI invocation alongside

  the installed `agent-launcher` command.
- Add a POSIX session/process-group receipt to fenced `AgentLauncher` starts.
  Named stop now signals the complete launcher group and removes the PID
  record only after bounded empty-group confirmation; missing or changed
  receipts fail closed. Provider `setsid()`/daemon escapes remain a separate
  release gate.
- Add PEP 621 metadata (`project.urls`, keywords) and tool hygiene configuration
  (`pytest` `--basetemp` addopts, `ruff` exclude for test tmp/archive dirs) to `pyproject.toml`.
- Harden CI matrix in `.github/workflows/process-gate.yml` with Python 3.11 coverage
  and integrate providerless contract tests (`test_contributing.py`, `test_contract.py`).
- Add contract test suite `tests/test_contract.py` asserting PEP 621 metadata completeness,
  cross-manifest version parity (`pyproject.toml` vs `agent_launcher.__version__`),
  public API exports completeness, provider catalog mappings, and documentation cross-links.
- Ignore `.pytest_tmp/` build cache directory in `.gitignore`.
- Reject bool, subnormal and practically unbounded command-start overrides;
  only 0.1 to 3600 seconds may be requested before any host is launched.
- Avoid premature receipt expiry for supported multi-command boot chains:
  default to a bounded 900-second final-start wait for chains versus five
  seconds for a single command, with a positive finite library/CLI override.
  A six-second successful precommand was red before this correction.
- Require a separate inherited final-command start receipt after GO. Windows
  acknowledges the final `Popen` child; POSIX uses Close-on-Exec EOF plus a
  surviving original host and an explicit E on exec failure. Missing receipts
  return an error without the providerless abort path; Windows batch target
  readiness and full tree stop remain release gates.
- Recover only finished, birth-certified pending named launch receipts under
  the per-name claim; retain active, malformed and unreadable PID evidence.
- Replace file-marker spawn authority with a bounded parent-held anonymous
  pipe. Execute parent-supplied runner code instead of generated work-dir
  copies, and send the verified command frame over the inherited OS channel;
  work-dir runner/manifest files remain evidence only. Move Windows batch
  adapter execution to a host-owned temporary directory.
- Prevent abort from terminating a reused PID captured after the starter exits:
  bracket birth capture with original-child checks, use only the held Windows
  process handle for immediate abort, and let the POSIX providerless gate
  self-expire instead of sending a PID-based signal.
- Require a finite positive process-birth anchor before provider release, even
  when a generic registry callback reports success. Preserve the callback's
  unverified registry receipt for forensics, but never use it to waive the
  birth gate.
- Replace caller-rendered Windows batch argv with a Python process host. Native
  executables receive structured argv; required `.cmd`/`.bat` shims receive the
  same argv through a fixed, payload-free adapter. Reject immediate child exits
  before PID registration, and bind PID records to process-birth identity where
  the host exposes it.

## [0.2.0] - 2026-09-09

### Added

- Provider-neutral starts for Claude, Codex, agy, and fail-closed Kimi with
  provider-specific instruction files.
- Preferred COMA 0.3 session argv plus a visible frozen fallback and four-way
  drift tests.
- The unified-gui host contract (`--provider`, `--prompt-file`, `--request`,
  `--cwd`, `--visible`) and a CLI checkpoint command.
- Separate launch cwd, safe dual-command process chains, UTF-8 Windows batch
  output, provider metadata, and provider-aware doctor checks.

### Preserved

- Existing Claude API/CLI input, visible/headless console behavior, PID registry,
  stop/status/steer/pause/resume/checkpoint control, and stale-PID cleanup.

### Documentation

- Added a verifiable contributor guide covering setup for the pinned
  `claude-bridge` dependency, local tests and formatting, platform evidence limits, extraction
  boundaries, security references, and the pull-request workflow.
- Added Ruff to the development extra so a fresh `pip install -e ".[dev]"` installs every tool
  required by the documented local quality gate.

## [0.1.1] - 2026-08-19

Pure refactor, no behaviour change (baseline 29 tests unchanged, still
green): `AgentLauncher._spawn()`'s body is extracted into a new public
module, `agent_launcher.process.spawn_named_process(name, label, cmd,
work_dir, headless)`. `_spawn()` now delegates to it.

Reason: cross-module composition (Sovereign-Programm-Ticket
`T-20260816-361197589`, Rest-Paket 2b) needed the Windows PID-stability
spawn primitive for a NON-claude process (an already-installed Sovereign
module's own start command, e.g. a host service) without re-solving
the "short-lived launcher PID vs. real PID" problem this module already
carries. `AgentLauncher.start()` stays claude-specific on purpose (builds
the `claude --model ...` command line, writes `CLAUDE.md`); the spawn
mechanics underneath it did not need to be.

### Added

- `agent_launcher.process.spawn_named_process()` -- public, generic named-
  process spawn (Windows batch-file console/headless, POSIX detached).
- 3 new tests (`test_process.py`), platform-gated like the rest of the
  suite. Full suite 29 → 32 (31 passed + 1 platform-skipped on this host).

## [0.1.0] - 2026-08-18

Initial extraction from BACH's Agent Launcher
(`system/hub/agent_launcher.py`), as part of the BACH extraction program
(Durchgang 4 / Agent-Launcher). See README.md for the full provenance
table and extraction boundary.

### Added

- `AgentProcessRegistry` -- named-process PID tracking, live-check, stale
  cleanup, listing.
- `AgentLauncher` -- start/stop named `claude` processes (Windows console
  spawn via generated batch file for a PID-stable session; POSIX detached
  spawn), per-agent `CLAUDE.md` generation.
- `OperatorControl` -- cooperative steer/pause/resume/checkpoint protocol
  for long-running agent processes.
- `run_doctor()` -- preflight checks (CLI reachable, registry dir
  writable), reusing `claude_bridge.cli_session.find_claude_cli`.
- `agent-launcher` CLI (`doctor`, `start`, `stop`, `status`, `steer`,
  `pause`, `resume`).
- 29 tests, all passing; `subprocess.Popen`/`subprocess.run` fully mocked
  so the suite needs no real `claude` CLI or live Windows console.
- Depends on `claude-bridge` (same extraction program, Durchgang 1) for
  CLI auto-detection instead of duplicating it.
