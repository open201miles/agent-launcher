# SPDX-License-Identifier: MIT
"""agent-launcher CLI -- start/stop/status/steer named agent processes."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import AgentLauncher, AgentProcessRegistry, OperatorControl, __version__, run_doctor
from .providers import PROVIDERS

DEFAULT_HOME = Path.home() / ".agent-launcher"


def _launcher(args: argparse.Namespace) -> AgentLauncher:
    return AgentLauncher(
        registry_dir=Path(args.registry_dir),
        work_root=Path(args.work_root),
        cli_path=args.cli_path or "",
    )


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = run_doctor(Path(args.registry_dir), args.cli_path or "", args.provider)
    for check in report.checks:
        print(f"[{check.status.upper()}] {check.message}")
    print(f"Overall: {report.overall_status.upper()} (ready={report.ready})")
    return 0 if report.ready else 1


def _cmd_start(args: argparse.Namespace) -> int:
    sources = [value for value in (args.instructions_file, args.prompt_file) if value]
    if len(sources) != 1:
        print("start requires exactly one instructions_file or --prompt-file.")
        return 2
    prompt_file = Path(sources[0])
    result = _launcher(args).start(
        args.name,
        prompt_file=prompt_file,
        display_name=args.display_name,
        provider=args.provider,
        request=args.request,
        model=args.model,
        effort=args.effort,
        permission_mode="full" if args.full else ("workspace-write" if args.workspace_write else "restricted"),
        max_turns=args.max_turns,
        headless=args.headless,
        cwd=Path(args.cwd) if args.cwd else None,
        allow_unverified=args.allow_unverified,
        command_start_timeout=args.command_start_timeout,
    )
    for notice in result.notices:
        print(notice)
    print(result.message)
    return 0 if result.ok else 1


def _cmd_stop(args: argparse.Namespace) -> int:
    result = _launcher(args).stop(args.name)
    print(result.message)
    return 0 if result.ok else 1


def _cmd_status(args: argparse.Namespace) -> int:
    registry = AgentProcessRegistry(Path(args.registry_dir))
    records = registry.list_all()
    if args.json:
        print(
            json.dumps(
                [{"name": r.name, "pid": r.pid, **r.metadata} for r in records],
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    if not records:
        print("No agents registered.")
        return 0
    for r in records:
        print(
            f"{r.name:25} PID {r.pid:>7}  provider={r.metadata.get('provider', 'claude')}  "
            f"model={r.model or '?'}  started={r.started_at or '?'}"
        )
    return 0


def _cmd_steer(args: argparse.Namespace) -> int:
    control = OperatorControl(_launcher(args).work_dir_for(args.name))
    notes = control.add_note(args.message)
    print(f"Queued ({len(notes)} note(s) pending).")
    return 0


def _cmd_pause(args: argparse.Namespace) -> int:
    control = OperatorControl(_launcher(args).work_dir_for(args.name))
    control.request_pause(args.reason or "Manually paused")
    print("Pause requested.")
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    control = OperatorControl(_launcher(args).work_dir_for(args.name))
    print("Resumed." if control.clear_pause_request() else "No pause was pending.")
    return 0


def _cmd_checkpoint(args: argparse.Namespace) -> int:
    control = OperatorControl(_launcher(args).work_dir_for(args.name))
    if args.clear:
        print("Checkpoint cleared." if control.clear_checkpoint() else "No checkpoint was present.")
        return 0
    if args.message:
        control.acknowledge_checkpoint(args.message)
        print("Checkpoint acknowledged.")
        return 0
    checkpoint = control.read_checkpoint()
    if checkpoint is None:
        print("No checkpoint was acknowledged.")
        return 1
    print(json.dumps(checkpoint, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-launcher")
    parser.add_argument("--version", action="version", version=f"agent-launcher {__version__}")
    parser.add_argument("--registry-dir", default=str(DEFAULT_HOME / "registry"))
    parser.add_argument("--work-root", default=str(DEFAULT_HOME / "work"))
    parser.add_argument("--cli-path", default="")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor")
    doctor.add_argument("--provider", choices=PROVIDERS, default="claude")
    doctor.set_defaults(func=_cmd_doctor)

    p_start = sub.add_parser("start")
    p_start.add_argument("name")
    p_start.add_argument("instructions_file", nargs="?")
    p_start.add_argument("--prompt-file")
    p_start.add_argument("--request", default="")
    p_start.add_argument("--display-name", default=None)
    p_start.add_argument("--provider", choices=PROVIDERS, default="claude")
    p_start.add_argument("--model", default=None)
    p_start.add_argument("--effort", default="")
    p_start.add_argument("--cwd")
    p_start.add_argument("--max-turns", type=int, default=None)
    mode = p_start.add_mutually_exclusive_group()
    mode.add_argument("--full", action="store_true", help="--dangerously-skip-permissions")
    mode.add_argument(
        "--workspace-write",
        action="store_true",
        help="write only inside the work tree (Codex: workspace-write sandbox, no network; "
        "Claude: file tools only, no shell/network; other providers are refused)",
    )
    visibility = p_start.add_mutually_exclusive_group()
    visibility.add_argument("--headless", action="store_true")
    visibility.add_argument("--visible", action="store_false", dest="headless")
    p_start.set_defaults(headless=False)
    p_start.add_argument("--allow-unverified", action="store_true")
    p_start.add_argument(
        "--command-start-timeout",
        type=float,
        default=None,
        help="final native command receipt wait, 0.1..3600s (default: 5s single, 900s chain)",
    )
    p_start.set_defaults(func=_cmd_start)

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("name")
    p_stop.set_defaults(func=_cmd_stop)

    p_status = sub.add_parser("status")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=_cmd_status)

    p_steer = sub.add_parser("steer")
    p_steer.add_argument("name")
    p_steer.add_argument("message")
    p_steer.set_defaults(func=_cmd_steer)

    p_pause = sub.add_parser("pause")
    p_pause.add_argument("name")
    p_pause.add_argument("reason", nargs="?", default="")
    p_pause.set_defaults(func=_cmd_pause)

    p_resume = sub.add_parser("resume")
    p_resume.add_argument("name")
    p_resume.set_defaults(func=_cmd_resume)

    p_checkpoint = sub.add_parser("checkpoint")
    p_checkpoint.add_argument("name")
    p_checkpoint.add_argument("message", nargs="?", default="")
    p_checkpoint.add_argument("--clear", action="store_true")
    p_checkpoint.set_defaults(func=_cmd_checkpoint)

    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ValueError as exc:
        print(f"Invalid agent name: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
