# SPDX-License-Identifier: MIT
"""
OperatorControl -- cooperative, file-based control of a running agent.

Generalized from the steer/pause/resume/checkpoint machinery in BACH's
``agent_launcher.py``. The idea: a long-running, autonomous CLI agent
cannot be safely interrupted mid-task the way a request/response API call
can -- but it *can* be asked, out of band, to check a small set of files at
its own safe checkpoints (after a tool call, before a status update,
before finishing) and act on what it finds there:

- **Steering notes**: short messages queued for the agent to read next.
  Injected into the initial instructions if queued before start; appended
  to a human-readable Markdown file the agent is told to poll while running.
- **Pause requests**: a cooperative "please stop at your next safe point"
  signal -- the agent decides when it's actually safe, this module does
  not (and cannot) forcibly suspend the process.
- **Checkpoints**: the agent's own acknowledgement that it has seen the
  current operator state up to a point in time.

Entirely file-based, no BACH dependency; the caller supplies a per-agent
working directory (in BACH: the agent's ``agent_<name>`` temp folder).
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Optional


class OperatorControl:
    """Cooperative control channel for one agent's working directory."""

    def __init__(self, agent_dir: Path):
        self.agent_dir = Path(agent_dir)

    # ---------- paths ----------

    @property
    def notes_path(self) -> Path:
        return self.agent_dir / "operator_notes.json"

    @property
    def notes_markdown_path(self) -> Path:
        return self.agent_dir / "OPERATOR_NOTES.md"

    @property
    def pause_path(self) -> Path:
        return self.agent_dir / "operator_pause.json"

    @property
    def checkpoint_path(self) -> Path:
        return self.agent_dir / "operator_checkpoint.json"

    # ---------- steering notes ----------

    def read_notes(self) -> list:
        if not self.notes_path.exists():
            return []
        try:
            payload = json.loads(self.notes_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if isinstance(payload, list):
            return [n for n in payload if isinstance(n, dict) and n.get("message")]
        return []

    def add_note(self, message: str) -> list:
        """Queues a steering note. Returns the updated note list."""
        notes = self.read_notes()
        notes.append({"message": message, "requested_at": datetime.now().isoformat()})
        self._write_notes(notes)
        return notes

    def clear_notes(self) -> int:
        """Removes all queued notes. Returns how many were cleared."""
        count = len(self.read_notes())
        self.notes_path.unlink(missing_ok=True)
        self._refresh_markdown([])
        return count

    def _write_notes(self, notes: list) -> None:
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.notes_path.write_text(
            json.dumps(notes, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        self._refresh_markdown(notes)

    # ---------- pause / resume ----------

    def read_pause_request(self) -> Optional[dict]:
        if not self.pause_path.exists():
            return None
        try:
            payload = json.loads(self.pause_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) and payload.get("reason") else None

    def request_pause(self, reason: str) -> None:
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.pause_path.write_text(
            json.dumps({"reason": reason, "requested_at": datetime.now().isoformat()},
                       indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        self._refresh_markdown(self.read_notes())

    def clear_pause_request(self) -> bool:
        existed = self.pause_path.exists()
        self.pause_path.unlink(missing_ok=True)
        self._refresh_markdown(self.read_notes())
        return existed

    # ---------- checkpoints ----------

    def read_checkpoint(self) -> Optional[dict]:
        if not self.checkpoint_path.exists():
            return None
        try:
            payload = json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if isinstance(payload, dict) and payload.get("acknowledged_at"):
            payload.setdefault("message", "Safe checkpoint reached.")
            return payload
        return None

    def acknowledge_checkpoint(self, message: str = "Safe checkpoint reached.") -> None:
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoint_path.write_text(
            json.dumps({"message": message, "acknowledged_at": datetime.now().isoformat()},
                       indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        self._refresh_markdown(self.read_notes())

    def clear_checkpoint(self) -> bool:
        existed = self.checkpoint_path.exists()
        self.checkpoint_path.unlink(missing_ok=True)
        self._refresh_markdown(self.read_notes())
        return existed

    # ---------- rendering ----------

    def render_startup_block(self) -> str:
        """Text block to inject into an agent's initial instructions,
        pointing it at the control files and any already-queued notes."""
        notes = self.read_notes()
        lines = [
            "\n## Operator Notes",
            (
                f"Check the file `{self.notes_markdown_path.name}` in the current working "
                "directory regularly at safe checkpoints -- especially after larger tool "
                "rounds, before status updates, and before finishing. It may also contain "
                "cooperative pause requests."
            ),
        ]
        if notes:
            lines.append("")
            lines.append("These notes were already queued before this start and apply immediately:")
            for note in notes:
                lines.append(f"- [{note.get('requested_at', 'no timestamp')}] {note['message']}")
        else:
            lines.append("")
            lines.append("No notes are currently queued.")
        lines.append("")
        return "\n".join(lines) + "\n"

    def _refresh_markdown(self, notes: list) -> None:
        pause = self.read_pause_request()
        checkpoint = self.read_checkpoint()

        if not notes and not pause and not checkpoint:
            self.notes_markdown_path.unlink(missing_ok=True)
            return

        lines = ["# Operator Notes", ""]
        if checkpoint:
            lines += [
                "## Last Checkpoint",
                "",
                f"- [{checkpoint.get('acknowledged_at', 'no timestamp')}] {checkpoint['message']}",
                "This confirms the agent has seen the operator state up to this checkpoint.",
                "",
            ]
        if pause:
            lines += [
                "## Pause Request",
                "",
                f"- [{pause.get('requested_at', 'no timestamp')}] {pause['reason']}",
                "Please stop at your next safe checkpoint, save a short summary of the "
                "current state, and wait to be resumed.",
                "",
            ]
        lines += ["## Steering Notes", "", "These notes apply to this agent session.", ""]
        if notes:
            for note in notes:
                lines.append(f"- [{note.get('requested_at', 'no timestamp')}] {note['message']}")
        else:
            lines.append("- No steering notes queued.")
        lines.append("")

        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.notes_markdown_path.write_text("\n".join(lines), encoding="utf-8")
