# Third-Party Licenses / Drittanbieter-Lizenzen

This document provides a comprehensive inventory of all third-party software components, libraries, and tools utilized by **agent-launcher** (`open201miles/agent-launcher`), including their respective licenses, operational scopes, and compliance certifications.

Last updated: **2026-10-01** (Audited for Pfad A Repository Hygiene, Level 1 SBOM, Lock Defense & Release Gates)

---

## 1. Runtime Dependencies

agent-launcher relies on a minimal, strictly vetted set of runtime dependencies:

| Package | Minimum Version | License | Upstream Source | Operational Scope |
|---|---|---|---|---|
| **psutil** | `>=7.0.0` | BSD-3-Clause | [giampaolo/psutil](https://github.com/giampaolo/psutil) | Cross-platform process tree inspection, PID validation, and birth timestamp anchoring |
| **filelock** | `>=3.16.0` | The Unlicense / CC0-1.0 | [tox-dev/filelock](https://github.com/tox-dev/filelock) | Deterministic cross-platform file locking for named registry claims |
| **claude-bridge** | `git+@91963484c955c003e1154ee54e7fbc8cb0124b0b` | MIT License | [open201miles/claude-bridge](https://github.com/open201miles/claude-bridge) | CLI session detection, bridge discovery, and provider instruction bindings |

Additionally, core lifecycle control, process supervision, anonymous pipe channels, and Windows Job Object fences rely on the **Python Standard Library** (`>=3.10`):
- `pathlib` (safe filesystem paths and registry trajectory inspection)
- `subprocess` (structured process spawning without shell interpretation)
- `ctypes` (native Win32 Job Object creation, process assignment, and termination limits)
- `argparse` (CLI command routing, options, and help formatting)
- `json` (atomic registry record serialization and checkpoint deserialization)
- `time`, `os`, `sys`, `typing`, `uuid` (platform detection and type safety)

This architecture guarantees:
- **100% Local-First / Zero-Egress Execution**: Process management executes entirely locally; zero telemetry sockets or external cloud API calls.
- **Unprivileged RunAsInvoker Execution**: Operates within standard user-mode privileges; zero administrative or UAC elevation.
- **Permissive Licensing**: 100% permissive licenses (BSD-3-Clause, Unlicense, MIT); 0% copyleft.

---

## 2. Development & Testing Dependencies

The following open-source tools are used exclusively for local development, linting, and automated contract testing:

| Package | Purpose | License | Source / Upstream |
|---|---|---|---|
| **pytest** (`>=8.0`) | Unit, contract, and regression testing harness | MIT License | [pytest-dev/pytest](https://github.com/pytest-dev/pytest) |
| **ruff** (`>=0.12`) | Fast Python linter and code style formatter | MIT / Apache-2.0 | [astral-sh/ruff](https://github.com/astral-sh/ruff) |

*Note: These tools are never distributed or required at runtime in production automation.*

---

## 3. Optional Dependencies

| Package | Purpose | License | Source / Upstream |
|---|---|---|---|
| **coma** | Provider argument matrix and session argv generation | MIT License | [open201miles/coma](https://github.com/open201miles/coma) |

---

## 4. Provenance & Extraction Boundary

- **Origin**: Extracted from BACH's Agent Launcher (`system/hub/agent_launcher.py`), generalized for standalone multi-agent orchestration.
- **Clean-Room Generalization**: Decoupled from BACH's internal SQLite database schemas (`bach_agents`), agent-folder scanning conventions, and `BaseHandler` runtime coupling.

---

## 5. Level 1 SBOM, Governance & Runtime Invariants Matrix

The following matrix maps architectural runtime invariants (`INV-LOCAL-01` to `INV-SLA-10`) to the underlying implementation components and verification mechanisms:

| Invariant ID | Invariant Scope | Underlying Implementation / Component | Applicable License | Compliance Assurance |
|:---:|---|---|---|---|
| **INV-LOCAL-01** | Zero-Egress / 100% Local-First | Python Standard Library (`subprocess`, `pathlib`) | PSFL-2.0 | Pure offline process supervision; zero external outbound network requests |
| **INV-UNPRIV-02** | Non-Elevation (RunAsInvoker) | Native User-Mode OS Execution | N/A | Strictly unprivileged user-mode execution; zero UAC or root elevation |
| **INV-WINJOB-03** | Windows Job Object Containment | `agent_launcher.windows_jobs` & `ctypes` Win32 API | MIT / PSFL-2.0 | Windows Job Object with `KILL_ON_JOB_CLOSE`; guaranteed cleanup of descendant processes |
| **INV-POSIX-04** | POSIX Process Group Containment | `agent_launcher.process` & `os.setpgid` | PSFL-2.0 | POSIX session / group tracking with bounded empty verification before PID clearing |
| **INV-CLAIM-05** | Atomic Named Claims & Anti-Reuse | `agent_launcher.registry` & `filelock` | Unlicense | Exclusive per-name claim lock; birth timestamp validation prevents PID reuse |
| **INV-DRYRUN-06** | Diagnostic Doctor & Read-Only Probe | `agent_launcher.doctor` (`run_doctor`) | MIT | Non-destructive environment and CLI health checks; fail-closed diagnostics |
| **INV-SLA-10** | Vulnerability Remediation SLA | Security Policy (`SECURITY.md`) | MIT | 48h acknowledgement, 5 business days triage, 30 calendar days remediation SLA |
