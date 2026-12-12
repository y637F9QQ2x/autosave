"""The audited deletion helper: Autosave deletes only files it created itself."""

from __future__ import annotations

import os

import pytest

from autosave.core.errors import RotationError
from autosave.core.naming import TEMP_PREFIX, TEMP_SUFFIX
from autosave.storage.deletion import DeletionRefused, delete_own_file, is_temporary_name


def anything(name: str) -> bool:
    return True


@pytest.mark.parametrize(
    "name, expected",
    [
        (TEMP_PREFIX + "abc" + TEMP_SUFFIX, True),
        (TEMP_PREFIX + "abc" + TEMP_SUFFIX + "-journal", True),
        (TEMP_PREFIX + "abc" + TEMP_SUFFIX + "-wal", True),
        (TEMP_PREFIX + "abc" + TEMP_SUFFIX + "-shm", True),
        (TEMP_PREFIX + TEMP_SUFFIX, False),  # no random part
        (TEMP_PREFIX + "abc" + TEMP_SUFFIX + "-other", False),
        ("abc" + TEMP_SUFFIX, False),
        ("sample.exe.bndb", False),
        ("", False),
        (None, False),
        (42, False),
    ],
)
def test_temporary_names(name, expected):
    assert is_temporary_name(name) is expected


def test_a_file_of_its_own_inside_its_folder_is_deleted(tmp_path):
    own = tmp_path / (TEMP_PREFIX + "x" + TEMP_SUFFIX)
    own.write_bytes(b"x")
    delete_own_file(str(own), str(tmp_path), is_temporary_name)
    assert not own.exists()


def test_a_foreign_name_is_refused(tmp_path):
    foreign = tmp_path / "notes.txt"
    foreign.write_bytes(b"x")
    with pytest.raises(DeletionRefused, match="is not a file Autosave created"):
        delete_own_file(str(foreign), str(tmp_path), is_temporary_name)
    assert foreign.exists()


def test_a_file_outside_the_folder_is_refused(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    elsewhere = tmp_path / "b" / (TEMP_PREFIX + "x" + TEMP_SUFFIX)
    elsewhere.write_bytes(b"x")
    with pytest.raises(DeletionRefused, match="is outside the backup folder"):
        delete_own_file(str(elsewhere), str(tmp_path / "a"), anything)
    nested = tmp_path / "a" / "sub"
    nested.mkdir()
    deeper = nested / (TEMP_PREFIX + "y" + TEMP_SUFFIX)
    deeper.write_bytes(b"x")
    with pytest.raises(DeletionRefused, match="is outside the backup folder"):
        delete_own_file(str(deeper), str(tmp_path / "a"), anything)  # only directly inside
    assert elsewhere.exists() and deeper.exists()


def test_a_link_is_refused_and_its_target_kept(tmp_path):
    target = tmp_path / "precious.bndb"
    target.write_bytes(b"x")
    link = tmp_path / (TEMP_PREFIX + "x" + TEMP_SUFFIX)
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    with pytest.raises(DeletionRefused, match="is a link"):
        delete_own_file(str(link), str(tmp_path), anything)
    assert target.exists() and os.path.islink(str(link))


def test_refusals_are_rotation_errors_and_os_errors_pass_through(tmp_path):
    assert issubclass(DeletionRefused, RotationError)
    with pytest.raises(FileNotFoundError):
        delete_own_file(str(tmp_path / (TEMP_PREFIX + "gone" + TEMP_SUFFIX)), str(tmp_path), is_temporary_name)
    folder = tmp_path / (TEMP_PREFIX + "dir" + TEMP_SUFFIX)
    folder.mkdir()
    with pytest.raises(OSError):  # a folder is never removed
        delete_own_file(str(folder), str(tmp_path), is_temporary_name)
    assert folder.is_dir()


def test_the_name_test_sees_only_the_file_name(tmp_path):
    seen = []
    own = tmp_path / "kept.bndb"
    own.write_bytes(b"x")
    with pytest.raises(DeletionRefused):
        delete_own_file(str(own), str(tmp_path), lambda name: seen.append(name) or False)
    assert seen == ["kept.bndb"] and own.exists()
