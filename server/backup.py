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

import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

from . import config, maintenance
from .security import inside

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
#: What it may unpack to. Pictures barely compress, so a real backup is not
#: far from its own size and the slack is for the text tables; 80 MB of zeros
#: is a file of about 80 GB, which is what this is here to refuse.
MAX_EXPANDED_BYTES = 400 * MB
MAX_MEMBERS = 50_000
#: The text of a backup is parsed into memory whole, where the smallest value
#: costs far more than the two bytes it was written with, so it is limited in
#: size and in how many values it holds. A shared catalogue of five hundred
#: products is well under 2 MB and about 50,000 values.
MAX_DATA_BYTES = 64 * MB
#: what the documents in one backup may unpack to while they are read for
#: prices: this, and eight times the room they take in the backup. A real one
#: says about twice its own size at most, even without a picture in it, so the
#: number of shares never decides whether they come back; only a file made to
#: unpack to a thousand times its size runs out
MAX_DOCUMENT_TEXT = 32 * MB
MAX_DATA_VALUES = 5_000_000
#: and this is how much of it goes into one file before the next is started
DATA_PART_BYTES = 24 * MB
DATA_PART_VALUES = 2_000_000
#: the files of one backup are read together, so their text has a limit too:
#: a hundred live catalogues of five hundred products and everything else
MAX_SET_DATA_BYTES = 256 * MB
MAX_PARTS = 200
#: A backup waits this long to be downloaded, and the parts of an unfinished
#: restore this long for the rest.
KEEP_MADE_S = 2 * 3600
KEEP_MADE_SETS = 2
KEEP_HELD_S = 24 * 3600
#: left free in every file for what is written last, and for zip's own notes
_SPARE = 32 * 1024
#: left free on the disk, which is the one the website writes to
_DISK_SPARE = 256 * MB

#: the settings key a restore signs the database with; never in a backup
MARKER = "backup.restoreId"
_SET = re.compile(r"[0-9a-f]{16}")
_PIECE = re.compile(r"(.+)#(\d{1,4})-(\d{1,4})", re.S)


class BackupError(Exception):
    """User-facing backup/restore problem."""


class BackupBusy(BackupError):
    """Not now: another restore or a save is in the way."""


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


def _collect() -> tuple[dict, list[tuple[str, Path]], dict]:
    """(the tables, the files and their names in the archive, the share state)."""
    from . import adminauth as aa
    from . import catalogue_share as share_mod
    from . import content, jobs, media

    jobs.all_jobs()                           # makes sure the table is there
    # nothing in this process can save between the first table and the last
    with aa._lock:
        db = aa._connect()
        data = {key: [dict(r) for r in db.execute(f"SELECT {columns} FROM {table}")]
                for key, (table, columns) in _TABLES.items()}
        data["settings"] = [r for r in data["settings"] if r["key"] != MARKER]
        data["publishes"] = [dict(r) for r in db.execute(
            "SELECT id, ts, by, pages FROM publishes ORDER BY id DESC LIMIT 20")]
        data["rentals"] = content.rentals_load()[0]
        stored = share_mod.stored()
    shares = share_mod.backup_state(*stored)
    data["catalogueShares"] = shares["shares"]
    data["catalogueAssets"] = shares["assets"]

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
    # content-addressed, so ten shares naming one photograph write it once
    files += [(f"catalogue-assets/{digest}.webp", share_mod.asset_path(digest))
              for digest in shares["files"]]
    files += [(f"catalogue-shares/{name}", path) for name, path in shares["pdfs"]]
    return data, files, shares


def _marks(raw: bytes) -> int:
    """About how many values a piece of JSON holds."""
    return sum(raw.count(mark) for mark in (b",", b"{", b"["))


def _texts(data: dict) -> list[bytes]:
    """The `data.json` of as many parts as the tables need. Every table is
    named in the first, so one that is empty is still said to be empty."""
    parts: list[dict] = [{key: [] for key in data}]
    size = values = 0
    for key, rows in data.items():
        for row in rows:
            raw = json.dumps(row, ensure_ascii=False).encode("utf-8")
            count = _marks(raw)
            if size and (size + len(raw) > DATA_PART_BYTES or values + count > DATA_PART_VALUES):
                parts.append({})
                size = values = 0
            parts[-1].setdefault(key, []).append(row)
            size, values = size + len(raw) + 40, values + count + 1
    return [json.dumps(p, ensure_ascii=False, indent=1).encode("utf-8") for p in parts]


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


def _write_parts(folder: Path, data: dict, files: list[tuple[str, Path]]) -> tuple[list[_Part], int]:
    """Fill as many zips as it takes: (the parts, files that had gone)."""
    parts: list[_Part] = []
    gone = 0

    def part(size: int) -> _Part:
        found = next((p for p in parts if p.room_for(size)), None)
        if found is None:
            found = _Part(folder / f"part-{len(parts) + 1}.zip")
            parts.append(found)
        return found

    try:
        texts = _texts(data)
        if sum(map(len, texts)) > MAX_SET_DATA_BYTES:
            raise BackupError(_TOO_MUCH)
        for raw in texts:
            parts.append(_Part(folder / f"part-{len(parts) + 1}.zip"))
            parts[-1].add("data.json", [raw])
        for name, path in files:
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
        for one in parts[len(texts):]:
            one.add("data.json", [b"{}"])
    except BaseException:
        for one in parts:
            one.z.close()
        raise
    return parts, gone


def _folder(kind: str) -> Path:
    """Where backups wait: "out" to be downloaded, "in" to be completed."""
    return config.RUNTIME_DIR / "backup-parts" / kind


def create_set() -> dict:
    """Make a backup on disk, in as many files as it takes, and describe it.

    What is handed over has been read back first: every file is opened and
    judged exactly as a restore would, so one that this panel would refuse is
    an error here and not on the day it is needed. `refused` counts entries a
    restore would leave out, `missing` files the website names and the server
    no longer has; both are normally 0.
    """
    try:
        with maintenance.writing():
            sweep(making=True)
            data, files, shares = _collect()
            name = secrets.token_hex(8)
            folder = _folder("out") / name
            folder.mkdir(parents=True)
            try:
                return _finish_set(folder, data, files, shares)
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
    except maintenance.Busy as exc:
        raise BackupBusy(str(exc))
    except OSError as exc:
        print(f"[backup] not made: {type(exc).__name__}", flush=True)
        raise BackupError("The backup could not be written, which can mean the disk is full.")


def _finish_set(folder: Path, data: dict, files: list, shares: dict) -> dict:
    names = {name for name, _ in files}
    gone = sum(f"media/{r['file']}" not in names for r in data["media"])
    total = sum(path.stat().st_size for _, path in files if path.is_file())
    if shutil.disk_usage(folder).free < total + _DISK_SPARE:
        raise BackupError("There is not enough room on the server's disk to make a backup "
                          f"({-(-total // MB)} MB of files). Free some space and try again.")
    parts, vanished = _write_parts(folder, data, files)
    manifest = {
        "version": BACKUP_VERSION if len(parts) == 1 else PART_VERSION,
        "set": folder.name,
        "parts": len(parts),
        "createdAt": int(time.time()),
        "createdAtHuman": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "contains": ["content", "designs", "collections", "pages", "vacancies", "settings",
                     "rentals", "media", "jasaniHidden", "catalogueShares"],
        "counts": {key: len(data.get(key) or []) for key in _COUNTED},
        "catalogueShares": shares["live"],
        "mediaFiles": len(data["media"]),
        "missing": shares["missing"] + gone + vanished,
    }
    for n, part in enumerate(parts, start=1):
        with part.z:
            part.z.writestr("manifest.json", json.dumps({**manifest, "part": n}, indent=1))
    paths = [p.path for p in parts]
    if len(paths) > MAX_PARTS or any(p.stat().st_size > MAX_RESTORE_BYTES for p in paths):
        raise BackupError(_TOO_MUCH)
    loaded = [_load(p) for p in paths]
    try:
        manifest["refused"] = _Plan(loaded, "").refused
    finally:
        for z, _, _ in loaded:
            z.close()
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
_TOO_LARGE = "That backup file is too large once unpacked."
_NOT_WRITTEN = ("The files in this backup could not be put in place, which can mean the disk "
                "is full. Nothing was changed.")
_NOT_UNDONE = ("The restore stopped and some files could not be put back yet. The old ones are "
               "kept, not deleted: the server tries again every minute, and its log says where "
               "they are.")
_COUNTED = ("content", "designs", "collections", "settings", "rentals", "media", "jobPosts",
            "catalogueShares")
_LISTS = (*_TABLES, "rentals", "catalogueShares", "catalogueAssets")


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


def _text(z: zipfile.ZipFile, name: str):
    """A JSON member, parsed, if it is small enough to hold."""
    if z.getinfo(name).file_size > MAX_DATA_BYTES:
        raise BackupError(_TOO_LARGE)
    raw = b"".join(_unpacked(z, name))
    if _marks(raw) > MAX_DATA_VALUES:
        raise BackupError(_TOO_LARGE)
    return json.loads(raw)


def _load(source) -> tuple[zipfile.ZipFile, dict, dict]:
    """Open, measure and check one uploaded file without writing anything.
    `source` is its bytes, its path, or the open file itself."""
    if isinstance(source, bytes):
        source = io.BytesIO(source)
    if isinstance(source, Path):
        size = source.stat().st_size
    else:
        source.seek(0, os.SEEK_END)
        size = source.tell()
        source.seek(0)
    if size > MAX_RESTORE_BYTES:
        raise BackupError(f"That backup file is too large: one file may be up to "
                          f"{MAX_RESTORE_BYTES // MB} MB.")
    try:
        z = zipfile.ZipFile(source)
        members = z.infolist()
        if (len(members) > MAX_MEMBERS
                or sum(m.file_size for m in members) > MAX_EXPANDED_BYTES):
            raise BackupError(_TOO_LARGE)
        # what this panel writes, and what `_unpacked` can hold to its size:
        # the others unpack a whole block before they can be stopped
        if any(m.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
               for m in members):
            raise BackupError(_NOT_OURS)
        manifest = _text(z, "manifest.json")
        data = _text(z, "data.json")
        if not isinstance(manifest, dict) or not isinstance(data, dict):
            raise BackupError(_NOT_OURS)
        if manifest.get("version") not in (BACKUP_VERSION, PART_VERSION):
            raise BackupError("This backup was made by a different version of the panel.")
        # every checksum, now: finding a damaged picture half way through a
        # restore is finding it too late
        if z.testzip() is not None:
            raise BackupError(_DAMAGED)
    except (KeyError, ValueError, RecursionError, zipfile.BadZipFile):
        raise BackupError(_NOT_OURS)
    except (EOFError, NotImplementedError, OSError, RuntimeError, zlib.error):
        raise BackupError(_DAMAGED)          # truncated, encrypted or exotic
    for key in _LISTS:
        rows = data.get(key)
        if rows is not None and not (isinstance(rows, list)
                                     and all(isinstance(r, dict) for r in rows)):
            raise BackupError(_NOT_OURS)
    _place(manifest)
    return z, manifest, data


def _place(manifest: dict) -> tuple[str, int, int] | None:
    """(backup, number, of how many) for one file of several. None when the
    file is a whole backup."""
    if manifest["version"] == BACKUP_VERSION:
        return None
    name, part, parts = (manifest.get(k) for k in ("set", "part", "parts"))
    if not (isinstance(name, str) and _SET.fullmatch(name) and type(part) is int
            and type(parts) is int and 1 < parts <= MAX_PARTS and 1 <= part <= parts):
        raise BackupError(_NOT_OURS)
    return name, part, parts


def inspect(source) -> dict:
    z, manifest, data = _load(source)
    z.close()
    return _summary(manifest, data)


def _summary(manifest: dict, data: dict) -> dict:
    counts = {key: len(data.get(key) or []) for key in _COUNTED}
    if _place(manifest):                      # one part holds only its share of them
        whole = manifest.get("counts")
        counts = {key: whole[key] if isinstance(whole, dict) and type(whole.get(key)) is int
                  else n for key, n in counts.items()}
    return {"manifest": manifest, "counts": counts}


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
        if not pieces or not _starts(pieces).startswith(b"%PDF-"):
            return False
        mine = min(self.room, catalogue.MAX_TEXT_BYTES)
        self.room -= mine
        try:
            self.room += catalogue.assert_price_free(b"".join(_content_of(pieces)), mine)
        except catalogue.CatalogueError:
            return False
        return True


def _plan_files(members: dict[str, list], owned: dict[str, str], lapsed: set[str]
                ) -> tuple[list[tuple[Path, list]], int, int, int]:
    """Where each file may go: (writes, library files, share files, refused).

    A name is checked against what its store can hold, not against what it
    must not be — a 16-hex picture, a 64-hex picture, a document some share in
    this same backup owns, a piece of replaceable artwork — then still has to
    land inside it, and the file has to be what the name says. `owned` is what
    each document is called on this server.
    """
    import hashlib

    from . import catalogue_share as share_mod
    from . import media

    def signed(rel: str, pieces: list) -> bool:
        return media.is_what_it_says(rel, _starts(pieces))

    def override_ok(rel: str, pieces: list) -> bool:
        if not media.override_name_ok(rel):
            return False
        if not rel.lower().endswith(".svg"):
            return signed(rel, pieces)
        # the same judgement the uploader makes; a backup of ours passes
        if sum(z.getinfo(name).file_size for z, name in pieces) > media.LIBRARY_MAX_BYTES:
            return False
        try:
            media.check_svg(b"".join(_content_of(pieces)))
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

    value = json.loads(raw)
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


def _plan_rows(data: dict, by: str) -> tuple[list[tuple[str, list[tuple]]], bytes | None, int]:
    """Every statement the restore will run, and the rental inventory's file,
    built before anything is changed.

    A row that is missing a column, or holds another kind of thing in one,
    raises here, while there is still nothing to undo. One that is whole and
    that the panel could not have saved is left out and counted.
    """
    from . import collections as co
    from . import content, design, jasani, jobs, mailer, media

    now, who = int(time.time()), by[:200]
    refused = 0

    def kept(key: str, check, identity) -> list[tuple[dict, tuple]]:
        """The rows that pass, each thing once."""
        nonlocal refused
        out, seen = [], set()
        for r in data.get(key) or []:
            clean = check(r)
            if clean is None or identity(clean) in seen:
                refused += 1
                continue
            seen.add(identity(clean))
            out.append((r, clean))
        return out

    def by_whom(r: dict, key: str) -> str:
        return str(r.get(key) or "")[:200]

    def doc(r):
        found = (design.restored_doc(r["page"], r["doc"])
                 if content.stored_page_ok(r["page"]) else None)
        return None if found is None else (r["page"], found)

    def setting(r):
        try:
            return r["key"], json.dumps(_setting(r["key"], r["value"]), ensure_ascii=False)
        except (AttributeError, TypeError, ValueError, RecursionError, OverflowError,
                mailer.MailError, media.MediaError):
            return None

    lists: list[tuple] = []
    for _, row in kept("collections", co.restored_row, lambda c: c[:2]):
        if sum(1 for one in lists if one[0] == row[0]) < co.MAX_ITEMS:
            lists.append(row)
        else:
            refused += 1
    taken: set[str] = set()                   # a vacancy's address is its own too
    posts = []
    for r, post in kept("jobPosts", jobs.restored_row, lambda c: c[0]):
        if post[1] in taken:
            refused += 1
        else:
            taken.add(post[1])
            posts.append((*post, by_whom(r, "updated_by")))
    ids = {p[0] for p in posts}
    moved = kept("jobSlugs", lambda r: (r["slug"], r["job_id"], int(r.get("moved_at") or 0))
                 if jobs.slug_ok(r["slug"]) and r["job_id"] in ids and r["slug"] not in taken
                 else None, lambda c: c[0])
    rentals = data.get("rentals")
    items = []
    for _, (item, whole) in kept("rentals", lambda r: (found := content.restored_rental(r))[0]
                                 and found, lambda c: c[0]["id"]):
        items.append(item)
        refused += not whole
    # said to be empty is empty; said nothing, or nothing anybody can read, is not
    inventory = None if rentals is None or (rentals and not items) else content.rentals_file(items)

    statements = [
        ("DELETE FROM content", []),
        ("INSERT INTO content (page, key, lang, value, updated_at, updated_by)"
         " VALUES (?,?,?,?,?,?)",
         [(*c, now, who) for _, c in kept("content", content.restored_text, lambda c: c[:3])]),
        ("DELETE FROM designs", []),
        ("INSERT INTO designs (page, doc, updated_at, updated_by) VALUES (?,?,?,?)",
         [(*c, now, who) for _, c in kept("designs", doc, lambda c: c[0])]),
        ("DELETE FROM collection_items", []),
        ("INSERT INTO collection_items (collection, item_id, position, hidden,"
         " data, updated_at, updated_by) VALUES (?,?,?,?,?,?,?)",
         [(*c, now, who) for c in lists]),
        ("DELETE FROM jasani_hidden", []),
        ("INSERT INTO jasani_hidden (market, product_id, code, name,"
         " hidden_at, hidden_by) VALUES (?,?,?,?,?,?)",
         [(*c, int(r.get("hidden_at") or now), by_whom(r, "hidden_by"))
          for r, c in kept("jasaniHidden", jasani.restored_hidden, lambda c: c[:2])]),
        # a slug is the name of the file publishing writes, and one shared with
        # a built-in page would quietly take that page's place
        ("DELETE FROM custom_pages", []),
        ("INSERT INTO custom_pages (slug, label, title, description, nav,"
         " created_at, created_by) VALUES (?,?,?,?,?,?,?)",
         [(*c, int(r.get("created_at") or now), by_whom(r, "created_by"))
          for r, c in kept("customPages", content.restored_page, lambda c: c[0])]),
        ("INSERT INTO settings (key, value, updated_at) VALUES (?,?,?)"
         " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
         " updated_at=excluded.updated_at",
         [(*c, now) for _, c in kept("settings", setting, lambda c: c[0])]),
        ("DELETE FROM media", []),
        ("INSERT INTO media (file, name, mime, bytes, width, height,"
         " alt, created_at, created_by) VALUES (?,?,?,?,?,?,?,?,?)",
         [(*c, int(r.get("created_at") or now), by_whom(r, "created_by"))
          for r, c in kept("media", media.restored_picture, lambda c: c[0])]),
    ]
    if data.get("jobPosts") is not None:      # a backup from before says nothing about them
        statements += [
            ("DELETE FROM job_posts", []),
            ("INSERT INTO job_posts (id, slug, status, data, sort_order, created_at,"
             " updated_at, published_at, updated_by) VALUES (?,?,?,?,?,?,?,?,?)", posts),
            ("DELETE FROM job_slugs", []),
            ("INSERT INTO job_slugs (slug, job_id, moved_at) VALUES (?,?,?)",
             [c for _, c in moved]),
        ]
    return statements, inventory, refused


class _Plan:
    """A backup, judged: what would be written, and how much would not."""

    def __init__(self, loaded: list, by: str):
        from . import catalogue_share as share_mod

        data: dict = {}
        for _, _, part in loaded:
            for key in _LISTS:
                if part.get(key) is not None:
                    data[key] = data.get(key, []) + part[key]
        self.data = data
        members, broken = _members(loaded)
        try:
            self.statements, self.inventory, rows = _plan_rows(data, by)
            self.shares, self.assets, owned, unsafe = share_mod.checked_state(
                data.get("catalogueShares"), data.get("catalogueAssets"), _Documents(members))
        except (KeyError, TypeError, ValueError, OverflowError):
            raise BackupError(_NOT_OURS)
        now = time.time()
        #: ran out since the backup was made: nothing is wrong, and there is
        #: no reason to put a copy of that catalogue back on the server
        lapsed = set()
        for r in self.shares or []:
            if r["pdf_file"] and not share_mod.is_live(r, now):
                lapsed.add(r["pdf_file"])
                r["pdf_file"], r["pdf_bytes"] = "", 0
        self.writes, self.library, self.shared, files = _plan_files(
            members, {member: name for member, name in owned.items() if name not in lapsed},
            {member for member, name in owned.items() if name in lapsed})
        #: every document a share has once this is restored, by its name here
        self.documents = set(owned.values()) - lapsed
        self.refused = rows + unsafe + broken + files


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


def restore(source, by: str) -> dict:
    """Replace panel-owned data with a backup's contents (admin accounts,
    sessions and customer submissions are never touched).

    `source` is one uploaded file. When it is one of several it is kept until
    the others are there, nothing is changed, and the answer says `waiting`
    and which are `missing`; the one that completes them restores them all.

    A restore that fails is undone before this returns, and one that is cut
    off is undone by `recover_interrupted`. `refused` in the answer counts what
    the backup named and this did not put back. A backup this panel made
    answers 0.
    """
    from . import catalogue_share as share_mod

    loaded = [_load(source)]
    try:
        with maintenance.alone():
            if _settle_all():
                raise BackupError("An earlier restore could not be undone yet, so this one was not "
                                  "started. Nothing was changed. The server log says which files "
                                  "are in the way.")
            place = _place(loaded[0][1])
            if place is not None:
                waiting = _hold(source, place)
                if waiting:
                    return {**_summary(*loaded[0][1:]), **waiting}
                loaded[0][0].close()
                loaded = []
                if sum(map(_text_size, (_held(place[0], n) for n in range(1, place[2] + 1)))) \
                        > MAX_SET_DATA_BYTES:
                    raise BackupError(_TOO_LARGE)
                loaded = [_load(_held(place[0], n)) for n in range(1, place[2] + 1)]
                if any(_place(m) != (place[0], n, place[2])
                       for n, (_, m, _) in enumerate(loaded, start=1)):
                    raise BackupError(_NOT_OURS)
            plan = _Plan(loaded, by)
            _apply(plan)
            _after_commit(plan)
            for z, _, _ in loaded:
                z.close()
            if place is not None:
                shutil.rmtree(_folder("in") / place[0], ignore_errors=True)
    except maintenance.Busy as exc:
        raise BackupBusy(str(exc))
    finally:
        for z, _, _ in loaded:
            z.close()
    return {**_summary(loaded[0][1], plan.data),
            "restoredFiles": plan.library,
            "restoredShareFiles": plan.shared,
            "restoredShares": len(plan.shares or []),
            "sharesUntouched": plan.shares is None,
            "refused": plan.refused}


def _text_size(path: Path) -> int:
    with zipfile.ZipFile(path) as z:
        return z.getinfo("data.json").file_size


def _held(name: str, part: int) -> Path:
    return _folder("in") / name / f"{part}.zip"


def _hold(source, place: tuple[str, int, int]) -> dict:
    """Keep one part. Empty when it was the last one missing. One backup is
    put together at a time: a part of another starts again with that one."""
    name, part, parts = place
    target = _held(name, part)
    try:
        for other in _folder("in").glob("*"):
            if other.name != name:
                shutil.rmtree(other, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        coming = target.with_suffix(".coming")
        with coming.open("wb") as out:
            if isinstance(source, bytes):
                out.write(source)
            else:
                source.seek(0)
                shutil.copyfileobj(source, out, MB)
        os.replace(coming, target)
    except OSError as exc:
        print(f"[backup] part not kept: {type(exc).__name__}", flush=True)
        raise BackupError(_NOT_WRITTEN)
    have = [n for n in range(1, parts + 1) if _held(name, n).is_file()]
    if len(have) == parts:
        return {}
    return {"waiting": True, "parts": parts, "part": part, "have": have,
            "missing": [n for n in range(1, parts + 1) if n not in have], "refused": 0}


def _apply(plan: _Plan) -> None:
    from . import adminauth as aa
    from . import catalogue_share as share_mod
    from . import content, jobs

    jobs.all_jobs()                               # makes sure the table is there
    files, stuck = None, 0
    try:
        files = _Swap()
        try:
            for target, pieces in plan.writes:
                files.add(target, _content_of(pieces))
            if plan.inventory is not None:
                files.add(content.RENTAL_RUNTIME, [plan.inventory])
            files.ready()
            # before the lock: this takes as long as the disk does, and every
            # page that counts a view would wait for it
            files.put()
            with aa._lock:
                conn = aa._connect()
                try:
                    for sql, rows in plan.statements:
                        if sql.startswith("DELETE"):
                            conn.execute(sql)
                        else:
                            conn.executemany(sql, rows)
                    share_mod.write_state(conn, plan.shares, plan.assets)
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
        raise BackupError(_NOT_UNDONE if stuck else _NOT_WRITTEN)
    except (sqlite3.Error, OverflowError, TypeError, ValueError):
        raise BackupError(_NOT_UNDONE if stuck else _NOT_OURS)


def _after_commit(plan: _Plan) -> None:
    """The website is the backup's from here on. What is left is to forget what
    was remembered about the old one, and its documents: they were made for
    links that no longer answer."""
    from . import catalogue_share as share_mod

    share_mod.forget_all()
    if plan.shares is not None:
        for path in share_mod.pdf_dir().glob("*.pdf"):
            if path.name not in plan.documents:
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
