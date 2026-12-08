# SPDX-License-Identifier: MIT
"""
Preflight checks -- generalized from BACH's ``_doctor_agent``/``_check_*``.

Checks whether the environment can actually start an agent: is a writable
registry directory available, and can the selected provider CLI be found and
does it respond to ``--version``.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .providers import UNVERIFIED_PROVIDERS, find_provider_cli, normalize_provider


@dataclass
class CheckResult:
    name: str
    status: str  # "ok" | "warn" | "error"
    message: str
    details: dict = field(default_factory=dict)


@dataclass
class DoctorReport:
    checks: list
    overall_status: str
    ready: bool


def _check_writable_dir(name: str, path: Path, label: str) -> CheckResult:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".agent_launcher_doctor_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return CheckResult(name, "ok", f"{label} is available and writable.", {"path": str(path)})
    except Exception as exc:
        return CheckResult(name, "error", f"{label} is not writable: {exc}", {"path": str(path)})


def _check_provider_cli(provider: str, configured_path: str = "") -> CheckResult:
    name = normalize_provider(provider)
    cli_path = find_provider_cli(name, configured_path)
    if not cli_path:
        return CheckResult(
            f"{name}_cli",
            "error",
            f"{name} CLI was not found.",
            {"expected_command": name},
        )
    try:
        result = subprocess.run(
            [cli_path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            encoding="utf-8",
            errors="replace",
        )
        version_text = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
        version_line = version_text.splitlines()[0].strip() if version_text else ""
        if version_line:
            status = "warn" if name in UNVERIFIED_PROVIDERS else "ok"
            suffix = (
                " Help contract only; prompt execution is unverified." if status == "warn" else ""
            )
            return CheckResult(
                f"{name}_cli",
                status,
                f"{name} CLI found ({version_line}).{suffix}",
                {"path": cli_path, "version": version_line},
            )
        return CheckResult(
            f"{name}_cli",
            "warn",
            f"{name} CLI found, but --version was empty.",
            {"path": cli_path, "returncode": result.returncode},
        )
    except Exception as exc:
        return CheckResult(
            f"{name}_cli",
            "warn",
            f"{name} CLI found, but the version check failed: {exc}",
            {"path": cli_path},
        )


def _check_claude_cli(configured_path: str = "") -> CheckResult:
    """Backward-compatible private helper retained for existing integrations."""
    return _check_provider_cli("claude", configured_path)


def run_doctor(
    registry_dir: Path,
    cli_path: str = "",
    provider: str = "claude",
) -> DoctorReport:
    """Runs the standard preflight checks and summarizes overall readiness."""
    checks = [
        _check_writable_dir("registry_dir", Path(registry_dir), "Registry directory"),
        _check_provider_cli(provider, cli_path),
    ]
    counts = {"ok": 0, "warn": 0, "error": 0}
    for c in checks:
        counts[c.status] = counts.get(c.status, 0) + 1
    overall = "error" if counts["error"] else ("warn" if counts["warn"] else "ok")
    return DoctorReport(checks=checks, overall_status=overall, ready=counts["error"] == 0)
