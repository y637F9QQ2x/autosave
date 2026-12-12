"""Everything Autosave does with files: sessions and their worker, backup copies,
SQLite snapshots and checks, listing, pruning and restoring.

The pure logic (scheduling, retention, naming, settings, reports) lives in
:mod:`..core`, which never touches the file system.  Every file deletion goes
through :mod:`.deletion`.
"""
