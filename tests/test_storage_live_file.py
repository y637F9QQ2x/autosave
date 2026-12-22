"""LiveFiles: reading the database Binary Ninja has open without releasing its locks."""

from __future__ import annotations

import os
import threading

import pytest

from autosave.storage import live_file
from autosave.core.errors import RotationError
from autosave.storage.live_file import FileReader, LiveFiles, default_process_locks, read_prefix


@pytest.fixture
def data_file(tmp_path):
    path = tmp_path / "db.bndb"
    path.write_bytes(bytes(range(256)) * 40)
    return path


def tracked_opens(monkeypatch):
    opened: list[str] = []
    closed: list[int] = []
    real_open = live_file._open_descriptor
    real_close = live_file._close_quietly

    def opening(path):
        opened.append(path)
        return real_open(path)

    def closing(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(live_file, "_open_descriptor", opening)
    monkeypatch.setattr(live_file, "_close_quietly", closing)
    return opened, closed


def test_locks_belong_to_the_process_everywhere_but_windows(monkeypatch):
    monkeypatch.setattr(live_file.os, "name", "posix")
    assert default_process_locks() is True
    monkeypatch.setattr(live_file.os, "name", "nt")
    assert default_process_locks() is False


def test_the_default_follows_the_platform_constant(monkeypatch):
    monkeypatch.setattr(live_file, "PROCESS_WIDE_LOCKS", True)
    assert LiveFiles().process_locks is True
    monkeypatch.setattr(live_file, "PROCESS_WIDE_LOCKS", False)
    assert LiveFiles().process_locks is False
    assert LiveFiles(process_locks=True).process_locks is True


def test_per_handle_locks_open_and_close_for_every_read(data_file, monkeypatch):
    opened, _ = tracked_opens(monkeypatch)
    live = LiveFiles(process_locks=False)
    for _ in range(3):
        with live.reader(str(data_file)) as reader:
            assert reader.read(0, 4) == b"\x00\x01\x02\x03"
        assert live.kept == 0
    assert len(opened) == 3
    os.remove(data_file)  # nothing keeps it open (Windows refuses to delete open files)


def test_process_locks_keep_one_descriptor_per_file(data_file, monkeypatch):
    opened, closed = tracked_opens(monkeypatch)
    live = LiveFiles(process_locks=True)
    with live.reader(str(data_file)) as first:
        assert first.read(250, 10) == bytes(range(250, 256)) + bytes(range(4))
    with live.reader(str(data_file)) as second:
        assert second.read(len(data_file.read_bytes()) - 2, 100) == b"\xfe\xff"  # short at the end
        assert second.read(10**9, 5) == b""
        assert second.stat().st_size == 256 * 40
    assert len(opened) == 1 and live.kept == 1 and closed == []
    live.close()
    assert live.closed and live.kept == 0 and len(closed) == 1
    live.close()  # closing twice is harmless
    os.remove(data_file)


def test_reads_go_on_until_the_size_or_the_end(data_file, monkeypatch):
    calls = []

    def one_byte_at_a_time(fd, size, offset):
        calls.append((size, offset))
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, 1)

    monkeypatch.setattr(live_file, "_pread", one_byte_at_a_time)
    with LiveFiles(process_locks=True) as live, live.reader(str(data_file)) as reader:
        assert reader.read(3, 4) == b"\x03\x04\x05\x06"
        assert reader.read(5, 0) == b""
    assert calls == [(4, 3), (3, 4), (2, 5), (1, 6)]
    monkeypatch.setattr(live_file, "_pread", None)  # the Windows way: seek, then read
    with LiveFiles(process_locks=True) as live, live.reader(str(data_file)) as reader:
        assert reader.read(255, 2) == b"\xff\x00"


def test_shared_descriptors_serve_threads_correctly(data_file):
    expected = data_file.read_bytes()
    problems = []
    with LiveFiles(process_locks=True) as live:

        def work(start):
            for offset in range(start, len(expected), 97):
                with live.reader(str(data_file)) as reader:
                    if reader.read(offset, 13) != expected[offset : offset + 13]:
                        problems.append(offset)

        threads = [threading.Thread(target=work, args=(start,)) for start in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert live.kept == 1
    assert problems == []


def test_a_replaced_file_gets_a_new_descriptor_and_the_old_one_is_kept(data_file, monkeypatch):
    generation = [0]
    real_identity = live_file._identity
    monkeypatch.setattr(live_file, "_identity", lambda info: real_identity(info) + (generation[0],))
    opened, closed = tracked_opens(monkeypatch)
    live = LiveFiles(process_locks=True, max_retired=1)
    with live.reader(str(data_file)):
        pass
    generation[0] = 1  # what is at the path now is another file
    with live.reader(str(data_file)):
        pass
    assert len(opened) == 2 and live.kept == 2 and closed == []  # the replaced file's descriptor stays open
    generation[0] = 2
    with live.reader(str(data_file)) as outer:
        generation[0] = 3
        with live.reader(str(data_file)):
            assert live.kept == 4 and closed == []  # nothing is closed while a reader may use it
        assert live.kept == 4  # the outer reader still reads through a replaced file's descriptor
        assert outer.read(0, 2) == b"\x00\x01"
    assert len(opened) == 4 and live.kept == 2 and len(closed) == 2  # beyond max_retired: the oldest go
    live.close()
    assert live.kept == 0 and len(closed) == 4


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace a file that is open")
def test_a_really_replaced_file_is_read_anew(tmp_path):  # pragma: no cover - POSIX only
    path = tmp_path / "db.bndb"
    path.write_bytes(b"old")
    with LiveFiles(process_locks=True) as live:
        assert read_prefix(str(path), 3, live) == b"old"
        replacement = tmp_path / "new.bndb"
        replacement.write_bytes(b"new")
        os.replace(replacement, path)
        assert read_prefix(str(path), 3, live) == b"new"
        assert live.kept == 2


def test_close_waits_for_readers_in_use(data_file):
    live = LiveFiles(process_locks=True)
    with live.reader(str(data_file)) as reader:
        live.close()
        assert live.kept == 1
        assert reader.read(0, 2) == b"\x00\x01"  # still usable until the backup is done
    assert live.kept == 0
    with pytest.raises(RotationError, match="no longer open"):
        with live.reader(str(data_file)):
            pass


def test_holding_keeps_reading_possible_until_the_end(data_file, tmp_path):
    other = tmp_path / "db.bndb-wal"
    other.write_bytes(b"log")
    live = LiveFiles(process_locks=True)
    with live.hold() as held:
        assert held is live
        assert read_prefix(str(data_file), 1, live) == b"\x00"
        live.close()  # the session ends while its backup runs
        assert read_prefix(str(data_file), 1, live) == b"\x00"
        assert read_prefix(str(other), 3, live) == b"log"  # even a file not read before
        assert live.kept == 2
    assert live.kept == 0
    with pytest.raises(RotationError):
        read_prefix(str(data_file), 1, live)
    with live.hold():  # holding a closed one keeps nothing open and allows reading until the end
        assert read_prefix(str(data_file), 1, live) == b"\x00"
    assert live.kept == 0


def test_a_closed_live_files_without_process_locks_still_reads(data_file):
    live = LiveFiles(process_locks=False)
    live.close()
    with live.reader(str(data_file)) as reader:
        assert reader.read(0, 1) == b"\x00"


def test_missing_files_and_bad_arguments(tmp_path, data_file, monkeypatch):
    for process_locks in (False, True):
        live = LiveFiles(process_locks=process_locks)
        with pytest.raises(FileNotFoundError):
            with live.reader(str(tmp_path / "missing.bndb")):
                pass
        for bad in ("", "a\x00b", None, 5):
            with pytest.raises(ValueError):
                with live.reader(bad):  # type: ignore[arg-type]
                    pass
        with live.reader(str(data_file)) as reader:
            with pytest.raises(ValueError):
                reader.read(-1, 4)
            with pytest.raises(ValueError):
                reader.read(0, -4)
            with pytest.raises(TypeError):
                reader.read(0, True)
            with pytest.raises(TypeError):
                reader.read(1.5, 4)  # type: ignore[arg-type]
        live.close()
        assert live.kept == 0
    with pytest.raises(TypeError):
        LiveFiles(process_locks=1)  # type: ignore[arg-type]
    for bad in (-1, True, 1.0):
        with pytest.raises(ValueError):
            LiveFiles(max_retired=bad)  # type: ignore[arg-type]


def test_a_failure_right_after_opening_closes_the_descriptor(data_file, monkeypatch):
    closed = []
    real_close = os.close
    monkeypatch.setattr(live_file.os, "close", lambda fd: closed.append(fd) or real_close(fd))
    monkeypatch.setattr(live_file.os, "fstat", lambda fd: (_ for _ in ()).throw(OSError(5, "I/O error")))
    live = LiveFiles(process_locks=True)
    with pytest.raises(OSError, match="I/O error"):
        with live.reader(str(data_file)):
            pass
    monkeypatch.undo()
    assert len(closed) == 1 and live.kept == 0
    with live.reader(str(data_file)) as reader:  # the failure left nothing behind
        assert reader.read(0, 1) == b"\x00"
    live.close()


def test_opening_does_its_file_io_outside_the_lock_close_takes(data_file, monkeypatch):
    """close() runs on the main thread: it must never wait for a stat or open on a slow share."""
    live = LiveFiles(process_locks=True)
    held_during_io: list[bool] = []
    closer_done: list[bool] = []
    real_identity = live_file._identity
    real_open = live_file._open_descriptor

    def identity(info):
        held_during_io.append(live._lock.locked())
        return real_identity(info)

    def opening(path):
        held_during_io.append(live._lock.locked())
        # The UI closes the file while the worker is still opening it.
        closer = threading.Thread(target=lambda: (live.close(), closer_done.append(True)))
        closer.start()
        closer.join(30)  # a hang guard, not a time budget: close() must not need this thread
        return real_open(path)

    monkeypatch.setattr(live_file, "_identity", identity)
    monkeypatch.setattr(live_file, "_open_descriptor", opening)
    with live.reader(str(data_file)) as reader:
        assert closer_done == [True]  # close() returned while the descriptor was being opened
        assert live.closed and live.kept == 1  # ... and left it to this reader
        assert reader.read(0, 4) == b"\x00\x01\x02\x03"
    assert held_during_io and not any(held_during_io)  # os.stat, open and os.fstat ran unlocked
    assert live.kept == 0  # the last reader closed it
    with pytest.raises(RotationError):
        with live.reader(str(data_file)):
            pass


def test_concurrent_openers_share_one_kept_descriptor(data_file, monkeypatch):
    opened, _ = tracked_opens(monkeypatch)
    live = LiveFiles(process_locks=True)
    start = threading.Barrier(4)
    results: list[bytes] = []

    def read():
        start.wait()
        with live.reader(str(data_file)) as reader:
            results.append(reader.read(1, 2))

    threads = [threading.Thread(target=read) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert results == [b"\x01\x02"] * 4 and len(opened) == 1 and live.kept == 1
    live.close()
    assert live.kept == 0


def test_closing_ignores_descriptors_that_are_already_gone(data_file):
    live = LiveFiles(process_locks=True)
    with live.reader(str(data_file)) as reader:
        os.close(reader._fd)  # something else closed it
    live.close()
    assert live.kept == 0


def test_read_prefix(data_file):
    assert read_prefix(str(data_file), 3) == b"\x00\x01\x02"
    with LiveFiles(process_locks=True) as live:
        assert read_prefix(str(data_file), 3, live) == b"\x00\x01\x02"
        assert live.kept == 1
    closed = LiveFiles(process_locks=True)
    closed.close()
    with pytest.raises(RotationError):
        read_prefix(str(data_file), 3, closed)


def test_file_reader_is_a_thin_view(data_file):
    fd = os.open(str(data_file), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        reader = FileReader(str(data_file), fd, threading.Lock())
        assert reader.path == str(data_file) and reader.read(1, 1) == b"\x01"
    finally:
        os.close(fd)
