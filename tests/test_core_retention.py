"""Retention: the newest backups are kept within the count and size limits."""

from __future__ import annotations

import math

import pytest

from autosave.core import retention
from autosave.core.retention import BackupInfo, RetentionPlan, RetentionPolicy

MIB = 1024 * 1024


def backups(*sizes: int, start: float = 1000.0) -> list[BackupInfo]:
    """Backups b0 (oldest) .. bN (newest), one second apart."""
    return [BackupInfo(f"/b/b{index}", size, start + index) for index, size in enumerate(sizes)]


def test_defaults():
    policy = RetentionPolicy()
    assert policy.max_count == 10
    assert policy.max_total_bytes == 500 * MIB


def test_oldest_are_deleted_first_by_count():
    items = backups(*([1] * 15))
    assert RetentionPolicy(max_count=10).apply(items) == [f"/b/b{index}" for index in range(5)]
    plan = RetentionPolicy(max_count=3).plan(items)
    assert [b.path for b in plan.keep] == ["/b/b14", "/b/b13", "/b/b12"]  # newest first
    assert [b.path for b in plan.delete] == [f"/b/b{index}" for index in range(12)]  # oldest first


def test_size_limit_is_respected():
    items = backups(4, 4, 4, 4, 4)
    plan = RetentionPolicy(max_count=None, max_total_bytes=10).plan(items)
    assert [b.path for b in plan.keep] == ["/b/b4", "/b/b3"]
    assert plan.kept_bytes == 8 <= 10
    assert [b.path for b in plan.delete] == ["/b/b0", "/b/b1", "/b/b2"]


def test_exact_fit_is_kept():
    plan = RetentionPolicy(max_count=None, max_total_bytes=12).plan(backups(4, 4, 4))
    assert plan.kept_bytes == 12 and not plan.delete


def test_no_gaps_once_a_backup_does_not_fit():
    # b1 is too big to fit after b2; the small b0 is older and goes as well.
    items = backups(1, 100, 5)
    plan = RetentionPolicy(max_count=None, max_total_bytes=10).plan(items)
    assert [b.path for b in plan.keep] == ["/b/b2"]
    assert [b.path for b in plan.delete] == ["/b/b0", "/b/b1"]


def test_both_limits_apply_together():
    items = backups(*([2 * MIB] * 8))
    assert len(RetentionPolicy(max_count=5, max_total_bytes=100 * MIB).plan(items).keep) == 5
    assert len(RetentionPolicy(max_count=5, max_total_bytes=7 * MIB).plan(items).keep) == 3


def test_no_limits_keep_everything():
    items = backups(*([10**12] * 50))
    assert RetentionPolicy(max_count=None, max_total_bytes=None).apply(items) == []


def test_zero_limits():
    items = backups(0, 5, 0)
    assert RetentionPolicy(max_count=0, max_total_bytes=None).apply(items) == ["/b/b0", "/b/b1", "/b/b2"]
    # A zero size limit keeps only empty files, newest first, until something does not fit.
    assert RetentionPolicy(max_count=None, max_total_bytes=0).apply(items) == ["/b/b0", "/b/b1"]


def test_empty_input():
    plan = RetentionPolicy().plan([])
    assert plan == RetentionPlan(keep=(), delete=())
    assert plan.kept_bytes == 0


def test_protected_backups_are_never_deleted_but_count():
    items = backups(4, 4, 4, 4)
    plan = RetentionPolicy(max_count=2, max_total_bytes=None).plan(items, protect=["/b/b0"])
    assert {b.path for b in plan.keep} == {"/b/b0", "/b/b3"}
    assert [b.path for b in plan.delete] == ["/b/b1", "/b/b2"]
    # Even beyond every limit.
    plan = RetentionPolicy(max_count=0, max_total_bytes=0).plan(items, protect=("/b/b1", "/b/unknown"))
    assert [b.path for b in plan.keep] == ["/b/b1"]
    # A single path may be given as a string; non-strings are ignored.
    assert RetentionPolicy(max_count=0).apply(items, protect="/b/b2") == ["/b/b0", "/b/b1", "/b/b3"]
    assert RetentionPolicy(max_count=0).apply(items, protect=[None, 3]) == ["/b/b0", "/b/b1", "/b/b2", "/b/b3"]


def test_order_of_the_input_does_not_matter():
    items = backups(3, 1, 4, 1, 5, 9, 2, 6)
    policy = RetentionPolicy(max_count=4, max_total_bytes=20)
    expected = policy.plan(items)
    assert policy.plan(list(reversed(items))) == expected
    assert policy.plan(items[3:] + items[:3]) == expected


def test_ties_are_broken_by_path():
    items = [BackupInfo("/b/z", 1, 5.0), BackupInfo("/b/a", 1, 5.0), BackupInfo("/b/m", 1, 5.0)]
    assert RetentionPolicy(max_count=1).apply(items) == ["/b/a", "/b/m"]


def test_duplicates_count_once():
    items = [BackupInfo("/b/x", 4, 1.0), BackupInfo("/b/x", 6, 2.0), BackupInfo("/b/y", 4, 3.0)]
    plan = RetentionPolicy(max_count=None, max_total_bytes=10).plan(items)
    assert [b.path for b in plan.keep] == ["/b/y", "/b/x"]
    assert plan.kept_bytes == 10
    assert plan.keep[1] == BackupInfo("/b/x", 6, 2.0)  # the newest description wins


def test_backup_info_validation_and_normalization():
    info = BackupInfo("/b/x", 3, 7)
    assert info.timestamp == 7.0 and isinstance(info.timestamp, float)
    with pytest.raises(TypeError):
        BackupInfo(None, 1, 1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        BackupInfo("", 1, 1.0)
    with pytest.raises(ValueError):
        BackupInfo("a\x00b", 1, 1.0)
    with pytest.raises(TypeError):
        BackupInfo("/b/x", True, 1.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        BackupInfo("/b/x", 1.5, 1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        BackupInfo("/b/x", -1, 1.0)
    with pytest.raises(ValueError):
        BackupInfo("/b/x", 2**63, 1.0)
    with pytest.raises(TypeError):
        BackupInfo("/b/x", 1, "1")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        BackupInfo("/b/x", 1, False)  # type: ignore[arg-type]
    for bad in (math.nan, math.inf, -math.inf, 10**400):
        with pytest.raises(ValueError):
            BackupInfo("/b/x", 1, bad)


def test_policy_validation():
    for value in (-1, retention.MAX_BACKUPS + 1):
        with pytest.raises(ValueError):
            RetentionPolicy(max_count=value)
    for value in (1.0, True, "3"):
        with pytest.raises(TypeError):
            RetentionPolicy(max_count=value)  # type: ignore[arg-type]
    for value in (-1, 2**63):
        with pytest.raises(ValueError):
            RetentionPolicy(max_total_bytes=value)
    with pytest.raises(TypeError):
        RetentionPolicy(max_total_bytes=1.5)  # type: ignore[arg-type]


def test_plan_rejects_foreign_objects_and_huge_inputs(monkeypatch):
    with pytest.raises(TypeError):
        RetentionPolicy().plan([("/b/x", 1, 1.0)])  # type: ignore[list-item]
    monkeypatch.setattr(retention, "MAX_BACKUPS", 5)
    with pytest.raises(ValueError, match="more than 5"):
        RetentionPolicy(max_count=1).plan(backups(*([1] * 6)))
    RetentionPolicy(max_count=1).plan(backups(*([1] * 5)))


def test_generators_are_accepted():
    items = backups(1, 1, 1)
    assert RetentionPolicy(max_count=1).apply(item for item in items) == ["/b/b0", "/b/b1"]
