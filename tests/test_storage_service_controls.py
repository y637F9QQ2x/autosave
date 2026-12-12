"""AutosaveService: pausing, opt-outs, origins, Start Automatically, per-file
settings, backup requests, jobs and user-facing notifications."""

from __future__ import annotations

import pytest

from autosave.core.config import AutosaveConfig
from autosave.core.scheduler import Action
from autosave.storage.service import AutosaveService, Job
from autosave.storage.session import AUTO, NO_PROGRESS, USER


@pytest.fixture
def database(tmp_path, database_file):
    path = tmp_path / "sample.exe.bndb"
    path.write_bytes(database_file(b"initial"))
    return path


class Recorder:
    def __init__(self):
        self.events: list[tuple[str, str]] = []
        self.notes: list[tuple[str, str]] = []
        self.jobs: list[tuple[object, str]] = []

    def on_event(self, level, message):
        self.events.append((level, message))

    def on_notify(self, level, message):
        self.notes.append((level, message))

    def runner(self, task, label):
        self.jobs.append((task, label))
        task()

    def messages(self, contains=""):
        return [message for _, message in self.events if contains in message]


def make_service(clock, wall, recorder, **kwargs):
    kwargs.setdefault("threaded", False)
    kwargs.setdefault("config", AutosaveConfig(baseline_backup=False))
    return AutosaveService(
        on_event=recorder.on_event, on_notify=recorder.on_notify, runner=recorder.runner, clock=clock,
        wall_clock=wall, **kwargs,
    )


class ConfiguredOps:
    """FakeOps with per-file settings (like Binary Ninja's resource scope)."""

    def __init__(self, ops, config, warnings=()):
        self._ops = ops
        self.config = config
        self.warnings = warnings
        self.reads = 0
        self.fail = False

    def __getattr__(self, name):
        return getattr(self._ops, name)

    def read_config(self):
        self.reads += 1
        if self.fail:
            raise RuntimeError("settings backend error")
        return self.config, self.warnings


def test_jobs_bind_progress_and_run_their_session(database, clock, wall, fake_ops):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    service.request_save("a", fake_ops(str(database)), name="sample.exe.bndb")
    assert service.run_once() == 1
    ((job, label),) = recorder.jobs
    assert isinstance(job, Job) and job.cancellable and label == "Autosave: saving sample.exe.bndb"
    assert job.progress is NO_PROGRESS and [event.kind for event in job.events] == ["saved", "backed_up"]
    texts = []

    class Progress:
        cancelled = False

        def report(self, text):
            texts.append(text)

    binding = AutosaveService(runner=lambda task, label: (task.bind(Progress()), task()), clock=clock, wall_clock=wall,
                              threaded=False, config=AutosaveConfig(baseline_backup=False))
    binding.request_save("b", fake_ops(str(database)))
    binding.run_once()
    assert any(text.startswith("Autosave: backing up sample.exe.bndb") for text in texts)


def test_backup_requests(database, clock, wall, fake_ops):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    assert service.request_backup("missing") is False
    service.request_save("one-off", fake_ops(str(database)))
    assert service.request_backup("one-off") is False  # only autosaved files
    service.run_once()
    service.add("a", fake_ops(str(database)), name="sample.exe.bndb")
    assert service.request_backup("a") is True
    assert service.run_once() == 1
    assert recorder.jobs[-1][1] == "Autosave: backing up sample.exe.bndb"
    assert recorder.messages("(it was saved outside Autosave)")


def test_pause_and_resume_all(database, clock, wall, fake_ops):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    ops = fake_ops(str(database))
    service.add("a", ops)
    assert not service.paused and service.pause_all() == 1 and service.paused
    service.add("b", fake_ops(str(database)))  # opened while paused: paused too
    assert all(status.held for status in service.statuses())
    ops.status["modified"] = True
    for _ in range(3):
        clock.advance(1000)
        assert service.run_once() == 0
    assert ops.saves == []
    service.request_save("a")  # the user asks: it happens anyway
    assert service.run_once() == 1 and len(ops.saves) == 1
    assert service.resume_all() == 2 and not service.paused
    assert not any(status.held for status in service.statuses())


def test_opt_outs_last_until_the_file_is_forgotten(database, clock, wall, fake_ops):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    service.add("a", fake_ops(str(database)), origin=AUTO)
    assert service.remove("a", opt_out=True) and service.opted_out("a")
    assert not service.remove("a", opt_out=True)
    assert service.add("a", fake_ops(str(database)), origin=USER) and not service.opted_out("a")
    service.remove("a", opt_out=True)
    service.forget("a")
    assert not service.opted_out("a") and not service.contains("a")
    service.add("b", fake_ops(str(database)))
    service.forget("b")
    assert not service.contains("b")
    service.forget("never-seen")


def test_the_users_choice_outlives_start_automatically(database, clock, wall, fake_ops):
    recorder = Recorder()
    settings = {"config": AutosaveConfig(baseline_backup=False)}
    service = make_service(clock, wall, recorder, config_provider=lambda: (settings["config"], ()))
    service.add("auto", fake_ops(str(database)), name="auto.bndb", origin=AUTO)
    service.add("user", fake_ops(str(database)), name="user.bndb", origin=USER)
    service.add("upgraded", fake_ops(str(database)), name="upgraded.bndb", origin=AUTO)
    assert service.add("upgraded", fake_ops(str(database)), origin=USER) is False  # already on: just remembered
    assert service.status("upgraded").origin == USER
    assert not service.adopting
    settings["config"] = AutosaveConfig(auto_start=False, baseline_backup=False)
    service.refresh_config(force=True)
    service.run_once()
    assert not service.contains("auto") and service.contains("user") and service.contains("upgraded")
    assert recorder.messages("Autosave stopped for auto.bndb: Start Automatically was turned off.")
    assert not service.adopting
    settings["config"] = AutosaveConfig(baseline_backup=False)
    service.refresh_config(force=True)
    assert service.adopting  # the UI may now pick up open files
    settings["config"] = AutosaveConfig(auto_start=False, baseline_backup=False)
    service.refresh_config(force=True)
    assert not service.adopting


def test_per_file_settings(database, clock, wall, fake_ops):
    recorder = Recorder()
    service = make_service(clock, wall, recorder, config_provider=lambda: (AutosaveConfig(baseline_backup=False), ()))
    inner = fake_ops(str(database))
    ops = ConfiguredOps(inner, AutosaveConfig(interval=45, baseline_backup=False), warnings=("intervalSeconds: x",))
    service.add("a", ops, name="big.bndb")
    inner.status["modified"] = True
    service.run_once()
    assert service.status("a").seconds_until_save == 45
    assert ops.reads == 1
    service.run_once()
    assert ops.reads == 1  # cached until the settings are reloaded
    clock.advance(45)
    assert service.run_once() == 1
    assert ops.reads == 2  # the reload after 10 s re-read the file's settings too
    assert recorder.messages("Autosave setting of big.bndb: intervalSeconds: x") == [
        "Autosave setting of big.bndb: intervalSeconds: x"]  # reported once
    ops.fail = True
    clock.advance(20)
    service.run_once()
    assert recorder.messages("could not read the settings of sample.exe.bndb")  # named after its view by now
    ops.config = "not a config"
    ops.fail = False
    clock.advance(20)
    service.run_once()
    assert service.config_for(service._sessions["a"]) == service.config


def test_auto_sessions_with_start_automatically_off_for_their_file(database, clock, wall, fake_ops):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    ops = ConfiguredOps(fake_ops(str(database)), AutosaveConfig(auto_start=False))
    service.add("a", ops, name="private.bndb", origin=AUTO)
    service.run_once()
    assert not service.contains("a")


def test_notifications_reach_the_user_and_sink_errors_are_ignored(database, clock, wall, fake_ops, tmp_path):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    service.request_save("a", fake_ops(str(database)), name="sample.exe.bndb")
    service.run_once()
    ((level, message),) = recorder.notes
    assert level == "info" and message.startswith("Autosave saved sample.exe.bndb and backed it up to ")
    service.request_save("b", fake_ops(None, original_path=str(tmp_path / "x.exe")), name="x.exe")
    service.run_once()
    assert recorder.notes[-1][0] == "warn" and "has no database yet" in recorder.notes[-1][1]

    def broken(level, message):
        raise RuntimeError("no UI")

    quiet = AutosaveService(on_notify=broken, clock=clock, wall_clock=wall, threaded=False,
                            config=AutosaveConfig(baseline_backup=False))
    quiet.request_save("a", fake_ops(str(database)))
    assert quiet.run_once() == 1
    silent = AutosaveService(clock=clock, wall_clock=wall, threaded=False)
    silent.request_save("a", fake_ops(str(database)))
    assert silent.run_once() == 1


def test_statuses_with_the_backups_on_disk(database, clock, wall, fake_ops):
    recorder = Recorder()
    service = make_service(clock, wall, recorder)
    service.request_save("a", fake_ops(str(database)))
    service.add("b", fake_ops(str(database)))
    service.request_save("b")
    service.run_once()
    (status,) = service.statuses(inventory=True)
    assert status.inventory is not None and status.inventory.count == 2
    assert service.statuses()[0].inventory is None


def test_a_job_is_a_plain_callable_for_simple_runners(database, clock, wall, fake_ops):
    from autosave.storage.session import AutosaveSession

    session = AutosaveSession(fake_ops(str(database)), AutosaveConfig(baseline_backup=False), clock=clock, wall_clock=wall)
    session.request_save()
    action, _ = session.poll()
    job = Job(session, action)
    job()
    assert action is Action.SAVE and [event.kind for event in job.events] == ["saved", "backed_up"]
