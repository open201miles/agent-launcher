"""Isolated POSIX process-host smoke without installing external module dependencies.

Run from a copied fixture tree containing agent_launcher/process.py and
tests/test_process.py. This tests only the process primitive, not the full
agent-launcher package, external claude-bridge dependency or host runtime.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import types

import pytest


root = Path(__file__).resolve().parents[1]
source = root / "agent_launcher" / "process.py"
package = types.ModuleType("agent_launcher")
package.__path__ = [str(source.parent)]
sys.modules["agent_launcher"] = package
spec = importlib.util.spec_from_file_location("agent_launcher.process", source)
assert spec is not None and spec.loader is not None
process = importlib.util.module_from_spec(spec)
sys.modules["agent_launcher.process"] = process
spec.loader.exec_module(process)

selector = (
    "workdir_marker_writer or workdir_writer_cannot_replace or "
    "failed_parent_frame or unix_birth_failure or parent_frame_write_is_bounded"
)
raise SystemExit(pytest.main(["-q", str(root / "tests" / "test_process.py"), "-k", selector]))
