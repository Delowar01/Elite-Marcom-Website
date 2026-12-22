"""Elite Marcom admin — media library, site-asset overrides, brand theme, GLB.

Uploaded library images are re-encoded to WebP (EXIF stripped) and served
from /media/. Site assets are never edited in place: replacements live in
runtime/overrides/ mirroring the public/ tree, checked by the static server
first — resetting an override restores the original file from git.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import time
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

from . import config, memory
from .security import inside

MEDIA_DIR = config.RUNTIME_DIR / "media"
GLB_DIR = config.RUNTIME_DIR / "media" / "glb"
OVERRIDES_DIR = config.RUNTIME_DIR / "overrides"

LIBRARY_MAX_BYTES = 15 * 1024 * 1024
LIBRARY_MAX_DIM = 2560
GLB_MAX_BYTES = 40 * 1024 * 1024
GLB_TARGET = "assets/aces-exhibition.glb"

# public paths that may be replaced through the panel, by extension
REPLACEABLE_EXTS = {".webp", ".png", ".jpg", ".jpeg", ".svg", ".glb"}


class MediaError(Exception):
    """User-facing validation error (message is safe to show)."""


# ---------------- signatures & conversion ----------------

def _sniff(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


#: How many pixels may be decoded. Pillow keeps 4 bytes of each, and the rest is
#: what was measured on top: a PNG with transparency takes 10, a JPEG that comes
#: in passes as many, a WebP 19. An ordinary JPEG can be decoded at half its
#: size, which a phone's 48 megapixels are: they were 370 MB of the 512 this
#: process may have.
MOST_PIXELS = {"png": 25_000_000, "jpeg": 25_000_000, "webp": 12_500_000}
MOST_PIXELS_JPEG = 60_000_000
MOST_PASSES = 100            # of a JPEG; every one goes over the whole picture, and ten is usual


# those with a length after them. Not what stands for a byte 255 in the picture, not
# the marks inside a pass, and not one there is none of: libjpeg steps over these
_MARKER = re.compile(rb"\xff([\xc0-\xcf\xd8-\xfe])")


def _passes(data: bytes):
    """How many colours each pass of a JPEG has in it, up to the end of the
    picture. A phone may put a film behind that, and a small picture in front."""
    at = 2
    while found := _MARKER.search(data, at):
        marker, at = found[1], found.end()
        if marker == b"\xd9":
            return
        if marker == b"\xda":
            yield int.from_bytes(data[at + 2:at + 3], "big")
        at += int.from_bytes(data[at:at + 2], "big")


def _in_one_pass(im, data: bytes) -> bool:
    """Whether a JPEG can be decoded a line at a time. libjpeg's own rule: it is
    not progressive, and its first pass has every colour in it. Of any other it
    keeps the whole picture, however small it is asked to make it."""
    return not im.info.get("progressive") and next(_passes(data), 0) == im.layers


def _open_image(data: bytes, max_dim: int = LIBRARY_MAX_DIM):
    """The picture, large enough for `max_dim`. Its size is known before it is decoded."""
    from PIL import Image

    if len(data) > LIBRARY_MAX_BYTES:
        raise MediaError("Images must be 15 MB or smaller.")
    kind = _sniff(data)
    if kind is None:
        raise MediaError("Please upload a PNG, JPEG or WebP image.")
    try:
        im = Image.open(io.BytesIO(data))
        width, height = im.size
        pixels = width * height
        if pixels > MOST_PIXELS[kind]:
            if kind != "jpeg" or pixels > MOST_PIXELS_JPEG or not _in_one_pass(im, data):
                raise MediaError(f"That picture has too many pixels ({width} × {height}). Please "
                                 "save it smaller, or as an ordinary JPEG of up to 60 megapixels.")
            smaller = max_dim / max(width, height)
            im.draft(None, (int(width * smaller), int(height * smaller)))
        if kind == "jpeg" and next(islice(_passes(data), MOST_PASSES, None), 0):
            raise MediaError("That picture is saved in an unusual way. Please save it again as "
                             "an ordinary JPEG.")
        im.load()
    except MediaError:
        raise
    except Exception:
        raise MediaError("That file is not a valid image.")
    if width < 8 or height < 8:
        raise MediaError("Image dimensions are out of range.")
    return im


def _encode(im, fmt: str, max_dim: int = LIBRARY_MAX_DIM) -> bytes:
    """Re-encode (strips EXIF/metadata) with an optional size cap. `im` itself
    is made smaller: a copy of it would be as large again."""
    if max(im.width, im.height) > max_dim:
        im.thumbnail((max_dim, max_dim))
    buf = io.BytesIO()
    if fmt == "webp":
        im.convert("RGBA" if "A" in im.getbands() else "RGB").save(
            buf, format="WEBP", quality=82, method=4)
    elif fmt == "png":
        im.convert("RGBA" if "A" in im.getbands() else "RGB").save(buf, format="PNG")
    else:  # jpeg
        im.convert("RGB").save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _as_we_keep_it(data: bytes, fmt: str, max_dim: int = LIBRARY_MAX_DIM) -> bytes:
    """An uploaded picture, encoded again. One at a time, whoever asks:
    uploads and the check of an import are on threads of their own."""
    with memory.one_at_a_time:
        return _encode(_open_image(data, max_dim), fmt, max_dim)


@contextmanager
def _written(target: Path, data: bytes):
    """`data`, whole, beside the file it is to be: `os.replace` it with that.
    The website is read meanwhile, and nobody is to be shown half a file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid():x}-{secrets.token_hex(8)}.part")
    try:
        tmp.write_bytes(data)
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def _put(target: Path, data: bytes) -> None:
    with _written(target, data) as tmp:
        os.replace(tmp, target)


#: the third is an "on" with more letters after it, up to an equals sign. It is
#: looked for once in every run of letters and not from each "on" there is: two
#: megabytes of "onononon" would be read a million times over, and nothing else
#: on the website runs while a pattern does
_SVG_BLOCK = re.compile(rb"<script|javascript:"
                        rb"|(?<![a-z])(?:(?!on[a-z])[a-z])*on[a-z]+\s*="
                        rb"|<foreignObject|data:text/html", re.IGNORECASE)


def check_svg(data: bytes) -> None:
    if len(data) > 2 * 1024 * 1024:
        raise MediaError("SVG files must be 2 MB or smaller.")
    head = data[:4096].lstrip()
    if not (head.startswith(b"<svg") or head.startswith(b"<?xml")):
        raise MediaError("That file is not a valid SVG.")
    if _SVG_BLOCK.search(data):
        raise MediaError("This SVG contains scripting and cannot be used.")
    try:
        from defusedxml import ElementTree

        ElementTree.fromstring(data.decode("utf-8", errors="strict"))
    except Exception:
        raise MediaError("That file is not a valid SVG.")


def _scan(data: bytes) -> None:
    from . import main as _main

    _main.scan_malware(data)


# ---------------- media library ----------------

def ingest_library_image(data: bytes, orig_name: str, alt: str, by: str) -> dict:
    from . import adminauth as aa

    _scan(data)
    encoded = _as_we_keep_it(data, "webp")
    digest = hashlib.sha256(encoded).hexdigest()[:16]
    file_name = f"{digest}.webp"
    from PIL import Image

    saved = Image.open(io.BytesIO(encoded))
    # the file and its entry together, or a delete could come between them
    with _written(MEDIA_DIR / file_name, encoded) as tmp, aa._lock:
        os.replace(tmp, MEDIA_DIR / file_name)
        conn = aa._connect()
        existing = conn.execute("SELECT id FROM media WHERE file=?", (file_name,)).fetchone()
        if existing:
            return library_get(existing["id"])
        cur = conn.execute(
            "INSERT INTO media (file, name, mime, bytes, width, height, alt, created_at, created_by) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (file_name, re.sub(r"[^\w. -]", "", orig_name)[:120] or "image",
             "image/webp", len(encoded), saved.width, saved.height,
             alt[:300], int(time.time()), by[:200]))
        conn.commit()
        return library_get(int(cur.lastrowid))


_LIBRARY_NAME = re.compile(r"[0-9a-f]{16}\.webp")
_GLB_NAME = re.compile(r"\d{1,12}-[\w-]{1,40}\.glb")


def library_name_ok(name: object) -> bool:
    """A name `ingest_library_image` gives a picture."""
    return isinstance(name, str) and bool(_LIBRARY_NAME.fullmatch(name))


def glb_name_ok(name: object) -> bool:
    """A name `glb_upload` gives a model."""
    return isinstance(name, str) and bool(_GLB_NAME.fullmatch(name))


def is_what_it_says(name: str, head: bytes) -> bool:
    """Do these first bytes belong in a file of this name? An SVG is text and
    has a check of its own, `check_svg`."""
    suffix = Path(name).suffix.lower()
    if suffix == ".glb":
        return head.startswith(b"glTF")
    return _sniff(head) == {".webp": "webp", ".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg"}.get(suffix, "")


def restored_picture(row: dict) -> tuple | None:
    """A library row out of a backup, or None when the uploader could not have
    written it: (file, name, mime, bytes, width, height, alt)."""
    sizes = [row["bytes"], row.get("width"), row.get("height")]
    name, alt = row["name"], row.get("alt") or ""
    if (not library_name_ok(row["file"]) or row["mime"] != "image/webp"
            or any(type(n) is not int or n < 0 for n in sizes if n is not None) or sizes[0] is None
            or not isinstance(name, str) or not isinstance(alt, str)):
        return None
    return (row["file"], name[:120], "image/webp", *sizes, alt[:300])


def library_get(media_id: int) -> dict | None:
    from . import adminauth as aa

    row = aa._connect().execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    return dict(row) if row else None


def library_list() -> list[dict]:
    from . import adminauth as aa

    rows = aa._connect().execute("SELECT * FROM media ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


_MEDIA_REF_RE = re.compile(r"/media/([A-Za-z0-9._-]{1,120})")


def _media_refs(blob: str) -> set[str]:
    return set(_MEDIA_REF_RE.findall(blob or ""))


def shown(conn, files) -> set[str]:
    """Which of these library files anything stored names. Only these are
    remembered: a text can name more of them than there are."""
    from . import content as ct

    found: set[str] = set()

    def look(blob: str) -> None:
        found.update(m[1] for m in _MEDIA_REF_RE.finditer(blob) if m[1] in files)

    for table, column in (("collection_items", "data"), ("designs", "doc"), ("content", "value"),
                          ("job_posts", "data"), ("settings", "value")):
        for row in conn.execute(f"SELECT {column} FROM {table} WHERE {column} LIKE '%/media/%'"):
            look(row[0])
    for item in ct.rentals_load()[0]:
        look(json.dumps(item))
    return found


_published: dict = {}          # file -> (what it was when it was read, the addresses in it)


def published_refs() -> dict[str, set[str]]:
    """Which library files each published page shows, in both editions. There
    may be six hundred of them, so one is read again only when it was replaced."""
    global _published
    from . import content as ct

    now, out = {}, {}
    for path in [*ct.PUBLISHED_DIR.glob("*.html"), *(ct.PUBLISHED_DIR / "ar").glob("*.html")]:
        try:
            st = path.stat()
            was = st.st_ino, st.st_mtime_ns, st.st_size
            entry = _published.get(path)
            if entry is None or entry[0] != was:
                entry = was, _media_refs(path.read_text(encoding="utf-8"))
        except OSError:
            continue             # taken off meanwhile
        now[path] = entry
        out.setdefault(path.stem, set()).update(entry[1])
    _published = now
    return out


def _public_href(page: str) -> str:
    from . import collections as co
    from . import content as ct

    # the page's OWN address, not `page_href` — that answers a different
    # question (which menu link is current) and would send you to /services
    # for a picture that is on /services/branding.
    if not page or page in co.GLOBAL_PAGES:
        # the header and the footer are on every page, so the home page is
        # where you go to look at them
        return "/"
    return "/" + ct.page_address(page)


#: What a setting that can hold a link is called in the panel, and its screen.
_SETTING_PLACE = {"announce": ("Announcement bar", "Link", "#operations"),
                  "email": ("Emails", "Button link", "#email")}


def library_usage() -> dict[str, list[dict]]:
    """Where each library image is placed: file name -> list of places.

    Found by looking for the image's own address inside the places an address
    can be stored — collection items, page designs, the keyed content model,
    the vacancies, the settings and the rental inventory — rather than by
    walking a list of known fields. And in the published pages: visitors see
    those, whatever has been changed in the panel since.
    A schema that gains an image field later is therefore covered without
    anybody remembering to come back here.

    Each place carries two links because they answer different questions:
    `href` is the live page, for "show me where this appears" (empty where
    there is none), and `adminHref` is the screen that owns it, for "let me change it".
    """
    from . import adminauth as aa
    from . import collections as co
    from . import content as ct
    from . import jobs

    known = {r["file"] for r in aa._connect().execute("SELECT file FROM media")}
    if not known:
        return {}
    out: dict[str, list[dict]] = {}
    labels = {page: cfg.get("label") or page for page, cfg in ct.all_pages().items()}
    labels.update({co.HEADER: "Header", co.FOOTER: "Footer"})

    def add(files: set[str], page: str, what: str, admin_href: str, href: str | None = None) -> None:
        for f in files & known:
            rows = out.setdefault(f, [])
            place = {"page": page, "pageLabel": labels.get(page, page), "what": what,
                     "href": _public_href(page) if href is None else href, "adminHref": admin_href}
            if not any((r["what"], r["page"], r["adminHref"]) == (what, page, admin_href) for r in rows):
                rows.append(place)

    conn = aa._connect()
    for row in conn.execute("SELECT collection, data FROM collection_items"):
        spec = co.SCHEMAS.get(row["collection"]) or {}
        page = spec.get("page") or ""
        add(_media_refs(row["data"]), page, spec.get("label") or row["collection"],
            f"#sections/{page}/{row['collection']}")
    for row in conn.execute("SELECT page, doc FROM designs"):
        add(_media_refs(row["doc"]), row["page"], "Page design",
            f"#editor/{row['page']}")
    for row in conn.execute("SELECT page, key, value FROM content"):
        add(_media_refs(row["value"]), row["page"], f"Text — {row['key']}",
            f"#pages/{row['page']}")
    for job in jobs.all_jobs():
        add(_media_refs(json.dumps(job)), "careers", f"Job post — {job.get('title') or job['id']}",
            f"#jobs/{job['id']}", f"/careers/{job['slug']}" if jobs.visible_on_site(job) else "")
    for row in conn.execute("SELECT key, value FROM settings"):
        page, what, admin_href = _SETTING_PLACE.get(row["key"].split(".")[0], ("Settings", row["key"], "#settings"))
        add(_media_refs(row["value"]), page, what, admin_href, "")
    try:
        products, _ = ct.rentals_load()
    except Exception:
        products = []
    for item in products:
        add(_media_refs(json.dumps(item)), "rental",
            f"Rental item — {item.get('name') or item.get('id')}", "#rentals")

    published = published_refs()
    everywhere = {co.HEADER, co.FOOTER, "_global"}
    for f in known & set().union(*published.values()):
        here = {p["page"] for p in out.get(f, [])}
        still = [] if here & everywhere else [p for p in labels if p not in here and f in published.get(p, ())]
        if still:
            what = "Published page" + (f" and {len(still) - 1} more" if still[1:] else "")
            # publishing takes it off only when nothing puts it on again
            what += "" if here else " — until the site is published again"
            add({f}, still[0], what, "#pages")
            out[f][-1]["published"] = True
    return out


def library_set_alt(media_id: int, alt: str) -> None:
    from . import adminauth as aa

    with aa._lock:
        conn = aa._connect()
        conn.execute("UPDATE media SET alt=? WHERE id=?", (alt[:300], media_id))
        conn.commit()


def library_delete(media_id: int) -> bool:
    """Remove an image nothing is using.

    An image still placed on a page is refused rather than deleted: the file
    would go, the page would keep pointing at it, and the first anybody would
    know is a broken picture on the live site. `library_usage` already knows
    every place it sits, so the panel can say which ones and let the admin
    take it off there first.
    """
    from . import adminauth as aa

    item = library_get(media_id)
    if item is not None:
        places = library_usage().get(item["file"]) or []
        if places and all(p.get("published") for p in places):
            raise MediaError(
                f"Visitors still see this image ({places[0]['pageLabel']}). Publish the site "
                "first — that takes it off the page, and then it can be deleted.")
        if places:
            where = ", ".join(f"{p['pageLabel']} — {p['what']}" for p in places[:4])
            more = f" and {len(places) - 4} more" if len(places) > 4 else ""
            raise MediaError(
                f"This image is still on the site ({where}{more}). Remove it there "
                "first — deleting it now would leave a broken picture on the page.")

    with aa._lock:
        conn = aa._connect()
        row = conn.execute("SELECT file FROM media WHERE id=?", (media_id,)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM media WHERE id=?", (media_id,))
        conn.commit()
        try:
            (MEDIA_DIR / Path(row["file"]).name).unlink(missing_ok=True)
        except OSError:
            pass
    return True


def media_file_path(name: str) -> Path | None:
    safe = Path(name).name
    if not re.fullmatch(r"[0-9a-f]{16}\.webp", safe):
        return None
    p = MEDIA_DIR / safe
    return p if p.is_file() and inside(MEDIA_DIR, p) else None


def storage_usage() -> dict:
    def _du(d: Path) -> int:
        if not d.exists():
            return 0
        return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())

    return {"libraryBytes": _du(MEDIA_DIR) - _du(GLB_DIR), "glbBytes": _du(GLB_DIR),
            "overridesBytes": _du(OVERRIDES_DIR)}


# ---------------- site assets & overrides ----------------

def _safe_rel(rel_path: str) -> str:
    rel = rel_path.replace("\\", "/").lstrip("/")
    if ".." in rel.split("/") or not rel:
        raise MediaError("Invalid asset path.")
    return rel


def override_name_ok(rel: str) -> bool:
    """Is this a name the override store has any business holding?

    Overrides are served ahead of `public/`, so the store is artwork and
    nothing else: a script or a page in it would be somebody else's code on
    the live site. The panel only ever writes these; a restored backup is what
    could bring something different.
    """
    if rel == IDENTITY_SLOTS["pdfLogo"]["path"]:
        return True
    return rel.startswith("assets/") and Path(rel).suffix.lower() in REPLACEABLE_EXTS


def override_for(rel_path: str) -> Path | None:
    """Called by the static server for every request — must stay cheap."""
    try:
        rel = _safe_rel(rel_path)
    except MediaError:
        return None
    if not override_name_ok(rel):
        return None
    p = (OVERRIDES_DIR / rel)
    return p if p.is_file() and inside(OVERRIDES_DIR, p) else None


def site_assets() -> list[dict]:
    """Images (and the GLB) under public/assets with override + usage info."""
    base = config.PUBLIC_DIR / "assets"
    usage = _usage_index()
    out = []
    for f in sorted(base.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in REPLACEABLE_EXTS:
            continue
        rel = f.relative_to(config.PUBLIC_DIR).as_posix()
        override = OVERRIDES_DIR / rel
        out.append({"path": rel, "bytes": f.stat().st_size,
                    "ext": f.suffix.lower().lstrip("."),
                    "overridden": override.is_file(),
                    "overrideBytes": override.stat().st_size if override.is_file() else 0,
                    "usedOn": usage.get(f.name, [])})
    return out


def _usage_index() -> dict[str, list[dict]]:
    """Map asset basename -> the places referencing it (best-effort).

    A page carries its public address so the panel can offer "look at it on
    the site"; a stylesheet or a script is named but has nowhere to send you,
    so it carries no link rather than a misleading one.
    """
    from . import content as ct

    index: dict[str, list[dict]] = {}
    labels = {page: cfg.get("label") or page for page, cfg in ct.PAGES.items()}
    sources: list[tuple[dict, str]] = []
    for src in sorted(config.PUBLIC_DIR.glob("*.html")):
        slug = src.stem
        sources.append(({"label": labels.get(slug, slug), "href": _public_href(slug)}, src))
    for src in sorted(config.PUBLIC_DIR.glob("*.css")) + sorted((config.PUBLIC_DIR / "js").glob("*.js")):
        sources.append(({"label": src.name, "href": ""}, src))
    texts = []
    for place, src in sources:
        try:
            texts.append((place, src.read_text(encoding="utf-8", errors="ignore")))
        except OSError:
            continue
    for f in (config.PUBLIC_DIR / "assets").rglob("*"):
        if not f.is_file():
            continue
        hits = [place for place, text in texts if f.name in text]
        if hits:
            index[f.name] = hits[:12]
    return index


def replace_site_asset(rel_path: str, data: bytes, by: str) -> dict:
    rel = _safe_rel(rel_path)
    original = config.PUBLIC_DIR / rel
    if not original.is_file() or not rel.startswith("assets/"):
        raise MediaError("Unknown site asset.")
    ext = original.suffix.lower()
    if ext not in REPLACEABLE_EXTS:
        raise MediaError("This file type cannot be replaced from the panel.")
    _scan(data)
    if ext == ".svg":
        check_svg(data)
        out = data
    elif ext == ".glb":
        raise MediaError("Replace the 3D model from the Website & Brand → 3D hero section.")
    else:
        fmt = {"png": "png", "jpg": "jpeg", "jpeg": "jpeg"}.get(ext.lstrip("."), "webp")
        out = _as_we_keep_it(data, fmt, 4096)
    _put(OVERRIDES_DIR / rel, out)
    return {"path": rel, "bytes": len(out)}


def reset_site_asset(rel_path: str) -> bool:
    rel = _safe_rel(rel_path)
    target = OVERRIDES_DIR / rel
    if not target.is_file():
        return False
    target.unlink()
    return True


# ---------------- identity slots ----------------

IDENTITY_SLOTS = {
    "logoLight": {"path": "assets/logo.svg", "kind": "svg",
                  "label": "Logo — light theme"},
    "logoDark": {"path": "assets/logo-light.svg", "kind": "svg",
                 "label": "Logo — dark theme"},
    "favicon": {"path": "assets/favicon.png", "kind": "favicon",
                "label": "Favicon (site icon)"},
    "pdfLogo": {"path": "pdf-logo.png", "kind": "pdflogo",
                "label": "PDF logo (printing manuals & exports)"},
}

_FAVICON_SIZES = {"assets/favicon.png": 48, "assets/favicon-64.png": 64,
                  "assets/favicon-180.png": 180, "assets/favicon-512.png": 512}


def identity_status() -> list[dict]:
    out = []
    for slot, cfg in IDENTITY_SLOTS.items():
        out.append({"slot": slot, "label": cfg["label"], "kind": cfg["kind"],
                    "path": cfg["path"],
                    "overridden": (OVERRIDES_DIR / cfg["path"]).is_file()})
    return out


def set_identity(slot: str, data: bytes, by: str) -> None:
    cfg = IDENTITY_SLOTS.get(slot)
    if cfg is None:
        raise MediaError("Unknown identity slot.")
    _scan(data)
    if cfg["kind"] == "svg":
        check_svg(data)
        _put(OVERRIDES_DIR / cfg["path"], data)
    elif cfg["kind"] == "favicon":
        with memory.one_at_a_time:
            icons = _favicons(data)
        for rel, icon in icons.items():
            _put(OVERRIDES_DIR / rel, icon)
    else:  # pdfLogo — transparent PNG used by reportlab documents
        _put(OVERRIDES_DIR / cfg["path"], _as_we_keep_it(data, "png", 1800))


def _favicons(data: bytes) -> dict[str, bytes]:
    im, out = _open_image(data), {}
    if im.width < 128 or im.height < 128:
        raise MediaError("Favicon source should be at least 128×128 px.")
    for rel, size in _FAVICON_SIZES.items():
        icon = im.convert("RGBA")                 # always another one
        icon.thumbnail((size, size))
        buf = io.BytesIO()
        icon.save(buf, format="PNG")
        out[rel] = buf.getvalue()
    return out


def reset_identity(slot: str) -> None:
    cfg = IDENTITY_SLOTS.get(slot)
    if cfg is None:
        raise MediaError("Unknown identity slot.")
    if cfg["kind"] == "favicon":
        for rel in _FAVICON_SIZES:
            (OVERRIDES_DIR / rel).unlink(missing_ok=True)
        return
    (OVERRIDES_DIR / cfg["path"]).unlink(missing_ok=True)


def pdf_logo_path() -> Path | None:
    p = OVERRIDES_DIR / IDENTITY_SLOTS["pdfLogo"]["path"]
    return p if p.is_file() else None


# ---------------- brand theme tokens ----------------

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# What a first-time visitor sees before they have expressed a preference.
# "auto" is the shipped behaviour — follow the device, fall back to dark — and
# it stays the default so nothing changes until somebody decides otherwise.
# A visitor's own choice always wins over any of these: it is stored in their
# browser and read first.
THEME_CHOICES = ("auto", "dark", "light")
DEFAULT_THEME = "auto"

TOKEN_DEFS = {
    "orange": {"var": "--orange", "label": "Primary orange", "default": "#ed6c26"},
    "orange2": {"var": "--orange-2", "label": "Orange highlight", "default": "#f18042"},
    "violet": {"var": "--violet", "label": "Violet", "default": "#7467c7"},
    "violet2": {"var": "--violet-2", "label": "Violet highlight", "default": "#8f77d6"},
}


def get_brand_tokens() -> dict:
    from . import adminauth as aa

    stored = aa.setting_get("brand.tokens") or {}
    theme = stored.get("theme")
    return {k: stored.get(k) or v["default"] for k, v in TOKEN_DEFS.items()} | {
        "radius": stored.get("radius"), "motion": stored.get("motion", True),
        "theme": theme if theme in THEME_CHOICES else DEFAULT_THEME}


def theme_changed_at() -> int:
    """When the baked default theme last changed — 0 if it never has."""
    from . import adminauth as aa

    stored = aa.setting_get("brand.tokens") or {}
    try:
        return int(stored.get("themeSetAt") or 0)
    except (TypeError, ValueError):
        return 0


def clean_brand_tokens(values: dict) -> dict:
    """The colours and choices as they are stored. Raises MediaError."""
    clean: dict = {}
    for key in TOKEN_DEFS:
        v = str(values.get(key) or "").strip()
        if v:
            if not _HEX_RE.match(v):
                raise MediaError(f"{TOKEN_DEFS[key]['label']} must be a #RRGGBB colour.")
            clean[key] = v.lower()
    if values.get("radius") not in (None, ""):
        try:
            r = float(values["radius"])
        except (TypeError, ValueError):
            raise MediaError("Corner radius must be a number.")
        if not 0 <= r <= 2:
            raise MediaError("Corner radius scale must be between 0 and 2.")
        clean["radius"] = r
    clean["motion"] = bool(values.get("motion", True))
    theme = str(values.get("theme") or DEFAULT_THEME).strip().lower()
    if theme not in THEME_CHOICES:
        raise MediaError("Default theme must be Follow the device, Dark or Light.")
    clean["theme"] = theme
    return clean


def save_brand_tokens(values: dict) -> dict:
    from . import adminauth as aa

    stored = aa.setting_get("brand.tokens") or {}
    clean = clean_brand_tokens(values)
    theme = clean["theme"]
    # Colours and motion reach the site through /theme-custom.css and are live
    # the moment they are saved. The theme is baked into the markup, so it is
    # an unpublished change to every page — remembered here so the Pages screen
    # can say so instead of claiming the site is up to date.
    previous = stored.get("theme") if isinstance(stored, dict) else None
    clean["themeSetAt"] = (int(time.time()) if theme != (previous or DEFAULT_THEME)
                           else int(stored.get("themeSetAt") or 0))
    aa.setting_set("brand.tokens", clean)
    return clean


def _luminance(hex_color: str) -> float:
    rgb = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def contrast_warnings(tokens: dict) -> list[str]:
    warnings = []
    orange = tokens.get("orange") or TOKEN_DEFS["orange"]["default"]
    if _contrast(orange, "#ffffff") < 2.4:
        warnings.append("Primary orange is very light — white button text may be hard to read "
                        f"(contrast {_contrast(orange, '#ffffff'):.1f}:1).")
    if _contrast(orange, "#202532") < 2.0:
        warnings.append("Primary orange is close to the dark panel colour — accents may not stand out "
                        f"(contrast {_contrast(orange, '#202532'):.1f}:1).")
    violet = tokens.get("violet2") or TOKEN_DEFS["violet2"]["default"]
    if _contrast(violet, "#202532") < 1.7:
        warnings.append("Violet highlight blends into dark surfaces.")
    return warnings


def theme_css() -> str:
    """The public /theme-custom.css payload — empty when brand is unchanged."""
    from . import adminauth as aa

    stored = aa.setting_get("brand.tokens") or {}
    lines = []
    for key, cfg in TOKEN_DEFS.items():
        v = stored.get(key)
        if v and _HEX_RE.match(str(v)) and v.lower() != cfg["default"]:
            lines.append(f"  {cfg['var']}: {v};")
    css = ""
    if lines:
        css += ":root {\n" + "\n".join(lines) + "\n}\n"
    radius = stored.get("radius")
    if isinstance(radius, (int, float)) and radius != 1 and 0 <= radius <= 2:
        css += (f".card, .admin-panel, .btn, .stat-card {{ border-radius: "
                f"calc(var(--radius, 16px) * {radius}); }}\n")
    if stored.get("motion") is False:
        css += ("*, *::before, *::after { animation-duration: 0.01ms !important; "
                "transition-duration: 0.01ms !important; scroll-behavior: auto !important; }\n")
    return css


# ---------------- 3D hero (GLB) manager ----------------

def glb_versions() -> dict:
    GLB_DIR.mkdir(parents=True, exist_ok=True)
    active_override = OVERRIDES_DIR / GLB_TARGET
    active_hash = None
    if active_override.is_file():
        active_hash = hashlib.sha256(active_override.read_bytes()).hexdigest()[:16]
    versions = []
    for f in sorted(GLB_DIR.glob("*.glb"), reverse=True):
        digest = hashlib.sha256(f.read_bytes()).hexdigest()[:16]
        versions.append({"file": f.name, "bytes": f.stat().st_size,
                         "uploadedAt": int(f.stat().st_mtime),
                         "active": digest == active_hash})
    original = config.PUBLIC_DIR / GLB_TARGET
    return {"versions": versions,
            "originalBytes": original.stat().st_size if original.is_file() else 0,
            "overrideActive": active_override.is_file()}


def glb_upload(data: bytes, orig_name: str) -> dict:
    if len(data) > GLB_MAX_BYTES:
        raise MediaError("GLB files must be 40 MB or smaller.")
    if len(data) < 100 or data[:4] != b"glTF":
        raise MediaError("That file is not a valid binary glTF (.glb) model.")
    version = int.from_bytes(data[4:8], "little")
    if version != 2:
        raise MediaError("Only glTF 2.0 models are supported.")
    _scan(data)
    safe = re.sub(r"[^\w-]", "", Path(orig_name).stem)[:40] or "model"
    name = f"{int(time.time())}-{safe}.glb"
    _put(GLB_DIR / name, data)
    return {"file": name, "bytes": len(data)}


def glb_activate(file_name: str) -> None:
    src = GLB_DIR / Path(file_name).name
    if not src.is_file():
        raise MediaError("Unknown model version.")
    _put(OVERRIDES_DIR / GLB_TARGET, src.read_bytes())


def glb_reset() -> None:
    (OVERRIDES_DIR / GLB_TARGET).unlink(missing_ok=True)


def glb_delete_version(file_name: str) -> bool:
    src = GLB_DIR / Path(file_name).name
    if not src.is_file():
        return False
    src.unlink()
    return True


# size is a fraction of the largest framing that never clips at any rotation:
# 1.0 is that maximum, above it the model fills more and its corners can reach
# the canvas edge as it turns.
HERO_RANGES = {"camz": (2.0, 12.0), "camy": (0.0, 4.0), "fov": (20.0, 70.0),
               "size": (0.6, 1.6)}


def get_hero_config() -> dict:
    from . import adminauth as aa

    cfg = aa.setting_get("hero.config") or {}
    return {k: cfg[k] for k in HERO_RANGES if isinstance(cfg.get(k), (int, float))}


def clean_hero_config(values: dict) -> dict:
    """The camera as it is stored. Raises MediaError."""
    clean = {}
    for key, (lo, hi) in HERO_RANGES.items():
        v = values.get(key)
        if v in (None, ""):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise MediaError("Camera values must be numbers.")
        if not lo <= f <= hi:
            raise MediaError(f"{key} must be between {lo} and {hi}.")
        clean[key] = round(f, 2)
    return clean


def save_hero_config(values: dict) -> dict:
    from . import adminauth as aa

    clean = clean_hero_config(values)
    aa.setting_set("hero.config", clean)
    return clean
