"""plugin.json and the repository files must satisfy the Binary Ninja extension rules."""

from __future__ import annotations

import json
import os
import re

import pytest

from autosave import __version__

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

REQUIRED = {
    "pluginmetadataversion": int,
    "name": str,
    "type": list,
    "api": list,
    "description": str,
    "longdescription": str,
    "license": dict,
    "platforms": list,
    "installinstructions": dict,
    "dependencies": dict,
    "version": str,
    "author": str,
    "minimumbinaryninjaversion": int,
}
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
ALLOWED_TYPES = {"core", "ui", "architecture", "binaryview", "helper", "sync"}
FORBIDDEN_NAME_WORDS = ("binary ninja", "binja", "plugin", "extension")
PLATFORMS = ["Darwin", "Linux", "Windows"]


@pytest.fixture(scope="module")
def manifest() -> dict:
    with open(os.path.join(ROOT, "plugin.json"), encoding="utf-8") as handle:
        return json.load(handle)


def _read(name: str) -> str:
    with open(os.path.join(ROOT, name), encoding="utf-8", newline="") as handle:
        return handle.read()


def test_required_keys_and_types(manifest):
    for key, kind in REQUIRED.items():
        assert key in manifest, f"missing key {key}"
        value = manifest[key]
        assert isinstance(value, kind) and not isinstance(value, bool), f"{key} has type {type(value).__name__}"
    assert set(manifest) == set(REQUIRED), "unexpected keys in plugin.json"


def test_metadata_version(manifest):
    assert manifest["pluginmetadataversion"] == 2


def test_version(manifest):
    version = manifest["version"]
    assert VERSION_RE.fullmatch(version)
    assert version == "1.0.0" == __version__


def test_types(manifest):
    types = manifest["type"]
    assert types and set(types) <= ALLOWED_TYPES
    assert len(types) == len(set(types)) and all(isinstance(item, str) for item in types)
    assert types == ["helper"]


def test_api(manifest):
    assert manifest["api"] == ["python3"]


def test_platforms_and_install_instructions(manifest):
    assert manifest["platforms"] == PLATFORMS
    instructions = manifest["installinstructions"]
    assert sorted(instructions) == PLATFORMS
    assert all(isinstance(text, str) and text.strip() for text in instructions.values())


def test_name(manifest):
    name = manifest["name"]
    assert 1 <= len(name) <= 64 and name.strip() == name
    lowered = name.lower()
    for word in FORBIDDEN_NAME_WORDS:
        assert word not in lowered, f"name must not contain {word!r}"
    assert name == "Autosave"


def test_descriptions(manifest):
    description = manifest["description"]
    assert 0 < len(description) <= 50 and "\n" not in description
    assert description == "Periodic database autosave with rolling backups"
    assert manifest["longdescription"] == ""  # the Extension Manager then shows README.md


def test_license_matches_license_file(manifest):
    license_info = manifest["license"]
    assert set(license_info) == {"name", "text"}
    assert license_info["name"] == "MIT"
    on_disk = _read("LICENSE").replace("\r\n", "\n")
    assert license_info["text"] == on_disk
    assert on_disk.startswith("MIT License\n\nCopyright (c) 2026 Kazuma Matsumoto\n\nPermission is hereby granted")
    assert on_disk.rstrip("\n").endswith("OTHER DEALINGS IN THE\nSOFTWARE.")


def test_author_and_minimum_version(manifest):
    assert manifest["author"] == "Kazuma Matsumoto"
    assert manifest["minimumbinaryninjaversion"] == 10601


def test_dependencies_are_empty(manifest):
    assert manifest["dependencies"] == {}
    assert not os.path.exists(os.path.join(ROOT, "requirements.txt"))


def test_manifest_file_encoding():
    raw = _read("plugin.json")
    assert not raw.startswith("﻿") and raw.endswith("\n")
    json.loads(raw)


def test_repository_layout():
    for name in ("plugin.json", "LICENSE", "README.md", "__init__.py", ".gitignore", "pyproject.toml"):
        assert os.path.isfile(os.path.join(ROOT, name)), name
    for name in ("__init__.py", "plugin.py", "bn_adapter.py", "core/__init__.py", "core/scheduler.py",
                 "core/retention.py", "core/rotation.py"):
        assert os.path.isfile(os.path.join(ROOT, "autosave", name)), name
    assert os.path.isfile(os.path.join(ROOT, "tests", "fake_binaryninja", "binaryninja", "__init__.py"))


def test_readme_images_use_absolute_urls():
    readme = _read("README.md")
    for target in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", readme):
        assert target.startswith("https://"), target


def test_readme_mentions_every_command_and_setting():
    readme = _read("README.md")
    for command in ("Enable for This File", "Disable for This File", "Save and Back Up Now", "Show Status"):
        assert command in readme
    from autosave.core.config import SETTING_FIELDS

    for item in SETTING_FIELDS:
        assert f"autosave.{item.key}" in readme, item.key


def test_gitignore_entries():
    entries = set(_read(".gitignore").split())
    assert {"__pycache__/", "*.pyc", ".pytest_cache/", "*.bndb", "dist/", "*.egg-info/", ".coverage"} <= entries


def test_pytest_configuration():
    text = _read("pyproject.toml")
    assert "[tool.pytest.ini_options]" in text
    assert 'testpaths = ["tests"]' in text
    assert 'addopts = "--import-mode=importlib -q"' in text


def test_readme_states_the_lock_limits_the_code_uses():
    from autosave.core.sqlite_backup import LOCK_TIMEOUT, MAX_RESTARTS

    readme = " ".join(_read("README.md").split())
    assert f"waits about {LOCK_TIMEOUT:.0f} seconds at most" in readme
    assert f"start over more than {MAX_RESTARTS} times" in readme
