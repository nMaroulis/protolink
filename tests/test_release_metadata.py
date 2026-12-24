"""Keep package metadata, lockfiles and the changelog on one release."""

import json
import re
import tomllib
from pathlib import Path

from protolink import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_release_versions_match() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    docs = json.loads((ROOT / "docs/package.json").read_text(encoding="utf-8"))
    docs_lock = json.loads((ROOT / "docs/package-lock.json").read_text(encoding="utf-8"))

    assert project["project"]["version"] == __version__
    assert docs["version"] == docs_lock["version"] == docs_lock["packages"][""]["version"] == __version__
    changelog = (ROOT / "docs/content/changelog.md").read_text(encoding="utf-8")
    assert re.search(rf"^## \[{re.escape(__version__)}\] - .+$", changelog, re.MULTILINE)


def test_tool_versions_match_test_extra_and_precommit() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for tool, group in (("ruff", "lint"), ("ty", "typing")):
        requirements = project["dependency-groups"][group]
        pin = next(requirement for requirement in requirements if requirement.startswith(f"{tool}=="))
        assert pin in project["project"]["optional-dependencies"]["test"]
        if tool == "ruff":
            version = pin.removeprefix("ruff==")
            assert f"rev: v{version}" in (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
