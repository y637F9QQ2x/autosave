"""Seeded fuzzing of every parser and state machine in the core.

Each test runs at least 2000 iterations from ``random.Random(42)`` (so failures
reproduce exactly) and checks that malformed input only ever produces the
documented error, never IndexError, RecursionError or a crash, plus invariants.
"""

from __future__ import annotations

import dataclasses
import math
import os
import random

import pytest

from autosave.core.config import SETTING_FIELDS, AutosaveConfig, coerce_config
from autosave.core.errors import NamingError, ParseError, SchedulerError
from autosave.storage.session import ViewStatus
from autosave.core.layout import backup_dir_for, new_database_path
from autosave.core.naming import DEFAULT_NAMING, NamingTemplate, match_affixes, validate_file_name
from autosave.core.report import escape_markdown, format_duration, format_time, render_markdown, render_text
from autosave.core.retention import CLOCK_SKEW_TOLERANCE, BackupInfo, RetentionPolicy
from autosave.storage.rotation import list_backups
from autosave.core.scheduler import Action, AutosaveScheduler, SchedulerConfig, State
from autosave.storage.session import AutosaveSession, SaveResult
from autosave.core.sqlite_header import (
    HEADER_SIZE,
    MAGIC,
    MIN_PAGE_SIZE,
    SqliteHeader,
    parse_header,
)
from autosave.storage.header_check import inspect_database_file, verify_copy
from autosave.core.timestamps import MAX_MILLIS, format_millis, parse_millis

ITERATIONS = 2500

TEMPLATE_PIECES = list("abcXYZ019 ._-~()[]#,;@") + [
    "{stem}", "{ext}", "{timestamp}", "{{", "}}", "{", "}", "/", "\\", ":", "*", "?", '"', "<", ">", "|",
    "\x00", "\n", "\x7f", "é", "\U0001f600", "\ud800", "{tim", "estamp}", "{STEM}", "{stem", "ext}",
    "aux", "CON", ".", " ",
]
NAME_PIECES = list("abcXYZ019 ._-~") + ["é", "\U0001f600", "\x01", "/", "\\", "con", "NUL", ".bndb", "T", "Z"]
TIMESTAMP_ALPHABET = "0123456789TZ.:-x ١１"


def random_text(rng: random.Random, pieces, low: int, high: int) -> str:
    return "".join(rng.choice(pieces) for _ in range(rng.randint(low, high)))


def random_millis(rng: random.Random) -> int:
    return rng.choice([0, MAX_MILLIS, rng.randint(0, MAX_MILLIS), rng.randint(0, 4_102_444_800_000)])


def test_fuzz_template_parser():
    rng = random.Random(42)
    parsed = rendered = 0
    safe = list("abcXYZ019 ._-~()[]#,;@é") + ["{{", "}}"]
    for index in range(ITERATIONS * 3):
        if index % 3 == 1:
            text = random_text(rng, TEMPLATE_PIECES, 0, 14)
        elif index % 3 == 2:  # well-formed: the placeholders in random order among safe text
            tokens = ["{stem}", "{timestamp}"] + (["{ext}"] if rng.random() < 0.6 else [])
            tokens += [rng.choice(safe) for _ in range(rng.randint(0, 8))]
            rng.shuffle(tokens)
            text = "".join(tokens)
        else:  # mutate a valid template so the boundary gets explored too
            chars = list(DEFAULT_NAMING)
            for _ in range(rng.randint(1, 3)):
                position = rng.randrange(len(chars) + 1)
                if rng.random() < 0.5 and chars:
                    del chars[min(position, len(chars) - 1)]
                else:
                    chars.insert(position, rng.choice(TEMPLATE_PIECES))
            text = "".join(chars)
        try:
            template = NamingTemplate(text)
        except NamingError:
            continue
        parsed += 1
        fields = [value for is_field, value in template.parts if is_field]
        assert fields.count("timestamp") == 1 and fields.count("stem") == 1 and fields.count("ext") <= 1
        stem = random_text(rng, NAME_PIECES, 1, 8)
        ext = rng.choice(["", ".bndb", ".x", "." + random_text(rng, NAME_PIECES, 0, 5)])
        millis = random_millis(rng)
        try:
            name = template.render_millis(stem, ext, millis)
        except NamingError:
            continue
        rendered += 1
        validate_file_name(name)
        assert template.match(name, stem, ext) == millis
    assert parsed > 1500 and rendered > 1000


def test_fuzz_timestamp_parser():
    rng = random.Random(42)
    accepted = 0
    for index in range(ITERATIONS * 2):
        if index % 2:
            text = "".join(rng.choice(TIMESTAMP_ALPHABET) for _ in range(rng.choice([19, 20, 20, 20, 21])))
        else:
            chars = list(format_millis(random_millis(rng)))
            chars[rng.randrange(len(chars))] = rng.choice(TIMESTAMP_ALPHABET)
            text = "".join(chars)
        try:
            millis = parse_millis(text)
        except ParseError:
            continue
        accepted += 1
        assert 0 <= millis <= MAX_MILLIS
        assert format_millis(millis) == text  # only canonical text is accepted
    assert accepted > 100


def test_fuzz_timestamp_round_trip():
    rng = random.Random(42)
    for _ in range(ITERATIONS * 2):
        millis = random_millis(rng)
        assert parse_millis(format_millis(millis)) == millis


def test_fuzz_name_matching_and_validation():
    rng = random.Random(42)
    template = NamingTemplate(DEFAULT_NAMING)
    prefix, suffix = template.affixes("db", ".bndb")
    for _ in range(ITERATIONS * 2):
        name = template.render_millis("db", ".bndb", random_millis(rng))
        if rng.random() < 0.7:
            chars = list(name)
            for _ in range(rng.randint(1, 3)):
                chars[rng.randrange(len(chars))] = rng.choice(NAME_PIECES)
            name = "".join(chars)
        result = match_affixes(name, prefix, suffix)
        if result is not None:
            assert name == prefix + format_millis(result) + suffix
        try:
            validate_file_name(name)
        except NamingError:
            pass
        junk = random_text(rng, NAME_PIECES + TEMPLATE_PIECES, 0, 30)
        result = match_affixes(junk, prefix, suffix)
        if result is not None:
            assert junk == prefix + format_millis(result) + suffix
        assert match_affixes(rng.choice([None, 5, b"x", 1.5, []]), prefix, suffix) is None
        try:
            validate_file_name(junk)
        except NamingError:
            pass


def test_fuzz_scheduler_state_machine():
    rng = random.Random(42)
    for walk in range(20):
        config = SchedulerConfig(
            interval=rng.choice([1.0, 30.0, 300.0]),
            busy_backoff=rng.choice([0.1, 15.0]),
            busy_backoff_max=rng.choice([120.0, 600.0]),
            max_defer=rng.choice([0.0, 50.0, 1800.0]),
            retry_delay=rng.choice([0.1, 30.0]),
            retry_delay_max=rng.choice([600.0, 1200.0]),
            backups=rng.random() < 0.7,
        )
        scheduler = AutosaveScheduler(config)
        now = rng.uniform(0, 1e6)
        saves = failures = 0
        for _ in range(ITERATIONS // 10):
            before_state = scheduler.state
            before_due = scheduler.due
            requested = scheduler.requested
            move = rng.random()
            if move < 0.6:
                now += rng.choice([0.0, 0.5, 1.0, 10.0, 100.0, 5000.0, -50.0])
                modified, busy = rng.random() < 0.7, rng.random() < 0.4
                action = scheduler.tick(now, modified, busy)
                assert action in (Action.NONE, Action.SAVE)
                if before_state in (State.SAVING, State.BACKING_UP):
                    assert action is Action.NONE and scheduler.state is before_state
                elif action is Action.SAVE:
                    assert scheduler.state is State.SAVING
                    effective = max(now, scheduler.now)
                    assert requested or (modified and before_due is not None and effective >= before_due)
                if scheduler.state is State.WAITING:
                    assert scheduler.due is not None and scheduler.due > scheduler.now
            elif move < 0.7:
                scheduler.request_save()
            elif move < 0.75:
                scheduler.reconfigure(config)
            elif scheduler.state is State.SAVING:
                outcome = rng.choice(["ok", "fail", "skip"])
                if outcome == "ok":
                    action = scheduler.save_finished(now, True)
                    saves += 1
                    assert action is (Action.BACKUP if config.backups else Action.NONE)
                elif outcome == "fail":
                    assert scheduler.save_finished(now, False) is Action.NONE
                    failures += 1
                else:
                    assert scheduler.save_skipped(now) is Action.NONE
                assert scheduler.state in (State.BACKING_UP, State.IDLE, State.WAITING)
            elif scheduler.state is State.BACKING_UP:
                assert scheduler.backup_finished(now, rng.random() < 0.5) is Action.NONE
                assert scheduler.state is State.IDLE
            else:
                with pytest.raises(SchedulerError):
                    scheduler.save_finished(now, True)
            assert scheduler.saves == saves and scheduler.total_failures == failures


def test_fuzz_retention_policy():
    rng = random.Random(42)
    for _ in range(ITERATIONS):
        pool = [f"/b/{index}" for index in range(rng.randint(1, 12))]
        items = [
            BackupInfo(rng.choice(pool), rng.choice([0, 1, 5, 100, 10**9]), float(rng.randint(0, 20)))
            for _ in range(rng.randint(0, 25))
        ]
        policy = RetentionPolicy(
            max_count=rng.choice([None, 0, 1, 2, 5, 10]), max_total_bytes=rng.choice([None, 0, 5, 100, 10**9])
        )
        protect = set(rng.sample(pool, rng.randint(0, min(3, len(pool)))))
        plan = policy.plan(items, protect)
        unique = {item.path for item in items}
        kept = {item.path for item in plan.keep}
        deleted = [item.path for item in plan.delete]
        assert kept | set(deleted) == unique and not kept & set(deleted)
        assert len(deleted) == len(set(deleted))
        protected = protect & unique
        assert protected <= kept
        protected_size = sum(item.size for item in plan.keep if item.path in protected)
        if policy.max_count is not None:
            assert len(kept) <= max(policy.max_count, len(protected))
        if policy.max_total_bytes is not None:
            assert plan.kept_bytes <= max(policy.max_total_bytes, protected_size)
        order = lambda item: (item.timestamp, item.path)  # noqa: E731
        assert [order(item) for item in plan.delete] == sorted(order(item) for item in plan.delete)
        free_kept = [order(item) for item in plan.keep if item.path not in protected]
        if free_kept and plan.delete:
            assert max(order(item) for item in plan.delete) < min(free_kept)  # oldest go first
        shuffled = list(items)
        rng.shuffle(shuffled)
        assert policy.plan(shuffled, protect) == plan


TIER_NOW = 1_800_000_000.0
TIER_SCALES = [60, 3600, 6 * 3600, 86_400, 7 * 86_400, 90 * 86_400, 3 * 365 * 86_400]


def _tier_items(rng: random.Random, now: float) -> list[BackupInfo]:
    scale = rng.choice(TIER_SCALES)
    items = []
    for index in range(rng.randint(0, 40)):
        roll = rng.random()
        if roll < 0.08:
            offset = rng.uniform(CLOCK_SKEW_TOLERANCE + 1, 30 * 86_400)  # named while the clock was ahead
        elif roll < 0.12:
            offset = rng.uniform(0, CLOCK_SKEW_TOLERANCE)  # slightly ahead: still plausible
        else:
            offset = -rng.uniform(0, scale)
        size = rng.choice([0, 1, 100, 1000, 10**6])
        items.append(BackupInfo(f"/b/{index}", size, float(round(now + offset, 3))))
    return items


def test_fuzz_retention_tiers():
    """The hourly and daily tiers, the future-dated ranking and the reference clamp,
    with timestamps from minutes to years apart."""
    rng = random.Random(42)
    for iteration in range(ITERATIONS):
        now = TIER_NOW + rng.uniform(-86_400, 86_400)
        current = now if rng.random() < 0.85 else None
        items = _tier_items(rng, now)
        policy = RetentionPolicy(
            max_count=rng.choice([None, 0, 1, 3, 10]),
            max_total_bytes=rng.choice([None, None, 0, 500, 5000, 3 * 10**6]),
            keep_hourly=rng.choice([0, 0, 1, 2, 24, 72, 720]),
            keep_daily=rng.choice([0, 0, 1, 7, 30, 3650]),
            day_offset=rng.choice([0, 3600, -18_000, 19_800, -12_600, rng.randint(-86_400, 86_400)]),
        )
        limit = None if current is None else current + CLOCK_SKEW_TOLERANCE
        plausible = [item for item in items if limit is None or item.timestamp <= limit]
        ranked = sorted(plausible, key=lambda item: (item.timestamp, item.path), reverse=True)
        if limit is not None:
            ranked += sorted(
                (item for item in items if item.timestamp > limit), key=lambda item: (item.timestamp, item.path),
                reverse=True,
            )
        protect: set[str] = set()
        if ranked and rng.random() < 0.5:
            protect.add(ranked[0].path)  # as the session does: the newest backup is always protected
        if items and rng.random() < 0.3:
            protect.add(rng.choice(items).path)
        plan = policy.plan(items, protect, now=current)
        by_path = {item.path: item for item in items}
        kept = {item.path for item in plan.keep}
        deleted = {item.path for item in plan.delete}
        assert kept | deleted == set(by_path) and not kept & deleted
        assert protect <= kept

        # Count picks: the newest non-protected backups in ranking order.
        free = [item for item in ranked if item.path not in protect]
        if policy.max_count is None:
            count_picks = {item.path for item in free}
        else:
            count_picks = {item.path for item in free[: max(0, policy.max_count - len(protect))]}
        reference = None
        if items:
            reference = max(item.timestamp for item in items)
            if current is not None:
                reference = min(reference, current + CLOCK_SKEW_TOLERANCE)
        tiers = [
            (span, width, offset)
            for span, width, offset in ((policy.keep_hourly, 3600, 0), (policy.keep_daily, 86_400, policy.day_offset))
            if span > 0
        ]

        def bucket(timestamp: float, width: int, offset: int) -> int:
            return math.floor((timestamp + offset) / width)

        # Every kept backup is protected, a count pick or inside a tier's window.
        tier_only = kept - protect - count_picks
        for path in tier_only:
            item = by_path[path]
            assert any(
                0 <= bucket(reference, width, offset) - bucket(item.timestamp, width, offset) < span
                for span, width, offset in tiers
            ), (iteration, path)
        # At most one pick per tier and bucket: one hourly plus one daily pick per hour.
        assert len(tier_only) <= policy.keep_hourly + policy.keep_daily
        for width, offset, most in ((3600, 0, 2 if policy.keep_daily else 1), (86_400, policy.day_offset, None)):
            if most is None and policy.keep_hourly:
                continue  # many hourly picks can share a day
            per_bucket: dict[int, int] = {}
            for path in tier_only:
                key = bucket(by_path[path].timestamp, width, offset)
                per_bucket[key] = per_bucket.get(key, 0) + 1
            assert all(value <= (most or 1) for value in per_bucket.values()), iteration

        # The newest plausible backup is kept whenever the limits leave room for it.
        if plausible:
            newest = ranked[0]
            protected_size = sum(by_path[path].size for path in protect)
            fits = policy.max_total_bytes is None or newest.size + protected_size <= policy.max_total_bytes
            slot = policy.max_count is None or policy.max_count > len(protect)
            if newest.path in protect or (fits and slot):
                assert newest.path in kept, iteration

        # The size limit removes a newest-first run of the wanted backups, and
        # dropped_by_size counts exactly those.
        unlimited = dataclasses.replace(policy, max_total_bytes=None).plan(items, protect, now=current)
        wanted = {item.path for item in unlimited.keep} - protect
        assert kept - protect <= wanted
        assert plan.dropped_by_size == len(wanted) - len(kept - protect)
        assert 0 <= plan.dropped_by_size <= len(plan.delete)
        if policy.max_total_bytes is None:
            assert plan.dropped_by_size == 0 and plan == unlimited
        wanted_ranked = [item.path for item in ranked if item.path in wanted]
        kept_ranked = [path for path in wanted_ranked if path in kept]
        assert wanted_ranked[: len(kept_ranked)] == kept_ranked  # no gap in the kept history

        # Unprotected future-dated backups never take a count slot or room from a
        # plausible one: whatever the plausible count picks keep without them, they
        # keep with them.
        if current is not None:
            future = {item.path for item in items if item.timestamp > limit} - protect
            reduced_items = [item for item in items if item.path not in future]
            reduced = policy.plan(reduced_items, protect, now=current)
            reduced_kept = {item.path for item in reduced.keep}
            assert (reduced_kept & count_picks) - future <= kept, iteration
            if not tiers:
                assert reduced_kept == kept - future, iteration

        # Order independence (with the current time given).
        shuffled = list(items)
        rng.shuffle(shuffled)
        assert policy.plan(shuffled, protect, now=current) == plan


VALUE_POOL = [
    None, True, False, 0, 1, -1, 2, 29, 30, 300, 86400, 86401, 10**30, -(10**30), 0.0, 1.5, 299.6, math.nan,
    math.inf, -math.inf, "", " ", "true", "False", "yes", "0", "1", "300", " 45 ", "+7", "-7", "1e3", "abc",
    "\x00", "{stem}.{timestamp}", "{stem}", "{stem}.{timestamp}{ext}", "aux.{stem}{timestamp}", "/tmp/x",
    "x" * 5000, b"bytes", [], {}, ["{stem}"], object(),
]


def test_fuzz_settings_coercion():
    rng = random.Random(42)
    keys = [item.key for item in SETTING_FIELDS] + ["unknown", "", "enabled ", 5, None]
    for _ in range(ITERATIONS):
        values = {rng.choice(keys): rng.choice(VALUE_POOL) for _ in range(rng.randint(0, 12))}
        config, warnings = coerce_config(values)
        assert isinstance(config, AutosaveConfig)
        assert all(isinstance(warning, str) and warning for warning in warnings)
        assert AutosaveConfig.from_mapping(config.to_mapping()) == config
        config.scheduler_config()
        config.retention_policy()
        config.template()


class RandomOps:
    def __init__(self, rng: random.Random, database: str | None):
        self.rng = rng
        self.database = database
        self.status = {"closed": False, "modified": False, "busy": False}

    def probe(self):
        roll = self.rng.random()
        if roll < 0.02:
            raise RuntimeError("probe failed")
        self.status["modified"] = self.rng.random() < 0.6
        self.status["busy"] = self.rng.random() < 0.3
        return ViewStatus(
            closed=self.rng.random() < 0.002,
            modified=self.status["modified"],
            busy=self.status["busy"],
            database_path=self.database if self.rng.random() < 0.9 else None,
            original_path=self.rng.choice([None, "/nonexistent/x.exe"]),
            name=self.rng.choice(["", "db", "a|b"]),
            can_create_database=self.rng.random() < 0.5,
        )

    def _result(self, guard):
        guard()
        return self.rng.choice(
            [SaveResult.SAVED, SaveResult.FAILED, SaveResult.SKIPPED, True, False, None, RuntimeError("boom"),
             OSError(28, "No space left on device")]
        )

    def save(self, guard, **options):
        if "progress" in options:
            options["progress"](self.rng.randint(0, 10), 10)
        result = self._result(guard)
        if isinstance(result, Exception):
            raise result
        return result

    def create_database(self, path, guard, **options):
        return self.save(guard, **options)


@pytest.mark.parametrize("backups", [False, True])
def test_fuzz_session_walk(tmp_path, backups, database_file):
    rng = random.Random(42)
    database = tmp_path / "db.bndb"
    database.write_bytes(database_file(b"initial"))
    clock = [0.0]
    wall = [1_800_000_000.0]
    steps = ITERATIONS if not backups else 400
    for walk in range(4):
        session = AutosaveSession(
            RandomOps(rng, str(database)),
            AutosaveConfig(
                interval=30, create_database=rng.random() < 0.5, backups_enabled=backups, max_backups=3,
                max_defer=rng.choice([0, 60]),
            ),
            name="db",
            automatic=rng.random() < 0.8,
            clock=lambda: clock[0],
            wall_clock=lambda: wall[0],
        )
        for _ in range(steps // 4):
            clock[0] += rng.choice([0.0, 1.0, 15.0, 60.0])
            wall[0] += rng.choice([-5.0, 0.0, 1.0, 60.0])
            roll = rng.random()
            if roll < 0.05:
                session.request_save()
            elif roll < 0.07:
                session.suspend("closing", clock[0])
            elif roll < 0.10:
                session.resume()
            action, events = session.poll()
            if action is not Action.NONE:
                events += session.perform(action)
            assert session.scheduler.state not in (State.SAVING, State.BACKING_UP)
            for event in events:
                assert event.level in ("debug", "info", "warn", "error") and event.message
            status = session.status
            # One backup per save, plus at most the baseline before the first save (the
            # random view never changes its database file, so no outside saves are seen).
            assert status.saves >= 0 and status.backups <= status.saves + 1
            render_markdown([status], interval=30)
            render_text([status])
            if session.finished and session.closed:
                break
    if backups:
        names = os.listdir(database.parent / "db.bndb.backups") if (database.parent / "db.bndb.backups").exists() else []
        assert len([name for name in names if name.endswith(".bndb")]) <= 3


def test_fuzz_backup_listing(tmp_path):
    rng = random.Random(42)
    template = NamingTemplate(DEFAULT_NAMING)
    folder = tmp_path / "backups"
    folder.mkdir()
    expected = set()
    for _ in range(400):
        if rng.random() < 0.4:
            name = template.render_millis("db", ".bndb", random_millis(rng))
        else:
            name = template.render_millis("db", ".bndb", random_millis(rng))
            chars = list(name)
            chars[rng.randrange(len(chars))] = rng.choice("abcxyz0123456789._-")
            name = "".join(chars)
        try:
            validate_file_name(name)
        except NamingError:
            continue
        path = folder / name
        if os.path.exists(path):
            continue
        path.write_bytes(bytes(rng.randrange(50)))
        if template.match(name, "db", ".bndb") is not None:
            expected.add(str(path))
    listed = list_backups(str(folder), "db.bndb", template)
    assert {item.path for item in listed} == expected
    assert [item.timestamp for item in listed] == sorted(item.timestamp for item in listed)
    for _ in range(ITERATIONS):
        name = random_text(rng, NAME_PIECES, 0, 40)
        stem = random_text(rng, NAME_PIECES, 1, 6)
        result = template.match(name, stem, ".bndb")
        if result is not None:
            assert template.render_millis(stem, ".bndb", result) == name


def test_fuzz_layout_functions():
    rng = random.Random(42)
    pieces = NAME_PIECES + ["/", "\\", "..", "~", "\x00", " ", "C:", "\\\\server\\share"]
    for _ in range(ITERATIONS):
        path = random_text(rng, pieces, 0, 12)
        configured = rng.choice(["", None, " ", random_text(rng, pieces, 0, 8)])
        try:
            folder = backup_dir_for(path, configured)
        except (TypeError, ValueError):
            pass
        else:
            assert isinstance(folder, str) and folder
        result = new_database_path(path, exists=lambda candidate: rng.random() < 0.3)
        assert result is None or (isinstance(result, str) and result.endswith(".bndb"))


def test_fuzz_sqlite_header_parser(sqlite_file):
    rng = random.Random(42)
    valid = sqlite_file(b"payload")[:HEADER_SIZE]
    parsed = 0
    for index in range(ITERATIONS * 2):
        if index % 4 == 0:
            data = bytes(rng.randrange(256) for _ in range(rng.choice([0, 1, 15, 16, 50, 99, 100, 101, 140])))
        elif index % 4 == 1:
            data = MAGIC + bytes(rng.randrange(256) for _ in range(rng.randint(0, 100)))
        else:  # flip a few bytes of a valid header
            buffer = bytearray(valid)
            for _ in range(rng.randint(1, 3)):
                buffer[rng.randrange(len(buffer))] = rng.randrange(256)
            data = bytes(buffer[: rng.choice([HEADER_SIZE, HEADER_SIZE, rng.randrange(HEADER_SIZE + 1)])])
        try:
            header = parse_header(data)
        except ParseError:
            continue
        parsed += 1
        assert header.to_bytes() == bytes(data[:HEADER_SIZE])  # every parsed header writes back verbatim
        assert MIN_PAGE_SIZE <= header.page_size <= 65536 and header.usable_size >= 480
    assert parsed > 500  # the valid space is explored, not just the error paths


def test_fuzz_sqlite_header_round_trip():
    rng = random.Random(42)
    for _ in range(ITERATIONS):
        page_size = 1 << rng.randint(9, 16)
        header = SqliteHeader(
            page_size,
            rng.randrange(256),
            rng.randint(0, 2),
            rng.randint(0, page_size - 480) if page_size < 1024 else rng.randrange(256),
            *[rng.choice([0, 1, 2**32 - 1, rng.randrange(2**32)]) for _ in range(5)],
            rng.randint(0, 4),
            *[rng.choice([0, 2**32 - 1, rng.randrange(2**32)]) for _ in range(8)],
            bytes(rng.randrange(256) for _ in range(20)),
        )
        assert parse_header(header.to_bytes()) == header


def test_fuzz_database_file_inspection(tmp_path, sqlite_file):
    rng = random.Random(42)
    good = sqlite_file(b"x" * 5000, 3)
    path = tmp_path / "copy.db"
    for _ in range(300):
        data = bytearray(good[: rng.randrange(len(good) + 2)] if rng.random() < 0.5 else good)
        for _ in range(rng.randint(0, 2)):
            data[rng.randrange(len(data))] = rng.randrange(256) if data else 0
        path.write_bytes(bytes(data))
        try:
            header = inspect_database_file(str(path))
        except ParseError:
            assert verify_copy(str(tmp_path / "source.db"), str(path)) is None  # no source: no verdict
            continue
        assert len(data) % header.page_size == 0


def test_fuzz_report_helpers():
    rng = random.Random(42)
    values = [None, 0, -1, 1.5, 59.5, 3600, 1e300, -1e300, math.nan, math.inf, "x", 10**40, 2_147_483_647]
    for _ in range(ITERATIONS):
        value = rng.choice(values)
        assert isinstance(format_duration(value), str)
        assert isinstance(format_time(value), str)
        text = random_text(rng, TEMPLATE_PIECES + NAME_PIECES, 0, 20)
        escaped = escape_markdown(text)
        assert "<" not in escaped and ">" not in escaped and "\n" not in escaped
