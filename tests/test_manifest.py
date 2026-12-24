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
INSTALL_TEXT = "Install via the Extension Manager (Plugins > Manage Extensions)."
# Split so that this file does not contain the phrases itself.
ATTRIBUTION_PHRASES = ("clau" + "de", "anthro" + "pic", "generated " + "with", "ai-" + "generated")
COMMANDS = (
    "Enable for This File", "Disable for This File", "Save and Back Up Now", "Show Status", "Pause All Files",
    "Resume All Files", "Open Backup Folder", "Restore a Backup...",
)
# Claims the README and the Extension Manager text must not make about this plugin.
SUPERIORITY_WORDS = re.compile(
    r"(?i)\b(?:first|only|best)\s+(?:plugin|tool|extension|solution|implementation)\b"
    r"|\bthe best\b|\bbetter than\b|\bsuperior\b|\bunlike\b"
)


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
    assert version == "1.0.5" == __version__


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
    assert all(text == INSTALL_TEXT for text in instructions.values())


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


def test_longdescription_is_what_the_extension_manager_shows(manifest):
    """100+ characters are shown instead of README.md, whose relative links would not work there."""
    long = manifest["longdescription"]
    assert 100 <= len(long) < 4000
    lines = long.split("\n")
    assert "## Features" in lines and "## Usage" in lines
    assert "Plugins > Autosave" in long and "Settings > Autosave" in long
    for command in COMMANDS:
        assert command in long, command
    assert re.findall(r"\]\((?!https://)[^)]*\)", long) == []  # no relative links
    assert "not affiliated with or endorsed by Vector 35" in long
    assert SUPERIORITY_WORDS.findall(long) == []
    assert "Kazuma Matsumoto" not in long


def test_license_matches_license_file(manifest):
    license_info = manifest["license"]
    assert set(license_info) == {"name", "text"}
    assert license_info["name"] == "MIT"
    on_disk = _read("LICENSE").replace("\r\n", "\n")
    assert license_info["text"] == on_disk
    assert on_disk.startswith("MIT License\n\nCopyright (c) 2026 Kazuma Matsumoto\n\nPermission is hereby granted")
    assert on_disk.rstrip("\n").endswith("OTHER DEALINGS IN THE\nSOFTWARE.")


def test_license_file_bytes_match_the_manifest(manifest):
    """Byte for byte: a LICENSE checked out with CRLF line ends must fail here, not on review."""
    with open(os.path.join(ROOT, "LICENSE"), "rb") as handle:
        raw = handle.read()
    assert b"\r" not in raw
    assert raw == manifest["license"]["text"].encode("utf-8")


def test_author_and_minimum_version(manifest):
    assert manifest["author"] == "Kazuma Matsumoto"
    assert manifest["minimumbinaryninjaversion"] == 10601


def test_dependencies_are_empty(manifest):
    assert manifest["dependencies"] == {}
    assert not os.path.exists(os.path.join(ROOT, "requirements.txt"))


def test_manifest_file_encoding():
    raw = _read("plugin.json")
    assert not raw.startswith("\ufeff") and raw.endswith("\n")
    json.loads(raw)


def test_repository_layout():
    for name in ("plugin.json", "LICENSE", "README.md", "__init__.py", ".gitignore", "pyproject.toml"):
        assert os.path.isfile(os.path.join(ROOT, name)), name
    for name in ("__init__.py", "plugin.py", "bn_adapter.py", "core/__init__.py", "core/scheduler.py",
                 "core/retention.py", "storage/__init__.py", "storage/deletion.py", "storage/rotation.py"):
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
    from autosave.plugin import SETTINGS

    flat = " ".join(readme.split())
    for key, properties in SETTINGS:
        assert properties["title"] in flat, key  # log messages and Show Status use the titles
    assert "## Installation" in readme.split("\n")


def test_readme_says_which_settings_come_from_the_user_settings_only():
    from autosave.core.config import USER_SCOPE_KEYS

    readme = " ".join(_read("README.md").split())
    assert "Every setting can also be set" not in readme
    assert "are taken from your user settings only" in readme
    for key in USER_SCOPE_KEYS:
        assert f"`autosave.{key}`" in readme, key


def test_readme_has_no_ai_attribution():
    readme = _read("README.md").lower()
    assert [phrase for phrase in ATTRIBUTION_PHRASES if phrase in readme] == []


def test_readme_credits_prior_art_humbly():
    readme = _read("README.md")
    assert "## Prior art" in readme.split("\n")
    section = readme.split("## Prior art", 1)[1].split("\n## ", 1)[0]
    flat = " ".join(section.split())
    for credited in ("Binary Ninja", "Vector 35", "binaryninja-api#2388", "Binja Snapshot Manager", "d0minik",
                     "AGPL-3.0", "IDA Pro", "Hex-Rays", "SQLite", "D. Richard Hipp", "public domain", "binjahub",
                     "matteyeux", "WTFPL", "MIT"):
        assert credited in flat, credited
    assert "No code from these projects is used; this implementation follows the public" in flat
    assert "not affiliated with or endorsed by" in flat
    assert SUPERIORITY_WORDS.findall(readme) == []


def test_readme_sections_and_license_line():
    lines = _read("README.md").split("\n")
    headings = [line for line in lines if line.startswith("## ")]
    for heading in ("## Installation", "## Usage", "## Settings", "## Limitations", "## Prior art",
                    "## Development", "## License"):
        assert heading in headings, heading
    assert headings.index("## Limitations") < headings.index("## Prior art") < headings.index("## Development")
    assert headings[-1] == "## License"
    readme = _read("README.md")
    assert readme.endswith("\nMIT, see [LICENSE](LICENSE).\n")
    assert "Kazuma Matsumoto" not in readme  # the copyright holder is named in LICENSE only


def test_shipped_text_has_no_personal_paths():
    # Built from pieces so that this file does not match itself.
    patterns = re.compile(r"(?i)([a-z]:[\\/]" + r"users[\\/]|[a-z]:[\\/]" + r"tools[\\/]|/" + "home/|/" + "Users/)")
    shipped = ["README.md", "plugin.json", "pyproject.toml", "__init__.py"]
    for base in ("autosave", "tests"):
        for directory, _, files in os.walk(os.path.join(ROOT, base)):
            shipped += [os.path.relpath(os.path.join(directory, name), ROOT) for name in files if name.endswith(".py")]
    for name in shipped:
        assert patterns.findall(_read(name)) == [], name


def test_gitignore_entries():
    entries = set(_read(".gitignore").split())
    assert {"__pycache__/", "*.pyc", ".pytest_cache/", "*.bndb", "dist/", "*.egg-info/", ".coverage"} <= entries


def test_gitattributes_forces_lf():
    assert _read(".gitattributes").split("\n")[0] == "* text=auto eol=lf"


def test_pytest_configuration():
    text = _read("pyproject.toml")
    assert "[tool.pytest.ini_options]" in text
    assert 'testpaths = ["tests"]' in text
    assert 'addopts = "--import-mode=importlib -q"' in text
    assert "fail_under = 90" in text


def _toml_tables(text: str) -> dict[str, dict[str, str]]:
    """``{table: {key: raw value}}`` of a flat TOML file (``tomllib`` needs Python 3.11).

    Only what pyproject.toml uses here: ``[table]`` headers and one-line
    ``key = value`` pairs; comments and blank lines are skipped, a key set twice
    in one table fails."""
    tables: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        header = re.fullmatch(r"\[([A-Za-z0-9_.-]+)\]", line)
        if header:
            assert header.group(1) not in tables, f"table [{header.group(1)}] appears twice"
            current = tables[header.group(1)] = {}
            continue
        key, sep, value = line.partition("=")
        assert sep and current is not None, f"unexpected line in pyproject.toml: {raw!r}"
        key = key.strip()
        assert key not in current, f"{key} is set twice"
        current[key] = value.split(" #")[0].strip()
    return tables


def test_toml_table_reader():
    tables = _toml_tables('# c\n[a]\nx = 1\n\n[b.c]\ny = "z"  # note\n')
    assert tables == {"a": {"x": "1"}, "b.c": {"y": '"z"'}}
    for broken in ("x = 1\n", "[a]\nx = 1\nx = 2\n", "[a]\n[a]\n", "[a]\njunk\n"):
        with pytest.raises(AssertionError):
            _toml_tables(broken)


def test_pyproject_tables_hold_the_exact_tool_settings():
    tables = _toml_tables(_read("pyproject.toml"))
    assert set(tables) == {"tool.pytest.ini_options", "tool.coverage.run", "tool.coverage.report"}
    assert "project" not in tables  # not an installable distribution
    assert tables["tool.pytest.ini_options"] == {
        "testpaths": '["tests"]',
        "addopts": '"--import-mode=importlib -q"',
    }
    assert tables["tool.coverage.run"] == {"source": '["autosave"]', "branch": "true"}
    report = tables["tool.coverage.report"]
    assert report["include"] == '["autosave/core/*", "autosave/storage/*"]'
    assert report["fail_under"] == "90"
    assert report["show_missing"] == "true"
    assert _read("pyproject.toml").splitlines()[0] == (
        "# Autosave is a Binary Ninja plugin, not an installable Python distribution."
    )


def test_gitattributes_has_no_line_that_undoes_lf():
    lines = [line.strip() for line in _read(".gitattributes").splitlines()]
    assert "\r" not in _read(".gitattributes")
    assert lines[0] == "* text=auto eol=lf"
    for line in lines[1:]:
        if not line or line.startswith("#"):
            continue
        attributes = line.split()[1:]
        for attribute in attributes:
            assert not _undoes_lf(attribute), line


def _undoes_lf(attribute):
    """Whether a .gitattributes attribute can stop text files from being stored
    and checked out with LF (``crlf`` is git's legacy spelling of ``text``)."""
    if attribute in ("-text", "binary", "text=false", "!text", "-eol", "!eol", "-crlf", "crlf", "!crlf"):
        return True
    if attribute.startswith("eol="):
        return attribute != "eol=lf"
    if attribute.startswith("crlf="):
        return attribute != "crlf=input"
    return False


@pytest.mark.parametrize(
    "attribute",
    ["-text", "binary", "text=false", "!text", "eol=crlf", "eol=native", "-eol", "!eol",
     "-crlf", "crlf", "!crlf", "crlf=true"],
)
def test_gitattributes_check_rejects_every_spelling_that_undoes_lf(attribute):
    assert _undoes_lf(attribute)


@pytest.mark.parametrize("attribute", ["text", "text=auto", "eol=lf", "crlf=input", "linguist-generated", "diff=python"])
def test_gitattributes_check_accepts_lf_keeping_attributes(attribute):
    assert not _undoes_lf(attribute)


def test_ci_runs_the_full_matrix_and_release_uses_the_vector35_action():
    ci = _read(os.path.join(".github", "workflows", "ci.yml"))
    for needle in ("ubuntu-latest", "windows-latest", '"3.10"', '"3.11"', '"3.12"', '"3.13"',
                   "coverage run", "coverage report"):
        assert needle in ci, needle
    assert "macos" not in ci.lower()  # the matrix is ubuntu and windows only
    assert "Vector35/plugin_actions@v1" in _read(os.path.join(".github", "workflows", "release.yml"))


def test_readme_names_only_the_ci_platforms_that_run():
    readme = " ".join(_read("README.md").split())
    claims = re.findall(r"CI runs the suite on (.*?)\.(?:\s|$)", readme)
    assert claims == ["Linux and Windows with Python 3.10 through 3.13"]
    assert "macos" not in claims[0].lower()
    assert "`AUTOSAVE_PERF`" in readme  # the opt-in time budgets are documented


def test_readme_states_the_lock_limits_the_code_uses():
    from autosave.storage.sqlite_backup import LOCK_TIMEOUT, MAX_RESTARTS

    readme = " ".join(_read("README.md").split())
    assert f"waits about {LOCK_TIMEOUT:.0f} seconds at most" in readme
    assert f"start over more than {MAX_RESTARTS} times" in readme
