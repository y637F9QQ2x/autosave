# Autosave

Periodic database autosave with rolling backups for Binary Ninja.

Autosave saves the database (`.bndb`) of the files you open in the Binary Ninja
user interface a few minutes after you change something, and keeps timestamped,
verified backup copies of each database: every recent one, plus one per hour and
one per day further back.

## How it works

### Saving

* **Only changed files are saved.** A file without unsaved changes is never saved.
  When Autosave first sees unsaved changes, it schedules a save
  `autosave.intervalSeconds` later (default: 300 seconds). Further changes do not
  push the save back. If the changes disappear in the meantime (you saved or undid
  them), nothing is saved.
* **Saving waits for analysis.** A save that falls due while analysis is running
  is postponed: it is checked again after 15 seconds, then after 30, 60 and 120
  seconds, and every 120 seconds after that. Once a save has been postponed for
  `autosave.maxDeferSeconds` (default: 1800 seconds) it happens even though
  analysis is still running; `0` waits until analysis is idle.
* **Saving waits for dialogs.** The save runs on Binary Ninja's main thread, and it
  is skipped (and tried again a little later) while a modal dialog is open.
* **Failed saves are retried** after 30 seconds, doubling up to 10 minutes while
  they keep failing. Every failure is written to the log.
* Saves use Binary Ninja's `save_auto_snapshot`, which adds a snapshot to the
  file's existing database. Every snapshot keeps undo data, so frequent autosaves
  make the database (and each backup of it) grow faster than occasional manual
  saves. Turn on `autosave.trimSnapshots` to let Binary Ninja trim older snapshots
  while autosaving; the database stays smaller, but its snapshot history is lost.
* While a save or backup runs, the status bar shows its progress. A backup can be
  cancelled there; a save is never interrupted halfway.

### Backups

* **When.** A backup is made after every autosave, after **Save and Back Up
  Now**, and after you save the file yourself (**File > Save**, or a script that
  saves it): the user interface reports such saves, and as a fallback Autosave
  notices when the database file changes without it. In addition, before
  Autosave first writes to a database after it was opened, it backs the database
  up as it was (`autosave.baselineBackup`, on by default), unless a backup made
  after the database's last change already exists. That copy is never deleted
  while the file stays open, so a bad autosave can always be undone.
* **Consistent copies.** Binary Ninja keeps its database (an SQLite file) open. A
  plain file copy could miss changes that SQLite still holds in its write-ahead
  log, or catch the file mid-transaction. On Windows, Autosave therefore copies
  databases with SQLite's online backup API (through Python's standard `sqlite3`
  module, opening the database read-only), which produces a consistent snapshot
  in every journal mode. Files SQLite cannot read are copied byte for byte and
  compared with the original by SHA-256; a database with an unfinished
  transaction journal or pending write-ahead log is never copied that way.
* **Linux and macOS.** There, file locks belong to the whole process, not to one
  open file: a second SQLite library in Binary Ninja's process (Python's
  `sqlite3`) would not be kept out while Binary Ninja writes, and closing its
  connection would release Binary Ninja's own locks on the database, so another
  program could then write to it at the same time ("How To Corrupt An SQLite
  Database File", section 2.2.1). Autosave therefore never opens the open
  database with Python's `sqlite3` on these systems. It reads the database (and
  its write-ahead log, if it has one) through one file descriptor that stays
  open until the file is closed or Autosave stops for it, so no backup closes a
  descriptor of the database while Binary Ninja may be writing it. The copy is
  kept only if no transaction was in progress before and after it and neither
  file changed meanwhile (sizes, times and SQLite headers); otherwise it is made
  again. SQLite then folds the copied log into the private copy, which is checked
  like every backup.
* **Locked databases.** A backup waits about 30 seconds at most while another
  connection (Binary Ninja saving, or another program) keeps the database
  locked, and gives up if the database changes so often that the copy has to
  start over more than 20 times. It then fails ("the last one failed" in Show
  Status), nothing is deleted, and the next backup tries again; autosaving of the
  other open files goes on in the meantime.
* **Verified copies.** Every copy is checked before it gets its final name: the
  SQLite header and length, then SQLite's `PRAGMA quick_check` (or the slower
  `integrity_check` with `autosave.thoroughCheck`). A copy that fails is deleted,
  the problem is logged, and **no older backup is deleted**, so saving a damaged
  database can never rotate out the good backups.
* **Atomic.** The copy is written to a temporary file, flushed to disk and then
  renamed, so a backup is either complete or absent.
* **Disk space.** No copy is made when it would leave less free space on the
  drive than the database's size (at least 64 MiB), so a backup never takes the
  space Binary Ninja needs for its next save. A warning is logged and Show Status
  says so.
* **Which backups are kept.** For each database, Autosave keeps
  * the newest `autosave.maxBackups` backups (default: 10),
  * the newest backup of each of the last `autosave.keepHourly` hours (default: 24),
  * the newest backup of each of the last `autosave.keepDaily` days (local days;
    default: 7),

  all counted back from the newest backup, so the history of a database you have
  not opened for a while is not thinned away. Everything else is deleted. With
  the defaults, a database you work on all day keeps about the last 50 minutes in
  full detail, the last day hour by hour and the last week day by day (at most 41
  files). The total size of the kept backups is limited by
  `autosave.maxBackupSizeMiB` (default: 2048 MiB); when the limit is reached the
  oldest backups go first. A database that alone is larger than the limit is not
  backed up at all (a warning is logged once, and Show Status says so).

### Files without a database

A binary that has never been saved as a database cannot be saved without choosing
a file name, so by default Autosave leaves it alone and logs, once, that it has no
database yet. Save it once (**File > Save**) and Autosave takes over.
**Enable for This File** and **Save and Back Up Now** say so in a message box.

With `autosave.createDatabase` turned on, Autosave instead creates `<file>.bndb`
next to the binary the first time it saves. It never overwrites an existing file:
if `<file>.bndb` already exists (checked again right before writing), it logs a
warning and does nothing. No database is ever created for files that belong to a
project or were extracted from a container.

### Files in projects

A database inside a Binary Ninja project is stored under an internal name in the
project's folder. Autosave never puts backups there: they go to
`<project folder>.autosave-backups/<file id>/` next to the project (or, with
`autosave.backupDirectory` set, to `<that folder>/project-<project id>/<file id>/`),
and they are named after the file's name in the project, for example
`malware.exe.20261129T173045.123Z.bndb`.

### Closing files

When the user interface starts closing a file, Autosave pauses that file, and no
file is saved while a modal dialog (such as the "save changes?" question) is open.
Once the file is closed, Autosave forgets it. If you cancel closing, autosaving
resumes as soon as you work in the file again (or after two minutes).

Autosave saves without asking. Changes that were autosaved *before* you closed the
file are in the database, even if you then answer "don't save". The backups hold
the earlier states.

## Commands

All commands are in **Plugins > Autosave**:

| Command | What it does |
| --- | --- |
| Enable for This File | Start autosaving the current file (needed when `autosave.enabled` is off). Warns when the file cannot be saved yet. |
| Disable for This File | Stop autosaving the current file until it is closed. |
| Save and Back Up Now | Save the current file's database now and back it up (when backups are on). The outcome is shown in a message box. |
| Show Status | A report of every autosaved file: state, next save, last save, backups made and kept, the backup folder, last problem. |
| Pause All Files | Stop saving and backing up every file (including files opened later) until **Resume All Files** or until Binary Ninja restarts. **Save and Back Up Now** still works. |
| Resume All Files | Undo **Pause All Files**. |
| Open Backup Folder | Show the folder with the current file's backups in the system file manager. |
| Restore a Backup... | Pick one of the current file's backups (newest first, with local time, age and size), save it as a new database, and open it if you like. The open database is never replaced. |

## Settings

All settings are in **Settings > Autosave**. Changes take effect within about ten
seconds, also for files that are already open. Every setting can also be set for
one project or one file (Binary Ninja's project and resource scopes), for example
a longer save delay for one large database, or `autosave.enabled` off for a file
that should never be autosaved.

| Setting | Default | Meaning |
| --- | --- | --- |
| `autosave.enabled` | on | Autosave every file opened in the user interface. Turning it off also stops autosaving the open files it started; files enabled with **Enable for This File** keep autosaving. Turning it back on picks up open files as soon as you work in them. |
| `autosave.intervalSeconds` | 300 | Seconds between the first unsaved change and the save (30 to 86400). |
| `autosave.maxDeferSeconds` | 1800 | Longest postponement while analysis runs; 0 waits for idle analysis (0 to 86400). |
| `autosave.createDatabase` | off | Create `<file>.bndb` for modified files that have no database (never overwrites). |
| `autosave.trimSnapshots` | off | Trim older database snapshots when autosaving (smaller databases, no snapshot history). |
| `autosave.backupsEnabled` | on | Back up the database after every autosave and every save made outside Autosave. |
| `autosave.baselineBackup` | on | Back up a database as it was before Autosave first writes to it. |
| `autosave.backupDirectory` | empty | Where backups go; see below. |
| `autosave.backupNaming` | `{stem}.{timestamp}{ext}` | Backup file name template; see below. |
| `autosave.maxBackups` | 10 | Newest backups always kept per database (1 to 1000). |
| `autosave.keepHourly` | 24 | Hours for which the newest backup of each hour is also kept (0 to 720). |
| `autosave.keepDaily` | 7 | Days for which the newest backup of each day is also kept (0 to 3650). |
| `autosave.maxBackupSizeMiB` | 2048 | Total size of the kept backups per database in MiB; 0 means no limit. |
| `autosave.thoroughCheck` | off | Check backups with SQLite's full `integrity_check` instead of `quick_check`. |

Out-of-range numbers are clamped and an unusable backup file name template falls
back to the default; both are reported in the log.

### Backup folders

* With `autosave.backupDirectory` empty, the backups of `C:\work\sample.exe.bndb`
  go to `C:\work\sample.exe.bndb.backups\`.
* With a folder set, every database gets its own subfolder there, named after the
  database plus the first 12 hex digits of the SHA-256 of its full path (for
  example `sample.exe.bndb-3f2a9c41d07e`). Databases with the same name in
  different places therefore never share, or delete, each other's backups. A
  relative folder is taken relative to the database's folder, and `~` stands for
  your home folder.
* Files in projects: see [Files in projects](#files-in-projects).

**Open Backup Folder** shows the folder of the current file.

### Backup names

The template has three placeholders:

* `{stem}`: the database file name without its last extension (`sample.exe`),
  required exactly once;
* `{timestamp}`: the UTC time of the backup in ISO 8601 basic format with
  milliseconds, for example `20261129T173045.123Z`, required exactly once;
* `{ext}`: the last extension including the dot (`.bndb`), optional.

`{{` and `}}` stand for literal braces. Characters that are not allowed in file
names on Windows (`< > : " / \ | ? *` and control characters) are rejected, as are
templates that produce reserved names such as `CON`. The default produces names
like `sample.exe.20261129T173045.123Z.bndb`. Names use UTC so they sort correctly
everywhere; Show Status and **Restore a Backup...** show local times. A new backup
is always named later than the existing ones, even if the system clock was turned
back, so names stay unique and in order. Only files whose names match the current
template are considered backups; after changing the template, backups with the old
naming are no longer pruned.

## Restoring a backup

Use **Plugins > Autosave > Restore a Backup...**: choose a backup from the list
(newest first, with its local time, age and size), choose where to save the copy
(by default `<name>.restored-<date>-<time>.bndb` next to the database), and open
it. The copy is written atomically and compared with the backup; the open
database and the backups are never changed. A backup is an ordinary database, so
you can also open it directly with **File > Open** (open a copy if you plan to
change it, so the backup stays as it was).

## Limitations

* Automatic autosaving needs the user interface: Autosave learns about opened and
  closed files from it. In headless scripts nothing is autosaved automatically. If
  the notifications cannot be subscribed to, Autosave stays off and says so in the
  log and in Show Status.
* Saves run on Binary Ninja's main thread, so the user interface is busy while one
  runs.
* Backups of saves made outside Autosave are made only for files Autosave is
  autosaving.
* "Disable for This File" lasts until the file is closed; to never autosave a file,
  turn `autosave.enabled` off for that file (resource scope).
* On Linux and macOS, a database is not backed up while one of Binary Ninja's
  transactions is changing it (the backup fails and the next one tries again),
  and the file descriptor Autosave keeps on it is closed only when the file is
  closed or Autosave stops for it; if Binary Ninja happens to be writing the
  database at that moment, its locks on the file are released early.

## Development

The plugin is split into a pure-Python core (`autosave/core`, standard library
only: the scheduler state machine, retention policy, backup rotation, SQLite
snapshot and integrity checks, naming templates, SQLite header check, settings
validation and status report), the Binary Ninja adapter
(`autosave/bn_adapter.py`) and the registration code (`autosave/plugin.py`).

Run the tests with `python -m pytest tests/`. They run against a stand-in for the Binary
Ninja API in `tests/fake_binaryninja`, so no Binary Ninja license is needed. When a
Binary Ninja installation is found (or `BN_API_PATH` points to its `python`
folder), `tests/test_api_conformance.py` checks the stand-in's signatures, enum
values and user-interface names against the installed API. The SQLite code is
tested against databases written by Python's `sqlite3` module, including
write-ahead-log databases, damaged copies, databases another connection keeps
locked, and the lock-free copy used on Linux and macOS (which runs on every
platform in the tests). The core modules have seeded fuzz
tests and more than 90% line and branch coverage. CI runs the suite on Linux,
Windows and macOS with Python 3.10 through 3.13.

## License

MIT, Copyright (c) 2026 Kazuma Matsumoto. See [LICENSE](LICENSE).
