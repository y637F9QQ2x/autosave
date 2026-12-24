# Autosave

Periodic database autosave with rolling backups for Binary Ninja.

Autosave saves the database (`.bndb`) of the files you open in the Binary Ninja
user interface a few minutes after you change something, and keeps timestamped,
verified backup copies of each database: every recent one, plus one per hour and
one per day further back.

## Installation

Install it from the Extension Manager (**Plugins > Manage Extensions**), or clone
(or copy) this repository into the Binary Ninja user plugins folder (**Plugins >
Open Plugin Folder...**) and restart Binary Ninja:

```
git clone https://github.com/y637F9QQ2x/autosave
```

The folder name does not matter. It needs Binary Ninja build 10601 or later with
Python 3 and no other packages.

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
  while the file stays open. If it cannot be made, a warning is logged and the
  autosave still runs (as it does when you cancel that backup).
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
  says so. Here and for the size limit below, a database's size includes its
  write-ahead log (`<database>-wal`), whose changes end up in the copy too.
* **Which backups are kept.** For each database, Autosave keeps
  * the newest `autosave.maxBackups` backups (default: 10),
  * the newest backup of each of the last `autosave.keepHourly` hours (default: 24),
  * the newest backup of each of the last `autosave.keepDaily` days (local days;
    default: 7),

  all counted back from the newest backup, so the history of a database you have
  not opened for a while is not thinned away. (A backup named more than an hour
  after the current time, made while the system clock was ahead, does not count
  as the newest one here.) Everything else is deleted. With the defaults, a
  database you work on all day keeps about the last 50 minutes in full detail,
  the last day hour by hour and the last week day by day (at most 41 files).
  `autosave.maxBackupSizeMiB` (default: 2048 MiB) limits the total size of the
  kept backups: when it is reached, the oldest backups go first, so a large
  database may keep a much shorter history than the settings above ask for
  (a warning is logged, and Show Status says so). The newest
  backup and the one from before the first autosave are always kept, even when
  together they exceed the limit. A database that alone is larger than the limit
  is not backed up at all (a warning is logged once, and Show Status says so).
* **Only its own files are deleted.** Autosave deletes nothing but its own
  backups (files whose names the backup name template produces for that
  database) and its own temporary copies (`.autosave-*.tmp`, with the journal
  files SQLite writes next to them), and only directly inside their folder;
  links are never followed.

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

## Usage

All commands are in **Plugins > Autosave**:

| Command | What it does |
| --- | --- |
| Enable for This File | Start autosaving the current file (needed when `autosave.enabled` is off). Also undoes a **Disable for This File** that was kept for later openings. Warns when the file cannot be saved yet. |
| Disable for This File | Stop autosaving the current file until it is closed. It then asks whether to keep the file off when it is opened again; that choice is stored in the file's database (see [Limitations](#limitations)). |
| Save and Back Up Now | Save the current file's database now and back it up (when backups are on). The outcome is shown in a message box. |
| Show Status | A report of every autosaved file: state, next save, last save, backups made and kept, the backup folder, last problem. |
| Pause All Files | Stop saving and backing up every file (including files opened later) until **Resume All Files** or until Binary Ninja restarts. **Save and Back Up Now** still works. |
| Resume All Files | Undo **Pause All Files**. |
| Open Backup Folder | Show the folder with the current file's backups in the system file manager. |
| Restore a Backup... | Pick one of the current file's backups (newest first, with local time, age and size), save it as a new database, and open it if you like. The open database is never replaced. |

## Settings

All settings are in **Settings > Autosave**. Changes take effect within about ten
seconds, also for files that are already open.

All of these settings are taken from your user settings only: Binary Ninja does
not store them in a file's database or a project, so a change reaches every
open file, and a database or project from someone else cannot change them: it
cannot send your backups elsewhere (to a network share, say), make them use more
space, or turn autosaving on for itself. A folder you set yourself may be
anywhere, a network folder included. To keep one file from being autosaved, use
**Disable for This File** and keep it off when it is opened again.

| Setting | Title | Default | Meaning |
| --- | --- | --- | --- |
| `autosave.enabled` | Start Automatically | on | Autosave every file opened in the user interface. Turning it off also stops autosaving the open files it started; files enabled with **Enable for This File** keep autosaving. Turning it back on picks up open files as soon as you work in them. |
| `autosave.intervalSeconds` | Save Delay (Seconds) | 300 | Seconds between the first unsaved change and the save (30 to 86400). |
| `autosave.maxDeferSeconds` | Longest Postponement During Analysis (Seconds) | 1800 | Longest postponement while analysis runs; 0 waits for idle analysis (0 to 86400). |
| `autosave.createDatabase` | Create Missing Databases | off | Create `<file>.bndb` for modified files that have no database (never overwrites). |
| `autosave.trimSnapshots` | Trim Snapshots When Saving | off | Trim older database snapshots when autosaving (smaller databases, no snapshot history). |
| `autosave.backupsEnabled` | Keep Rolling Backups | on | Back up the database after every autosave and every save made outside Autosave. |
| `autosave.baselineBackup` | Back Up Before the First Autosave | on | Back up a database as it was before Autosave first writes to it. |
| `autosave.backupDirectory` | Backup Folder | empty | Where backups go; see below. |
| `autosave.backupNaming` | Backup File Name | `{stem}.{timestamp}{ext}` | Backup file name template; see below. |
| `autosave.maxBackups` | Recent Backups to Keep | 10 | Newest backups always kept per database (1 to 1000). |
| `autosave.keepHourly` | Hourly Backups (Hours) | 24 | Hours for which the newest backup of each hour is also kept (0 to 720). |
| `autosave.keepDaily` | Daily Backups (Days) | 7 | Days for which the newest backup of each day is also kept (0 to 3650). |
| `autosave.maxBackupSizeMiB` | Backup Size Limit (MiB) | 2048 | Total size of the kept backups per database in MiB; 0 means no limit. |
| `autosave.thoroughCheck` | Thorough Backup Check | off | Check backups with SQLite's full `integrity_check` instead of `quick_check`. |

Out-of-range numbers are clamped and an unusable backup file name template falls
back to the default; both are reported in the log.

### Backup folders

* With `autosave.backupDirectory` empty, the backups of `C:\work\sample.exe.bndb`
  go to `C:\work\sample.exe.bndb.backups\`. A database file name longer than 192
  bytes (UTF-8) is shortened there and followed by the first 12 hex digits of the
  SHA-256 of its full path, so two long names that only differ at the end never
  share a folder.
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
templates that produce reserved names such as `CON`. A database whose name would
start such a name (for example `aux.bndb` or `con.exe.bndb`) gets backups named
`_aux.<time>.bndb` and `_con.exe.<time>.bndb`. The default produces names like
`sample.exe.20261129T173045.123Z.bndb`. Names use UTC so they sort correctly
everywhere; Show Status and **Restore a Backup...** show local times. A new backup
is always named later than the existing ones, even if the system clock was turned
back (by up to an hour), so names stay unique and in order. Only files whose names
match the current template are considered backups; after changing the template,
backups with the old naming are no longer pruned.

## Restoring a backup

Use **Plugins > Autosave > Restore a Backup...**: choose a backup from the list
(newest first, with its local time, age and size), choose where to save the copy
(by default `<name>.restored-<date>-<time>.bndb` next to the database), and open
it. The copy is written atomically and compared with the backup; the status bar
shows its progress, and it can be cancelled there. The open database and the
backups are never changed: a name that is an open database Autosave handles, a
backup, or a file in the backup folder is refused. A backup is an ordinary
database, so you can also open it directly with **File > Open** (open a copy if
you plan to change it, so the backup stays as it was).

## Limitations

* Automatic autosaving needs the user interface: Autosave learns about opened and
  closed files from it. In headless scripts nothing is autosaved automatically. If
  the notifications cannot be subscribed to, Autosave stays off and says so in the
  log and in Show Status.
* Saves run on Binary Ninja's main thread, so the user interface is busy while one
  runs.
* Backups of saves made outside Autosave are made only for files Autosave is
  autosaving.
* "Disable for This File" lasts until the file is closed unless you choose to keep
  the file off when it is opened again. That choice is kept in the file's own
  metadata (`autosave.state`), so it reaches the database only when the file is
  next saved (Binary Ninja then counts the file as changed), and it travels with
  the database. **Enable for This File** removes it again. A database can use it
  only to keep itself from being autosaved, never to turn autosaving on.
* Earlier versions of Autosave let Binary Ninja copy some of its settings into
  each file's database when the file was first opened. Such copies are ignored:
  every setting is read from your user settings.
* On Linux and macOS, a database is not backed up while one of Binary Ninja's
  transactions is changing it (the backup fails and the next one tries again),
  and the file descriptor Autosave keeps on it is closed only when the file is
  closed or Autosave stops for it; if Binary Ninja happens to be writing the
  database at that moment, its locks on the file are released early.

## Prior art

Autosave is a small, independent helper that covers only part of what the tools
below offer, and it owes them a great deal. With sincere thanks to:

* **Binary Ninja** by [Vector 35](https://binary.ninja/) (commercial software; its
  [Python API](https://github.com/Vector35/binaryninja-api) is MIT-licensed).
  Autosave does no saving of its own: Binary Ninja's database snapshots
  (`save_auto_snapshot`) do it. An autosave interval for databases has long been
  requested of Binary Ninja itself
  ([binaryninja-api#2388](https://github.com/Vector35/binaryninja-api/issues/2388),
  opened by nshp); Autosave only tries to help in the meantime, and a built-in
  feature would be its natural home.
* **Binja Snapshot Manager** by d0minik
  ([d0mnik/binja_snapshot_manager](https://github.com/d0mnik/binja_snapshot_manager),
  AGPL-3.0), a Binary Ninja plugin that takes, restores and deletes snapshots of
  a database's state from the user interface. It came before Autosave, and for
  keeping and restoring states by hand it is the tool to reach for.
* **IDA Pro** by [Hex-Rays](https://hex-rays.com/) (commercial software), whose
  [database snapshots](https://docs.hex-rays.com/ida-actions/savebasesnap) have
  long let analysts keep and restore earlier states of their work. Autosave's
  restorable backups serve a similar purpose for Binary Ninja databases.
* **SQLite** by D. Richard Hipp and the SQLite developers
  ([public domain](https://www.sqlite.org/copyright.html)). The consistent copies
  and the checks rely on SQLite and its documentation: the
  [online backup API](https://www.sqlite.org/backup.html) (through Python's
  standard `sqlite3` module), `PRAGMA quick_check` and `integrity_check`, the
  [database file format](https://www.sqlite.org/fileformat2.html) and
  [How To Corrupt An SQLite Database File](https://www.sqlite.org/howtocorrupt.html).
* **binjahub** by [matteyeux](https://github.com/matteyeux/binjahub) (WTFPL), a
  Binary Ninja plugin and HTTP API that keeps databases on a remote server.

No code from these projects is used; this implementation follows the public
Binary Ninja Python API and SQLite documentation. Autosave is not affiliated with
or endorsed by Vector 35, d0minik, Hex-Rays, the SQLite developers or matteyeux.

## Development

The plugin is split into a pure-Python core (`autosave/core`, standard library
only and without any file access: the scheduler state machine, retention policy,
naming templates, SQLite header parsing, settings validation and status report),
the file-system layer (`autosave/storage`: the autosave sessions and their
worker, backup rotation and restoring, SQLite snapshots and integrity checks),
the Binary Ninja adapter (`autosave/bn_adapter.py`) and the registration code
(`autosave/plugin.py`). Every file deletion goes through one audited function,
`autosave/storage/deletion.py`, which deletes only Autosave's own temporary
copies and backups after checking that each lies directly in its folder, is not
a link and has one of Autosave's names; `tests/test_engineering_rules.py` checks
that no other code deletes files.

Run the tests with `python -m pytest tests/` (CI runs `python -m coverage run -m
pytest tests/` and `python -m coverage report`). They run against a stand-in for
the Binary Ninja API in `tests/fake_binaryninja`, so no Binary Ninja license is
needed. The SQLite code is tested against databases written by Python's `sqlite3`
module, including write-ahead-log databases, damaged copies, databases another
connection keeps locked, and the lock-free copy used on Linux and macOS (which
runs on every platform in the tests). The core modules have seeded fuzz tests,
and the core and storage modules together have more than 90% line and branch
coverage. CI runs the suite on Linux and Windows with Python 3.10 through 3.13.

| Environment variable | Effect |
| --- | --- |
| `BN_API_PATH` | The `python` folder of a Binary Ninja installation. When it is set, or an installation is found in a usual place, `tests/test_api_conformance.py` checks the stand-in's signatures, enum values and user-interface names against the installed API; otherwise those tests are skipped. |
| `AUTOSAVE_PERF` | When set, the tests that time their work also check it against a time budget. By default they check only the results, since shared CI machines are slower. |

## License

No third-party code or data is bundled, with one exception:
`.github/workflows/release.yml` is the release workflow template of Vector35's
[sample_plugin](https://github.com/Vector35/sample_plugin) (MIT License), copied
unmodified as its header invites plugin authors to do. The tests create every
database they use, and the stand-ins for Binary Ninja in `tests/fake_binaryninja`
were written for these tests; they reproduce only the names, signatures and enum
values of the public Binary Ninja Python API (Vector 35, MIT license) that
Autosave uses.

MIT, see [LICENSE](LICENSE).
