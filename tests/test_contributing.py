import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTRIBUTING = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
PYPROJECT = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")


def test_contributing_local_links_exist():
    targets = re.findall(r"\[[^]]+\]\(([^)]+)\)", CONTRIBUTING)
    local_targets = [
        target for target in targets if "://" not in target and not target.startswith("#")
    ]
    assert local_targets
    for target in local_targets:
        assert (REPO_ROOT / target).is_file(), f"Broken local CONTRIBUTING link: {target}"


def test_contributing_commands_match_project_tooling():
    for command in (
        'python -m pip install -e ".[dev]"',
        "python -m pytest -q",
        "python -m ruff check tests/test_contributing.py",
        "python -m ruff format --check tests/test_contributing.py",
        "git diff --check",
    ):
        assert command in CONTRIBUTING
    assert 'dev = ["pytest>=8", "ruff>=0.12"]' in PYPROJECT


def test_contributing_states_dependency_contract():
    assert (
        "claude-bridge @ git+https://github.com/open201miles/claude-bridge.git"
        "@91963484c955c003e1154ee54e7fbc8cb0124b0b"
    ) in PYPROJECT
    assert "git ls-remote https://github.com/open201miles/claude-bridge.git HEAD" in CONTRIBUTING
    assert "pinned" in CONTRIBUTING.lower()
    assert "Do not put a token in the URL" in CONTRIBUTING


def test_contributing_preserves_scope_and_platform_limits():
    normalized = " ".join(CONTRIBUTING.split())
    for marker in (
        "BACH agent or expert discovery",
        "BACH persona/display-name lookup",
        "BACH `BaseHandler`",
        "BACH-specific generated `CLAUDE.md` content",
        "A pass on Windows does not prove a real POSIX process lifecycle",
    ):
        assert marker in normalized
    assert "README.md" in CONTRIBUTING
    assert "SECURITY.md" in CONTRIBUTING
