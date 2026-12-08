"""Contract tests for PEP 621 metadata, version consistency, and module integrity."""

from __future__ import annotations

import re
from pathlib import Path

import agent_launcher

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
README_PATH = REPO_ROOT / "README.md"
README_DE_PATH = REPO_ROOT / "README_de.md"


def _read_pyproject() -> str:
    return PYPROJECT_PATH.read_text(encoding="utf-8")


def test_pep621_metadata_fields():
    content = _read_pyproject()
    assert 'name = "agent-launcher"' in content
    assert 'requires-python = ">=3.10"' in content
    assert 'license = "MIT"' in content
    assert "[project.urls]" in content
    assert 'Homepage = "https://github.com/open201miles/agent-launcher"' in content
    assert 'Repository = "https://github.com/open201miles/agent-launcher.git"' in content
    assert 'Issues = "https://github.com/open201miles/agent-launcher/issues"' in content
    assert (
        'Changelog = "https://github.com/open201miles/agent-launcher/blob/main/CHANGELOG.md"'
        in content
    )
    assert "keywords = [" in content


def test_version_parity_across_manifests():
    content = _read_pyproject()
    match = re.search(r'version\s*=\s*"([^"]+)"', content)
    assert match is not None, "pyproject.toml must define project version"
    pyproject_version = match.group(1)

    assert agent_launcher.__version__ == pyproject_version
    assert (REPO_ROOT / "SKILL.md").is_file(), "SKILL.md must exist"
    assert (REPO_ROOT / "llm.txt").is_file(), "llm.txt must exist"


def test_module_public_api_exports():
    assert hasattr(agent_launcher, "__all__")
    assert isinstance(agent_launcher.__all__, list)
    for symbol in agent_launcher.__all__:
        assert hasattr(agent_launcher, symbol), (
            f"Exported symbol {symbol} missing in agent_launcher"
        )


def test_providers_contract_consistency():
    from agent_launcher.providers import INSTRUCTION_FILES, PROVIDERS

    expected_providers = {"claude", "codex", "agy", "kimi"}
    assert set(PROVIDERS) == expected_providers
    for provider in expected_providers:
        assert provider in INSTRUCTION_FILES
        filename = INSTRUCTION_FILES[provider]
        assert filename in {"CLAUDE.md", "AGENTS.md", "GEMINI.md"}


def test_readme_crosslinks_and_license_references():
    readme_en = README_PATH.read_text(encoding="utf-8")
    readme_de = README_DE_PATH.read_text(encoding="utf-8")

    assert "README_de.md" in readme_en
    assert "README.md" in readme_de
    assert "LICENSE" in readme_en
    assert "LICENSE" in readme_de


def test_pep561_py_typed_present():
    py_typed = REPO_ROOT / "agent_launcher" / "py.typed"
    assert py_typed.is_file(), "agent_launcher/py.typed must exist for PEP 561"


def test_license_files_and_level1_sbom_inventory():
    notice = REPO_ROOT / "NOTICE"
    tpl_md = REPO_ROOT / "THIRD_PARTY_LICENSES.md"
    tpl_txt = REPO_ROOT / "THIRD_PARTY_LICENSES.txt"
    sec_md = REPO_ROOT / "SECURITY.md"

    assert notice.is_file(), "NOTICE file must exist"
    assert tpl_md.is_file(), "THIRD_PARTY_LICENSES.md must exist"
    assert tpl_txt.is_file(), "THIRD_PARTY_LICENSES.txt must exist"
    assert sec_md.is_file(), "SECURITY.md must exist"

    tpl_text = tpl_md.read_text(encoding="utf-8")
    assert "psutil" in tpl_text
    assert "filelock" in tpl_text
    assert "claude-bridge" in tpl_text
    assert "INV-LOCAL-01" in tpl_text
    assert "INV-SLA-10" in tpl_text

    sec_text = sec_md.read_text(encoding="utf-8")
    assert "INV-SLA-10" in sec_text
    assert "48 hours" in sec_text
    assert "30 calendar days" in sec_text


def test_pep639_license_files_in_pyproject():
    content = _read_pyproject()
    assert 'license-files = ["LICENSE", "NOTICE", "THIRD_PARTY_LICENSES.md", "THIRD_PARTY_LICENSES.txt"]' in content
    assert '"Third-Party Licenses"' in content
    assert 'agent_launcher = ["py.typed"]' in content

