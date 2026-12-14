"""The scheduler state machine, driven by a fake clock."""

from __future__ import annotations

import math

import pytest

from autosave.core.errors import ConfigError, SchedulerError
from autosave.core.scheduler import Action, AutosaveScheduler, SchedulerConfig, State


def make(**overrides) -> AutosaveScheduler:
    return AutosaveScheduler(SchedulerConfig(**overrides))


def run_until_save(scheduler: AutosaveScheduler, start: float) -> float:
    """Tick (modified, not busy) once a second until SAVE; return that time."""
    now = start
    for _ in range(100_000):
        if scheduler.tick(now, True, False) is Action.SAVE:
            return now
        now += 1.0
    raise AssertionError("no save")


def test_initial_state():
    scheduler = AutosaveScheduler()
    assert scheduler.state is State.IDLE
    assert scheduler.config == SchedulerConfig()
    assert scheduler.config.interval == 300.0
    assert scheduler.due is None and scheduler.cycle_start is None and scheduler.now is None
    assert scheduler.saves == scheduler.total_failures == scheduler.skips == 0
    assert scheduler.backups == scheduler.backup_failures == 0
    assert scheduler.last_save is None and not scheduler.requested and not scheduler.manual
    assert scheduler.seconds_until_due(0.0) is None


def test_seconds_until_due_reads_the_due_time_once():
    """Another thread may end the cycle (setting the due time to None) between
    two reads of it; the answer must come from one consistent read."""

    class Racing(AutosaveScheduler):
        reads = 0

        @property
        def _due(self):
            Racing.reads += 1
            return 400.0 if Racing.reads == 1 else None

        @_due.setter
        def _due(self, value):
            pass

    scheduler = make()
    scheduler.tick(100.0, True, False)
    assert scheduler.state is State.WAITING
    scheduler.__class__ = Racing
    assert scheduler.seconds_until_due(150.0) == 250.0


def test_idle_detection_never_saves_without_changes():
    scheduler = AutosaveScheduler()
    for second in range(0, 7 * 24 * 3600, 37):
        assert scheduler.tick(float(second), False, second % 2 == 0) is Action.NONE
    assert scheduler.state is State.IDLE and scheduler.saves == 0


def test_full_cycle_with_backup():
    scheduler = AutosaveScheduler()
    assert scheduler.tick(100.0, True, False) is Action.NONE
    assert scheduler.state is State.WAITING
    assert scheduler.cycle_start == 100.0 and scheduler.due == 400.0
    assert scheduler.seconds_until_due(150.0) == 250.0
    assert scheduler.tick(399.9, True, False) is Action.NONE
    assert scheduler.tick(400.0, True, False) is Action.SAVE
    assert scheduler.state is State.SAVING and not scheduler.manual
    assert scheduler.due is None
    # Nothing new is issued while the save runs, whatever the inputs.
    assert scheduler.tick(401.0, True, True) is Action.NONE
    assert scheduler.tick(10_000.0, False, False) is Action.NONE
    assert scheduler.save_finished(10_001.0, True) is Action.BACKUP
    assert scheduler.state is State.BACKING_UP
    assert scheduler.saves == 1 and scheduler.last_save == 10_001.0
    assert scheduler.tick(10_002.0, True, False) is Action.NONE
    assert scheduler.backup_finished(10_003.0, True) is Action.NONE
    assert scheduler.state is State.IDLE and scheduler.backups == 1
    # Changes after the save start a new cycle with a full interval.
    assert scheduler.tick(10_004.0, True, False) is Action.NONE
    assert scheduler.due == 10_304.0


def test_without_backups_a_save_goes_straight_back_to_idle():
    scheduler = make(interval=10.0, backups=False)
    run_until_save(scheduler, 0.0)
    assert scheduler.save_finished(20.0, True) is Action.NONE
    assert scheduler.state is State.IDLE


def test_changes_that_disappear_cancel_the_save():
    scheduler = make(interval=60.0)
    scheduler.tick(0.0, True, False)
    assert scheduler.state is State.WAITING
    assert scheduler.tick(30.0, False, False) is Action.NONE  # the user saved or undid everything
    assert scheduler.state is State.IDLE and scheduler.due is None
    assert scheduler.tick(1000.0, False, False) is Action.NONE
    assert scheduler.saves == 0


def test_later_changes_do_not_push_the_save_back():
    scheduler = make(interval=60.0)
    scheduler.tick(0.0, True, False)
    for second in range(1, 60):
        assert scheduler.tick(float(second), True, False) is Action.NONE
    assert scheduler.tick(60.0, True, False) is Action.SAVE


def test_backoff_while_analysis_runs():
    scheduler = make(interval=100.0, busy_backoff=15.0, busy_backoff_max=120.0, max_defer=0.0)
    scheduler.tick(0.0, True, False)
    now = 100.0
    delays = []
    for _ in range(7):
        assert scheduler.tick(now, True, True) is Action.NONE
        assert scheduler.state is State.WAITING
        delays.append(scheduler.due - now)
        assert scheduler.tick(scheduler.due - 0.5, True, True) is Action.NONE  # before the re-check
        now = scheduler.due
    assert delays == [15.0, 30.0, 60.0, 120.0, 120.0, 120.0, 120.0]
    assert scheduler.deferrals == 7
    # Analysis finished: the next re-check saves.
    assert scheduler.tick(now, True, False) is Action.SAVE
    scheduler.save_finished(now, True)
    assert scheduler.deferrals == 0


def test_busy_only_matters_once_a_save_is_due():
    scheduler = make(interval=100.0)
    scheduler.tick(0.0, True, True)
    assert scheduler.due == 100.0
    assert scheduler.tick(50.0, True, True) is Action.NONE
    assert scheduler.deferrals == 0
    assert scheduler.tick(100.0, True, False) is Action.SAVE


def test_max_defer_forces_a_save_during_long_analysis():
    scheduler = make(interval=100.0, busy_backoff=15.0, busy_backoff_max=120.0, max_defer=600.0)
    scheduler.tick(0.0, True, False)
    now = 100.0
    while True:
        action = scheduler.tick(now, True, True)
        if action is Action.SAVE:
            break
        assert scheduler.due <= 700.0  # re-checks never overshoot the deadline
        now = scheduler.due
    assert now == 700.0  # due at 100, overdue for 600 s
    assert scheduler.state is State.SAVING


def test_a_late_tick_past_the_deadline_saves_at_once():
    scheduler = make(interval=100.0, max_defer=600.0)
    scheduler.tick(0.0, True, False)
    assert scheduler.tick(5000.0, True, True) is Action.SAVE


def test_max_defer_zero_waits_for_idle_analysis_forever():
    scheduler = make(interval=10.0, max_defer=0.0)
    scheduler.tick(0.0, True, False)
    now = 10.0
    for _ in range(1000):
        assert scheduler.tick(now, True, True) is Action.NONE
        now = scheduler.due
    assert now > 100_000
    assert scheduler.tick(now, True, False) is Action.SAVE


def test_failed_saves_are_retried_with_backoff():
    scheduler = make(interval=10.0, retry_delay=30.0, retry_delay_max=600.0)
    now = run_until_save(scheduler, 0.0)
    delays = []
    for _ in range(7):
        assert scheduler.save_finished(now, False) is Action.NONE
        assert scheduler.state is State.WAITING
        delays.append(scheduler.due - now)
        assert scheduler.tick(scheduler.due - 1.0, True, False) is Action.NONE
        now = scheduler.due
        assert scheduler.tick(now, True, False) is Action.SAVE
    assert delays == [30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0]
    assert scheduler.consecutive_failures == 7 and scheduler.total_failures == 7
    assert scheduler.save_finished(now, True) is Action.BACKUP
    assert scheduler.consecutive_failures == 0 and scheduler.total_failures == 7


def test_a_failed_save_of_a_file_that_is_no_longer_modified_goes_idle():
    scheduler = make(interval=10.0)
    run_until_save(scheduler, 0.0)
    scheduler.save_finished(11.0, False)
    assert scheduler.tick(12.0, False, False) is Action.NONE
    assert scheduler.state is State.IDLE


def test_skipped_saves_back_off_like_busy_analysis():
    scheduler = make(interval=10.0, busy_backoff=5.0, busy_backoff_max=40.0)
    now = run_until_save(scheduler, 0.0)
    delays = []
    for _ in range(5):
        assert scheduler.save_skipped(now) is Action.NONE
        assert scheduler.state is State.WAITING
        delays.append(scheduler.due - now)
        now = scheduler.due
        assert scheduler.tick(now, True, False) is Action.SAVE
    assert delays == [5.0, 10.0, 20.0, 40.0, 40.0]
    assert scheduler.skips == 5 and scheduler.total_failures == 0


def test_manual_request_saves_immediately():
    scheduler = AutosaveScheduler()
    scheduler.request_save()
    assert scheduler.requested
    assert scheduler.tick(0.0, False, True) is Action.SAVE  # clean and busy: still saves
    assert scheduler.manual and not scheduler.requested
    assert scheduler.save_finished(1.0, True) is Action.BACKUP


def test_manual_request_during_a_save_is_served_afterwards():
    scheduler = make(interval=10.0, backups=False)
    run_until_save(scheduler, 0.0)
    scheduler.request_save()
    assert scheduler.tick(11.0, False, False) is Action.NONE  # still saving
    scheduler.save_finished(12.0, True)
    assert scheduler.tick(13.0, False, False) is Action.SAVE
    assert scheduler.manual


def test_manual_request_while_waiting_skips_the_delay():
    scheduler = make(interval=1000.0)
    scheduler.tick(0.0, True, False)
    scheduler.request_save()
    assert scheduler.tick(1.0, True, True) is Action.SAVE


def test_cancel_request():
    scheduler = AutosaveScheduler()
    scheduler.request_save()
    scheduler.cancel_request()
    assert scheduler.tick(0.0, False, False) is Action.NONE


def test_reconfigure_reschedules_a_pending_save():
    scheduler = make(interval=300.0)
    scheduler.tick(100.0, True, False)
    scheduler.reconfigure(SchedulerConfig(interval=60.0))
    assert scheduler.due == 160.0
    assert scheduler.config.interval == 60.0
    assert scheduler.tick(160.0, True, False) is Action.SAVE


def test_reconfigure_keeps_postponed_and_retried_saves():
    scheduler = make(interval=10.0)
    scheduler.tick(0.0, True, False)
    scheduler.tick(10.0, True, True)  # postponed
    due = scheduler.due
    scheduler.reconfigure(SchedulerConfig(interval=1000.0))
    assert scheduler.due == due
    other = make(interval=10.0)
    run_until_save(other, 0.0)
    other.save_finished(10.0, False)
    due = other.due
    other.reconfigure(SchedulerConfig(interval=1000.0))
    assert other.due == due
    idle = AutosaveScheduler()
    idle.reconfigure(SchedulerConfig(interval=5.0))
    assert idle.state is State.IDLE and idle.due is None
    with pytest.raises(TypeError):
        idle.reconfigure({"interval": 5.0})  # type: ignore[arg-type]


def test_a_clock_going_backwards_stands_still():
    scheduler = make(interval=100.0)
    scheduler.tick(1000.0, True, False)
    assert scheduler.tick(10.0, True, False) is Action.NONE
    assert scheduler.now == 1000.0
    assert scheduler.tick(1099.0, True, False) is Action.NONE
    assert scheduler.tick(1100.0, True, False) is Action.SAVE
    assert scheduler.save_finished(5.0, True) is Action.BACKUP
    assert scheduler.last_save == 1100.0


@pytest.mark.parametrize("now, error", [("1", TypeError), (None, TypeError), (True, TypeError),
                                         (math.nan, ValueError), (math.inf, ValueError), (10**400, ValueError)])
def test_invalid_times(now, error):
    scheduler = AutosaveScheduler()
    with pytest.raises(error):
        scheduler.tick(now, True, False)
    with pytest.raises(error):
        scheduler.seconds_until_due(now) if scheduler.state is State.WAITING else scheduler.abandon(now)


def test_truthy_inputs_are_accepted():
    scheduler = make(interval=1.0)
    scheduler.tick(0, 1, 0)
    assert scheduler.state is State.WAITING
    assert scheduler.tick(1, "yes", None) is Action.SAVE


def test_out_of_order_completions_are_errors():
    scheduler = AutosaveScheduler()
    with pytest.raises(SchedulerError, match="save_finished"):
        scheduler.save_finished(0.0, True)
    with pytest.raises(SchedulerError, match="save_skipped"):
        scheduler.save_skipped(0.0)
    with pytest.raises(SchedulerError, match="backup_finished"):
        scheduler.backup_finished(0.0, True)
    scheduler.request_save()
    scheduler.tick(0.0, False, False)
    with pytest.raises(SchedulerError):
        scheduler.backup_finished(0.0, True)


def test_abandon():
    scheduler = make(interval=1.0)
    assert scheduler.abandon(0.0) is Action.NONE and scheduler.state is State.IDLE
    run_until_save(scheduler, 0.0)
    assert scheduler.abandon(5.0) is Action.NONE
    assert scheduler.state is State.WAITING and scheduler.total_failures == 1
    now = run_until_save(scheduler, scheduler.due)
    assert scheduler.save_finished(now, True) is Action.BACKUP
    assert scheduler.abandon(now) is Action.NONE
    assert scheduler.state is State.IDLE and scheduler.backup_failures == 1


def test_failed_backup_is_counted():
    scheduler = make(interval=1.0)
    now = run_until_save(scheduler, 0.0)
    scheduler.save_finished(now, True)
    scheduler.backup_finished(now, False)
    assert scheduler.backup_failures == 1 and scheduler.backups == 0
    assert scheduler.state is State.IDLE


def test_config_validation():
    assert SchedulerConfig(interval=1, busy_backoff=1).interval == 1.0
    for bad in (
        {"interval": 0.5},
        {"interval": 8 * 24 * 3600},
        {"busy_backoff": 0.0},
        {"busy_backoff": 30.0, "busy_backoff_max": 10.0},
        {"max_defer": -1.0},
        {"max_defer": 31 * 24 * 3600.0},
        {"retry_delay": 0.01},
        {"retry_delay": 100.0, "retry_delay_max": 50.0},
    ):
        with pytest.raises(ConfigError):
            SchedulerConfig(**bad)
    for bad in ({"interval": "300"}, {"interval": None}, {"max_defer": True}, {"backups": 1}):
        with pytest.raises(TypeError):
            SchedulerConfig(**bad)
    for bad in ({"interval": math.nan}, {"retry_delay": math.inf}):
        with pytest.raises(ValueError):
            SchedulerConfig(**bad)
    with pytest.raises(TypeError):
        AutosaveScheduler({"interval": 1})  # type: ignore[arg-type]


def test_very_long_backoff_sequences_stay_capped():
    scheduler = make(interval=1.0, busy_backoff=0.1, busy_backoff_max=7 * 24 * 3600.0, max_defer=0.0)
    scheduler.tick(0.0, True, False)
    now = 1.0
    for _ in range(200):
        scheduler.tick(now, True, True)
        assert scheduler.due - now == pytest.approx(min(0.1 * 2.0 ** min(scheduler.deferrals - 1, 60), 7 * 24 * 3600.0))
        assert scheduler.due - now <= 7 * 24 * 3600.0 + 1e-6
        now = scheduler.due
