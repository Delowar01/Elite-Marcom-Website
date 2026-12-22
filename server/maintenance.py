"""One restore at a time, and nobody saving into the middle of it.

A restore replaces most of what the panel owns, in files and in the database,
and takes seconds. Two at once, or a save landing half way through one, would
leave a website that is neither the backup nor what was there before. So a
restore runs **alone**, and everything that writes what a restore replaces
says that it is **writing**: any number may write together, none while a
restore runs, and a restore waits for those already at it.

The lock is SQLite's own, on an empty file of its own. It holds between the
processes of a server as well as between its threads, on Windows and on Linux
alike, and the operating system lets go of it when a process dies, so a
restore that was killed can never leave the panel locked.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from . import config

#: How long a restore waits for saves that are already running to finish.
WAIT_S = 15.0


class Busy(Exception):
    """Somebody else holds it. Says so in words an admin can act on."""


class Taken(Busy):
    """And not a restore that others have to wait for: another of the same kind."""


def _open(wait: float, name: str = "restore-lock.db") -> sqlite3.Connection:
    config.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(config.RUNTIME_DIR / name, timeout=wait,
                           isolation_level=None, check_same_thread=False)


@contextmanager
def _nobody_else(conn: sqlite3.Connection, busy: str):
    try:
        try:
            conn.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise Taken(busy) from None
        yield
    finally:
        conn.close()


@contextmanager
def writing():
    """Held around anything that writes what a restore replaces."""
    conn = _open(0)
    try:
        try:
            conn.execute("BEGIN")
            conn.execute("SELECT 1 FROM sqlite_master").fetchone()      # takes the shared lock
        except sqlite3.OperationalError:
            raise Busy("A backup is being restored. Nothing was saved; please try again "
                       "in a minute.") from None
        yield
    finally:
        conn.close()


@contextmanager
def alone(wait: float | None = None):
    """Held by a restore, from its first check to its last file."""
    with _nobody_else(_open(WAIT_S if wait is None else wait),
                      "Another restore, or something still being saved, is in the way. "
                      "Nothing was changed; please try again in a minute."):
        yield


@contextmanager
def one_backup():
    """Held while a backup is made, checked or restored. Each of those may take
    all the memory and all the room on the disk that there is for it, so there
    is one at a time; saving goes on meanwhile. Whoever comes second is told
    so at once: those who wait would hold the threads the website runs on.

    An import that is being checked is waited for, by the one backup that got
    this far: eighty megabytes were uploaded for it."""
    with _nobody_else(_open(0, "backup-lock.db"),
                      "Another backup is being made, checked or restored. Nothing was changed; "
                      "please try again in a minute."), \
         _nobody_else(_open(WAIT_S, "import-lock.db"),
                      "A rental import is being checked. Nothing was changed; please try again "
                      "in a minute."):
        yield


@contextmanager
def one_check():
    """Held while a rental import is checked, which may need most of the memory
    too: one at a time, and not beside a backup."""
    with _nobody_else(_open(0, "import-lock.db"),
                      "Another import is being checked, or a backup is being made or restored. "
                      "Please try again in a minute."):
        yield
