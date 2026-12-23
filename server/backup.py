"""Elite Marcom admin — backups, restore and scheduled publishing (Phase 6).

A backup holds everything the panel owns: page content (all languages), pages
and vacancies created in the panel, design overrides, settings, rental
inventory, and the media library, its files included. Customer submissions are
deliberately NOT included — they are encrypted personal data with their own
retention rules and must not travel in an operational backup.

**Shared catalogue links are included**, because a client is holding one. A
link that stopped working after a restore would be a broken promise made to
somebody outside the company, so the backup carries the share rows, the frozen
snapshots, the photographs the live ones reference and their optional
documents. It does not carry a raw token and does not need to: the client has
it, and the database only ever stored its SHA-256.

**A backup this panel makes, this panel can restore.** One upload has a limit
(`MAX_RESTORE_BYTES`), so a backup that does not fit in one file is written as
several. They are uploaded one at a time, in any order, and nothing changes
until the last one is there. Nothing is ever left out to make a backup smaller.

**Everything in an uploaded backup is untrusted**, the member names and the
rows alike. A restore runs as the service account, so a name that leaves its
store is a file written anywhere that account can write, and some rows become
file names later: a page's slug is what publishing writes, a share's document
is what a public address reads. So the whole backup is read, measured and
judged before anything is changed, a row goes back only if the panel could
have saved it, what does not belong is left out and counted, and a file that
is malformed is refused with nothing touched.

**What a backup does not have, it says nothing about.** A list that is there
replaces what is on the server, and one that is there and empty empties it. One
that is not there is from before that part of the panel, and what is on the
server stays. Four lists are in every backup ever made (`_ALWAYS`), so a file
without one of those is not a whole backup and is refused.

**It runs beside other systems**, in a process that may use 512 MB of memory
and on a disk it shares. So a backup is never in memory whole, on the way out
or in: rows are read, judged and put aside on the disk one at a time
(`_rows`, `_Stage`) and files in pieces, and how much there is in all the files
of a backup together has a limit (`_open_set`), as has the room it may take
(`_check_room`). There is one of them at a time (`maintenance.one_backup`),
because each may use all of that. And because a few kilobytes can be made to
take far more than their length, whatever is kept while the rest is read has
a limit of its own.

**A restore is not one atomic step**, and this is what it is instead. Files
and database cannot be changed in the same instant. A restore runs alone
(`maintenance`): no other restore, and nobody saving. It writes down what it is
about to replace and keeps the old files (`_Swap`), then moves the new files
into place and commits the database, and the commit is what decides. Cut off
before it, the next start of the server puts the old files back; cut off after
it, there is nothing to undo. Between the first file and the commit, normally
well under a second, a visitor can be served the backup's artwork or rental
list on a page from before it. Not another client's catalogue: a picture is
named after its content and a document after its link.
"""
from __future__ import annotations

import codecs
import functools
import io
import json
import mmap
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
import zipfile
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import config, maintenance, memory, pictures
from .security import MAX_STRUCTURE, inside, json_loads, json_structure

MB = 1024 * 1024
BACKUP_VERSION = 1
#: One file of several. A version of its own, so that a panel from before
#: this refuses the file instead of restoring a third of a website.
PART_VERSION = 2
#: What one uploaded file may be. The request around it is a little larger,
#: so a proxy in front has to allow more than this (see CLAUDE.md).
MAX_RESTORE_BYTES = 80 * MB
#: What this panel fills one file to: comfortably inside the limit, and inside
#: it still when a proxy allows no more than 80 MB for the whole request.
PART_BYTES = 72 * MB
#: A file that is larger than a whole part is cut into pieces of this size.
PIECE_BYTES = 32 * MB
#: What one file may unpack to. Pictures barely compress, so a real one is not
#: far from its own size and the slack is for the text tables; 80 MB of zeros
#: is a file of about 80 GB, which is what this is here to refuse.
MAX_EXPANDED_BYTES = 400 * MB

# What all the files of one backup may come to together. A restore keeps them
# on the disk until the last has arrived and then unpacks them beside what they
# replace, so for a moment a backup takes about twice its own size.
#: unpacked, and as they were uploaded
MAX_SET_BYTES = config.BACKUP_MAX_BYTES
#: of that, text: more than a hundred live catalogues of five hundred products
#: and everything else. It never is in memory together; this is about the time
#: the database takes to write it
MAX_SET_DATA_BYTES = 256 * MB
MAX_SET_ROWS = 200_000
MAX_MEMBERS = 50_000
MAX_PARTS = 200
#: the lists of what each file holds, which stay in memory while it is open.
#: Our own come to 7 MB with as many files in them as there may be; a zip can
#: carry a comment and a note of 65,000 characters with every one
MAX_INDEX = 16 * MB

# What may be in memory at one time.
#: one row, in characters. The longest there is is a shared catalogue of five
#: hundred products with every field full, 2.2 million. How many values there
#: may be in it is another limit: `MAX_STRUCTURE`
MAX_ROW = 5 * 1024 * 1024
#: the name of a file in the archive
MAX_PATH = 300
#: the name of a list, every one of which is remembered. Ours are 15 at most
MAX_NAME = 60
#: what a file says about itself, which is kept for each file of a backup.
#: Ours is half a kilobyte
MAX_MANIFEST = 16 * 1024
#: one read. `zipfile` reads the list of what an archive holds in one go, and
#: makes an object of every name, before anybody can count them
MAX_READ = 8 * MB
#: one document, which is searched for prices from end to end. The largest the
#: panel makes, five hundred products with three pictures in high quality, is
#: about ninety. One larger than `IN_MEMORY` is read from the disk
MAX_DOCUMENT_BYTES = 160 * MB
IN_MEMORY = 32 * MB
#: what the documents in one backup may unpack to while they are read for
#: prices: this, and eight times the room they take in the backup. A real one
#: says about twice its own size at most, even without a picture in it, so the
#: number of shares never decides whether they come back; only a file made to
#: unpack to a thousand times its size runs out
MAX_DOCUMENT_TEXT = 32 * MB
#: how long a backup may take to be judged, in seconds of processor time, of
#: which the server gives this process half. The most text a backup can have
#: takes about forty; nobody can save while a restore does this
MAX_WORK_S = 180
#: how much text goes into one file before the next is started
DATA_PART_BYTES = 24 * MB
#: A backup waits this long to be downloaded, and the parts of an unfinished
#: restore this long for the rest.
KEEP_MADE_S = 2 * 3600
KEEP_MADE_SETS = 2
KEEP_HELD_S = 24 * 3600
#: left free in every file for what is written last, and for zip's own notes
_SPARE = 32 * 1024

#: the settings key a restore signs the database with; never in a backup
MARKER = "backup.restoreId"
_SET = re.compile(r"[0-9a-f]{16}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} UTC")
_PIECE = re.compile(r"(.+)#(\d{1,4})-(\d{1,4})", re.S)


class BackupError(Exception):
    """User-facing backup/restore problem."""


class BackupTooLarge(BackupError):
    """More than this panel will unpack, or read at once."""

    def __init__(self, text: str = "That backup is too large once unpacked. Nothing was changed."):
        super().__init__(text)


class BackupNotNow(BackupError):
    """There is nothing wrong with the backup. The server cannot take it as it
    is: no room, or something is in the way."""


def _forgotten(work):
    """An error keeps every step it came through, and with them whatever they
    were reading, for as long as somebody has the error. What went wrong with a
    backup is a sentence, so it leaves here without the rest. And whether it
    went well or not, what the work needed goes back."""
    @functools.wraps(work)
    def run(*args, **kwargs):
        try:
            return work(*args, **kwargs)
        except BackupError as exc:
            exc.__traceback__ = exc.__context__ = exc.__cause__ = None
            raise
        finally:
            memory.give_back()
    return run


class BackupBusy(BackupNotNow):
    """Another restore or a save is in the way."""


# ---------------- the disk ----------------

def _keep_free(total: int) -> int:
    """What stays free whatever happens: a twentieth of the disk, five GB at
    most. The website writes to it too, and on the server so do other systems
    and their databases, which a full disk stops as surely as this one."""
    return min(5 * 1024 * MB, total // 20)


def _check_room(need: int) -> None:
    """Said before the first byte is written, and not when the disk is full."""
    disk = shutil.disk_usage(config.RUNTIME_DIR)
    if disk.free < need + _keep_free(disk.total):
        raise BackupNotNow(
            f"There is not enough room on the server's disk. This needs {-(-need // MB)} MB and "
            f"{max(0, disk.free - _keep_free(disk.total)) // MB} MB can be used; the rest is kept "
            "free for the website and whatever else runs there. Nothing was changed. "
            "Free some space and try again.")


# ---------------- making one ----------------

#: said instead of handing over a file that would be refused on the day it is needed
_TOO_MUCH = ("This backup would be too large for the panel to restore, so it was not made. "
             "Ask for a copy of the server's data folder instead.")

#: every table a backup carries as a list of rows
_TABLES = {
    "content": ("content", "page, key, lang, value, updated_at, updated_by"),
    "designs": ("designs", "page, doc, updated_at, updated_by"),
    # the items inside a section — a restore without these would put the
    # shipped lists back and quietly drop every service added in the panel
    "collections": ("collection_items",
                    "collection, item_id, position, hidden, data, updated_at, updated_by"),
    # pages created in the panel: a restore that dropped these would take
    # the pages themselves away, not just their text
    "customPages": ("custom_pages", "slug, label, title, description, nav, created_at, created_by"),
    "jobPosts": ("job_posts", "id, slug, status, data, sort_order, created_at, updated_at, "
                              "published_at, updated_by"),
    "jobSlugs": ("job_slugs", "slug, job_id, moved_at"),
    # which supplier items an admin has taken off the website by hand
    "jasaniHidden": ("jasani_hidden", "market, product_id, code, name, hidden_at, hidden_by"),
    "settings": ("settings", "key, value, updated_at"),
    "media": ("media", "file, name, mime, bytes, width, height, alt, created_at, created_by"),
}


@contextmanager
def _one_moment():
    """The database as it is now, however long reading it takes, on a
    connection of its own, so that nobody who saves has to wait for it."""
    from . import adminauth as aa
    from . import jobs

    jobs.ensure()
    db = sqlite3.connect(str(aa._DB_PATH), isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        db.execute("SELECT 1 FROM settings LIMIT 1").fetchone()      # from here on
        yield db
    finally:
        db.close()


def _tables(db, shares, pictures: set) -> dict:
    """Every list a backup has, each read as it is asked for. `pictures` is
    given the library files the website names."""
    from . import content

    def table(key: str):
        name, columns = _TABLES[key]
        for r in db.execute(f"SELECT {columns} FROM {name}"):
            if key == "media":
                pictures.add(f"media/{r['file']}")
            if key != "settings" or r["key"] != MARKER:
                yield dict(r)

    return {**{key: table(key) for key in _TABLES},
            "publishes": map(dict, db.execute(
                "SELECT id, ts, by, pages FROM publishes ORDER BY id DESC LIMIT 20")),
            "rentals": content.rentals_load()[0],
            "catalogueShares": shares.shares(db),
            "catalogueAssets": shares.assets(db)}      # once the shares have been read


def _library() -> list[tuple[str, Path]]:
    """Uploaded files and replaced artwork, and what each is called in the backup."""
    from . import media

    files: list[tuple[str, Path]] = []
    for prefix, base, found, allowed in (
            ("media/", media.MEDIA_DIR, media.MEDIA_DIR.glob("*.webp"), media.library_name_ok),
            ("media/glb/", media.GLB_DIR, media.GLB_DIR.glob("*.glb"), media.glb_name_ok),
            ("overrides/", media.OVERRIDES_DIR, media.OVERRIDES_DIR.rglob("*"),
             media.override_name_ok)):
        for path in sorted(found):
            rel = path.relative_to(base).as_posix()
            if path.is_file() and inside(base, path) and allowed(rel):
                files.append((prefix + rel, path))
    return files


def _shared(shares) -> list[tuple[str, Path]]:
    """What the live shares need. Content-addressed, so ten naming one
    photograph write it once."""
    from . import catalogue_share as share_mod

    return ([(f"catalogue-assets/{digest}.webp", share_mod.asset_path(digest))
             for digest in sorted(shares.pictures)]
            + [(f"catalogue-shares/{name}", path) for name, path in sorted(shares.pdfs)])


def _texts(data: dict, counts: dict[str, int]):
    """What goes into the `data.json` of each part in turn, as many as the
    tables need: {list: its rows, written}. Every table is named in the first,
    so one that is empty is still said to be empty. `counts` is filled in."""
    counts.update(dict.fromkeys(data, 0))
    part: dict[str, list[bytes]] = {key: [] for key in data}
    size = total = 0
    for key, rows in data.items():
        for row in rows:
            raw = json.dumps(row, ensure_ascii=False).encode("utf-8")
            if size and size + len(raw) > DATA_PART_BYTES:
                yield part
                part, size = {}, 0
            part.setdefault(key, []).append(raw)
            size += len(raw) + 40
            total += len(raw) + 40
            counts[key] += 1
            if total > MAX_SET_DATA_BYTES or sum(counts.values()) > MAX_SET_ROWS:
                raise BackupError(_TOO_MUCH)
    yield part


def _as_json(part: dict[str, list[bytes]]):
    yield b"{"
    for n, (key, rows) in enumerate(part.items()):
        yield (b",\n" if n else b"\n") + json.dumps(key).encode() + b": ["
        for m, raw in enumerate(rows):
            yield (b",\n " if m else b"\n ") + raw
        yield b"]"
    yield b"}"


class _Part:
    """One zip being filled."""

    def __init__(self, path: Path):
        self.path = path
        self.z = zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED)
        self.index = 0                        # what the directory at its end will take
        self.expanded = 0

    def room_for(self, size: int) -> bool:
        return (self.z.start_dir + self.index + size + _SPARE <= PART_BYTES
                and self.expanded + size <= MAX_EXPANDED_BYTES // 2
                and len(self.z.filelist) < MAX_MEMBERS // 2)

    def add(self, name: str, pieces) -> None:
        info = zipfile.ZipInfo(name, time.localtime()[:6])
        # a photograph or a PDF is as small as it gets, and trying again costs
        # more time than everything else here together
        info.compress_type = (zipfile.ZIP_DEFLATED if name.endswith((".json", ".svg", ".glb"))
                              else zipfile.ZIP_STORED)
        with self.z.open(info, "w") as out:
            for piece in pieces:
                out.write(piece)
                self.expanded += len(piece)
        self.index += 200 + 3 * len(name.encode("utf-8"))


def _pieces(f, size: int):
    while size > 0 and (piece := f.read(min(size, MB))):
        size -= len(piece)
        yield piece


def _write_parts(folder: Path, texts, files) -> tuple[list[_Part], int]:
    """Fill as many zips as it takes: (the parts, files that had gone). `files`
    is asked for the files once the tables have been read, because it is the
    shares that say which photographs are needed."""
    parts: list[_Part] = []
    gone = 0

    def part(size: int) -> _Part:
        found = next((p for p in parts if p.room_for(size)), None)
        if found is None:
            found = _Part(folder / f"part-{len(parts) + 1}.zip")
            parts.append(found)
        return found

    try:
        for text in texts:
            parts.append(_Part(folder / f"part-{len(parts) + 1}.zip"))
            parts[-1].add("data.json", _as_json(text))
        with_text = len(parts)
        for name, path in files():
            try:
                f = path.open("rb")
            except FileNotFoundError:         # deleted since it was listed
                gone += 1
                continue
            with f:
                size = os.fstat(f.fileno()).st_size
                if size + _SPARE <= PART_BYTES:
                    part(size).add(name, _pieces(f, size))
                    continue
                count = -(-size // PIECE_BYTES)
                for n in range(1, count + 1):
                    piece = min(PIECE_BYTES, size - (n - 1) * PIECE_BYTES)
                    part(piece).add(f"{name}#{n}-{count}", _pieces(f, piece))
        for one in parts[with_text:]:
            one.add("data.json", [b"{}"])
    except BaseException:
        for one in parts:
            one.z.close()
        raise
    return parts, gone


def _folder(kind: str) -> Path:
    """Where backups wait: "out" to be downloaded, "in" to be completed."""
    return config.RUNTIME_DIR / "backup-parts" / kind


@_forgotten
def create_set() -> dict:
    """Make a backup on disk, in as many files as it takes, and describe it.

    What is handed over has been read back first: every file is opened and
    judged exactly as a restore would, so one that this panel would refuse is
    an error here and not on the day it is needed. `refused` counts entries a
    restore would leave out, `missing` files the website names and the server
    no longer has; both are normally 0.
    """
    try:
        with maintenance.one_backup(), maintenance.writing():
            sweep(making=True)
            name = secrets.token_hex(8)
            folder = _folder("out") / name
            folder.mkdir(parents=True)
            try:
                return _finish_set(folder)
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
    except maintenance.Busy as exc:
        raise BackupBusy(str(exc))
    except OSError as exc:
        print(f"[backup] not made: {type(exc).__name__}", flush=True)
        raise BackupNotNow("The backup could not be written, which can mean the disk is full.")


def _finish_set(folder: Path) -> dict:
    from . import catalogue_share as share_mod

    shares, named, counts = share_mod.Carried(), set(), {}
    files: list[tuple[str, Path]] = []

    def room() -> None:
        total = sum(path.stat().st_size for _, path in files if path.is_file())
        if total > MAX_SET_BYTES:
            raise BackupError(_TOO_MUCH)
        _check_room(total)

    def all_files() -> list[tuple[str, Path]]:
        files.extend(_shared(shares))
        room()
        return files

    with _one_moment() as db:
        files.extend(_library())              # after that moment: see `missing`
        room()
        parts, vanished = _write_parts(
            folder, _texts(_tables(db, shares, named), counts), all_files)
    gone = len(named - {name for name, _ in files})
    manifest = {
        "version": BACKUP_VERSION if len(parts) == 1 else PART_VERSION,
        "set": folder.name,
        "parts": len(parts),
        "createdAt": int(time.time()),
        "createdAtHuman": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "contains": ["content", "designs", "collections", "pages", "vacancies", "settings",
                     "rentals", "media", "jasaniHidden", "catalogueShares"],
        "counts": {key: counts[key] for key in _COUNTED},
        "catalogueShares": shares.live,
        "mediaFiles": counts["media"],
        "missing": shares.missing + gone + vanished,
    }
    for n, part in enumerate(parts, start=1):
        with part.z:
            part.z.writestr("manifest.json", json.dumps({**manifest, "part": n}, indent=1))
    paths = [p.path for p in parts]
    if (len(paths) > MAX_PARTS or any(p.stat().st_size > MAX_RESTORE_BYTES for p in paths)
            or sum(p.stat().st_size for p in paths) > MAX_SET_BYTES):
        raise BackupError(_TOO_MUCH)
    loaded = []
    try:
        loaded = _open_set(paths)
        # and in half the time, because the day it is needed may be a slow one
        manifest["refused"] = _Plan(loaded, "", most=MAX_WORK_S / 2).refused
    except BackupTooMany as exc:
        raise BackupError(f"{_TOO_MUCH} It has more {exc.name} than the panel can work with.")
    except BackupTooLarge:
        raise BackupError(_TOO_MUCH)
    finally:
        _close(loaded)
    # written last: a folder without it is a backup that was never finished
    (folder / "set.json").write_text(json.dumps(manifest), encoding="utf-8")
    return _described(folder)


def _described(folder: Path) -> dict:
    manifest = json.loads((folder / "set.json").read_text(encoding="utf-8"))
    paths = [folder / f"part-{n}.zip" for n in range(1, manifest["parts"] + 1)]
    return {**manifest, "bytes": sum(p.stat().st_size for p in paths),
            "files": [{"part": n, "bytes": p.stat().st_size}
                      for n, p in enumerate(paths, start=1)]}


def made() -> list[dict]:
    """The backups that can still be downloaded, newest first."""
    out = []
    for folder in _folder("out").glob("*"):
        try:
            out.append(((folder / "set.json").stat().st_mtime_ns, _described(folder)))
        except (OSError, ValueError, KeyError):
            continue                          # being made, or being swept
    return [m for _, m in sorted(out, key=lambda one: one[0], reverse=True)]


def part_path(name: str, part: int) -> Path | None:
    """One file of a backup that was made here, or None."""
    folder = _folder("out") / name
    if not _SET.fullmatch(name) or not (folder / "set.json").is_file():
        return None
    path = folder / f"part-{int(part)}.zip"
    return path if path.is_file() else None


def sweep(now: float | None = None, making: bool = False) -> None:
    """Forget backups nobody downloaded in time, all but the newest few, and
    the parts of restores nobody finished. `making`: leave room for one more."""
    now = time.time() if now is None else now

    def age(folder: Path) -> float:
        try:
            return now - folder.stat().st_mtime
        except OSError:
            return 0

    out = sorted((f for f in _folder("out").glob("*") if f.is_dir()), key=age)
    old = [f for n, f in enumerate(out) if age(f) > KEEP_MADE_S
           or (n >= KEEP_MADE_SETS - making and (f / "set.json").exists())]
    old += [f for f in _folder("in").glob("*") if age(f) > KEEP_HELD_S]
    for folder in old:
        shutil.rmtree(folder, ignore_errors=True)


def create() -> tuple[bytes, dict]:
    """The whole backup as one file, for whoever wants it in hand. Refuses
    rather than hands over a part of one."""
    info = create_set()
    folder = _folder("out") / info["set"]
    try:
        if info["parts"] > 1:
            raise BackupError(f"This backup needs {info['parts']} files. Make it with "
                              "Create backup on the Operations screen, and keep all of them.")
        return (folder / "part-1.zip").read_bytes(), info
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# ---------------- reading a backup back ----------------

_NOT_OURS = "This is not a valid Elite Marcom backup file. Nothing was changed."
_DAMAGED = "This backup file is damaged. Nothing was changed."
_TOO_SLOW = "That backup takes too long to read. Nothing was changed."
_INCOMPLETE = ("This backup is incomplete: it has no list of {}, and every backup has one. "
               "Nothing was changed.")
_NOT_WRITTEN = ("The files in this backup could not be put in place, which can mean the disk "
                "is full. Nothing was changed.")
_NOT_UNDONE = ("The restore stopped and some files could not be put back yet. The old ones are "
               "kept, not deleted: the server tries again every minute, and its log says where "
               "they are.")
_COUNTED = ("content", "designs", "collections", "settings", "rentals", "media", "jobPosts",
            "catalogueShares")
_LISTS = (*_TABLES, "rentals", "catalogueShares", "catalogueAssets")
#: in every backup ever made, by the first version too: without one of these it
#: is not a whole backup
_ALWAYS = {"content": "page texts", "designs": "design changes", "settings": "settings",
           "media": "library pictures"}
#: these came with the part of the panel they belong to. A backup without one
#: is from before it, and what is on the server is left as it is
_LATER = {"collections": "section items", "customPages": "pages made in the panel",
          "jobPosts": "vacancies", "jobSlugs": "old vacancy addresses",
          "jasaniHidden": "hidden gift items", "rentals": "rental items",
          "catalogueShares": "shared catalogues",
          "catalogueAssets": "the catalogue picture list"}


def _complete(lists) -> None:
    missing = [name for key, name in _ALWAYS.items() if key not in lists]
    if missing:
        raise BackupError(_INCOMPLETE.format(" or ".join(missing)))


#: The panel and the website read these from end to end, some of them for every
#: visitor, so a backup that is fine to restore can be too much a minute later,
#: and again whenever the server starts. {list: (rows, bytes of text)}, many
#: times what a website has; a list that is not here is short by itself, or is
#: only ever read a row at a time.
MOST = {
    "content": (10_000, 10 * MB),
    "designs": (1_000, 10 * MB),
    "collections": (5_000, 10 * MB),
    "customPages": (300, MB),
    "jobPosts": (1_000, 10 * MB),
    "jobSlugs": (5_000, MB),
    "jasaniHidden": (50_000, 20 * MB),
    "media": (20_000, 20 * MB),
    "rentals": (10_000, 10 * MB),
}


class BackupTooMany(BackupTooLarge):
    """More of one thing than the panel can work with afterwards."""

    def __init__(self, key: str):
        self.name = {**_ALWAYS, **_LATER}[key]
        super().__init__(f"That backup has more {self.name} than the panel can work with. "
                         "Nothing was changed.")


def _untouched(lists) -> dict[str, str]:
    """What this backup says nothing about: {list: what the panel calls it}."""
    return {key: name for key, name in _LATER.items() if key not in lists}


def _under(base: Path, rel: str) -> Path | None:
    """`base/rel`, or None when `rel` does not name a file inside `base`.

    Looking for ".." is not enough and never was: an **absolute** right-hand
    side replaces the left of a `/` join outright, so `Path("/a/b") / "/etc/x"`
    is `/etc/x` with no dots in it. Containment is decided on the **resolved**
    path, so a symlink already sitting in the store cannot lend its target.
    """
    if not rel or rel.startswith("/") or rel.endswith("/") or "\\" in rel:
        return None
    if any(part in ("", ".", "..") for part in rel.split("/")):
        return None
    target = base / rel
    return target if inside(base, target) else None


def _unpacked(z: zipfile.ZipFile, name: str):
    """A member's bytes, a piece at a time, and never more than it declares.

    The declared size is what the limits are decided on and is only the
    file's word for it: asked for "everything", `zipfile` unpacks first and
    cuts to that size afterwards.
    """
    left = z.getinfo(name).file_size
    with z.open(name) as f:
        while left > 0 and (piece := f.read(min(left, 1024 * 1024))):
            left -= len(piece)
            yield piece


class _Archive(zipfile.ZipFile):
    """An uploaded zip, read no more than `most` at a time, the list of what it
    holds included. Closing it closes the file, if it was opened here."""

    def __init__(self, source, most: int | None = None):
        self._source, self._opened = source, isinstance(source, Path)
        if self._opened:
            self._source = source.open("rb")
        try:
            super().__init__(_Bounded(self._source, most or MAX_READ))
            #: how long the list of what it holds is
            self.index = self._source.seek(0, os.SEEK_END) - self.start_dir
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        super().close()
        if self._opened:
            self._source.close()


class _Bounded:
    """A file that does not hand out more than `most` at once."""

    def __init__(self, f, most: int):
        self._f, self.seek, self.tell, self._most = f, f.seek, f.tell, most

    def seekable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        got = self._f.read(self._most + 1 if size < 0 else min(size, self._most + 1))
        if len(got) > self._most:
            raise BackupTooLarge
        return got


class _Json:
    """JSON out of an archive, a value at a time: a list of any length takes
    the memory of its longest row."""

    _space = re.compile(r"[ \t\n\r]*")
    _read = json.JSONDecoder().raw_decode

    def __init__(self, pieces):
        self.more = codecs.iterdecode(pieces, "utf-8")
        self.text, self.at = "", 0

    def _fill(self) -> bool:
        piece = next(self.more, "")
        self.text, self.at = self.text[self.at:] + piece, 0
        return piece != ""

    def next(self) -> str:
        """The character the next thing starts with; none at the end."""
        while True:
            self.at = self._space.match(self.text, self.at).end()
            if self.at < len(self.text):
                return self.text[self.at]
            if not self._fill():
                return ""

    def take(self, *wanted: str) -> str:
        found = self.next()
        if found not in wanted:
            raise ValueError("not JSON")
        self.at += 1
        return found

    def value(self):
        self.next()
        while True:
            try:
                found, end = self._read(self.text, self.at)
                if end < len(self.text):      # or a number could go on in the next piece
                    # what was read is not kept as text while the row is judged
                    self.text, self.at = ((self.text[end:], 0) if end > MB else (self.text, end))
                    return found
            except ValueError:
                pass                          # not kept: it has the whole text
            rest = self.text[self.at:]
            if len(rest) > MAX_ROW or json_structure(rest) > MAX_STRUCTURE:
                raise BackupTooLarge
            if not self._fill():
                raise ValueError("not JSON")
            # as much again before the next try, or a row of thirty pieces is
            # read from its start thirty times
            while len(self.text) < min(2 * len(rest), MAX_ROW) and self._fill():
                pass


#: what `_rows` says once for every list that is there, whatever is in it
_HERE = object()


def _rows(z: zipfile.ZipFile):
    """`data.json`, a row at a time: (list, row). Nothing else is ever in one,
    except lists this version does not know."""
    text = _Json(_unpacked(z, "data.json"))
    named, rows = set(), 0
    text.take("{")
    if text.next() == "}":
        text.take("}")
    else:
        while True:
            key = text.value()
            if (not isinstance(key, str) or len(key) > MAX_NAME or key in named
                    or len(named) > 100):
                raise ValueError("not a list of ours")
            named.add(key)
            text.take(":")
            if text.next() == "[":
                text.take("[")
                yield key, _HERE
                if text.next() == "]":
                    text.take("]")
                else:
                    while True:
                        row = text.value()
                        if key in _LISTS and not isinstance(row, dict):
                            raise ValueError("not a row")
                        yield key, row
                        row = None            # gone before the next is read
                        rows += 1
                        if rows > MAX_SET_ROWS:
                            raise BackupTooLarge
                        if text.take(",", "]") == "]":
                            break
            elif text.value() is not None and key in _LISTS:
                raise ValueError("not a list")
            if text.take(",", "}") == "}":
                break
    if text.next():
        raise ValueError("something after the end")


def _manifest(z: zipfile.ZipFile) -> dict:
    """What a file says about itself, as far as anybody here reads it. The
    rest is dropped, and what is not what it should be with it: this is kept
    for every file of a backup, and goes to the browser."""
    if z.getinfo("manifest.json").file_size > MAX_MANIFEST:
        raise BackupError(_NOT_OURS)
    said = json.loads(b"".join(_unpacked(z, "manifest.json")))
    if not isinstance(said, dict):
        raise BackupError(_NOT_OURS)

    def numbers(found, keys) -> dict:
        return {key: found[key] for key in keys if isinstance(found, dict)
                and type(found.get(key)) is int and 0 <= found[key] < 2 ** 53}

    out = numbers(said, ("version", "part", "parts", "createdAt"))
    for key, like in (("set", _SET), ("createdAtHuman", _DAY)):
        if isinstance(said.get(key), str) and like.fullmatch(said[key]):
            out[key] = said[key]
    # the version before this one had a budget for shared catalogues, and noted
    # in the second how many came without what
    for key, keys in (("counts", _COUNTED), ("catalogueSharesTrimmed", ("assets", "pdfs"))):
        if isinstance(said.get(key), dict):
            out[key] = numbers(said[key], keys)
    return out


def _load(source, known: bool = False) -> tuple[_Archive, dict, dict[str, int]]:
    """Open, measure and check one uploaded file without writing anything:
    (the archive, its manifest, how many rows each of its lists has). `source`
    is its bytes, its path, or the open file itself. `known`: this was done
    when it was uploaded, and only what it is and how much matters now."""
    if isinstance(source, bytes):
        source = io.BytesIO(source)
    if isinstance(source, Path):
        size = source.stat().st_size
    else:
        source.seek(0, os.SEEK_END)
        size = source.tell()
        source.seek(0)
    if size > MAX_RESTORE_BYTES:
        raise BackupTooLarge(f"That backup file is too large: one file may be up to "
                             f"{MAX_RESTORE_BYTES // MB} MB.")
    z, counts = None, {}
    try:
        z = _Archive(source)
        members = z.infolist()
        if (len(members) > MAX_MEMBERS
                or sum(m.file_size for m in members) > MAX_EXPANDED_BYTES):
            raise BackupTooLarge
        # a file is read by its name: a name that is there fifty thousand times
        # is the one large file fifty thousand times. And what comes after a
        # NUL is part of no name, but it is kept
        if (len(set(z.namelist())) < len(members)
                or any("\0" in m.orig_filename or len(m.filename) > MAX_PATH for m in members)):
            raise BackupError(_NOT_OURS)
        # what this panel writes, and what `_unpacked` can hold to its size:
        # the others unpack a whole block before they can be stopped
        if any(m.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
               for m in members):
            raise BackupError(_NOT_OURS)
        manifest = _manifest(z)
        if z.getinfo("data.json").file_size > MAX_SET_DATA_BYTES:
            raise BackupTooLarge
        if manifest.get("version") not in (BACKUP_VERSION, PART_VERSION):
            raise BackupError("This backup was made by a different version of the panel.")
        part = _place(manifest)
        if not known:
            # every checksum, now: finding a damaged picture half way through a
            # restore is finding it too late
            if z.testzip() is not None:
                raise BackupError(_DAMAGED)
            for key, row in _rows(z):
                counts[key] = 0 if row is _HERE else counts[key] + 1
                row = None                    # see `_rows`
                if key in MOST and counts[key] > MOST[key][0]:
                    raise BackupTooMany(key)
            if part is None:
                _complete(counts)
        return z, manifest, counts
    except BaseException as exc:
        if z is not None:
            z.close()
        if isinstance(exc, (KeyError, ValueError, RecursionError, zipfile.BadZipFile)):
            raise BackupError(_NOT_OURS)
        if isinstance(exc, (EOFError, NotImplementedError, OSError, RuntimeError, zlib.error)):
            raise BackupError(_DAMAGED)       # truncated, encrypted or exotic
        raise


def _open_set(sources: list, known: bool = False) -> list:
    """The files of one backup, all open, if that is not too much together:
    each of two hundred can be inside its own limits and still fill the disk."""
    loaded: list = []
    names = unpacked = text = index = 0
    try:
        for source in sources:
            loaded.append(_load(source, known))
            z = loaded[-1][0]
            names += len(z.infolist())
            unpacked += sum(m.file_size for m in z.infolist())
            text += z.getinfo("data.json").file_size
            index += z.index
            if (names > MAX_MEMBERS or unpacked > MAX_SET_BYTES or text > MAX_SET_DATA_BYTES
                    or index > MAX_INDEX):
                raise BackupTooLarge
        return loaded
    except BaseException:
        _close(loaded)
        raise


def _close(loaded: list) -> None:
    for z, _, _ in loaded:
        z.close()


def _place(manifest: dict) -> tuple[str, int, int] | None:
    """(backup, number, of how many) for one file of several. None when the
    file is a whole backup."""
    if manifest["version"] == BACKUP_VERSION:
        return None
    name, part, parts = manifest.get("set"), manifest.get("part", 0), manifest.get("parts", 0)
    if not (name and 1 < parts <= MAX_PARTS and 1 <= part <= parts):
        raise BackupError(_NOT_OURS)
    return name, part, parts


@_forgotten
def inspect(source) -> dict:
    with _alone():
        z, manifest, counts = _load(source)
        z.close()
    # one file of several cannot say what the others hold
    return {**_summary(manifest, counts),
            "leftAlone": [] if _place(manifest) else list(_untouched(counts).values())}


def _summary(manifest: dict, counts: dict) -> dict:
    counts = {key: counts.get(key, 0) for key in _COUNTED}
    if _place(manifest):                      # one part holds only its share of them
        counts.update(manifest.get("counts", {}))
    trimmed = manifest.get("catalogueSharesTrimmed", {})
    return {"manifest": manifest, "counts": counts,
            "leftOut": {"photographs": trimmed.get("assets", 0), "documents": trimmed.get("pdfs", 0)}}


def _members(loaded: list) -> tuple[dict[str, list], int]:
    """Every file in the archives, whole again: ({name: where its pieces are},
    how many could not be). A name counts once, whoever says it twice."""
    whole: dict[str, list] = {}
    cut: dict[str, dict[int, tuple]] = {}
    refused = 0
    for z, _, _ in loaded:
        for name in z.namelist():
            if name in ("manifest.json", "data.json"):
                continue
            piece = _PIECE.fullmatch(name)
            if piece is None:
                if name in whole:
                    refused += 1
                else:
                    whole[name] = [(z, name)]
            else:
                key = f"{piece[1]}#{int(piece[3])}"
                refused += int(piece[2]) in cut.setdefault(key, {})
                cut[key][int(piece[2])] = (z, name)
    for key, pieces in cut.items():
        name, count = key.rsplit("#", 1)
        if name in whole or sorted(pieces) != list(range(1, int(count) + 1)):
            refused += len(pieces)
        else:
            whole[name] = [pieces[n] for n in sorted(pieces)]
    return whole, refused


def _content_of(pieces: list):
    for z, name in pieces:
        yield from _unpacked(z, name)


def _member(name: str, data: bytes) -> tuple[zipfile.ZipFile, str]:
    """What we have made of a file, to be stored in its place."""
    with zipfile.ZipFile(buf := io.BytesIO(), "w") as z:
        z.writestr(name, data)
    return zipfile.ZipFile(buf), name


def _starts(pieces: list) -> bytes:
    return next(_content_of(pieces), b"")


class _Documents:
    """The shared catalogues' documents that are here, whole, and what we
    would have made: a client opens one straight from the link, so it is held
    to the same last check as a new one.

    One is read when its share asks for it, so a file no share owns costs
    nothing, and all of them share one allowance.
    """

    def __init__(self, members: dict[str, list]):
        self.members = members
        self.room = MAX_DOCUMENT_TEXT + 8 * sum(
            z.getinfo(part).compress_size for name, pieces in members.items()
            if name.startswith("catalogue-shares/") for z, part in pieces)

    def __contains__(self, name: str) -> bool:
        from . import catalogue

        pieces = self.members.get("catalogue-shares/" + name)
        size = sum(z.getinfo(part).file_size for z, part in pieces or ())
        if not size or size > MAX_DOCUMENT_BYTES or not _starts(pieces).startswith(b"%PDF-"):
            return False
        mine = min(self.room, catalogue.MAX_TEXT_BYTES)
        self.room -= mine
        try:
            with _at_hand(pieces, size) as document:
                self.room += catalogue.assert_price_free(document, mine)
        except catalogue.CatalogueError:
            return False
        return True


@contextmanager
def _at_hand(pieces: list, size: int):
    """A whole file, to be searched from end to end."""
    if size <= IN_MEMORY:
        whole = io.BytesIO()                  # a joined list would be in memory twice
        whole.writelines(_content_of(pieces))
        yield whole.getvalue()
        return
    with tempfile.TemporaryFile(dir=config.RUNTIME_DIR) as f:
        f.writelines(_content_of(pieces))
        f.flush()
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as whole:
            yield whole


def _clock(most: float):
    """To be asked before every row and every file whether there is still time."""
    until = time.thread_time() + most

    def in_time() -> None:
        if time.thread_time() > until:
            raise BackupTooLarge(_TOO_SLOW)
    return in_time


def _plan_files(members: dict[str, list], owned: dict[str, str], lapsed: set[str], in_time, trying: bool
                ) -> tuple[list[tuple[Path, list]], int, int, int]:
    """Where each file may go: (writes, library files, share files, refused).

    A name is checked against what its store can hold, not against what it
    must not be — a 16-hex picture, a 64-hex picture, a document some share in
    this same backup owns, a piece of replaceable artwork — then still has to
    land inside it, and the file has to be what the name says. `owned` is what
    each document is called on this server. `trying` is for a backup that was
    just made: a logo that cannot be opened now does not stop it.
    """
    import hashlib

    from . import catalogue_share as share_mod
    from . import media

    def signed(rel: str, pieces: list) -> bool:
        return media.is_what_it_says(rel, _starts(pieces))

    def override_ok(rel: str, pieces: list) -> bool:
        if not media.override_name_ok(rel):
            return False
        logo = rel == media.IDENTITY_SLOTS["pdfLogo"]["path"]
        if not logo and not rel.lower().endswith(".svg"):
            return signed(rel, pieces)
        # the same judgement the uploader makes; a backup of ours passes
        if sum(z.getinfo(name).file_size for z, name in pieces) > media.LIBRARY_MAX_BYTES:
            return False
        data = b"".join(_content_of(pieces))
        try:
            if logo:
                pieces[:] = [_member(rel, media.pdf_logo(data))]
            else:
                media.check_svg(data)
        except pictures.NotNow as exc:
            if not trying:
                raise BackupError(f"{exc} Nothing was changed.")
        except media.MediaError:
            return False
        return True

    def asset_ok(rel: str, pieces: list) -> bool:
        """The name is the hash of the bytes, and it is what a link asks for."""
        if not share_mod.asset_name_ok(rel) or not signed(rel, pieces):
            return False
        digest = hashlib.sha256()
        for piece in _content_of(pieces):
            digest.update(piece)
        return digest.hexdigest() == rel[:-5]

    stores = {
        "media/glb/": (media.GLB_DIR, lambda rel, p: media.glb_name_ok(rel) and signed(rel, p)),
        "media/": (media.MEDIA_DIR, lambda rel, p: media.library_name_ok(rel) and signed(rel, p)),
        "overrides/": (media.OVERRIDES_DIR, override_ok),
        "catalogue-assets/": (share_mod.assets_dir(), asset_ok),
        "catalogue-shares/": (share_mod.pdf_dir(), lambda rel, _: rel in owned),
    }
    writes: list[tuple[Path, list]] = []
    library = shared = refused = 0
    for name, pieces in members.items():
        in_time()
        prefix = next((p for p in stores if name.startswith(p)), None)
        rel = name[len(prefix or ""):]
        if prefix == "catalogue-shares/" and rel in lapsed:
            continue
        base, allowed = stores[prefix] if prefix else (None, None)
        target = None
        if prefix and allowed(rel, pieces):
            target = _under(base, owned[rel] if prefix == "catalogue-shares/" else rel)
        if target is None:
            refused += 1
            continue
        writes.append((target, pieces))
        library += prefix.startswith("media/")
        shared += prefix.startswith("catalogue-")
    return writes, library, shared, refused


def _setting(key: str, raw: str):
    """A stored setting out of a backup, held to the rules it was saved under.
    Raises when the panel could not have saved it."""
    from . import mailer, media
    from .admin_api import clean_setting

    value = json_loads(raw)
    if key == "brand.tokens" and isinstance(value, dict):
        return {**media.clean_brand_tokens(value), "themeSetAt": int(value.get("themeSetAt") or 0)}
    if key == "hero.config" and isinstance(value, dict):
        return media.clean_hero_config(value)
    if key.startswith("email."):
        return mailer.clean_setting(key[len("email."):], value)
    if key in [f"jasani.hideZeroStock.{m}" for m in config.JASANI_HOSTS] and isinstance(value, bool):
        return value
    if key == "publish.scheduledBy" and isinstance(value, str):
        return value[:200]
    if key in ("publish.scheduledAt", "backup.lastAt") and type(value) is int:
        # a moment that has passed would publish the restored website at once
        return value if key == "backup.lastAt" or value > time.time() else 0
    return clean_setting(key, value)


def _judged(key: str, r: dict, now: int, who: str) -> tuple | None:
    """(what the row is called, the row as `_INSERT` takes it), or None when
    the panel could not have saved it. The rule for a row lives beside the
    function that saves one."""
    from . import collections as co
    from . import content, design, jasani, jobs, mailer, media

    def by_whom(column: str) -> str:
        return str(r.get(column) or "")[:200]

    if key == "content":
        c = content.restored_text(r)
        return c and (c[:3], (*c, now, who))
    if key == "designs":
        doc = design.restored_doc(r["page"], r["doc"]) if content.stored_page_ok(r["page"]) else None
        return None if doc is None else (r["page"], (r["page"], doc, now, who))
    if key == "collections":
        c = co.restored_row(r)
        return c and (c[:2], (*c, now, who))
    if key == "customPages":
        # a slug is the name of the file publishing writes, and one shared with
        # a built-in page would quietly take that page's place
        c = content.restored_page(r)
        return c and (c[0], (*c, int(r.get("created_at") or now), by_whom("created_by")))
    if key == "jobPosts":
        c = jobs.restored_row(r)
        return c and (c[0], (*c, by_whom("updated_by")))
    if key == "jasaniHidden":
        c = jasani.restored_hidden(r)
        return c and (c[:2], (*c, int(r.get("hidden_at") or now), by_whom("hidden_by")))
    if key == "media":
        c = media.restored_picture(r)
        return c and (c[0], (*c, int(r.get("created_at") or now), by_whom("created_by")))
    try:
        value = json.dumps(_setting(r["key"], r["value"]), ensure_ascii=False)
    except (AttributeError, TypeError, ValueError, RecursionError, OverflowError,
            mailer.MailError, media.MediaError):
        return None
    return r["key"], (r["key"], value, now)


class _Stage:
    """Rows on their way to the database, on the disk beside the new files:
    one line each, a file for every list."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.files: dict = {}

    def _open(self, key: str, mode: str):
        # half a character cannot be written here, nor in the database
        return (self.folder / f"rows-{key}").open(mode, encoding="utf-8")

    def add(self, key: str, row) -> None:
        if key not in self.files:
            self.files[key] = self._open(key, "w")
        self.files[key].write(json.dumps(row, ensure_ascii=False) + "\n")

    def close(self) -> None:
        for f in self.files.values():
            f.close()

    def rows(self, key: str):
        if key in self.files:
            with self._open(key, "r") as f:
                yield from map(json.loads, f)


class _Plan:
    """A backup, judged row by row: what would be written, and how much would
    not. The rows that pass are put aside in `stage`; without one this only
    judges, which is how a backup is tried when it is made.

    A row that is missing a column, or holds another kind of thing in one,
    raises here, while there is still nothing to undo. One that is whole and
    that the panel could not have saved is left out and counted.
    """

    def __init__(self, loaded: list, by: str, stage: _Stage | None = None,
                 most: float | None = None):
        from . import adminauth as aa
        from . import catalogue_share as share_mod

        self.stage = stage
        self.now, self.who = int(time.time()), by[:200]
        #: the lists that are there, and how many rows the backup has in each
        self.counts: dict[str, int] = {}
        self.refused = 0
        self._kept: dict[str, set] = {key: set() for key in _LISTS}
        self._size: dict[str, int] = {}
        self._in_list: dict[str, int] = {}
        self._vacancies: set[str] = set()
        self._addresses: set[str] = set()         # and what each is called on the website
        self._moved: list[tuple] = []
        members, broken = _members(loaded)
        in_time = _clock(MAX_WORK_S if most is None else most)
        self.links = share_mod.Returning(_Documents(members))
        try:
            for z, _, _ in loaded:
                for key, row in _rows(z):
                    if key not in _LISTS:
                        continue
                    self.counts.setdefault(key, 0)
                    if row is not _HERE:
                        in_time()
                        self.counts[key] += 1
                        self._judge(key, row)
                        row = None                # see `_rows`
                    if key in MOST and self.counts[key] > MOST[key][0]:
                        raise BackupTooMany(key)
                if sum(self.counts.values()) > MAX_SET_ROWS:
                    raise BackupTooLarge
            _complete(self.counts)
            if "jobPosts" not in self.counts:
                for j in aa._connect().execute("SELECT id, slug FROM job_posts"):
                    self._vacancies.add(j["id"])
                    self._addresses.add(j["slug"])
            for slug, job, at in self._moved:     # the vacancies may have come last
                if job in self._vacancies and slug not in self._addresses:
                    self._keep("jobSlugs", slug, (slug, job, at))
                else:
                    self.refused += 1
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            raise BackupError(_NOT_OURS)
        finally:
            if stage is not None:
                stage.close()
        self.writes, self.library, self.shared, files = _plan_files(
            members, self.links.owned, self.links.lapsed, in_time, trying=stage is None)
        self.refused += self.links.refused + broken + files

    def _put(self, key: str, row) -> None:
        # the database would say this too, but not before the files have moved
        if any(isinstance(v, int) and not -2 ** 63 <= v < 2 ** 63
               for v in (row.values() if isinstance(row, dict) else row)):
            raise OverflowError(key)
        if key in MOST:
            self._size[key] = self._size.get(key, 0) + len(
                json.dumps(row, ensure_ascii=False).encode("utf-8"))
            if self._size[key] > MOST[key][1]:
                raise BackupTooMany(key)
        if self.stage is not None:
            self.stage.add(key, row)

    def _keep(self, key: str, name, row) -> bool:
        """Each thing once."""
        if name in self._kept[key]:
            self.refused += 1
            return False
        self._kept[key].add(name)
        self._put(key, row)
        return True

    def _judge(self, key: str, r: dict) -> None:
        from . import collections as co
        from . import content, jobs

        if key in ("catalogueShares", "catalogueAssets"):
            row = self.links.share(r) if key == "catalogueShares" else self.links.asset(r)
            if row is not None:
                self._put(key, row)
        elif key == "rentals":
            item, whole = content.restored_rental(r)
            if item is None:
                self.refused += 1
            elif self._keep(key, item["id"], item):
                self.refused += not whole
        elif key == "jobSlugs":
            moved = (r["slug"], r["job_id"], int(r.get("moved_at") or 0))
            if jobs.slug_ok(moved[0]) and jobs.id_ok(moved[1]):
                self._moved.append(moved)
            else:
                self.refused += 1
        elif not (found := _judged(key, r, self.now, self.who)):
            self.refused += 1
        elif key == "collections" and self._in_list.get(found[1][0], 0) >= co.MAX_ITEMS:
            self.refused += 1
        elif key == "jobPosts" and found[1][1] in self._addresses:
            self.refused += 1                     # a vacancy's address is its own too
        elif self._keep(key, *found):
            if key == "collections":
                self._in_list[found[1][0]] = self._in_list.get(found[1][0], 0) + 1
            elif key == "jobPosts":
                self._vacancies.add(found[0])
                self._addresses.add(found[1][1])

    def inventory(self):
        """The rental list's file, in pieces, or None to leave the one that is
        here: said to be empty is empty, and said nothing, or nothing anybody
        can read, is not."""
        from . import content

        said = self.counts.get("rentals")
        if said is None or (said and not self._kept["rentals"]):
            return None
        return content.rentals_file(self.stage.rows("rentals"))


# ---------------- putting it in place ----------------

def _sync() -> None:
    """Everything written so far is on the disk and not only on its way."""
    if hasattr(os, "sync"):
        os.sync()


def _mark(path: Path) -> list[int] | None:
    """Which file this is. A move keeps both; a save made since changes one."""
    try:
        found = path.stat()
    except FileNotFoundError:
        return None
    return [found.st_size, found.st_mtime_ns]


class _Swap:
    """Files that go into place together, and can be put back after a crash.

    Everything happens in a folder of its own inside the runtime directory.
    `add` writes each new file there in full, which is where a full disk shows
    itself. `ready` gives every file about to be replaced a second name in the
    folder, and only then writes `journal.json`: from there on whoever finds
    the folder can undo what comes next. `put` moves the new files over the
    old ones, so an address never answers "not found" in between. `settle`
    ends it, and asks the database which way: a restore that was committed has
    signed it with the name of this folder.
    """

    def __init__(self) -> None:
        self.folder = config.RUNTIME_DIR / f".restoring-{secrets.token_hex(8)}"
        self.folder.mkdir(parents=True)
        self.files: list[dict] = []
        self.made: list[str] = []                 # folders that were not there

    def add(self, target: Path, pieces) -> None:
        staged = self.folder / f"new-{len(self.files)}"
        with staged.open("wb") as f:
            f.writelines(pieces)
            if not hasattr(os, "sync"):
                f.flush()
                os.fsync(f.fileno())
        self.files.append({"target": self._name(target), "new": _mark(staged), "old": False})

    @staticmethod
    def _name(path: Path) -> str:
        """As the journal has it: `RUNTIME_DIR / name` is the path again,
        wherever a store is kept."""
        inside_it = path.is_relative_to(config.RUNTIME_DIR)
        return (path.relative_to(config.RUNTIME_DIR) if inside_it else path).as_posix()

    def ready(self) -> None:
        for n, f in enumerate(self.files):
            target = config.RUNTIME_DIR / f["target"]
            if target.is_dir():
                raise IsADirectoryError(str(target))
            if target.exists():
                try:
                    os.link(target, self.folder / f"old-{n}")
                except OSError:                   # a disk without hard links
                    shutil.copy2(target, self.folder / f"old-{n}")
                f["old"] = True
            for parent in target.parents:
                if parent.exists() or self._name(parent) in self.made:
                    break
                self.made.append(self._name(parent))
        _sync()
        with (self.folder / "journal.json").open("w", encoding="utf-8") as out:
            json.dump({"files": self.files, "made": self.made}, out)
            out.flush()
            os.fsync(out.fileno())
        _sync()

    def put(self) -> None:
        for n, f in enumerate(self.files):
            target = config.RUNTIME_DIR / f["target"]
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(self.folder / f"new-{n}", target)
        _sync()

    @staticmethod
    def settle(folder: Path) -> int:
        """Finish or undo the restore this folder belongs to. Safe to do again
        when it was cut off itself. Returns how many files could not be put
        back; the folder stays until there are none."""
        from . import adminauth as aa

        try:
            journal = json.loads((folder / "journal.json").read_bytes())
        except (FileNotFoundError, ValueError):
            journal = None                        # nothing had been moved yet
        except OSError:
            return 1
        stuck = 0
        if journal is not None and aa.setting_get(MARKER) != folder.name:
            for n, f in reversed(list(enumerate(journal["files"]))):
                target = config.RUNTIME_DIR / f["target"]
                try:
                    if (folder / f"new-{n}").exists() or _mark(target) != f["new"]:
                        continue                  # never moved, already undone, or saved since
                    if f["old"]:
                        os.replace(folder / f"old-{n}", target)
                    else:
                        target.unlink()
                except OSError:
                    stuck += 1
            if stuck:
                print(f"[backup] {stuck} files of an unfinished restore could not be put back; "
                      f"the old ones are in {folder}", flush=True)
                return stuck
            for rel in journal["made"]:
                try:
                    (config.RUNTIME_DIR / rel).rmdir()
                except OSError:
                    pass                          # never made, or used since
            _sync()
        shutil.rmtree(folder, ignore_errors=True)
        return 0


def _settle_all() -> int:
    """Every restore that was cut off. The caller is `maintenance.alone`."""
    return sum(_Swap.settle(folder) for folder in sorted(config.RUNTIME_DIR.glob(".restoring-*")))


def recover_interrupted(wait: float | None = None) -> None:
    """Finish or undo a restore that a crash or a power cut stopped. Called
    before the server answers its first request, and once a minute after."""
    if not any(config.RUNTIME_DIR.glob(".restoring-*")):
        return
    try:
        with maintenance.alone(wait):
            if not _settle_all():
                print("[backup] a restore that was cut off has been cleaned up", flush=True)
    except maintenance.Busy:
        pass                                      # it is still running, somewhere else
    except sqlite3.Error as exc:
        print(f"[backup] an unfinished restore is waiting: {type(exc).__name__}", flush=True)


@_forgotten
def restore(source, by: str) -> dict:
    """Replace panel-owned data with a backup's contents (admin accounts,
    sessions and customer submissions are never touched).

    `source` is one uploaded file. When it is one of several it is kept until
    the others are there, nothing is changed, and the answer says `waiting`
    and which are `missing`; the one that completes them restores them all.

    A restore that fails is undone before this returns, and one that is cut
    off is undone by `recover_interrupted`. `refused` in the answer counts what
    the backup named and this did not put back; a backup this panel made
    answers 0. `untouched` are the lists it does not have, which are as they
    were.
    """
    with _alone():
        return _restore(source, by)


@contextmanager
def _alone():
    try:
        with maintenance.one_backup():
            yield
    except maintenance.Busy as exc:
        raise BackupBusy(str(exc))


def _restore(source, by: str) -> dict:
    loaded, held = [_load(source)], None
    try:
        with maintenance.alone():
            if _settle_all():
                raise BackupNotNow("An earlier restore could not be undone yet, so this one was "
                                   "not started. Nothing was changed. The server log says which "
                                   "files are in the way.")
            manifest = loaded[0][1]
            place = _place(manifest)
            if place is not None:
                held = _folder("in") / place[0]
                waiting = _hold(source, place)
                if waiting:
                    return {**_summary(*loaded[0][1:]), **waiting}
                _close(loaded)
                loaded = []
                loaded = _open_set([_held(place[0], n) for n in range(1, place[2] + 1)], known=True)
                if any(_place(m) != (place[0], n, place[2])
                       for n, (_, m, _) in enumerate(loaded, start=1)):
                    raise BackupError(_NOT_OURS)
            plan = _apply(loaded, by)
            _after_commit(plan)
            _close(loaded)
            if held is not None:
                shutil.rmtree(held, ignore_errors=True)
    except maintenance.Busy as exc:
        raise BackupBusy(str(exc))
    except (BackupError, zipfile.BadZipFile, EOFError, zlib.error) as exc:
        if held is not None and not isinstance(exc, BackupNotNow):
            _close(loaded)                        # no other file can make it right
            shutil.rmtree(held, ignore_errors=True)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(_DAMAGED)               # while it waited for the others
    finally:
        _close(loaded)
    untouched = _untouched(plan.counts)
    return {**_summary(manifest, plan.counts),
            "restoredFiles": plan.library,
            "restoredShareFiles": plan.shared,
            "restoredShares": plan.links.kept,
            "sharesUntouched": "catalogueShares" in untouched,
            "untouched": list(untouched), "leftAlone": list(untouched.values()),
            "refused": plan.refused}


def _held(name: str, part: int) -> Path:
    return _folder("in") / name / f"{part}.zip"


def _hold(source, place: tuple[str, int, int]) -> dict:
    """Keep one part. Empty when it was the last one missing. One backup is
    put together at a time: a part of another starts again with that one."""
    name, part, parts = place
    target = _held(name, part)
    others = [f for f in _folder("in").glob("*") if f.name != name]
    source = io.BytesIO(source) if isinstance(source, bytes) else source
    size = source.seek(0, os.SEEK_END)
    whole = size + sum(p.stat().st_size for p in target.parent.glob("*.zip") if p != target)
    if whole > MAX_SET_BYTES:
        raise BackupTooLarge
    # and to unpack what is here by then. What is left of another backup goes
    _check_room(size + whole - sum(p.stat().st_size for f in others for p in f.glob("*.zip")))
    for other in others:
        shutil.rmtree(other, ignore_errors=True)
    coming = target.with_suffix(".coming")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with coming.open("wb") as out:
            source.seek(0)
            shutil.copyfileobj(source, out, MB)
        os.replace(coming, target)
    except OSError as exc:
        coming.unlink(missing_ok=True)
        print(f"[backup] part not kept: {type(exc).__name__}", flush=True)
        raise BackupNotNow(_NOT_WRITTEN)
    have = [n for n in range(1, parts + 1) if _held(name, n).is_file()]
    if len(have) == parts:
        return {}
    return {"waiting": True, "parts": parts, "part": part, "have": have,
            "missing": [n for n in range(1, parts + 1) if n not in have], "refused": 0}


#: how each list goes back: what empties it, and one of its rows. The words and
#: the design of a page go back over what is there, see `_write_rows`
_WRITE = {
    "content": ("DELETE FROM content",
                "INSERT OR REPLACE INTO content (page, key, lang, value, updated_at, updated_by)"
                " VALUES (?,?,?,?,?,?)"),
    "designs": ("DELETE FROM designs",
                "INSERT OR REPLACE INTO designs (page, doc, updated_at, updated_by)"
                " VALUES (?,?,?,?)"),
    "collections": ("DELETE FROM collection_items",
                    "INSERT INTO collection_items (collection, item_id, position, hidden,"
                    " data, updated_at, updated_by) VALUES (?,?,?,?,?,?,?)"),
    "jasaniHidden": ("DELETE FROM jasani_hidden",
                     "INSERT INTO jasani_hidden (market, product_id, code, name,"
                     " hidden_at, hidden_by) VALUES (?,?,?,?,?,?)"),
    "customPages": ("DELETE FROM custom_pages",
                    "INSERT INTO custom_pages (slug, label, title, description, nav,"
                    " created_at, created_by) VALUES (?,?,?,?,?,?,?)"),
    "jobPosts": ("DELETE FROM job_posts",
                 "INSERT INTO job_posts (id, slug, status, data, sort_order, created_at,"
                 " updated_at, published_at, updated_by) VALUES (?,?,?,?,?,?,?,?,?)"),
    "jobSlugs": ("DELETE FROM job_slugs",
                 "INSERT INTO job_slugs (slug, job_id, moved_at) VALUES (?,?,?)"),
    "media": ("DELETE FROM media",
              "INSERT INTO media (file, name, mime, bytes, width, height,"
              " alt, created_at, created_by) VALUES (?,?,?,?,?,?,?,?,?)"),
    # one by one, by name: a setting the backup does not know may be newer
    "settings": ("",
                 "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?)"
                 " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                 " updated_at=excluded.updated_at"),
}


def _write_rows(conn, plan: _Plan, stage: _Stage) -> None:
    """The lists the backup has, and no other. The caller commits."""
    from . import catalogue_share as share_mod
    from . import media

    library = {r["file"]: tuple(r) for r in conn.execute(f"SELECT {_TABLES['media'][1]} FROM media")}
    for key, (empty, insert) in _WRITE.items():
        if key not in plan.counts:
            continue
        if key in ("content", "designs") and "customPages" not in plan.counts:
            # what is on a page the backup cannot know about stays with the page
            empty += " WHERE page NOT IN (SELECT slug FROM custom_pages)"
        if empty:
            conn.execute(empty)
        conn.executemany(insert, stage.rows(key))
    for r in conn.execute("SELECT file FROM media"):
        library.pop(r["file"], None)
    if library:
        # every backup lists the library, and not everything that shows a
        # picture from it: what was left alone keeps its picture's entry too
        still = media.shown(conn, library)
        conn.executemany(_WRITE["media"][1], [
            row for file, row in library.items()
            if file in still and (media.MEDIA_DIR / file).is_file()])
    share_mod.write_state(conn, *(stage.rows(key) if key in plan.counts else None
                                  for key in ("catalogueShares", "catalogueAssets")))


def _apply(loaded: list, by: str) -> _Plan:
    from . import adminauth as aa
    from . import content, jobs

    jobs.ensure()
    # everything is written beside what it replaces first, and the text is then
    # written to the database, which writes it down twice
    _check_room(sum(m.file_size for z, _, _ in loaded for m in z.infolist())
                + 2 * sum(z.getinfo("data.json").file_size for z, _, _ in loaded))
    files, stuck = None, 0
    try:
        files = _Swap()
        try:
            stage = _Stage(files.folder)
            plan = _Plan(loaded, by, stage)
            for target, pieces in plan.writes:
                files.add(target, _content_of(pieces))
            if (inventory := plan.inventory()) is not None:
                files.add(content.RENTAL_RUNTIME, inventory)
            files.ready()
            # before the lock: this takes as long as the disk does, and every
            # page that counts a view would wait for it
            files.put()
            with aa._lock:
                conn = aa._connect()
                try:
                    _write_rows(conn, plan, stage)
                    conn.execute(
                        "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?)"
                        " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                        " updated_at=excluded.updated_at",
                        (MARKER, json.dumps(files.folder.name), int(time.time())))
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
        except BaseException:
            stuck = 1                             # unless settling says otherwise
            stuck = files.settle(files.folder)
            if aa.setting_get(MARKER) != files.folder.name:
                raise                             # and not when only the answer was lost
        else:
            files.settle(files.folder)
    except (OSError, sqlite3.OperationalError) as exc:
        print(f"[backup] restore undone: {type(exc).__name__}", flush=True)
        raise BackupNotNow(_NOT_UNDONE if stuck else _NOT_WRITTEN)
    except (sqlite3.Error, OverflowError, TypeError, ValueError):
        raise BackupError(_NOT_UNDONE if stuck else _NOT_OURS)
    return plan


def _after_commit(plan: _Plan) -> None:
    """The website is the backup's from here on. What is left is to forget what
    was remembered about the old one, and the documents nobody's link leads to
    any more."""
    from . import catalogue_share as share_mod

    share_mod.forget_all()
    if "catalogueShares" in plan.counts:
        ours = {*plan.links.owned.values(), *plan.links.staying}
        for path in share_mod.pdf_dir().glob("*.pdf"):
            if path.name not in ours:
                path.unlink(missing_ok=True)


# ---------------- scheduled publishing ----------------

def get_schedule() -> dict:
    from . import adminauth as aa

    at = aa.setting_get("publish.scheduledAt", 0) or 0
    return {"at": int(at), "by": aa.setting_get("publish.scheduledBy", "") or ""}


def set_schedule(when_ts: int, by: str) -> dict:
    from . import adminauth as aa

    if when_ts and when_ts < time.time() - 60:
        raise BackupError("Choose a time in the future.")
    if when_ts and when_ts > time.time() + 365 * 86400:
        raise BackupError("Scheduled publishing is limited to one year ahead.")
    aa.setting_set("publish.scheduledAt", int(when_ts))
    aa.setting_set("publish.scheduledBy", by[:200] if when_ts else "")
    return get_schedule()


def run_due_publish() -> dict | None:
    """Called by the background tick; publishes once the moment arrives."""
    from . import adminauth as aa
    from . import content

    schedule = get_schedule()
    if not schedule["at"] or schedule["at"] > time.time():
        return None
    try:
        with maintenance.writing():
            schedule = get_schedule()             # a restore may have just changed it
            if not schedule["at"] or schedule["at"] > time.time():
                return None
            aa.setting_set("publish.scheduledAt", 0)
            result = content.publish_all(schedule["by"] or "scheduler", note="scheduled publish")
    except maintenance.Busy:
        return None                               # the next tick asks again
    aa.audit(None, "site.published_scheduled", "pages",
             {"by": schedule["by"], **result}, "")
    return result
