# Security Policy

> **Response times:** This is a small open-source project. All response times named in this repository are goals, not commitments.
>
> **Antwortzeiten:** Dies ist ein kleines Open-Source-Projekt. Alle in diesem Repository genannten Antwortzeiten sind Ziele, keine Zusagen.

## Supported version

Security fixes target the current development branch (`0.2.x`).

## Reporting

Do not attach credentials or private configuration to a public issue.
Please report security vulnerabilities privately via [GitHub Security Advisories](https://github.com/open201miles/agent-launcher/security/advisories/new) (preferred), or email `kontakt@lukas-geiger-ai.de` with the smallest reproducible description.

## Trust boundaries

- `AgentLauncher.start()` runs the `claude` CLI as an independent OS
  process with the configured `permission_mode`/`allowed_tools`. Restricted
  mode defaults to the local read-only tools `Read,Grep,Glob`; command
  execution (`Bash`) and network tools (`WebFetch`, `WebSearch`) require an
  explicit caller override. Full mode remains an explicit
  `--dangerously-skip-permissions` choice. For non-Claude providers,
  restricted-mode enforcement belongs to the external provider.
- On Windows, `start()` writes a JSON command manifest and a fixed Python
  process-host copy inside the agent's own working directory for evidence,
  but executes parent-supplied `-c` code and receives authorized commands
  through an explicitly inherited anonymous pipe. Native provider
  commands are passed to `subprocess.Popen` as structured argv with
  `shell=False`. Windows can route `.cmd`/`.bat` files through `cmd.exe` even
  from such calls, so batch shims use a fixed wrapper containing only trusted
  environment-slot names in a host-owned temporary directory, with delayed expansion disabled. Quoted slot values
  keep `&|<>^%!`, spaces, Unicode and quotes out of wrapper source while
  preserving the provider argv. The host remains the stable, tree-owning PID
  used by stop/status while supporting short command chains and visible or
  headless consoles.
- A bounded startup gate rejects a process host that has already exited before
  registration. Registry records include a process-birth identity when the host
  exposes one, so a reused PID is not accepted as the owned process.
- A named start may clear only its own still-pending, birth-certified receipt
  under the per-name claim after the recorded host has demonstrably ended.
  It does not signal that PID; active, malformed, missing-birth, or unreadable
  receipts remain for manual recertification.
- The parent closes its copy of the gate's read end immediately after spawn,
  checks that the original host still lives before release, and sends the
  command frame with nonblocking, five-second bounded writes. A stalled gate
  fails closed instead of keeping the caller blocked indefinitely. This gate
  alone does not substitute for a held stop fence. The runner acknowledges the frame
  before GO and separately reports the final command start after GO. A missing
  post-GO receipt fails the start result but does not blindly terminate a
  potentially released child. For Windows batch shims, the reported child is
  `cmd.exe`, not yet proof that the provider behind the shim is ready.
- Windows named starts now assign the gated runner to a fresh Job before GO.
  The runner inherits a Job handle, while the parent writes its internal fence
  receipt directly into the named registry. Windows stop reopens that matching
  Job, requires live host membership and zero active members after
  TerminateJobObject before unregistering. Old or invalid Job receipts fail
  closed. The fresh Job is configured and read back with KILL_ON_JOB_CLOSE and
  without breakaway limits: on this host an explicit CreateProcess breakaway
  returned Win32 error 5, and a last-holder-close test killed its ordinary
  CreateProcess child. A real Launcher host-exit test retained its stale PID
  record instead of claiming stop success. These are not universal provider
  or target-host receipts: nested jobs, local registry tampering and processes
  launched through Win32_Process.Create remain production gates. The latter
  does not inherit ordinary CreateProcess Job membership.
- POSIX named starts record the fresh session/process-group identity before
  provider release. Stop verifies that the birth-bound host is still that
  session leader, signals the whole group, and requires the group to be empty
  before unregistering the PID. Missing, legacy or changed receipts fail
  closed. This covers descendants that remain in the launcher session; a
  provider that calls `setsid()` or daemonizes out of it remains a separate
  provider-escape gate and is not claimed stopped.
- File-marker paths and generated runner/manifest copies in the work directory
  are not release authority. A writer limited to that directory cannot cause
  provider launch by forging those artifacts. This is not an authorization
  boundary against a process that can modify the parent, inherited OS handles,
  provider executables or instruction content.
- `OperatorControl` is a **cooperative** channel: pause requests and
  steering notes are suggestions the agent is instructed to check at its
  own safe checkpoints, not an enforced interrupt. A misbehaving or
  already-compromised agent process can simply ignore them.
- `AgentProcessRegistry` tracks PIDs by name in plain JSON files; any
  local process with filesystem access to the registry directory can read
  or forge entries. This is a coordination primitive, not a security
  boundary.

## Local data

Registry and control files (`*.pid`, `operator_notes.json`,
`operator_pause.json`, `operator_checkpoint.json`, per-agent `CLAUDE.md`)
contain agent names, models, timestamps, and whatever instructions/notes
the caller supplies -- no secrets or credentials by design, since none of
this module's storage schemas have a field for them. Callers that embed
sensitive content in their own instructions text are responsible for
keeping the resulting `CLAUDE.md`/work directories out of shared or
synchronized folders.

## Remediation SLA (INV-SLA-10)

For confirmed security vulnerabilities affecting `agent-launcher`:
- **Initial Acknowledgement**: within 48 hours
- **Triage & Risk Assessment**: within 5 business days
- **Remediation & Fix Release**: within 30 calendar days (governed by invariant `INV-SLA-10`)

### Deutsch / Behebungsziel

Für bestätigte Sicherheitslücken in `agent-launcher` streben wir folgende Zielzeiten an:
- **Erste Bestätigung**: innerhalb von 48 Stunden
- **Triage & Risikobewertung**: innerhalb von 5 Werktagen
- **Behebung & Patch-Bereitstellung**: innerhalb von maximal 30 Kalendertagen (gemäß Richtlinie `INV-SLA-10`)

