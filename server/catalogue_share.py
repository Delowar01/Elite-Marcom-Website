"""Shareable web catalogues — a link a client opens in a browser.

A share is a **frozen copy** of a catalogue, not a live view of one. The
products, their quantities, the stock timestamp and the photographs are all
written once, when the link is made, and never rebuilt: a client opening a
month-old link sees the catalogue that was shared rather than whatever the
supplier sells today, and opening it reaches the supplier for nothing at all.
That is the whole design, and three properties fall out of it.

**No supplier call can happen on a page view.** The snapshot is built from the
same cached products the PDF is built from (`jasani.item_list` /
`item_detail`), and the photographs are copied into
``runtime/catalogue-assets`` while the share is being made. A visitor's
browser only ever reads our own database and our own files.

**The price boundary is the same boundary.** Every customer-facing string in a
snapshot comes out of `catalogue.to_dto` — the allowlist that cannot carry a
price field and the sanitizer that cannot carry a price sentence — and
`assert_snapshot_price_free` is the second line, exactly as
`catalogue.assert_price_free` is for the PDF. A snapshot that fails it is
refused; nothing is published half-checked.

**The link is the credential, so the database cannot hand one out.** Only
``sha256(token)`` is stored. A token is 128 bits from `secrets`, it is shown
to the admin who made it once, and it is never written to a log, an audit
entry or an error message — the audit records the share's id, which is what
somebody revoking it needs.

Pictures are addressed by the hash of their own bytes, so two products
carrying one photograph are one file and re-sharing the same products copies
nothing. `catalogue_assets` remembers which supplier URL produced which hash
so that re-share does not re-read the image host either. Cleanup is
mark-and-sweep over the live snapshots — a file no share references is a file
nothing can reach — with a grace period, because a build writes its pictures
before it has a snapshot to name them in.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from . import catalogue as cat
from . import config, maintenance
from .security import inside, json_loads

#: 16 bytes of `secrets` — 128 bits, URL-safe, 22 characters.
TOKEN_BYTES = 16
#: What the share dialog offers. 0 means no expiry; 30 days is the default,
#: because a link that outlives the stock figures printed on it is a link
#: that quietly becomes wrong.
EXPIRY_CHOICES = (7, 30, 90, 0)
DEFAULT_EXPIRY_DAYS = 30
SHARES_LISTED = 100

#: A browser is not a printing press. 900px is twice the width a card or a
#: detail pane draws a photograph at on a large screen, and WebP at 74 is
#: between a third and a half of the JPEG the PDF carries.
WEB_IMAGE_DIM = 900
WEB_QUALITY = 74
#: The same three the PDF carries: the grid shows the first, the detail pane
#: shows the set. More than that is a gallery nobody scrolls.
IMAGES_PER_PRODUCT = cat.IMAGES_PER_ITEM
#: Bounded exactly as the PDF's photo cache is: a share is built one product
#: at a time and must not grow a working set with the catalogue.
URL_CACHE_MAX = 200
#: How long a newly written picture is safe from the sweep. A build writes
#: its photographs before it has a snapshot to name them in, so a sweep
#: running at that moment would delete a share's imagery out from under it.
#: The index row is touched both when a picture is written and when one is
#: reused, so "recently touched" is the whole of that protection.
ASSET_GRACE_S = 3600.0
#: The sweep is cheap but not free, so an ordinary page of the panel runs it
#: at most this often.
CLEANUP_EVERY_S = 3600.0
_last_cleanup = 0.0
#: How long a URL -> picture mapping may be reused by a **new** share before
#: the image host is asked again.
#:
#: A supplier can replace the photograph behind an address it has already
#: used, and content addressing cannot see that: the URL is the same, so the
#: mapping answers with yesterday's file for ever. Seven days is the
#: judgement — the products feed itself turns over daily, a catalogue a
#: client is shown is worth a week-old photograph but not a year-old one, and
#: at 500 products a weekly re-read is 500 file reads from a public image
#: host, which is charged to nothing. It is deliberately long enough that
#: back-to-back shares of the same selection still copy nothing.
#:
#: This applies to share CREATION only. A share already made is frozen for
#: ever by design, and no page view ever revalidates anything.
SOURCE_TTL_S = 7 * 86400.0

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


class ShareError(Exception):
    """Something about this share cannot be published. The message is shown
    to an admin, so it says what to do about it."""


# ---------------- where the files live ----------------

def assets_dir():
    path = config.RUNTIME_DIR / "catalogue-assets"
    path.mkdir(parents=True, exist_ok=True)
    return path


def pdf_dir():
    path = config.RUNTIME_DIR / "catalogue-shares"
    path.mkdir(parents=True, exist_ok=True)
    return path


def asset_path(name: str):
    """The file for a picture, or None if that is not a picture's name.

    The name is a SHA-256 in lower-case hex and nothing else, so there is no
    separator a traversal could use — this is a shape check, not an escaping
    one.
    """
    stem = name[:-5] if name.endswith(".webp") else name
    if not _HASH_RE.fullmatch(stem):
        return None
    path = assets_dir() / f"{stem}.webp"
    return path if path.exists() and inside(assets_dir(), path) else None


def pdf_name(row) -> str:
    """What a share's document is called on this server: the share's number
    **and its link**. The number alone is not enough to tie the two together.
    A restore can give number 7 to another client, and puts its files in place
    a moment before the database says so; a document that is named after its
    link as well can never answer the old one."""
    return f"share-{int(row['id'])}-{row['token_hash'][:16]}.pdf"


def _numbered_name(row) -> str:
    """What it is called in a backup, and was called on a server before the
    link was part of the name. Nothing is written under this name any more."""
    return f"share-{int(row['id'])}.pdf"


def pdf_path(row):
    """A share's **own** document, or None if the row does not name it.

    The name comes out of the database, and a row can arrive in a restored
    backup, so a name that is merely well formed proves nothing: it could be
    another client's. This path is read on a public address, carried by a
    backup, and unlinked when a share is revoked or lapses, and every one of
    those goes through here.
    """
    name = row["pdf_file"]
    if name not in (pdf_name(row), _numbered_name(row)):
        return None
    path = pdf_dir() / name
    return path if inside(pdf_dir(), path) else None


# ---------------- tokens ----------------

def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


# ---------------- pictures ----------------

def web_image(raw: bytes) -> bytes | None:
    """One photograph, re-encoded for a browser.

    The same ceilings as `catalogue.prepare_image`: the header is read and an
    enormous picture refused before a pixel is decoded, and transparency is
    flattened onto white rather than left to whatever the page background
    happens to be. Nothing of the original is carried over — no EXIF, no
    colour profile, no embedded thumbnail.
    """
    if not raw or len(raw) > cat.MAX_IMAGE_BYTES:
        return None
    try:
        from PIL import Image

        probe = Image.open(io.BytesIO(raw))
        if probe.width * probe.height > cat.MAX_IMAGE_PIXELS:
            return None
        im = probe
        im.load()
        if max(im.width, im.height) > WEB_IMAGE_DIM:
            im.thumbnail((WEB_IMAGE_DIM, WEB_IMAGE_DIM))
        if im.mode in ("RGBA", "LA", "P"):
            flat = Image.new("RGB", im.size, (255, 255, 255))
            rgba = im.convert("RGBA")
            flat.paste(rgba, mask=rgba.split()[-1])
            im = flat
        else:
            im = im.convert("RGB")
        out = io.BytesIO()
        im.save(out, "WEBP", quality=WEB_QUALITY, method=4)
        im.close()
        return out.getvalue()
    except Exception:
        return None                      # one bad photo, not a failed share


def store_asset(encoded: bytes) -> str:
    """Write a picture under the hash of its own bytes and return that hash.

    Content addressing is what makes a second share of the same products
    free: the file is already there, byte for byte, so it is not written
    again.

    The temporary file is **per writer**, not per picture. Two share builds
    meeting the same uncached photograph at the same moment both see the
    destination missing and both write; with one shared `<digest>.webp.part`
    they were writing the same bytes to the same path and then both renaming
    it, so whichever lost the race renamed a file that was no longer there.
    A unique name in the same directory makes them independent, and
    `os.replace` is atomic within a directory, so the loser simply overwrites
    the winner's result with the identical bytes. A reader never sees a
    partial file, because a partial file never has the final name.
    """
    digest = hashlib.sha256(encoded).hexdigest()
    path = assets_dir() / f"{digest}.webp"
    if path.exists():
        _touch_file(path)
        return digest
    tmp = path.with_name(f"{digest}.{os.getpid():x}-{secrets.token_hex(8)}.part")
    try:
        tmp.write_bytes(encoded)
        os.replace(tmp, path)            # atomic; the loser writes it again
    finally:
        #: a failed write must not leave debris behind for the sweep to find
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return digest


def _touch_file(path) -> None:
    """Say on the file itself that a build has just named it. The index row
    says so too, but a restore replaces that table under a build that is still
    running, and the sweep would then take the pictures it has gathered."""
    try:
        os.utime(path)
    except OSError:
        pass


def _url_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _asset_for_url(url: str) -> tuple[str | None, bool]:
    """(hash, fresh) for a supplier URL this store has seen before.

    `fresh` says whether the mapping is young enough for a **new** share to
    reuse without looking at the image host again. A remembered hash whose
    file has gone is not a hit at all.

    A hit is **touched** — `last_used_at`, never `fetched_at`: the picture is
    about to be named by a share that does not exist yet, and a touched row
    is what keeps the sweep off it in the meantime. Touching the fetch time
    instead is how a mapping could live for ever: every reuse made it look
    newly read, so it could never go stale and a replaced photograph could
    never be discovered.
    """
    from . import adminauth as aa

    key = _url_key(url)
    row = aa._connect().execute(
        "SELECT hash, fetched_at FROM catalogue_assets WHERE url_key=?",
        (key,)).fetchone()
    path = assets_dir() / f"{row['hash']}.webp" if row else None
    if path is None or not path.exists():
        return None, False
    _touch_file(path)
    _touch_url(key)
    fresh = (time.time() - (row["fetched_at"] or 0)) < SOURCE_TTL_S
    return row["hash"], fresh


def _touch_url(key: str) -> None:
    from . import adminauth as aa

    with aa._lock:
        conn = aa._connect()
        conn.execute("UPDATE catalogue_assets SET last_used_at=? WHERE url_key=?",
                     (int(time.time()), key))
        conn.commit()


def _remember_url(url: str, digest: str, size: int) -> None:
    """Record what the image host served, and when. Both timestamps move:
    this is a read and a use at the same moment."""
    from . import adminauth as aa

    now = int(time.time())
    with aa._lock:
        conn = aa._connect()
        conn.execute(
            "INSERT INTO catalogue_assets (url_key, hash, bytes, fetched_at, "
            "last_used_at) VALUES (?,?,?,?,?) ON CONFLICT(url_key) DO UPDATE SET "
            "hash=excluded.hash, bytes=excluded.bytes, "
            "fetched_at=excluded.fetched_at, last_used_at=excluded.last_used_at",
            (_url_key(url), digest, size, now, now))
        conn.commit()


# ---------------- the snapshot ----------------

#: The three fields the viewer renders, and the only stock strings it draws.
#: Python decides what a quantity *means* — `catalogue.stock_state` is the one
#: reading of the figures, shared with the PDF page — and the browser prints
#: what it is given. A second set of rounding and threshold rules written in
#: JavaScript would be a second standard, and two standards are one that can
#: disagree with a client's document.
STOCK_PRESENTATION_KEYS = ("stockState", "stockLabel", "stockFigure")


def stock_presentation(item: dict) -> dict:
    """`{stockState, stockLabel, stockFigure}` for one frozen product.

    Written into a new snapshot, and derived here for an older one. A share
    made before these fields existed carries only `qty` and `known`, which is
    all this needs: the verdict is recomputed from the **frozen** figures, so
    an old link keeps its own quantities, its own known/unknown verdict and
    its own timestamp and simply gains the wording the page should always
    have used. Nothing is written back — the commercial snapshot a client is
    holding is not edited in order to render it.
    """
    stored = str(item.get("stockState") or "")
    if stored in cat.STOCK_LABEL:
        state = stored
    else:
        state = cat.stock_state(item.get("qty"), bool(item.get("known", True)))
    figure = (cat.STOCK_UNKNOWN_FIGURE if state == "unknown"
              else cat.stock_sentence(item.get("qty"), True)[0])
    return {"stockState": state,
            "stockLabel": cat.STOCK_LABEL[state],
            "stockFigure": item.get("stockFigure") or figure}


#: What a share carries about one product. Every one of these comes out of
#: `catalogue.to_dto`, so the share and the PDF are the same record read
#: twice, and a field the panel's toggles switched off is left out of the
#: snapshot entirely rather than hidden by the viewer: a viewer cannot show
#: what it was never given.
def snapshot_product(dto: dict, images: list[str], options: dict) -> dict:
    out: dict = {"name": dto.get("name") or "Product"}
    if options.get("code", True):
        out["code"] = dto.get("code") or ""
    if options.get("description", True) and dto.get("description"):
        out["desc"] = dto["description"]
    if options.get("specs", True):
        rows = cat.spec_rows(dto)
        if rows:
            out["specs"] = [[k, v] for k, v in rows]
    if options.get("stock", True):
        out["qty"] = dto.get("available")
        out["known"] = cat._item_known(dto)
        #: the sentence itself, written by the same function the PDF page
        #: uses — "Availability unavailable" rather than a confident nought
        #: has to read identically in both, and two implementations of that
        #: are one that can drift
        out["stockText"] = cat.stock_sentence(dto.get("available"),
                                              cat._item_known(dto))[0]
        out.update(stock_presentation(out))
    cats = [c[:240] for c in (dto.get("categories") or []) if c][:4]      # as a name is
    if cats:
        out["cats"] = cats
    if images:
        out["img"] = images
    return out


#: Everything a snapshot may hold, and so everything a visitor can be sent.
#: An allowlist, not a list of what to remove: a row can arrive in a restored
#: backup, and a field nobody thought of is exactly the one that would leak.
#: `_insert` writes the first, `snapshot_product` the second, and a test holds
#: them to each other.
SNAPSHOT_FIELDS = ("title", "market", "stockAt", "stockKnown", "lowStock", "options", "products")
PRODUCT_FIELDS = ("name", "code", "desc", "specs", "qty", "known", "stockText",
                  *STOCK_PRESENTATION_KEYS, "cats", "img")
OPTION_FIELDS = ("description", "specs", "stock", "stockDate", "code", "contents")
SPEC_LABELS = frozenset(label for _, label in cat.SPEC_FIELDS) | {"Category", "Options"}

_PRICE_SCAN_KEYS = ("name", "code", "desc", "stockText", *STOCK_PRESENTATION_KEYS)


def assert_snapshot_price_free(products: list[dict], title: str = "") -> None:
    """Second line of defence for the web catalogue, and the same test the
    finished PDF gets.

    `to_dto` is what makes a snapshot price-free; this refuses to publish one
    where it did not. It reads the strings a client would see — the title, the
    names, the codes, the descriptions, the specification rows and the
    category labels — and nothing else, and it reports the indicator rather
    than the figure, because a number that is not ours to show is not ours to
    log either.
    """
    def check(value: str, where: str) -> None:
        if cat.has_price_text(value):
            raise ShareError(
                f"A price indicator reached the catalogue ({where}). "
                "The products need checking before this can be shared.")

    check(title, "the title")
    for n, item in enumerate(products, 1):
        for key in _PRICE_SCAN_KEYS:
            check(str(item.get(key) or ""), f"product {n}")
        for row in item.get("specs") or []:
            for cell in row:
                check(str(cell), f"product {n}")
        for label in item.get("cats") or []:
            check(str(label), f"product {n}")


# ---------------- making one ----------------

def _expiry(days) -> int | None:
    try:
        n = int(days)
    except (TypeError, ValueError):
        n = DEFAULT_EXPIRY_DAYS
    if n not in EXPIRY_CHOICES:
        n = DEFAULT_EXPIRY_DAYS
    return None if n == 0 else int(time.time()) + n * 86400


async def _build(job: dict, rows: list[dict], *, market: str, title: str,
                 options: dict, stock_at, stock_is_known: bool,
                 expiry_days, allow_pdf: bool, by: str) -> dict:
    """Freeze one catalogue: the records, the pictures, and optionally the PDF.

    One product at a time, exactly as the PDF is drawn — a picture is fetched,
    re-encoded, written and dropped before the next product is looked at — so
    a five-hundred product share costs the same working set as a five-product
    one. The PDF, when the share allows one, is drawn in the **same pass**:
    the photographs are already in hand, so the document a client downloads is
    built from the same pictures the page shows rather than from a second
    reading of the catalogue.
    """
    from . import jasani

    clean_title = cat.document_title(title)
    doc = None
    if allow_pdf:
        doc = cat.Document(market=market, title=clean_title, count=len(rows),
                           stock_at=stock_at, stock_is_known=stock_is_known,
                           options=options)
    url_cache: dict[str, str | None] = {}
    prepared_cache: dict[tuple, bytes | None] = {}
    stats: dict[str, int] = {}
    products: list[dict] = []
    job["state"] = "images"

    async def picture(url: str) -> tuple[str | None, bytes | None]:
        """(asset hash, the original bytes if they were read just now).

        Three cases, and the middle one is the whole point of `fetched_at`.
        A mapping we have never seen is read. A mapping younger than
        `SOURCE_TTL_S` is reused without touching the image host — which is
        what makes re-sharing the same selection free. A mapping older than
        that is **revalidated**: the public picture is read once, re-encoded
        and re-hashed, so a photograph the supplier replaced behind the same
        address reaches the next share. If that read fails, the picture we
        already hold is used rather than losing the product its photograph,
        and `fetched_at` is left alone so the next share tries again.

        None of this is a Jasani API call. It is a file read from the public
        image host, the same line `supplier_video` draws, and it is charged
        to no budget.
        """
        cached, fresh = _asset_for_url(url)
        if cached and fresh:
            return cached, None
        raw = None
        try:
            raw = await jasani._fetch_image_bytes(url)
        except Exception:
            raw = None
        encoded = web_image(raw) if raw else None
        if encoded is None:
            return cached, raw           # last-known-good, or nothing at all
        digest = store_asset(encoded)
        _remember_url(url, digest, len(encoded))
        return digest, raw

    async def pictures(dto: dict) -> tuple[list[str], list[bytes]]:
        """(asset hashes for the page, prepared JPEGs for the PDF)."""
        hashes: list[str] = []
        blobs: list[bytes] = []
        for n, url in enumerate((dto.get("images") or [])[:IMAGES_PER_PRODUCT]):
            slot = "main" if n == 0 else "side"
            known = url_cache.get(url, "?")
            raw = None
            if known == "?":
                known, raw = await picture(url)
                if len(url_cache) < URL_CACHE_MAX:
                    url_cache[url] = known
            if known:
                hashes.append(known)
            if doc is not None:
                #: keyed on the slot as well, exactly as the PDF's own cache
                #: is: one URL used as a leading shot and as a side view is
                #: two different pictures
                blob = prepared_cache.get((url, slot), "?")
                if blob == "?":
                    if raw is None:
                        try:
                            raw = await jasani._fetch_image_bytes(url)
                        except Exception:
                            raw = None
                    blob = cat.prepare_image(raw, slot=slot,
                                             quality=options.get("quality")) if raw else None
                    if len(prepared_cache) < cat.PHOTO_CACHE_MAX:
                        prepared_cache[(url, slot)] = blob
                if blob:
                    blobs.append(blob)
            del raw
        return hashes, blobs

    #: The cover is the approved fixed Elite Marcom composition, so nothing
    #: is read for it. Before that it was built from the first few products'
    #: pictures, which is why this used to prefetch them.
    if doc is not None:
        doc.cover()
        if options.get("contents"):
            heads = []
            for row in rows:
                head = cat.to_dto(jasani.item_detail(market, row["id"]) or dict(row))
                heads.append((head["code"] or "—", head["name"] or "Product"))
            doc.contents(heads)

    job["state"] = "drawing"
    job["done"] = 0
    for n, row in enumerate(rows):
        detail = jasani.item_detail(market, row["id"]) or dict(row)
        detail["available"] = row.get("available")
        detail["availableKnown"] = row.get("availableKnown")
        dto = cat.to_dto(detail, stats)
        del detail
        hashes, blobs = await pictures(dto)
        products.append(snapshot_product(dto, hashes, options))
        if doc is not None:
            doc.page(dto, blobs)
        del dto, hashes, blobs
        job["done"] = n + 1
        job["sanitizedProducts"] = stats.get("products", 0)
        job["sanitizedFields"] = stats.get("fields", 0)

    assert_snapshot_price_free(products, clean_title)
    pdf = doc.finish() if doc is not None else None

    token = new_token()
    record = _insert(token, title=clean_title, market=market, products=products,
                     options=options, stock_at=stock_at,
                     stock_is_known=stock_is_known,
                     expires_at=_expiry(expiry_days), allow_pdf=bool(allow_pdf),
                     pdf=pdf, by=by)
    #: handed back once and never stored: only the hash is in the database,
    #: so neither the panel nor anybody else can read this link again
    record["url"] = f"/catalogue/{token}"
    return record


def _insert(token: str, *, title: str, market: str, products: list[dict],
            options: dict, stock_at, stock_is_known: bool, expires_at,
            allow_pdf: bool, pdf: bytes | None, by: str) -> dict:
    from . import adminauth as aa

    #: what the page shows, not how a picture was encoded — the quality mode
    #: is a property of the optional PDF and means nothing to the viewer
    shown = {k: bool(v) for k, v in options.items() if k != "quality"}
    snapshot = json.dumps({
        "title": title, "market": market, "stockAt": stock_at,
        "stockKnown": bool(stock_is_known),
        "lowStock": config.LOW_STOCK_THRESHOLD,
        "options": shown,
        "products": products,
    }, ensure_ascii=False, separators=(",", ":"))
    now = int(time.time())
    with aa._lock:
        conn = aa._connect()
        cur = conn.execute(
            "INSERT INTO catalogue_shares (token_hash, title, market, products, "
            "options, snapshot, stock_at, allow_pdf, created_at, created_by, "
            "expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (hash_token(token), title, market, len(products),
             json.dumps(shown, sort_keys=True),
             snapshot, int(stock_at) if stock_at else None, 1 if allow_pdf else 0,
             now, by[:200], expires_at))
        share_id = int(cur.lastrowid)
        if pdf is not None:
            name = pdf_name({"id": share_id, "token_hash": hash_token(token)})
            (pdf_dir() / name).write_bytes(pdf)
            conn.execute("UPDATE catalogue_shares SET pdf_file=?, pdf_bytes=? WHERE id=?",
                         (name, len(pdf), share_id))
        conn.commit()
    return {"id": share_id, "title": title, "market": market,
            "products": len(products), "allowPdf": bool(allow_pdf),
            "expiresAt": expires_at, "createdAt": now,
            "pdfBytes": len(pdf) if pdf else 0}


def spawn(job_token: str, rows: list[dict], **kw) -> None:
    """Run a share build on a worker thread, through the catalogue's own job
    registry — one progress mechanism, so the panel polls shares and PDFs the
    same way."""

    def work() -> None:
        import asyncio

        job = cat._jobs.get(job_token)
        if job is None:
            return
        record, error = None, ""
        try:
            # a restore replaces the table this ends in and the pictures it
            # gathers on the way, so it waits, or this does not start
            with maintenance.writing():
                record = asyncio.run(_build(job, rows, **kw))
        except (ShareError, cat.CatalogueError, maintenance.Busy) as exc:
            error = str(exc)[:200]
        except Exception as exc:              # pragma: no cover - defensive
            error = f"The catalogue could not be shared ({exc.__class__.__name__})."
        # the outcome is recorded before the terminal state is published, for
        # the same reason the PDF worker does it in that order: the panel
        # polls this job from another thread
        if record is None:
            job["error"] = error
        else:
            job["share"] = record
            job["done"] = len(rows)
        if job.get("on_finish"):
            try:
                job["on_finish"](record is not None, job)
            except Exception:
                pass
        job["state"] = "failed" if record is None else "done"
        job["finished"] = record is not None

    threading.Thread(target=work, daemon=True).start()


# ---------------- reading one ----------------

def resolve(token: str) -> tuple[dict | None, str]:
    """(record, reason) for a link.

    The reason is what the viewer shows, and the three answers are deliberately
    different: a link that never existed and a link that was taken down read
    the same to a visitor ("not available"), while one that simply ran out of
    time says so, because that is a thing the client can ask to have renewed.
    """
    from . import adminauth as aa

    if not token or len(token) > 120:
        return None, "unknown"
    #: every column but the snapshot. A grid of two dozen pictures is two
    #: dozen requests, and carrying half a megabyte of frozen catalogue
    #: through each of them to serve one photograph is the difference
    #: between a page that opens and one that crawls.
    row = aa._connect().execute(
        "SELECT id, token_hash, title, market, products, options, stock_at, allow_pdf, "
        "pdf_file, pdf_bytes, created_at, created_by, expires_at, revoked_at, "
        "views, last_viewed_at FROM catalogue_shares WHERE token_hash=?",
        (hash_token(token),)).fetchone()
    if row is None:
        return None, "unknown"
    if row["revoked_at"]:
        return None, "revoked"
    if row["expires_at"] and int(row["expires_at"]) < int(time.time()):
        return None, "expired"
    return dict(row), "ok"


def count_view(share_id: int) -> None:
    """One more view. Deliberately the only thing recorded: a counter and a
    timestamp, no address, no user agent, no identifier of any kind — there
    is nothing here that could become tracking later."""
    from . import adminauth as aa

    try:
        with aa._lock:
            conn = aa._connect()
            conn.execute("UPDATE catalogue_shares SET views=views+1, "
                         "last_viewed_at=? WHERE id=?", (int(time.time()), share_id))
            conn.commit()
    except Exception:
        pass                                  # a counter must never fail a page


#: Parsed snapshots, kept briefly. Bounded and short-lived: this is a read
#: cache in front of one SQLite row, not a second copy of the store.
#: by the link's hash and not by the share's number: a restore can put another
#: client's catalogue under a number this process still remembers
#: (when, the catalogue, how much text it came from)
_SNAPSHOTS: dict[str, tuple[float, dict, int]] = {}
_SNAPSHOT_MAX = 8
#: and no more than this of them together. The longest the panel makes is four
#: MB, and the longest a restore takes is twenty
_SNAPSHOT_BYTES = 24 * 1024 * 1024
_SNAPSHOT_TTL_S = 300.0
#: one at a time: a long catalogue takes a moment to read, and everybody who
#: opens a new link at once would otherwise read it for themselves. And always
#: the same thread: each keeps some of the memory it has worked in
_reader = ThreadPoolExecutor(1, thread_name_prefix="catalogue")


def _forget(row) -> None:
    _SNAPSHOTS.pop(row["token_hash"], None)
    _HASHES.pop(row["token_hash"], None)


def snapshot_of(row: dict) -> dict:
    """The frozen catalogue behind a share, read and parsed once.

    `resolve` deliberately leaves the snapshot column behind, so this is
    where it is fetched — and remembered, because a client opening a
    catalogue asks for the index and then one product at a time.
    """
    share_id = int(row.get("id") or 0)
    raw = row.get("snapshot")
    if raw is None and share_id:
        link = str(row.get("token_hash") or "")

        def remembered() -> dict | None:
            hit = _SNAPSHOTS.get(link)
            return hit[1] if hit and time.time() - hit[0] < _SNAPSHOT_TTL_S else None

        def read() -> dict:
            if (data := remembered()) is None:
                raw = _stored_snapshot(share_id, link)
                data, size = _parse_snapshot(raw), sys.getsizeof(raw)
                room = _SNAPSHOT_BYTES - size
                for old in list(_SNAPSHOTS):      # the oldest first
                    if sum(entry[2] for entry in list(_SNAPSHOTS.values())) > room:
                        _SNAPSHOTS.pop(old, None)
                _keep(_SNAPSHOTS, _SNAPSHOT_MAX, link, data, size)
            return data

        data = remembered()
        return _reader.submit(read).result() if data is None else data
    return _parse_snapshot(raw)


def _stored_snapshot(share_id: int, link: str) -> str:
    """By its number and its link: between the two questions a restore can
    have given the number to another client."""
    from . import adminauth as aa

    with closing(sqlite3.connect(str(aa._DB_PATH))) as db:
        got = db.execute("SELECT snapshot FROM catalogue_shares WHERE id=? AND token_hash=?",
                         (share_id, link)).fetchone()
    return got[0] if got else ""


def _keep(memory: dict, most: int, link: str, *value) -> None:
    for oldest in list(memory)[:max(0, len(memory) - most + 1)]:
        memory.pop(oldest, None)
    memory[link] = (time.time(), *value)


def _pictures_in(raw) -> set[str]:
    """The pictures a stored snapshot names, whatever else is in it."""
    try:
        products = json.loads(raw or "{}")["products"]
        return {h for p in products for h in p.get("img") or [] if isinstance(h, str)}
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return set()


#: the longest text a snapshot may hold, and what is written about a share. A
#: description is cut at 1,200 characters and nothing else is as long; the
#: rest is room for what an older version wrote. The page is made of them for
#: whoever opens the link, so they are not as long as a file can make them
MAX_TEXT = 10_000
#: and what one product has on the first page, which everybody who opens the
#: link is sent for all of them at once: 1,500 at most today
MAX_LISTED = 4_000


def _snapshot_ok(data) -> bool:
    """Is this the shape `snapshot_product` and `_insert` write?

    Everything that reads a snapshot takes the shape for granted, on a public
    page and while the next backup is being made, and the row may have come
    out of an uploaded file.
    """
    def said(v) -> bool:
        return isinstance(v, str) and len(v) <= MAX_TEXT

    def text(v) -> bool:
        return v is None or said(v)

    def number(v) -> bool:
        # Python also reads NaN and Infinity out of JSON, and no browser does
        return v is None or (isinstance(v, (int, float)) and -2 ** 53 < v < 2 ** 53)

    def few(v, most: int = 20) -> bool:
        """No longer than anything here is, with room for what an older
        version wrote. Showing a record copies it, so what it may hold is
        what decides the memory it takes."""
        return isinstance(v, list) and len(v) <= most

    def texts(v) -> bool:
        return v is None or (few(v) and all(map(said, v)))

    def spec(v) -> bool:
        return (isinstance(v, list) and len(v) == 2 and said(v[0])
                and (said(v[1]) or (v[1] is not None and number(v[1]))))

    def product(p) -> bool:
        return (isinstance(p, dict)
                and all(text(p.get(k)) for k in ("name", "code", "desc", "stockState",
                                                 "stockLabel", "stockFigure", "stockText"))
                and texts(p.get("cats")) and texts(p.get("img"))
                and sum(map(len, (p.get("name") or "", p.get("code") or "", p.get("stockText") or "",
                                  *(p.get("cats") or [])))) <= MAX_LISTED
                and all(map(_HASH_RE.fullmatch, p.get("img") or []))
                and number(p.get("qty")) and isinstance(p.get("known"), (bool, type(None)))
                and few(p.get("specs") or []) and all(map(spec, p.get("specs") or [])))

    return (isinstance(data, dict) and text(data.get("title"))
            and data.get("market") in (None, "", *config.JASANI_HOSTS)
            and number(data.get("stockAt")) and number(data.get("lowStock"))
            and isinstance(data.get("stockKnown"), (bool, type(None)))
            and isinstance(data.get("options") or {}, dict)
            and few(data.get("products") or [], cat.MAX_ITEMS)
            and all(map(product, data.get("products") or [])))


def _public(data: dict) -> dict:
    """A snapshot with the fields a visitor may read, and no other."""
    def product(p: dict) -> dict:
        out = {k: p[k] for k in PRODUCT_FIELDS if k in p}
        if out.get("specs"):
            out["specs"] = [row for row in out["specs"] if row[0] in SPEC_LABELS]
        return out

    out = {k: data[k] for k in SNAPSHOT_FIELDS if k in data}
    if out.get("options"):
        out["options"] = {k: bool(v) for k, v in out["options"].items() if k in OPTION_FIELDS}
    if out.get("products"):
        out["products"] = [product(p) for p in out["products"]]
    return out




def _loads(raw) -> tuple[dict | None, bool]:
    """(what may be shown of a stored snapshot, whether that is all of it).

    None when it is not one of ours: the wrong shape, or a price in its text,
    which nothing the panel writes can hold.
    """
    try:
        data = json_loads(raw or "{}")
        if not _snapshot_ok(data):
            return None, False
        public = _public(data)
        # as it was frozen, and as it is about to be read: taking a name out
        # can bring a word and a figure together
        plain = _unnamed(public)
        for shown in (public, plain) if plain != public else (public,):
            assert_snapshot_price_free(shown.get("products") or [], shown.get("title") or "")
    except (ShareError, TypeError, ValueError, RecursionError):
        return None, False
    return public, public == data


def _kept(raw: str) -> tuple[str | None, bool]:
    """A stored snapshot as it may be stored again, and whether that is all of
    it; None when it is not one of ours."""
    public, whole = _loads(raw)
    if public is None or whole:
        return (None if public is None else raw), whole
    return json.dumps(public, ensure_ascii=False), False


def _parse_snapshot(raw) -> dict:
    data, _ = _loads(raw)
    return {} if data is None else _unnamed(data)


def _unnamed(data: dict) -> dict:
    """A share made before product text stopped naming its supplier is cleaned
    as it is read; the stored record stays exactly as it was frozen."""
    from .jasani import without_supplier_name as clean

    data = {**data, "title": clean(data.get("title") or ""),
            "products": [dict(p) for p in data.get("products") or []]}
    for item in data["products"]:
        item["name"] = clean(item.get("name") or "") or item.get("code") or "Product"
        if item.get("desc"):
            item["desc"] = clean(item["desc"], prose=True)
        if item.get("cats"):
            item["cats"] = [c for c in map(clean, item["cats"]) if c]
        if item.get("specs"):
            item["specs"] = [[k, v] for k, v in ((k, clean(str(v))) for k, v in item["specs"]) if v]
    return data


def index_payload(row: dict) -> dict:
    """The list a viewer loads first: one small record per product.

    Everything a grid, a search box and the category filter need, and nothing
    else — the specifications and the description are the bulk of a snapshot
    and are read one product at a time, when a client actually opens one.
    """
    data = snapshot_of(row)
    items = []
    for n, item in enumerate(data.get("products") or []):
        small = {"i": n, "name": item.get("name") or "Product"}
        if item.get("code"):
            small["code"] = item["code"]
        if item.get("img"):
            small["img"] = item["img"][0]
        if "qty" in item:
            shown = stock_presentation(item)
            small.update(shown)
            small["known"] = bool(item.get("known", True))
            #: the quantity travels only where it is an answer. An unknown
            #: item's frozen figure is whatever the snapshot happened to
            #: carry — stale, or a plain nought — and a number the viewer
            #: never receives is a number it can never print.
            if shown["stockState"] != "unknown":
                small["qty"] = item.get("qty")
            #: kept for a browser still holding the previous viewer
            small["stockText"] = item.get("stockText") or ""
        if item.get("cats"):
            small["cats"] = item["cats"]
        items.append(small)
    return {
        "title": data.get("title") or cat.document_title(row.get("title") or ""),
        "market": data.get("market") or row.get("market") or "",
        "stockAt": data.get("stockAt"),
        "stockKnown": bool(data.get("stockKnown", True)),
        "lowStock": data.get("lowStock", config.LOW_STOCK_THRESHOLD),
        "options": data.get("options") or {},
        "allowPdf": bool(row.get("allow_pdf")) and bool(row.get("pdf_file")),
        "sharedAt": row.get("created_at"),
        "expiresAt": row.get("expires_at"),
        "count": len(items),
        "items": items,
    }


#: Which pictures one share may serve, remembered alongside the snapshot it
#: came from so a grid of twenty-four images resolves it once.
_HASHES: dict[str, tuple[float, frozenset]] = {}
_HASHES_MAX = 24
_HASHES_TTL_S = 300.0


def hashes_for(row: dict) -> frozenset:
    """The set of pictures this share names.

    An asset is a product photograph from a public image host, so this is not
    secrecy; it is scope. A link hands out the catalogue it was made for, and
    nothing else in the store.
    """
    link = str(row.get("token_hash") or "")
    hit = _HASHES.get(link)
    if hit is not None and time.time() - hit[0] < _HASHES_TTL_S:
        return hit[1]
    found = frozenset(str(h) for item in snapshot_of(row).get("products") or []
                      for h in item.get("img") or [])
    _keep(_HASHES, _HASHES_MAX, link, found)
    return found


def product_payload(row: dict, index: int) -> dict | None:
    data = snapshot_of(row)
    items = data.get("products") or []
    if not isinstance(index, int) or index < 0 or index >= len(items):
        return None
    #: a copy, because the parsed snapshot is cached and shared between
    #: requests: the frozen record is read to render, never edited to render
    item = dict(items[index])
    item["i"] = index
    if "qty" in item:
        shown = stock_presentation(item)
        item.update(shown)
        if shown["stockState"] == "unknown":
            item.pop("qty", None)
    return item


# ---------------- the admin's own list ----------------

def listing(limit: int = SHARES_LISTED) -> list[dict]:
    from . import adminauth as aa

    rows = aa._connect().execute(
        "SELECT id, title, market, products, allow_pdf, pdf_bytes, created_at, "
        "created_by, expires_at, revoked_at, revoked_by, views, last_viewed_at "
        "FROM catalogue_shares ORDER BY created_at DESC LIMIT ?",
        (max(1, min(500, int(limit))),)).fetchall()
    now = int(time.time())
    out = []
    for r in rows:
        row = dict(r)
        state = ("revoked" if row["revoked_at"] else
                 "expired" if row["expires_at"] and row["expires_at"] < now else "live")
        out.append({
            "id": row["id"], "title": cat.document_title(row["title"]), "market": row["market"],
            "products": row["products"], "allowPdf": bool(row["allow_pdf"]),
            "pdfBytes": row["pdf_bytes"], "createdAt": row["created_at"],
            "createdBy": row["created_by"], "expiresAt": row["expires_at"],
            "revokedAt": row["revoked_at"], "revokedBy": row["revoked_by"],
            "views": row["views"], "lastViewedAt": row["last_viewed_at"],
            "state": state,
        })
    return out


def revoke(share_id: int, by: str) -> dict | None:
    """Take a link down. The row stays — who shared what, and when it was
    stopped, is the point of keeping it — but the snapshot and the PDF go,
    because a revoked share has no reason to hold a copy of the catalogue."""
    from . import adminauth as aa

    with aa._lock:
        conn = aa._connect()
        row = conn.execute("SELECT * FROM catalogue_shares WHERE id=?",
                           (share_id,)).fetchone()
        if row is None:
            return None
        if not row["revoked_at"]:
            conn.execute("UPDATE catalogue_shares SET revoked_at=?, revoked_by=?, "
                         "snapshot='', pdf_file='', pdf_bytes=0 WHERE id=?",
                         (int(time.time()), by[:200], share_id))
            conn.commit()
            if (document := pdf_path(row)) is not None:
                document.unlink(missing_ok=True)
    _forget(row)
    return {"id": share_id, "title": cat.document_title(row["title"]),
            "products": row["products"]}


# ---------------- keeping the store honest ----------------

def cleanup(now: float | None = None, grace: float | None = None) -> dict:
    """Drop what no live share can reach.

    An expired share loses its snapshot and its PDF — the link already answers
    "expired", so the copy of the catalogue behind it is dead weight — and then
    every picture is swept: the hashes every live snapshot still names are
    marked, and a file nothing names is removed. Mark-and-sweep rather than
    reference counting, because a count that drifts leaves either a broken
    picture or a file nobody can ever delete.

    A picture written or reused in the last `ASSET_GRACE_S` is marked too. A
    build writes its photographs before it has a snapshot to name them in, so
    without that a sweep landing mid-build would delete the imagery of a share
    about to exist. `grace=0` sweeps everything unreferenced, which is what a
    test wants and what nothing in the application asks for.
    """
    from . import adminauth as aa

    stamp = int(now if now is not None else time.time())
    grace = ASSET_GRACE_S if grace is None else grace
    hold = stamp - grace

    def recent(path) -> bool:
        return bool(grace) and path.stat().st_mtime > hold

    expired = 0
    with aa._lock:
        conn = aa._connect()
        rows = conn.execute(
            "SELECT id, token_hash, pdf_file FROM catalogue_shares WHERE snapshot<>'' "
            "AND expires_at IS NOT NULL AND expires_at < ?", (stamp,)).fetchall()
        for row in rows:
            conn.execute("UPDATE catalogue_shares SET snapshot='', pdf_file='', "
                         "pdf_bytes=0 WHERE id=?", (row["id"],))
            _forget(row)
            if (document := pdf_path(row)) is not None:
                document.unlink(missing_ok=True)
            expired += 1
        if expired:
            conn.commit()
        live = conn.execute(
            "SELECT id, token_hash, pdf_file FROM catalogue_shares WHERE snapshot<>''").fetchall()
    keep: set[str] = set()
    owned: set[str] = set()
    for row in live:
        if (document := pdf_path(row)) is not None:
            owned.add(document.name)
        #: one at a time and without the lock: sixty long catalogues are many
        #: megabytes, and a visit is counted under that lock
        keep |= _pictures_in(_stored_snapshot(row["id"], row["token_hash"]))
    with aa._lock:
        #: `last_used_at`, because the question here is "might a build still
        #: be writing a share around this picture", not "how old is the
        #: supplier's copy". Strictly newer, so `grace=0` protects nothing at
        #: all rather than everything written in the current second.
        fresh = aa._connect().execute(
            "SELECT DISTINCT hash FROM catalogue_assets WHERE last_used_at > ?",
            (hold,)).fetchall()
    keep.update(str(r["hash"]) for r in fresh)
    removed = freed = 0
    #: a document that is not some live share's own can never be served, and
    #: it is still a copy of somebody's catalogue
    for path in [p for p in assets_dir().glob("*.webp") if p.stem not in keep] + [
            p for p in pdf_dir().glob("*.pdf") if p.name not in owned]:
        try:
            if not recent(path):
                freed += path.stat().st_size
                path.unlink()
                removed += 1
        except OSError:
            pass
    #: a writer that died mid-write left a `.part` behind; nothing else ever
    #: does, so anything older than the grace period is debris
    for path in assets_dir().glob("*.part"):
        try:
            if path.stat().st_mtime <= hold:
                freed += path.stat().st_size
                path.unlink()
                removed += 1
        except OSError:
            pass
    # the URL index remembers a hash only while its file is there, so the
    # sweep above is what decides which rows are still meaningful
    with aa._lock:
        conn = aa._connect()
        rows = conn.execute("SELECT url_key, hash FROM catalogue_assets").fetchall()
        gone = [(r["url_key"],) for r in rows
                if not (assets_dir() / f"{r['hash']}.webp").exists()]
        if gone:
            conn.executemany("DELETE FROM catalogue_assets WHERE url_key=?", gone)
            conn.commit()
    return {"expired": expired, "assetsRemoved": removed, "bytesFreed": freed}


def cleanup_due(force: bool = False) -> dict | None:
    """Sweep, but not on every page the panel draws."""
    global _last_cleanup

    now = time.time()
    if not force and now - _last_cleanup < CLEANUP_EVERY_S:
        return None
    _last_cleanup = now
    try:
        with maintenance.writing():           # not in the middle of a restore
            return cleanup(now)
    except Exception:                         # pragma: no cover - defensive
        return None                           # housekeeping never fails a page


def _size(path) -> int:
    try:
        return path.stat().st_size
    except OSError:                           # swept between glob and stat
        return 0


# ---------------- what an operational backup carries ----------------
#
# A share link is in a client's hands. Losing the server it points at and
# restoring from a backup should not break it, so the backup carries the rows,
# the frozen snapshots, the photographs and the optional documents of the
# shares that are still **live**. It does not carry the raw token and does not
# need to: the client already holds it, and the database only ever had its
# SHA-256.

#
# There is no size limit here. A backup that outgrows one file is written as
# several (`backup.create_set`), so nothing a client's link needs is ever left
# out to make it fit.


def is_live(row: dict, now: float | None = None) -> bool:
    stamp = now if now is not None else time.time()
    return (not row.get("revoked_at")
            and bool(row.get("snapshot"))
            and (not row.get("expires_at") or int(row["expires_at"]) > stamp))


class Carried:
    """The shares on their way into a backup, a row at a time: a hundred long
    catalogues are more text than this process should hold together.

    Every row is carried, because who shared what and when it was stopped is
    history worth keeping and costs a few hundred bytes. The **weight** — the
    snapshot, the pictures, the document — is carried only for a share that
    still answers.

    What the files are is known once both have been read to the end. `missing`
    counts files a live share names and the server no longer has. There is
    nothing to carry for those, and the backup says so rather than leaving it
    to be found out after a restore. `pdfs` is each document's name in the
    backup, which any version of the panel can read, and where it is.
    """

    def __init__(self) -> None:
        self.pictures: set[str] = set()
        self.pdfs: list[tuple] = []
        self.missing = self.live = 0

    def shares(self, db):
        now = time.time()
        for found in db.execute("SELECT * FROM catalogue_shares ORDER BY created_at DESC"):
            row = dict(found)
            if not is_live(row, now):
                #: history without weight: a withdrawn or lapsed link has nothing
                #: left to serve, so its copy of the catalogue is not carried
                row.update(snapshot="", pdf_file="", pdf_bytes=0)
                yield row
                continue
            self.live += 1
            # only their names: the backup is read back, and judged, once written
            for digest in _pictures_in(row["snapshot"]) - self.pictures:
                if asset_path(digest) is None:
                    self.missing += 1
                else:
                    self.pictures.add(digest)
            if row["pdf_file"]:
                document = pdf_path(row)
                if document is not None and document.exists():
                    row["pdf_file"] = _numbered_name(row)
                    self.pdfs.append((row["pdf_file"], document))
                else:
                    row.update(pdf_file="", pdf_bytes=0)
                    self.missing += 1
            yield row

    def assets(self, db):
        """The index of the pictures those shares name. After `shares`."""
        for row in db.execute("SELECT url_key, hash, bytes, fetched_at, last_used_at "
                              "FROM catalogue_assets"):
            if row["hash"] in self.pictures:
                yield dict(row)


class Returning:
    """The shares on their way back out of a backup, judged a row at a time.

    `documents` is what the backup holds. `owned` is the name each of them
    gets on this server, and `lapsed` the ones whose share ran out since the
    backup was made: nothing is wrong with those, and there is no reason to
    put a copy of that catalogue back. `staying` are documents that are here
    already and that the backup does not have.
    """

    def __init__(self, documents=()) -> None:
        self.documents = documents
        self.owned: dict[str, str] = {}
        self.lapsed: set[str] = set()
        self.staying: set[str] = set()
        self.refused = self.kept = 0
        self.now = int(time.time())
        self._taken: set = set()

    def share(self, r: dict) -> dict | None:
        """The row that may go back, or None. Raises `ValueError` or
        `TypeError` on one that is not a share at all.

        A share is left out when it cannot be one of ours: no usable number or
        link, the number or link of a share already accepted, or a catalogue
        that cannot be read or that states a price. One that names a document
        which is not its own, or which the backup does not hold, keeps its page
        and loses its Download button: a document already on this server under
        the same number may be somebody else's. Unless it is the same share,
        number and link: a share never changes, so its document here is its
        document. The version before this one left documents out of a backup
        that got too large.
        """
        row = dict(r)
        for key in ("id", "products", "pdf_bytes", "created_at", "views"):
            row[key] = int(row.get(key) or 0)
        for key in ("stock_at", "expires_at", "revoked_at", "last_viewed_at"):
            row[key] = int(row[key]) if row.get(key) else None
        for key in ("token_hash", "title", "market", "options", "snapshot",
                    "pdf_file", "created_by", "revoked_by"):
            row[key] = row.get(key) or ""
            if not isinstance(row[key], str) or (key != "snapshot" and len(row[key]) > MAX_TEXT):
                raise ValueError(key)
        snapshot, whole = _kept(row["snapshot"])
        if (snapshot is None or not 0 < row["id"] < 2 ** 53 or row["market"] not in config.JASANI_HOSTS
                or not _HASH_RE.fullmatch(row["token_hash"])
                or self._taken & {row["id"], row["token_hash"]}):
            self.refused += 1
            return None
        self._taken |= {row["id"], row["token_hash"]}
        row["snapshot"] = snapshot
        self.refused += not whole
        if row["pdf_file"]:
            name, row["pdf_file"] = row["pdf_file"], ""
            if (name == _numbered_name(row) and row["allow_pdf"] and row["snapshot"]
                    and not row["revoked_at"] and name in self.documents):    # read last
                if is_live(row, self.now):
                    row["pdf_file"] = self.owned[name] = pdf_name(row)
                else:
                    self.lapsed.add(name)
            else:
                self.refused += 1
        if not row["pdf_file"]:
            here = self._here(row)
            row["pdf_file"], row["pdf_bytes"] = (here.name, _size(here)) if here else ("", 0)
        self.kept += 1
        return row

    def _here(self, row: dict):
        """The document this very share has on this server, if it has one."""
        from . import adminauth as aa

        if not (row["allow_pdf"] and row["snapshot"] and is_live(row, self.now)):
            return None
        same = aa._connect().execute(
            "SELECT * FROM catalogue_shares WHERE id=? AND token_hash=? AND pdf_file<>''",
            (row["id"], row["token_hash"])).fetchone()
        path = pdf_path(same) if same else None
        if path is None or not path.is_file():
            return None
        self.staying.add(path.name)
        return path

    def asset(self, a: dict) -> dict | None:
        if not (isinstance(a.get("url_key"), str) and _HASH_RE.fullmatch(a["url_key"])
                and _HASH_RE.fullmatch(str(a.get("hash")))):
            self.refused += 1
            return None
        # a time still to come would keep a replaced photograph for ever
        return {**a, "bytes": int(a.get("bytes") or 0),
                "fetched_at": min(self.now, int(a.get("fetched_at") or 0)),
                "last_used_at": min(self.now, int(a.get("last_used_at") or self.now))}


def forget_all() -> None:
    """Drop what is remembered about shares: the table under it was replaced."""
    _SNAPSHOTS.clear()
    _HASHES.clear()


def write_state(conn, shares, assets) -> None:
    """Put the share table back exactly as it was, from rows `Returning` has
    passed. The caller holds the lock and commits, so a backup restores its
    links and the website in one transaction.

    The number is preserved, because a share's document is stored under it, and
    so is `token_hash` — that is what makes the link a client already holds
    keep working. The raw token is not in the backup and is not needed.

    `None`, for either, means the backup has nothing to say about it, which is
    not the same as saying there are none: the table is left exactly as it is.
    Nothing at all in it is an answer and does replace it. Getting that wrong
    would have had restoring a six-month-old backup silently kill every link a
    client is holding today.
    """
    now = int(time.time())
    if shares is not None:
        conn.execute("DELETE FROM catalogue_shares")
        conn.executemany(
            "INSERT INTO catalogue_shares (id, token_hash, title, "
            "market, products, options, snapshot, stock_at, allow_pdf, "
            "pdf_file, pdf_bytes, created_at, created_by, expires_at, "
            "revoked_at, revoked_by, views, last_viewed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ((r.get("id"), r["token_hash"], r.get("title") or "", r.get("market") or "",
              int(r.get("products") or 0), r.get("options") or "{}",
              r.get("snapshot") or "", r.get("stock_at"),
              1 if r.get("allow_pdf") else 0, r.get("pdf_file") or "",
              int(r.get("pdf_bytes") or 0), int(r.get("created_at") or now),
              r.get("created_by") or "", r.get("expires_at"), r.get("revoked_at"),
              r.get("revoked_by") or "", int(r.get("views") or 0),
              r.get("last_viewed_at")) for r in shares))
    if assets is not None:
        conn.execute("DELETE FROM catalogue_assets")
        conn.executemany(
            "INSERT OR REPLACE INTO catalogue_assets (url_key, hash, bytes, "
            "fetched_at, last_used_at) VALUES (?,?,?,?,?)",
            ((a["url_key"], a["hash"], int(a.get("bytes") or 0),
              int(a.get("fetched_at") or 0), int(a.get("last_used_at") or now)) for a in assets))


def asset_name_ok(name: str) -> bool:
    return bool(_HASH_RE.fullmatch(name[:-5])) if name.endswith(".webp") else False


def store_status() -> dict:
    """What the share store is holding, for the panel."""
    from . import adminauth as aa

    files = list(assets_dir().glob("*.webp"))
    pdfs = list(pdf_dir().glob("*.pdf"))
    row = aa._connect().execute(
        "SELECT COUNT(*) AS n, SUM(CASE WHEN revoked_at IS NULL AND "
        "(expires_at IS NULL OR expires_at > ?) THEN 1 ELSE 0 END) AS live "
        "FROM catalogue_shares", (int(time.time()),)).fetchone()
    return {"shares": row["n"] or 0, "live": row["live"] or 0,
            "assets": len(files), "assetBytes": sum(_size(f) for f in files),
            "pdfs": len(pdfs), "pdfBytes": sum(_size(f) for f in pdfs)}
