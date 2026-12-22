"""Elite Marcom admin — backups, restore and scheduled publishing (Phase 6).

A backup is a single zip holding everything the panel owns: page content
(all languages), pages created in the panel, design overrides, settings,
rental inventory, media metadata and the uploaded media files themselves.
Customer submissions are deliberately NOT included — they are encrypted
personal data with their own retention rules and must not travel in an
operational backup.

**Shared catalogue links are included**, because a client is holding one. A
link that stopped working after a restore would be a broken promise made to
somebody outside the company, so the zip carries the share rows, the frozen
snapshots, the photographs the live ones reference and their optional
documents. It does not carry a raw token and does not need to: the client has
it, and the database only ever stored its SHA-256. `catalogue_share` decides
what is worth carrying; this module only packs it.

**Everything in an uploaded backup is untrusted**, the member names and the
rows alike. A restore runs as the service account, so a name that leaves its
store is a file written anywhere that account can write, and some rows become
file names later: a page's slug is what publishing writes, a share's document
is what a public address reads. So the whole archive is read, measured and
judged before anything is changed, what does not belong is left out and
counted, and a file that is malformed is refused with nothing touched.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .security import inside

BACKUP_VERSION = 1
MAX_RESTORE_BYTES = 80 * 1024 * 1024
#: What it may unpack to. Pictures barely compress, so a real backup is not
#: far from its own size and the slack is for the text tables; 80 MB of zeros
#: is a file of about 80 GB, which is what this is here to refuse.
MAX_EXPANDED_BYTES = 400 * 1024 * 1024
MAX_MEMBERS = 50_000
#: The text of a backup is parsed into memory whole, where the smallest value
#: costs far more than the two bytes it was written with, so it is limited in
#: size and in how many values it holds. A shared catalogue of five hundred
#: products is well under 2 MB and about 50,000 values.
MAX_DATA_BYTES = 64 * 1024 * 1024
MAX_DATA_VALUES = 5_000_000
_MEDIA_NAME = re.compile(r"^[0-9a-f]{16}\.webp$")


class BackupError(Exception):
    """User-facing backup/restore problem."""


def _rows(table: str, columns: str) -> list[dict]:
    from . import adminauth as aa

    return [dict(r) for r in aa._connect().execute(f"SELECT {columns} FROM {table}").fetchall()]


def create() -> tuple[bytes, dict]:
    from . import adminauth as aa
    from . import catalogue_share as share_mod
    from . import content, media

    manifest = {
        "version": BACKUP_VERSION,
        "createdAt": int(time.time()),
        "createdAtHuman": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "contains": ["content", "designs", "collections", "pages", "settings", "rentals",
                     "media", "jasaniHidden", "catalogueShares"],
    }
    payload = {
        "content": _rows("content", "page, key, lang, value, updated_at, updated_by"),
        "designs": _rows("designs", "page, doc, updated_at, updated_by"),
        # the items inside a section — a restore without these would put the
        # shipped lists back and quietly drop every service added in the panel
        "collections": _rows("collection_items",
                             "collection, item_id, position, hidden, data, updated_at, updated_by"),
        # pages created in the panel: a restore that dropped these would take
        # the pages themselves away, not just their text
        "customPages": _rows("custom_pages",
                             "slug, label, title, description, nav, created_at, created_by"),
        # which supplier items an admin has taken off the website by hand
        "jasaniHidden": _rows("jasani_hidden",
                              "market, product_id, code, name, hidden_at, hidden_by"),
        "settings": _rows("settings", "key, value, updated_at"),
        "media": _rows("media", "file, name, mime, bytes, width, height, alt, created_at, created_by"),
        "rentals": content.rentals_load()[0],
        "publishes": [dict(r) for r in aa._connect().execute(
            "SELECT id, ts, by, pages FROM publishes ORDER BY id DESC LIMIT 20").fetchall()],
    }
    # the media library comes first and the shared catalogues have what it
    # leaves of a file that can still be restored
    stored = [f for base, found in ((media.MEDIA_DIR, media.MEDIA_DIR.glob("*.webp")),
                                    (media.OVERRIDES_DIR, media.OVERRIDES_DIR.rglob("*")))
              for f in sorted(found) if f.is_file() and inside(base, f)
              and f.stat().st_size <= 45 * 1024 * 1024]
    room = MAX_RESTORE_BYTES - 10 * 1024 * 1024 - sum(f.stat().st_size for f in stored)
    shares = share_mod.backup_state(max(share_mod.BACKUP_ASSET_BUDGET,
                                        min(room, 2 * share_mod.BACKUP_ASSET_BUDGET)))
    payload["catalogueShares"] = shares["shares"]
    payload["catalogueAssets"] = shares["assets"]
    manifest["catalogueShares"] = shares["live"]
    manifest["catalogueShareBytes"] = shares["bytes"]
    if shares["dropped"]["assets"] or shares["dropped"]["pdfs"]:
        #: said out loud rather than discovered after a restore
        manifest["catalogueSharesTrimmed"] = shares["dropped"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=1))
        z.writestr("data.json", json.dumps(payload, ensure_ascii=False, indent=1))
        for f in stored:
            z.write(f, f"media/{f.name}" if f.parent == media.MEDIA_DIR
                    else f"overrides/{f.relative_to(media.OVERRIDES_DIR).as_posix()}")
        # content-addressed, so ten shares naming one photograph write it once
        for digest in shares["files"]:
            f = share_mod.asset_path(digest)
            if f is not None:
                z.write(f, f"catalogue-assets/{digest}.webp")
        for name in shares["pdfs"]:
            f = share_mod.pdf_dir() / name
            if f.exists():
                z.write(f, f"catalogue-shares/{name}")
    manifest["bytes"] = buf.tell()
    manifest["mediaFiles"] = len(payload["media"])
    return buf.getvalue(), manifest


# ---------------- reading a backup back ----------------

_NOT_OURS = "This is not a valid Elite Marcom backup file. Nothing was changed."
_DAMAGED = "This backup file is damaged. Nothing was changed."
_TOO_LARGE = "That backup file is too large once unpacked."
_NOT_WRITTEN = ("The files in this backup could not be put in place, which can mean the disk "
                "is full. Nothing was changed.")
_NOT_UNDONE = ("The restore stopped and some files could not be put back where they were. They "
               "were moved aside, not deleted, and the server log says where.")

#: every table a backup carries as a list of rows
_TABLES = ("content", "designs", "collections", "customPages", "jasaniHidden",
           "settings", "media", "rentals", "catalogueShares", "catalogueAssets")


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
    if sum(raw.count(mark) for mark in (b",", b"{", b"[")) > MAX_DATA_VALUES:
        raise BackupError(_TOO_LARGE)
    return json.loads(raw)


def _load(blob: bytes) -> tuple[zipfile.ZipFile, dict, dict]:
    """Open, measure and check an uploaded backup without writing anything."""
    if len(blob) > MAX_RESTORE_BYTES:
        raise BackupError("That backup file is too large.")
    try:
        z = zipfile.ZipFile(io.BytesIO(blob))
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
        if manifest.get("version") != BACKUP_VERSION:
            raise BackupError("This backup was made by a different version of the panel.")
        # every checksum, now: finding a damaged picture half way through a
        # restore is finding it too late
        if z.testzip() is not None:
            raise BackupError(_DAMAGED)
    except (KeyError, ValueError, RecursionError, zipfile.BadZipFile):
        raise BackupError(_NOT_OURS)
    except (EOFError, NotImplementedError, OSError, RuntimeError, zlib.error):
        raise BackupError(_DAMAGED)          # truncated, encrypted or exotic
    for key in _TABLES:
        rows = data.get(key)
        if rows is not None and not (isinstance(rows, list)
                                     and all(isinstance(r, dict) for r in rows)):
            raise BackupError(_NOT_OURS)
    return z, manifest, data


def inspect(blob: bytes) -> dict:
    _, manifest, data = _load(blob)
    return _summary(manifest, data)


def _summary(manifest: dict, data: dict) -> dict:
    return {"manifest": manifest,
            "counts": {key: len(data.get(key) or []) for key in
                       ("content", "designs", "collections", "settings", "rentals",
                        "media", "catalogueShares")}}


def _plan_files(z: zipfile.ZipFile) -> tuple[list[tuple[Path, str]], int, int, int]:
    """Where each member may go: (writes, library files, share files, refused).

    A member name is checked against what its store can hold, not against what
    it must not be — a 16-hex picture, a 64-hex picture, share-<n>.pdf, a
    piece of replaceable artwork — and then still has to land inside it.
    """
    from . import catalogue_share as share_mod
    from . import media

    def override_ok(rel: str, name: str) -> bool:
        if not media.override_name_ok(rel):
            return False
        if rel.lower().endswith(".svg"):
            # the same judgement the uploader makes; a backup of ours passes
            if z.getinfo(name).file_size > media.LIBRARY_MAX_BYTES:
                return False
            try:
                media.check_svg(b"".join(_unpacked(z, name)))
            except media.MediaError:
                return False
        return True

    stores = {
        "media/": (media.MEDIA_DIR, lambda rel, _: bool(_MEDIA_NAME.fullmatch(rel))),
        "overrides/": (media.OVERRIDES_DIR, override_ok),
        "catalogue-assets/": (share_mod.assets_dir(),
                              lambda rel, _: share_mod.asset_name_ok(rel)),
        "catalogue-shares/": (share_mod.pdf_dir(),
                              lambda rel, _: share_mod.pdf_name_ok(rel)),
    }
    writes: list[tuple[Path, str]] = []
    library = shared = refused = 0
    for name in z.namelist():
        if name in ("manifest.json", "data.json"):
            continue
        prefix = next((p for p in stores if name.startswith(p)), None)
        if prefix is None:
            refused += 1
            continue
        base, allowed = stores[prefix]
        rel = name[len(prefix):]
        target = _under(base, rel) if allowed(rel, name) else None
        if target is None:
            refused += 1
            continue
        writes.append((target, name))
        library += prefix == "media/"
        shared += prefix.startswith("catalogue-")
    return writes, library, shared, refused


def _setting_ok(key: str, raw: str) -> bool:
    """Is this a value the setting can hold? The readers take its kind for
    granted, and one of them answers on every page."""
    from .admin_api import SETTINGS_KEYS

    kind = ({**SETTINGS_KEYS, "brand.tokens": dict, "hero.config": dict,
             "publish.scheduledAt": int, "backup.lastAt": int}).get(key)
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return False
    return kind is None or value is None or (
        isinstance(value, kind) and not (kind is int and isinstance(value, bool)))


def _plan_rows(data: dict, by: str) -> tuple[list[tuple[str, list[tuple]]], bytes, int]:
    """Every statement the restore will run, and the rental inventory's file,
    built before anything is changed.

    A row that is missing a column raises here, while there is still nothing
    to undo. One that has them all and holds something its readers could not
    use is left out and counted.
    """
    from . import content, design

    now, who = int(time.time()), by[:200]

    def rows(key: str) -> list[dict]:
        return data.get(key) or []

    # held to the rules `content.page_create` applies: a slug is the name of
    # the file publishing writes, and one shared with a built-in page would
    # quietly take that page's place
    pages = [r for r in rows("customPages") if content.page_slug_ok(r["slug"])]
    pictures = [r for r in rows("media") if _MEDIA_NAME.fullmatch(str(r["file"]))]
    docs = [(r["page"], doc) for r in rows("designs")
            if (doc := design.restored_doc(r["page"], r["doc"])) is not None]
    settings = [r for r in rows("settings") if _setting_ok(r["key"], r["value"])]
    rentals = [r for r in rows("rentals") if content.rental_ok(r)]
    refused = sum(len(rows(key)) - len(kept) for key, kept in (
        ("customPages", pages), ("media", pictures), ("designs", docs),
        ("settings", settings), ("rentals", rentals)))
    inventory = content.rentals_file(rentals) if rentals else b""
    return [
        ("DELETE FROM content", []),
        ("INSERT INTO content (page, key, lang, value, updated_at, updated_by)"
         " VALUES (?,?,?,?,?,?)",
         [(r["page"], r["key"], r["lang"], content.clean_stored(r["key"], r["value"]), now, who)
          for r in rows("content")]),
        ("DELETE FROM designs", []),
        ("INSERT INTO designs (page, doc, updated_at, updated_by) VALUES (?,?,?,?)",
         [(page, doc, now, who) for page, doc in docs]),
        ("DELETE FROM collection_items", []),
        ("INSERT INTO collection_items (collection, item_id, position, hidden,"
         " data, updated_at, updated_by) VALUES (?,?,?,?,?,?,?)",
         [(r["collection"], r["item_id"], int(r.get("position") or 0),
           1 if r.get("hidden") else 0, r.get("data") or "{}", now, who)
          for r in rows("collections")]),
        ("DELETE FROM jasani_hidden", []),
        ("INSERT INTO jasani_hidden (market, product_id, code, name,"
         " hidden_at, hidden_by) VALUES (?,?,?,?,?,?)",
         [(r["market"], r["product_id"], r.get("code", ""), r.get("name", ""),
           r.get("hidden_at", now), r.get("hidden_by", "")) for r in rows("jasaniHidden")]),
        ("DELETE FROM custom_pages", []),
        ("INSERT INTO custom_pages (slug, label, title, description, nav,"
         " created_at, created_by) VALUES (?,?,?,?,?,?,?)",
         [(r["slug"], r["label"], r["title"], r.get("description", ""),
           int(r.get("nav", 1)), r.get("created_at", now), r.get("created_by", ""))
          for r in pages]),
        ("INSERT INTO settings (key, value, updated_at) VALUES (?,?,?)"
         " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
         " updated_at=excluded.updated_at",
         [(r["key"], r["value"], now) for r in settings]),
        ("DELETE FROM media", []),
        ("INSERT OR IGNORE INTO media (file, name, mime, bytes, width, height,"
         " alt, created_at, created_by) VALUES (?,?,?,?,?,?,?,?,?)",
         [(r["file"], r["name"], r["mime"], r["bytes"], r.get("width"),
           r.get("height"), r.get("alt", ""), r.get("created_at", now),
           r.get("created_by", "")) for r in pictures]),
    ], inventory, refused


class _Swap:
    """Files that go into place together, or not at all.

    Each is written in full to a folder of its own first, which is where a
    full disk shows itself, and only then moved over what is there; what was
    there is kept until everything, the database included, has gone through.
    """

    def __init__(self) -> None:
        config.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        self.folder = Path(tempfile.mkdtemp(prefix=".restore-", dir=config.RUNTIME_DIR))
        self.targets: list[Path] = []
        self.moved: list[tuple[Path, Path | None]] = []      # target, what it replaced
        self.made: list[Path] = []                           # folders that were not there
        self.stuck = 0                                       # what undo could not put back

    def add(self, target: Path, pieces) -> None:
        with (self.folder / f"new-{len(self.targets)}").open("wb") as f:
            f.writelines(pieces)
        self.targets.append(target)

    def put(self) -> None:
        for n, target in enumerate(self.targets):
            missing = [p for p in target.parents if not p.exists()]
            target.parent.mkdir(parents=True, exist_ok=True)
            self.made += reversed(missing)
            if target.is_dir():
                raise IsADirectoryError(str(target))
            old = self.folder / f"old-{n}" if target.exists() else None
            if old is not None:
                os.replace(target, old)
            self.moved.append((target, old))
            os.replace(self.folder / f"new-{n}", target)

    def undo(self) -> None:
        for target, old in reversed(self.moved):
            try:
                if old is None:
                    target.unlink(missing_ok=True)
                else:
                    os.replace(old, target)
            except OSError:
                self.stuck += 1
        if self.stuck:
            print(f"[backup] {self.stuck} files left in {self.folder}", flush=True)
        for folder in reversed(self.made):
            try:
                folder.rmdir()
            except OSError:
                pass                      # something else has been put in it

    def close(self) -> None:
        if not self.stuck:
            shutil.rmtree(self.folder, ignore_errors=True)


def restore(blob: bytes, by: str) -> dict:
    """Replace panel-owned data with the backup's contents (admin accounts,
    sessions and customer submissions are never touched).

    All of it or none of it: whatever goes wrong, and whenever, the website is
    left as it was. `refused` in the answer counts what the backup named and
    this did not put back. A backup this panel made always answers 0.
    """
    from . import adminauth as aa
    from . import catalogue_share as share_mod
    from . import content

    z, manifest, data = _load(blob)
    writes, library, shared, refused = _plan_files(z)
    try:
        statements, inventory, dropped = _plan_rows(data, by)
        shares, assets, unsafe = share_mod.checked_state(data.get("catalogueShares"),
                                                         data.get("catalogueAssets"))
    except (KeyError, TypeError, ValueError, OverflowError):
        raise BackupError(_NOT_OURS)
    refused += dropped + unsafe
    files = None
    try:
        files = _Swap()
        try:
            for target, name in writes:
                files.add(target, _unpacked(z, name))
            if inventory:
                files.add(content.RENTAL_RUNTIME, [inventory])
            with aa._lock:
                conn = aa._connect()
                try:
                    for sql, rows in statements:
                        if sql.startswith("DELETE"):
                            conn.execute(sql)
                        else:
                            conn.executemany(sql, rows)
                    share_result = share_mod.write_state(conn, shares, assets)
                    files.put()
                    conn.commit()
                except BaseException:
                    try:
                        conn.rollback()
                    finally:
                        files.undo()
                    raise
        finally:
            files.close()
    except (OSError, sqlite3.OperationalError) as exc:
        print(f"[backup] restore undone: {type(exc).__name__}", flush=True)
        raise BackupError(_NOT_UNDONE if files and files.stuck else _NOT_WRITTEN)
    except (sqlite3.Error, OverflowError, TypeError, ValueError):
        raise BackupError(_NOT_UNDONE if files and files.stuck else _NOT_OURS)
    share_mod.forget_all()
    info = _summary(manifest, data)
    info["restoredFiles"] = library
    info["restoredShareFiles"] = shared
    info["restoredShares"] = share_result["shares"]
    info["sharesUntouched"] = share_result["skipped"]
    info["refused"] = refused
    return info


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
    aa.setting_set("publish.scheduledAt", 0)
    result = content.publish_all(schedule["by"] or "scheduler", note="scheduled publish")
    aa.audit(None, "site.published_scheduled", "pages",
             {"by": schedule["by"], **result}, "")
    return result
