"""Backup folder layout, path keys and the path of newly created databases."""

from __future__ import annotations

import os

import pytest

from autosave.core.layout import (
    BACKUP_DIR_SUFFIX,
    KEY_LENGTH,
    MAX_COMPONENT_BYTES,
    backup_dir_for,
    default_backup_dir,
    new_database_path,
    path_key,
)
from autosave.core.naming import utf8_length


def test_path_key_known_answers():
    # FIPS 180-2, appendix B.1: SHA-256("abc"); and SHA-256 of the empty message.
    assert path_key("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"[:KEY_LENGTH]
    assert path_key("") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"[:KEY_LENGTH]
    assert len(path_key("x" * 10_000)) == KEY_LENGTH
    assert path_key("\ud800") == path_key("\ud800")  # lone surrogates do not raise
    with pytest.raises(TypeError):
        path_key(b"abc")  # type: ignore[arg-type]


def test_default_backup_dir_sits_next_to_the_database(tmp_path):
    database = tmp_path / "sample.exe.bndb"
    assert default_backup_dir(str(database)) == str(tmp_path / ("sample.exe.bndb" + BACKUP_DIR_SUFFIX))
    assert backup_dir_for(str(database)) == default_backup_dir(str(database))
    assert backup_dir_for(str(database), "   ") == default_backup_dir(str(database))
    assert backup_dir_for(str(database), None) == default_backup_dir(str(database))


def test_relative_database_paths_are_made_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert default_backup_dir("db.bndb") == str(tmp_path / "db.bndb.backups")


def test_configured_folder_gets_one_subfolder_per_database(tmp_path):
    shared = tmp_path / "shared"
    first = tmp_path / "a" / "sample.bndb"
    second = tmp_path / "b" / "sample.bndb"
    first_dir = backup_dir_for(str(first), str(shared))
    second_dir = backup_dir_for(str(second), str(shared))
    assert os.path.dirname(first_dir) == str(shared)
    assert first_dir != second_dir
    key = path_key(os.path.normcase(os.path.abspath(str(first))))
    assert os.path.basename(first_dir) == f"sample.bndb-{key}"
    assert backup_dir_for(str(first), str(shared)) == first_dir  # deterministic
    assert backup_dir_for(str(first), f"  {shared}  ") == first_dir  # surrounding blanks ignored


def test_relative_configured_folder_is_relative_to_the_database(tmp_path):
    database = tmp_path / "work" / "sample.bndb"
    folder = backup_dir_for(str(database), "backups")
    assert os.path.dirname(folder) == str(tmp_path / "work" / "backups")
    assert os.path.dirname(backup_dir_for(str(database), os.path.join("..", "elsewhere"))) == str(tmp_path / "elsewhere")


def test_home_folder_is_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    folder = backup_dir_for(str(tmp_path / "db.bndb"), os.path.join("~", "bk"))
    assert os.path.dirname(folder) == str(tmp_path / "bk")


def test_long_names_are_shortened(tmp_path):
    database = tmp_path / ("é" * 150 + ".bndb")
    for folder in (default_backup_dir(str(database)), backup_dir_for(str(database), str(tmp_path / "x"))):
        assert utf8_length(os.path.basename(folder)) <= MAX_COMPONENT_BYTES


def test_long_names_that_differ_only_at_the_end_get_their_own_folders(tmp_path):
    """Shortened alike, they would share a folder and prune each other's backups."""
    first = tmp_path / ("\u6f22" * 69 + "\u4e00.bndb")  # 70 CJK characters: 210 bytes in UTF-8
    second = tmp_path / ("\u6f22" * 69 + "\u4e8c.bndb")
    folders = [default_backup_dir(str(path)) for path in (first, second)]
    assert folders[0] != folders[1]
    for path, folder in zip((first, second), folders):
        name = os.path.basename(folder)
        assert os.path.dirname(folder) == str(tmp_path) and utf8_length(name) <= MAX_COMPONENT_BYTES
        key = path_key(os.path.normcase(os.path.abspath(str(path))))
        assert name.endswith(f"-{key}{BACKUP_DIR_SUFFIX}")
        assert default_backup_dir(str(path)) == folder  # deterministic
    # Names that fit keep exactly "<name>.backups", as before.
    fits = tmp_path / ("x" * (MAX_COMPONENT_BYTES - len(BACKUP_DIR_SUFFIX)))
    assert default_backup_dir(str(fits)) == str(tmp_path / (fits.name + BACKUP_DIR_SUFFIX))
    assert default_backup_dir(str(tmp_path / "\u6f22.bndb")) == str(tmp_path / ("\u6f22.bndb" + BACKUP_DIR_SUFFIX))


@pytest.mark.parametrize("bad", ["", "   ", "a\x00b", "x" * 40000])
def test_bad_database_paths(bad):
    with pytest.raises(ValueError):
        default_backup_dir(bad)
    with pytest.raises(ValueError):
        backup_dir_for(bad, "x")


def test_bad_types():
    with pytest.raises(TypeError):
        default_backup_dir(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        backup_dir_for(b"db.bndb")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        backup_dir_for("db.bndb", 5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        backup_dir_for("db.bndb", "a\x00b")


def test_platform_path_errors_become_value_errors(tmp_path, monkeypatch):
    def broken(path):
        raise OSError("invalid path")

    monkeypatch.setattr(os.path, "abspath", broken)
    with pytest.raises(ValueError, match="not a usable path"):
        default_backup_dir("db.bndb")
    monkeypatch.undo()
    monkeypatch.setattr(os.path, "expanduser", lambda path: (_ for _ in ()).throw(KeyError("no such user")))
    with pytest.raises(ValueError, match="configured is not a usable path"):
        backup_dir_for(str(tmp_path / "db.bndb"), "~nobody/x")


def test_paths_without_a_file_name(tmp_path):
    root = os.path.abspath(os.sep)
    with pytest.raises(ValueError, match="no file name"):
        default_backup_dir(root)
    with pytest.raises(ValueError, match="no file name"):
        backup_dir_for(root, str(tmp_path))


def test_new_database_path(tmp_path):
    binary = tmp_path / "sample.exe"
    binary.write_bytes(b"MZ")
    assert new_database_path(str(binary), os.path.lexists) == str(binary) + ".bndb"
    (tmp_path / "sample.exe.bndb").write_bytes(b"existing")
    assert new_database_path(str(binary), os.path.lexists) is None  # never overwrite
    assert new_database_path(str(tmp_path / "x.bndb"), os.path.lexists) is None  # already a database
    assert new_database_path(str(tmp_path / "X.BNDB"), os.path.lexists) is None


@pytest.mark.parametrize("bad", [None, "", "  ", "a\x00b", 42, b"x", "x" * 40000])
def test_new_database_path_rejects_unusable_input(bad):
    assert new_database_path(bad, os.path.lexists) is None


def test_new_database_path_with_custom_and_failing_checks():
    assert new_database_path("/data/x", exists=lambda path: False) == "/data/x.bndb"
    assert new_database_path("/data/x", exists=lambda path: True) is None

    def broken(path: str) -> bool:
        raise OSError("permission denied")

    assert new_database_path("/data/x", exists=broken) is None


def test_new_database_path_needs_an_existence_check():
    """The core never looks at the file system itself: the caller says what exists."""
    with pytest.raises(TypeError):
        new_database_path("/data/x")  # type: ignore[call-arg]


def test_dangling_links_count_as_existing(tmp_path):
    binary = tmp_path / "sample.exe"
    try:
        os.symlink(str(tmp_path / "missing"), str(tmp_path / "sample.exe.bndb"))
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    assert new_database_path(str(binary), os.path.lexists) is None
