"""AutosaveService: the session table, the worker pass and the worker thread."""

from __future__ import annotations

import threading
import time

import pytest

from autosave.core.config import AutosaveConfig
from autosave.storage.service import AutosaveService
from autosave.storage.session import CLOSING


@pytest.fixture
def database(tmp_path, database_file):
    path = tmp_path / "sample.exe.bndb"
    path.write_bytes(database_file(b"initial"))
    return path


class Recorder:
    def __init__(self):
        self.events: list[tuple[str, str]] = []
        self.labels: list[str] = []

    def on_event(self, level: str, message: str) -> None:
        self.events.append((level, message))

    def runner(self, task, label: str) -> None:
        self.labels.append(label)
        task()

    def messages(self, level: str | None = None) -> list[str]:
        return [message for lvl, message in self.events if level is None or lvl == level]


def make_service(clock, wall, recorder=None, **kwargs) -> AutosaveService:
    recorder = recorder or Recorder()
    kwargs.setdefault("threaded", False)
    kwargs.setdefault("config", AutosaveConfig(baseline_backup=False))  # baselines: see test_core_session
    return AutosaveService(
        on_event=recorder.on_event, runner=recorder.runner, clock=clock, wall_clock=wall, **kwargs
    )


def test_session_table(database, clock, wall, fake_ops):
    service = make_service(clock, wall)
    ops = fake_ops(str(database))
    assert len(service) == 0 and not service.contains("a") and not service.is_automatic("a")
    assert service.add("a", ops, name="b-file") is True
    assert service.add("a", ops) is False  # already autosaved
    assert service.add("b", fake_ops(str(database)), name="a-file") is True
    assert len(service) == 2 and service.contains("a") and service.is_automatic("a")
    assert [status.name for status in service.statuses()] == ["a-file", "b-file"]
    assert service.status("a").name == "b-file" and service.status("missing") is None
    assert service.remove("a") is True and service.remove("a") is False
    assert not service.contains("a")
    service.clear()
    assert len(service) == 0


def test_a_pass_saves_due_files(database, clock, wall, fake_ops):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    ops = fake_ops(str(database))
    service.add("a", ops, name="sample.exe.bndb")
    ops.status["modified"] = True
    assert service.run_once() == 0
    clock.advance(300)
    assert service.run_once() == 1
    assert recorder.labels == ["Autosave: saving sample.exe.bndb"]
    assert recorder.messages("info")[0] == "Autosave saved sample.exe.bndb."
    assert recorder.messages("info")[1].startswith("Autosave backed up sample.exe.bndb to ")
    assert service.status("a").saves == 1
    assert service.run_once() == 0


def test_one_off_saves(database, clock, wall, fake_ops):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    assert service.request_save("x") is False  # unknown and no ops given
    ops = fake_ops(str(database))
    assert service.request_save("x", ops, name="one-off") is True
    assert service.contains("x") and not service.is_automatic("x")
    assert service.run_once() == 1
    assert ops.saves == [("save", str(database))]
    assert len(service) == 0  # the one-off session ended
    # A request for an autosaved file goes through its session.
    service.add("y", ops)
    service.suspend("y")
    assert service.request_save("y") is True
    assert service.status("y").suspended is None  # a request resumes the file
    assert service.run_once() == 1 and len(ops.saves) == 2
    assert len(service) == 1


def test_enabling_upgrades_one_off_and_suspended_sessions(database, clock, wall, fake_ops):
    service = make_service(clock, wall)
    ops = fake_ops(str(database))
    service.request_save("x", ops)
    assert service.add("x", ops) is True and service.is_automatic("x")
    service.suspend("x", CLOSING)
    assert service.add("x", ops) is True and service.status("x").suspended is None
    service.remove("x")
    service.request_save("z", ops)
    service.run_once()
    assert not service.contains("z")
    assert service.add("z", ops) is True  # finished sessions are replaced


def test_suspend_and_resume(database, clock, wall, fake_ops):
    service = make_service(clock, wall)
    assert service.suspend("none") is False and service.resume("none") is False
    service.add("a", fake_ops(str(database)))
    service.add("b", fake_ops(str(database)))
    assert not service.has_suspended()
    assert service.suspend("a", "other") is True
    assert service.has_suspended() and service.has_suspended("other") and not service.has_suspended(CLOSING)
    assert service.resume("a", CLOSING) is False  # suspended for another reason
    assert service.resume("a") is True and not service.has_suspended()
    assert service.resume("a") is False  # not suspended
    assert service.suspend_all() == 2 and service.has_suspended(CLOSING)
    assert service.resume("b", CLOSING) is True
    assert service.status("a").suspended == CLOSING


def test_closing_sessions_resume_after_a_while(database, clock, wall, fake_ops):
    service = make_service(clock, wall, close_resume_after=120.0)
    ops = fake_ops(str(database))
    service.add("a", ops)
    service.suspend("a", CLOSING)
    service.suspend_all("manual")  # other reasons are never resumed automatically
    service.resume("a")
    service.suspend("a", CLOSING)
    clock.advance(119)
    service.run_once()
    assert service.status("a").suspended == CLOSING
    clock.advance(1)
    service.run_once()
    assert service.status("a").suspended is None
    never = make_service(clock, wall, close_resume_after=0)
    never.add("b", fake_ops(str(database)))
    never.suspend("b", CLOSING)
    clock.advance(10**6)
    never.run_once()
    assert never.status("b").suspended == CLOSING


def test_a_failing_runner_is_reported_and_does_not_wedge_the_file(database, clock, wall, fake_ops):
    recorder = Recorder()

    def broken_runner(task, label):
        raise RuntimeError("cannot start a background task")

    service = AutosaveService(on_event=recorder.on_event, runner=broken_runner, clock=clock, wall_clock=wall, threaded=False)
    ops = fake_ops(str(database), name="db")
    service.add("a", ops, name="db")
    service.request_save("a")
    assert service.run_once() == 0
    assert recorder.messages("error") == ["Autosave failed unexpectedly for db: cannot start a background task"]
    assert service.status("a").state == "waiting"  # the save counts as failed and will be retried
    assert ops.saves == []


def test_a_broken_session_does_not_stop_the_others(database, clock, wall, fake_ops, monkeypatch):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    broken_ops, good_ops = fake_ops(str(database), name="broken"), fake_ops(str(database), name="good")
    service.add("broken", broken_ops, name="broken")
    service.add("good", good_ops, name="good")
    session = service._sessions["broken"]

    def explode(*args, **kwargs):
        raise RuntimeError("session bug")

    monkeypatch.setattr(session, "poll", explode)
    monkeypatch.setattr(session, "abandon_if_stuck", explode)
    service.request_save("good")
    assert service.run_once() == 1
    assert recorder.messages("error") == ["Autosave failed unexpectedly for broken: session bug"]
    assert good_ops.saves == [("save", str(database))]


def test_event_sink_errors_are_ignored(database, clock, wall, fake_ops):
    def broken_sink(level, message):
        raise RuntimeError("log is gone")

    service = AutosaveService(on_event=broken_sink, clock=clock, wall_clock=wall, threaded=False)
    ops = fake_ops(str(database))
    service.request_save("a", ops)
    assert service.run_once() == 1  # the default runner runs the task inline
    assert ops.saves == [("save", str(database))]
    AutosaveService(clock=clock, threaded=False)._emit([])  # no sink at all


def test_configuration_comes_from_the_provider(database, clock, wall, fake_ops):
    recorder = Recorder()
    current = {"config": AutosaveConfig(interval=60), "warnings": ("intervalSeconds: clamped",)}
    calls = []

    def provider():
        calls.append(clock.now)
        return current["config"], current["warnings"]

    service = make_service(clock, wall, recorder, config_provider=provider, config_refresh=10.0)
    assert service.config.interval == 60 and len(calls) == 1
    assert recorder.messages("warn") == ["Autosave setting intervalSeconds: clamped"]
    ops = fake_ops(str(database))
    service.add("a", ops)
    ops.status["modified"] = True
    service.run_once()
    assert len(calls) == 1  # refreshed at most every 10 s
    current["config"] = AutosaveConfig(interval=30)
    clock.advance(10)
    service.run_once()
    assert len(calls) == 2 and service.config.interval == 30
    assert recorder.messages("warn") == ["Autosave setting intervalSeconds: clamped"]  # not repeated
    assert service.status("a").seconds_until_save == 20.0  # the pending save was rescheduled
    clock.advance(20)
    assert service.run_once() == 1
    current["warnings"] = ("maxBackups: clamped",)
    clock.advance(10)
    service.run_once()
    assert recorder.messages("warn")[-1] == "Autosave setting maxBackups: clamped"
    assert service.refresh_config() == service.config  # too early: cached


def test_provider_failures_keep_the_last_configuration(clock, wall):
    recorder = Recorder()
    responses = iter([(AutosaveConfig(interval=90), ()), RuntimeError("settings unavailable"), ("bad", ())])

    def provider():
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    service = make_service(clock, wall, recorder, config_provider=provider)
    assert service.config.interval == 90
    service.refresh_config(force=True)
    service.refresh_config(force=True)
    assert service.config.interval == 90
    assert recorder.messages("warn") == [
        "Autosave could not read its settings: settings unavailable",
        "Autosave could not read its settings: the configuration provider returned no AutosaveConfig",
    ]
    plain = make_service(clock, wall)
    assert plain.refresh_config(force=True) == AutosaveConfig(baseline_backup=False)  # make_service default
    plain.set_config(AutosaveConfig(interval=31))
    assert plain.config.interval == 31
    with pytest.raises(TypeError):
        plain.set_config({"interval": 31})  # type: ignore[arg-type]


def test_constructor_validation(clock):
    with pytest.raises(TypeError):
        AutosaveService(config={"interval": 1})  # type: ignore[arg-type]
    for bad in (0, -1, 3601, True, "2"):
        with pytest.raises(ValueError):
            AutosaveService(poll_interval=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            AutosaveService(config_refresh=bad)  # type: ignore[arg-type]
    for bad in (-1, True, "1"):
        with pytest.raises(ValueError):
            AutosaveService(close_resume_after=bad)  # type: ignore[arg-type]
    assert AutosaveService(config=AutosaveConfig(interval=45), threaded=False).config.interval == 45


def wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_the_worker_thread(database, fake_ops):
    recorder = Recorder()
    service = AutosaveService(on_event=recorder.on_event, runner=recorder.runner, poll_interval=0.05)
    assert not service.running
    ops = fake_ops(str(database))
    service.request_save("a", ops, name="db")  # starts the worker
    try:
        assert wait_for(lambda: ops.saves == [("save", str(database))])
        assert service.running
        assert service.start() is False  # already running
        assert wait_for(lambda: len(service) == 0)
        service.request_save("a", ops)  # wakes the worker right away
        assert wait_for(lambda: len(ops.saves) == 2)
    finally:
        service.stop(timeout=5.0)
    assert not service.running
    service.request_save("a", ops)  # a stopped service does not restart by itself
    assert not service.running
    assert service.start() is True
    try:
        assert wait_for(lambda: len(ops.saves) == 3)
    finally:
        service.stop(timeout=5.0)
    assert not service.running
    assert recorder.messages("error") == []


def test_the_worker_survives_a_failing_pass(monkeypatch):
    recorder = Recorder()
    service = AutosaveService(on_event=recorder.on_event, poll_interval=0.01)
    passes = []

    def failing_pass():
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("unexpected")
        return 0

    monkeypatch.setattr(service, "run_once", failing_pass)
    service.start()
    try:
        assert wait_for(lambda: len(passes) >= 3)
    finally:
        service.stop(timeout=5.0)
    assert recorder.messages("error")[0] == "Autosave worker error: unexpected"


def test_concurrent_control_calls_while_the_worker_runs(tmp_path, fake_ops, sqlite_file):
    """UI-thread calls race the worker; nothing may raise, wedge or save twice at once."""
    import random

    recorder = Recorder()
    service = AutosaveService(on_event=recorder.on_event, runner=recorder.runner, poll_interval=0.001)
    databases = []
    for index in range(4):
        path = tmp_path / f"db{index}.bndb"
        path.write_bytes(sqlite_file(b"initial"))
        databases.append(str(path))
    active = {"saves": 0, "max": 0}
    guard = threading.Lock()

    def counting_save(ops):
        with guard:
            active["saves"] += 1
            active["max"] = max(active["max"], active["saves"])
        time.sleep(0.0005)
        with guard:
            active["saves"] -= 1

    errors = []

    def hammer(seed: int) -> None:
        rng = random.Random(seed)
        try:
            for _ in range(300):
                key = rng.randrange(4)
                ops = fake_ops(databases[key], name=f"db{key}")
                ops.on_save = counting_save
                ops.status["modified"] = rng.random() < 0.5
                choice = rng.random()
                if choice < 0.3:
                    service.request_save(key, ops)
                elif choice < 0.5:
                    service.add(key, ops)
                elif choice < 0.6:
                    service.remove(key)
                elif choice < 0.7:
                    service.suspend(key)
                elif choice < 0.8:
                    service.resume(key)
                elif choice < 0.9:
                    service.statuses()
                    service.has_suspended()
                else:
                    service.suspend_all("other")
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=hammer, args=(seed,)) for seed in range(8)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
    finally:
        service.stop(timeout=10.0)
    assert not errors
    assert not service.running
    assert active["max"] == 1  # one worker: saves never overlap
    assert [message for message in recorder.messages("error") if "unexpectedly" in message] == []


def test_stop_from_the_worker_thread_does_not_deadlock():
    service = AutosaveService(poll_interval=0.01)
    stopped = threading.Event()

    def stop_from_inside():
        service.stop(timeout=5.0)
        stopped.set()
        return 0

    service.run_once = stop_from_inside  # type: ignore[method-assign]
    service.start()
    assert stopped.wait(5.0)
    assert wait_for(lambda: not service.running)
