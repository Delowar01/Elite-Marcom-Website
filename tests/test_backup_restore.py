"""What a restored backup may touch.

A backup zip is a file somebody uploads. It usually came from this panel, but
nothing about it proves that, so everything in it — the member names *and* the
rows, because some rows become file names later — is untrusted input. The
restore runs with the service account's privileges and is available to anybody
holding `settings.manage`, which is why a name that escapes a store is a
problem worth more than a tidy error.

Each hostile case here was reproduced against the code before it was fixed.
"""
from __future__ import annotations

import io
import json
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from server import adminauth as aa
from server import analytics, backup, catalogue_share as cs
from server import config, content, media, security
from server.main import app

from tests.backup_helpers import GLB, PNG, WEBP, asset_name, carried, photo, put_shares

PASSWORD = "correct-horse-battery"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 9 9"><path d="M0 0h9v9z"/></svg>'
TOKEN = "T" * 22


@pytest.fixture(autouse=True)
def stores(tmp_path, monkeypatch):
    """Every store of its own, one level below a directory nothing may reach."""
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(config, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(media, "MEDIA_DIR", runtime / "media")
    monkeypatch.setattr(media, "GLB_DIR", runtime / "media" / "glb")
    monkeypatch.setattr(media, "OVERRIDES_DIR", runtime / "overrides")
    monkeypatch.setattr(content, "PUBLISHED_DIR", runtime / "published" / "site")
    monkeypatch.setattr(content, "RENTAL_RUNTIME", runtime / "data" / "rental-inventory.json")
    monkeypatch.setattr(aa, "_DB_PATH", runtime / "admin.db")
    monkeypatch.setattr(analytics, "_DB_PATH", runtime / "analytics.db")
    for local in (aa._local, analytics._local):
        if hasattr(local, "conn"):
            del local.conn
    cs._SNAPSHOTS.clear()
    cs._HASHES.clear()
    security.limiter._hits.clear()
    yield tmp_path
    for local in (aa._local, analytics._local):
        if hasattr(local, "conn"):
            del local.conn


#: the lists every backup has, and nothing in them
NOTHING = {"content": [], "designs": [], "settings": [], "media": []}


def archive(members=(), manifest=None, bare=False, **data) -> bytes:
    """A backup holding `data`, and nothing in the lists every backup has
    unless `data` says so; `bare` leaves even those to `data`."""
    if not bare:
        data = {**NOTHING, **data}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(
            {"version": backup.BACKUP_VERSION} if manifest is None else manifest))
        z.writestr("data.json", json.dumps(data))
        for name, body in members:
            z.writestr(name, body)
    return buf.getvalue()


def outside(root) -> list[str]:
    """Everything on disk that is not inside the runtime directory."""
    runtime = root / "runtime"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                  if p != runtime and runtime not in p.parents)


def share_row(**over) -> dict:
    row = {"id": 7, "token_hash": cs.hash_token(TOKEN), "title": "Summer gifts",
           "market": "ksa", "products": 0, "options": "{}",
           "snapshot": json.dumps({"products": []}), "allow_pdf": 1,
           "pdf_file": "share-7.pdf", "pdf_bytes": 9, "created_at": int(time.time())}
    return {**row, **over}


def signed_in(role: str = "owner") -> tuple[TestClient, dict]:
    email = f"{role}@elitemarcom.com"
    aa.create_user(email, role, PASSWORD, role)
    c = TestClient(app)
    r = c.post("/api/admin/login", json={"email": email, "password": PASSWORD}).json()
    c.post("/api/admin/2fa/verify", json={
        "pending": r["pending"], "code": aa._totp_at(r["secret"], int(time.time() // 30))})
    return c, {"X-CSRF": c.get("/api/admin/me").json()["csrf"]}


# ---------------- a member name is not a path ----------------

def test_an_absolute_override_name_does_not_leave_the_store(stores):
    """The one `..` never saw: an absolute right-hand side replaces the left
    of a `/` join outright, so `overrides//etc/cron.d/x` was /etc/cron.d/x."""
    target = stores / "assets" / "planted.svg"
    target.parent.mkdir()
    info = backup.restore(archive([("overrides/" + str(target), SVG)]), "test")
    assert not target.exists()
    assert outside(stores) == ["assets"]
    assert info["refused"] == 1


@pytest.mark.parametrize("name", [
    "overrides/../planted.svg",
    "overrides/assets/../../../planted.svg",
    "overrides/assets\\..\\..\\planted.svg",
    "overrides/C:\\planted.svg",
    "overrides/",
    "overrides/assets/",
    "media/../../planted.webp",
    "media//planted.webp",
    "media/0123456789abcdef.webp\n",
    "catalogue-assets/../../planted.webp",
    "catalogue-shares/../../planted.pdf",
    "catalogue-shares/share-1.pdf\n",
    "/planted.svg",
    "../planted.svg",
])
def test_no_store_can_be_steered_by_a_member_name(stores, name):
    backup.restore(archive([(name, SVG)]), "test")
    assert outside(stores) == []
    for store in ("media", "overrides", "catalogue-assets", "catalogue-shares"):
        base = stores / "runtime" / store
        assert not [p for p in base.rglob("*") if p.is_file()], store


def test_a_symlink_already_in_a_store_does_not_lend_its_target(stores):
    elsewhere = stores / "elsewhere"
    elsewhere.mkdir()
    media.OVERRIDES_DIR.mkdir(parents=True)
    media.MEDIA_DIR.mkdir(parents=True)
    (media.OVERRIDES_DIR / "assets").symlink_to(elsewhere)
    (media.MEDIA_DIR / "0123456789abcdef.webp").symlink_to(elsewhere / "picture.webp")
    info = backup.restore(archive([("overrides/assets/logo.svg", SVG),
                                   ("media/0123456789abcdef.webp", WEBP)]), "test")
    assert list(elsewhere.iterdir()) == []
    assert info["refused"] == 2


def test_a_symlink_member_is_written_as_plain_bytes_never_as_a_link(stores):
    secret = stores / "secret.txt"
    secret.write_text("private")
    buf = io.BytesIO(archive())
    with zipfile.ZipFile(buf, "a") as z:
        link = zipfile.ZipInfo("media/0123456789abcdef.webp")
        link.create_system, link.external_attr = 3, (0o120777 << 16)
        z.writestr(link, str(secret))
    backup.restore(buf.getvalue(), "test")
    written = media.MEDIA_DIR / "0123456789abcdef.webp"
    assert not written.is_symlink() and not written.exists()     # nor is a path a picture


# ---------------- an override is artwork, not code ----------------

@pytest.mark.parametrize("name", ["js/site.js", "styles.css", "index.html",
                                  "assets/run.js", "robots.txt"])
def test_a_restore_cannot_replace_the_sites_own_code(stores, name):
    """Overrides are served ahead of `public/`, so one named js/site.js would
    have been a script of somebody else's on every page of the live site."""
    info = backup.restore(archive([("overrides/" + name, b"alert(1)")]), "test")
    assert info["refused"] == 1
    assert b"alert(1)" not in TestClient(app).get("/" + name).content


def test_an_override_that_is_not_artwork_is_never_served(stores):
    planted = media.OVERRIDES_DIR / "js" / "site.js"
    planted.parent.mkdir(parents=True)
    planted.write_text("alert(1)")
    assert media.override_for("js/site.js") is None


def test_a_scripted_svg_is_judged_on_the_way_back_in_too(stores):
    bad = SVG.replace(b"<path", b"<script>alert(1)</script><path")
    info = backup.restore(archive([("overrides/assets/logo.svg", bad)]), "test")
    assert info["refused"] == 1
    assert media.override_for("assets/logo.svg") is None


# ---------------- a row can become a file name ----------------

def test_a_restored_share_cannot_serve_a_file_that_is_not_its_document(stores):
    secret = stores / "secret.env"
    secret.write_text("KEY=1")
    info = backup.restore(archive(catalogueShares=[share_row(pdf_file=str(secret))]), "test")
    r = TestClient(app).get(f"/catalogue/{TOKEN}/pdf")
    assert r.status_code == 404 and "KEY=1" not in r.text
    assert info["refused"] == 1


def test_a_share_row_already_in_the_database_cannot_reach_out_either(stores):
    """The restore refuses it, and the reader does not depend on that."""
    secret = stores / "secret.env"
    secret.write_text("KEY=1")
    put_shares([share_row()])
    with aa._lock:
        aa._connect().execute("UPDATE catalogue_shares SET pdf_file=?", (str(secret),))
        aa._connect().commit()
    assert TestClient(app).get(f"/catalogue/{TOKEN}/pdf").status_code == 404
    assert str(secret) not in json.dumps([str(p) for p in carried()[1]])
    cs.revoke(7, "test")
    assert secret.read_text() == "KEY=1"


@pytest.mark.parametrize("slug", ["../../../planted", "/planted", "index", "admin", "UP", "a\n"])
def test_a_restored_page_is_held_to_the_rules_of_a_created_one(stores, slug):
    info = backup.restore(archive(customPages=[
        {"slug": slug, "label": "Planted", "title": "Planted"},
        {"slug": "our-team", "label": "Our team", "title": "Our team"}]), "test")
    assert [p["slug"] for p in content.custom_pages()] == ["our-team"]
    assert info["refused"] == 1
    assert outside(stores) == []


def test_rows_that_name_files_are_checked_against_the_store(stores):
    good = {"file": "0123456789abcdef.webp", "name": "a.webp", "mime": "image/webp", "bytes": 1}
    info = backup.restore(archive(
        media=[good, {**good, "file": "../../admin.db"}],
        catalogueShares=[],
        catalogueAssets=[{"url_key": "a" * 64, "hash": "a" * 64},
                         {"url_key": "b" * 64, "hash": "../x"}]),
        "test")
    db = aa._connect()
    assert [r["file"] for r in db.execute("SELECT file FROM media")] == [good["file"]]
    assert [r["hash"] for r in db.execute("SELECT hash FROM catalogue_assets")] == ["a" * 64]
    assert info["refused"] == 2


# ---------------- a bad file changes nothing ----------------

def seed_content():
    with aa._lock:
        aa._connect().execute(
            "INSERT INTO content (page, key, lang, value, updated_at, updated_by) "
            "VALUES ('index', 'hero.title1', 'en', 'Kept', 1, 'x')")
        aa._connect().commit()


def content_rows() -> list[str]:
    # a second connection, so an uncommitted delete cannot hide
    import sqlite3

    db = sqlite3.connect(aa._DB_PATH)
    try:
        return [r[0] for r in db.execute("SELECT value FROM content")]
    finally:
        db.close()


@pytest.mark.parametrize("data", [
    {"content": [{"page": "index"}]},                       # a column missing
    {"content": "not a list"},
    {"content": ["not a row"]},
    {"content": [{"page": "index", "key": "k", "lang": "en", "value": {"a": 1}}]},
    {"rentals": {"not": "a list"}},
    {"catalogueShares": [{"token_hash": "x", "products": "many"}]},
    # each of these used to fail only after the website had been replaced
    {"catalogueShares": [share_row(expires_at={"a": 1})]},
    {"catalogueShares": [share_row(expires_at="never")]},
    {"catalogueShares": [share_row(revoked_at=[1])]},
    {"catalogueShares": [share_row(stock_at={"a": 1})]},
    {"catalogueShares": [share_row(title="\ud800")]},
    {"catalogueShares": [], "catalogueAssets": [{"url_key": "a" * 64, "hash": "a" * 64,
                                                 "bytes": 10 ** 30}]},
    {"rentals": [{"id": "rent-a", "name": "\ud800", "category": "x"}]},
])
def test_a_malformed_backup_is_refused_and_leaves_everything_as_it_was(stores, data):
    """It used to delete the content table, trip over the row and leave the
    delete sitting in an open transaction for the next save to commit."""
    seed_content()
    logo = ("overrides/assets/logo.svg", SVG)
    new = [{"page": "index", "key": "hero.title1", "lang": "en", "value": "Replaced"}]
    with pytest.raises(backup.BackupError):
        backup.restore(archive([logo], **{"content": new, **data}), "test")
    assert not aa._connect().in_transaction
    assert content_rows() == ["Kept"]
    assert media.override_for("assets/logo.svg") is None


def on_disk(root) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and not p.name.startswith(("admin.db", "analytics.db", "restore-lock.db",
                                                          "backup-lock.db", "import-lock.db"))}


@pytest.mark.parametrize("members", [
    [("overrides/assets/a.png", PNG), ("overrides/assets/a.png/b.png", PNG)],
    [("overrides/assets/" + "a" * 300 + ".png", PNG)],
    [("overrides/assets/folder.png", PNG)],           # a folder already has that name
], ids=["a file and a folder", "a name too long", "a folder in the way"])
def test_files_go_into_place_together_or_not_at_all(stores, members):
    """A picture written before the one that failed used to stay replaced."""
    seed_content()
    picture = media.MEDIA_DIR / "0123456789abcdef.webp"
    inside = media.OVERRIDES_DIR / "assets" / "folder.png" / "kept.png"
    for path in (picture, inside):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"kept")
    before = on_disk(stores)
    new = [{"page": "index", "key": "hero.title1", "lang": "en", "value": "Replaced"}]
    c, head = signed_in()
    r = c.post("/api/admin/backup/restore", headers=head, data={"confirm": "RESTORE"}, files={
        "file": ("b.zip", archive([("media/0123456789abcdef.webp", WEBP), *members],
                                  content=new), "application/zip")})
    assert r.status_code == 400 and "Nothing was changed" in r.json()["detail"]
    assert on_disk(stores) == before and content_rows() == ["Kept"]
    assert aa._connect().execute(
        "SELECT COUNT(*) FROM audit WHERE action='backup.restore_refused'").fetchone()[0] == 1


def test_a_disk_that_fills_up_part_way_changes_nothing(stores, monkeypatch):
    seed_content()
    picture = media.MEDIA_DIR / "0123456789abcdef.webp"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"kept")
    before, calls, real = on_disk(stores), [], backup.os.replace

    def replace(src, dst):
        calls.append(dst)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        real(src, dst)

    monkeypatch.setattr(backup.os, "replace", replace)
    with pytest.raises(backup.BackupError, match="Nothing was changed"):
        backup.restore(archive([("media/0123456789abcdef.webp", WEBP),
                                ("media/1123456789abcdef.webp", WEBP)], content=[]), "test")
    assert len(calls) == 3                            # one went in, one did not, one came back
    assert on_disk(stores) == before and content_rows() == ["Kept"]


def test_what_cannot_be_put_back_is_kept_and_not_thrown_away(stores, monkeypatch, capsys):
    """The disk goes for good half way: the only copy of the old picture is
    the one in the restore's own folder, and the next look puts it back."""
    picture = media.MEDIA_DIR / "0123456789abcdef.webp"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"kept")
    calls, real = [], backup.os.replace

    def replace(src, dst):
        calls.append(dst)
        if len(calls) > 1:
            raise OSError(5, "Input/output error")
        real(src, dst)

    monkeypatch.setattr(backup.os, "replace", replace)
    with pytest.raises(backup.BackupError, match="could not be put back yet"):
        backup.restore(archive([("media/0123456789abcdef.webp", WEBP),
                                ("media/1123456789abcdef.webp", WEBP)]), "test")
    aside = [p for p in (stores / "runtime").glob(".restoring-*/old-*")]
    assert [p.read_bytes() for p in aside] == [b"kept"]
    assert aside[0].parent.name in capsys.readouterr().out
    monkeypatch.setattr(backup.os, "replace", real)
    backup.recover_interrupted()
    assert picture.read_bytes() == b"kept" and not aside[0].parent.exists()


# ---------------- a row that would break the site later ----------------

def everything_answers(c) -> list:
    """The addresses that read what a backup carries, and any that fail."""
    broken = []
    for url in ("/", "/rental", "/api/rentals/products", "/api/site/hero", "/api/site/announcement",
                "/theme-custom.css", "/sitemap.xml", f"/catalogue/{TOKEN}",
                f"/catalogue/{TOKEN}/index.json", f"/catalogue/{TOKEN}/p/0.json",
                "/api/admin/operations", "/api/admin/backup", "/api/admin/pages",
                "/api/admin/pages/index", "/api/admin/settings", "/api/admin/brand",
                "/api/admin/email", "/api/admin/insights", "/api/admin/media",
                "/api/admin/rentals", "/api/admin/jasani/catalogue/shares"):
        security.limiter._hits.clear()
        r = c.get(url)
        if r.status_code >= 500:
            broken.append((url, r.status_code))
    try:
        content.publish_all("test")
    except Exception as exc:
        broken.append(("publish", repr(exc)))
    return broken


def snap(**product) -> dict:
    return share_row(snapshot=json.dumps({"products": [{"name": "Bottle", **product}]}))


@pytest.mark.parametrize("data", [
    *({"catalogueShares": [share_row(snapshot=text)]} for text in (
        '{"products":[1]}', '{"products":{"a":1}}', "[1]", "not json", "[" * 200_000,
        '{"products":[],"options":5}', '{"products":[],"title":5}')),
    {"catalogueShares": [share_row(id=10 ** 30)]},
    {"catalogueShares": [share_row(token_hash="hash")]},
    {"catalogueShares": [], "catalogueAssets": [{"url_key": {"a": 1}, "hash": "a" * 64}]},
    *({"catalogueShares": [snap(**bad)]} for bad in (
        {"name": 5}, {"specs": [["a", "b", "c"]]}, {"specs": 5}, {"cats": 5}, {"cats": [5]},
        {"img": 5}, {"img": [{}]}, {"qty": "x"}, {"stockState": []}, {"desc": 5}, {"code": {}})),
    *({"designs": [{"page": "index", "doc": doc}]} for doc in (
        "[1]", "not json", '{"elements":[1]}', '{"elements":{"main":{"styles":[1]}}}',
        '{"sections":{"added":[1]}}', '{"sections":{"order":5}}',
        '{"sections":{"added":[{"id":"a1","template":"nope"}]}}',
        '{"elements":{"main":{"styles":{"base":{"color":"red;}</style><h1>x"}}}}')),
    *({"settings": [{"key": k, "value": v}]} for k, v in (
        ("site.languages", "5"), ("brand.tokens", "[1]"), ("hero.config", "[1]"),
        ("publish.scheduledAt", '"x"'), ("backup.lastAt", '"x"'), ("announce.startsAt", "[]"),
        ("analytics.retentionDays", '"x"'), ("notify.emails", "5"), ("announce.text", "not json"))),
    *({"rentals": [row]} for row in (
        {"x": 1}, {"id": "rent-a", "name": 5, "category": "x"},
        {"id": "rent-a", "name": "A", "category": "x", "images": 5},
        {"id": "rent-a", "name": "A", "category": "x", "tags": [{}]},
        {"id": "rent-a", "name": "A", "category": "x", "stockByMarket": 5},
        {"id": "../x", "name": "A", "category": "x"})),
], ids=lambda d: json.dumps(d)[:70])
def test_a_row_of_the_wrong_shape_is_left_out_and_counted(stores, data):
    """Accepted without a word, each of these broke a page, publishing or the
    next backup."""
    info = backup.restore(archive(**data), "test")
    assert info["refused"] == 1
    c, _ = signed_in()
    c = TestClient(app, cookies=c.cookies, raise_server_exceptions=False)
    assert everything_answers(c) == []


def test_a_share_already_stored_in_the_wrong_shape_does_not_stop_a_backup(stores):
    put_shares([share_row()])
    with aa._lock:
        aa._connect().execute("UPDATE catalogue_shares SET snapshot=?", ('{"products":[1]}',))
        aa._connect().commit()
    cs._SNAPSHOTS.clear()
    assert backup.create()[1]["catalogueShares"] == 1
    assert TestClient(app).get(f"/catalogue/{TOKEN}/index.json").json()["items"] == []


def test_restored_text_is_held_to_the_same_whitelist_as_typed_text(stores):
    rows = [{"page": "index", "key": "hero.lead", "lang": "en",
             "value": 'Good <strong>work</strong> &amp; <img src=x onerror=alert(1)><script>x()</script>'}]
    doc = {"elements": {"main": {"text": "<b>Bold</b><iframe src=x></iframe>"}}, "sections": {}}
    backup.restore(archive(content=rows, designs=[{"page": "index", "doc": json.dumps(doc)}]), "test")
    assert content_rows() == ["Good <strong>work</strong> &amp; x()"]
    from server import design
    assert design.get_doc("index")["elements"]["main"]["text"] == "<b>Bold</b>"


# ---------------- what a small file may cost ----------------

def test_only_the_compression_this_panel_writes_is_read(stores):
    for method in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", method) as z:
            z.writestr("manifest.json", json.dumps({"version": 1}))
            z.writestr("data.json", json.dumps(NOTHING))
        with pytest.raises(backup.BackupError, match="not a valid"):
            backup.inspect(buf.getvalue())


def test_a_member_is_never_unpacked_past_the_size_it_declares(stores):
    """The declared size is the attacker's word for it. Here 13 bytes are
    declared, with the right checksum for them, and 64 MB follow."""
    import struct
    import tracemalloc
    import zlib

    first = b'{"version":1}'
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    packed = packer.compress(first + b" " * (64 * 1024 * 1024)) + packer.flush()
    name, crc = b"manifest.json", zlib.crc32(first)
    local = struct.pack("<4s5H3I2H", b"PK\3\4", 20, 0, 8, 0, 33, crc, len(packed), len(first),
                        len(name), 0) + name + packed
    data = json.dumps(NOTHING).encode()
    size = len(data)
    second = struct.pack("<4s5H3I2H", b"PK\3\4", 20, 0, 0, 0, 33, zlib.crc32(data), size, size, 9, 0) \
        + b"data.json" + data

    def entry(method, body_crc, size, full, label, offset):
        return struct.pack("<4s6H3I5H2I", b"PK\1\2", 20, 20, 0, method, 0, 33, body_crc, size, full,
                           len(label), 0, 0, 0, 0, 0, offset) + label

    index = entry(8, crc, len(packed), len(first), name, 0) \
        + entry(0, zlib.crc32(data), size, size, b"data.json", len(local))
    blob = local + second + index + struct.pack(
        "<4s4H2IH", b"PK\5\6", 0, 0, 2, 2, len(index), len(local) + len(second), 0)
    tracemalloc.start()
    try:
        backup.inspect(blob)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 * 1024 * 1024


def test_the_text_of_a_backup_has_its_own_limits(stores, monkeypatch):
    for name, data in (("MAX_SET_DATA_BYTES", {"x": "a" * 2000}), ("MAX_SET_ROWS", {"x": [{}] * 2000})):
        with monkeypatch.context() as limited:
            limited.setattr(backup, name, 1000)
            with pytest.raises(backup.BackupError, match="too large"):
                backup.inspect(archive(**data))
        assert backup.inspect(archive(**data))


# ---------------- a link planted in a store ----------------

def test_a_symlink_in_a_store_is_neither_served_nor_carried(stores):
    secret = stores / "secret.txt"
    secret.write_text("TOPSECRET")
    digest = "a" * 64
    for path in (cs.pdf_dir() / "share-7.pdf", cs.pdf_dir() / cs.pdf_name(share_row()), cs.assets_dir() / f"{digest}.webp",
                 media.MEDIA_DIR / "0123456789abcdef.webp", media.OVERRIDES_DIR / "assets" / "x.png"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(secret)
    put_shares([snap(img=[digest])])
    c = TestClient(app)
    for url in (f"/catalogue/{TOKEN}/pdf", f"/catalogue/{TOKEN}/i/{digest}.webp",
                "/media/0123456789abcdef.webp", "/assets/x.png"):
        assert b"TOPSECRET" not in c.get(url).content, url
    z = zipfile.ZipFile(io.BytesIO(backup.create()[0]))
    assert [n for n in z.namelist() if b"TOPSECRET" in z.read(n)] == []


def test_a_damaged_archive_is_noticed_before_anything_is_written(stores):
    seed_content()
    body = bytes(range(256)) * 40
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("manifest.json", json.dumps({"version": 1}))
        z.writestr("data.json", json.dumps(NOTHING))
        z.writestr("overrides/assets/logo.svg", SVG)
        z.writestr("media/0123456789abcdef.webp", body)
    blob = bytearray(buf.getvalue())
    blob[blob.index(body) + 100] ^= 0xFF
    with pytest.raises(backup.BackupError, match="damaged"):
        backup.restore(bytes(blob), "test")
    assert content_rows() == ["Kept"]
    assert media.override_for("assets/logo.svg") is None


@pytest.mark.parametrize("manifest", [[], "x", {"version": 99}, {}])
def test_a_file_that_is_not_our_backup_says_so(manifest):
    with pytest.raises(backup.BackupError):
        backup.inspect(archive(manifest=manifest))


def test_an_archive_that_unpacks_out_of_all_proportion_is_refused(monkeypatch):
    monkeypatch.setattr(backup, "MAX_EXPANDED_BYTES", 1024 * 1024, raising=False)
    bomb = archive([("media/0123456789abcdef.webp", b"\0" * (2 * 1024 * 1024))])
    assert len(bomb) < 10_000
    with pytest.raises(backup.BackupError, match="too large"):
        backup.inspect(bomb)


# ---------------- and a real one still comes back whole ----------------

def test_a_real_backup_round_trips_every_store(stores):
    seed_content()
    content.page_create("our-team", "Our team", "", "", True, "test")
    files = {
        media.MEDIA_DIR / "0123456789abcdef.webp": photo(3_000),
        media.OVERRIDES_DIR / "assets" / "logo.svg": SVG,
        media.OVERRIDES_DIR / "assets" / "gallery" / "deep" / "one.webp": WEBP,
        media.OVERRIDES_DIR / "pdf-logo.png": PNG,
        media.OVERRIDES_DIR / media.GLB_TARGET: GLB,
        cs.assets_dir() / asset_name(WEBP): WEBP,
        cs.pdf_dir() / cs.pdf_name(share_row()): b"%PDF-1.4 the document",
    }
    for path, body in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    digest = asset_name(WEBP)[:-5]
    snapshot = json.dumps({"products": [{"name": "Bottle", "img": [digest]}]})
    put_shares([share_row(snapshot=snapshot, pdf_file=cs.pdf_name(share_row()))], [{"url_key": "a" * 64, "hash": digest}])

    blob, _ = backup.create()
    for path in files:
        path.unlink()
    with aa._lock:
        for table in ("content", "custom_pages", "catalogue_shares", "catalogue_assets"):
            aa._connect().execute(f"DELETE FROM {table}")
        aa._connect().commit()

    info = backup.restore(blob, "test")
    assert info["refused"] == 0
    assert {p: p.read_bytes() for p in files} == files
    assert content_rows() == ["Kept"]
    assert [p["slug"] for p in content.custom_pages()] == ["our-team"]
    r = TestClient(app).get(f"/catalogue/{TOKEN}/pdf")
    assert r.status_code == 200 and r.content == b"%PDF-1.4 the document"


def test_what_the_site_ships_with_and_what_the_panel_saves_both_come_back(stores):
    """The checks on the way in must not refuse a thing we wrote ourselves."""
    from server import design

    design.set_doc("index", {
        "elements": {"main": {"styles": {"base": {"padding-top": "20px"}}, "text": "A <b>b</b> &amp; c",
                              "hidden": {"mobile": True}, "anim": {"type": "none"}}},
        "sections": {"added": [{"id": "a1", "from": {"page": "about", "sec": "s1"}},
                               {"id": "a2", "template": "blank",
                                "children": [{"id": "e1", "template": "heading"}]}],
                     "order": ["a2", "s0", "a1"], "removed": ["s2"]}}, "test")
    content.set_values("index", {"hero.lead": "Fish &amp; <strong>chips</strong> < 5"}, "en", "test")
    media.save_brand_tokens({"orange": "#ff0000", "radius": 1.2, "theme": "dark"})
    media.save_hero_config({"camz": 5})
    aa.setting_set("site.languages", ["en", "ar"])
    aa.setting_set("notify.emails", ["a@b.co"])
    aa.setting_set("jasani.hideZeroStock.ksa", True)
    shipped = content.rentals_load()[0]
    assert shipped
    tables = ("content", "designs", "settings")
    keep = lambda: {t: [tuple(r)[:4] for r in aa._connect().execute(  # noqa: E731
        f"SELECT {'page, key, lang, value' if t == 'content' else 'page, doc' if t == 'designs' else 'key, value'}"
        f" FROM {t} ORDER BY 1, 2") if r[0] != backup.MARKER] for t in tables}
    before, blob = keep(), backup.create()[0]
    with aa._lock:
        for t in tables:
            aa._connect().execute(f"DELETE FROM {t}")
        aa._connect().commit()
    info = backup.restore(blob, "test")
    assert info["refused"] == 0 and keep() == before
    assert content.rentals_load() == (shipped, "custom")


def test_a_backup_from_before_shared_catalogues_leaves_live_links_alone(stores):
    put_shares([share_row()])
    info = backup.restore(archive(content=[]), "test")
    assert info["sharesUntouched"] is True
    assert TestClient(app).get(f"/catalogue/{TOKEN}").status_code == 200


# ---------------- who may, and what is written down ----------------

def test_a_backup_larger_than_an_ordinary_request_can_be_restored(stores):
    """The general cap on a request body is 8 MB and a backup carries the
    media library; without its own allowance a real one was refused with a
    413 before the restore ever saw it."""
    c, head = signed_in()
    picture = photo(9 * 1024 * 1024)
    big = archive([("media/0123456789abcdef.webp", picture)])
    assert len(big) > 8 * 1024 * 1024
    for route, form in (("inspect", {}), ("restore", {"confirm": "RESTORE"})):
        r = c.post(f"/api/admin/backup/{route}", headers=head, data=form,
                   files={"file": ("b.zip", big, "application/zip")})
        assert r.status_code == 200, (route, r.text)
    assert (media.MEDIA_DIR / "0123456789abcdef.webp").read_bytes() == picture


@pytest.mark.parametrize("path", ["/api/admin/backup/restore", "/api/admin/backup/inspect",
                                  "/api/admin/rentals/import/validate"])
def test_the_larger_allowance_is_for_people_who_are_signed_in(stores, path):
    r = TestClient(app).post(path, content=b"0" * (9 * 1024 * 1024),
                             headers={"content-type": "multipart/form-data; boundary=x"})
    assert r.status_code == 413


@pytest.mark.parametrize("path", ["/api/admin/backup/restore", "/api/admin/jasani/items",
                                  "/api/insights/collect"])
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_a_body_that_does_not_say_how_long_it_is_is_not_read(stores, path, method):
    """The cap is decided on the declared length, so there has to be one."""
    sent = []

    def body():
        for _ in range(20):
            sent.append(1)
            yield b"0" * (1024 * 1024)

    c, head = signed_in()
    r = c.request(method, path, content=body(), headers={**head, "content-type": "application/json"})
    assert r.status_code == 411
    r = c.request(method, path, content=b"0" * (9 * 1024 * 1024), headers=head)
    assert r.status_code != 200 and (r.status_code == 413 or path.endswith("/restore"))


def test_restoring_needs_the_permission_the_confirmation_and_the_csrf_token(stores):
    seed_content()
    blob = archive(content=[])
    up = lambda: {"file": ("b.zip", blob, "application/zip")}  # noqa: E731
    url, form = "/api/admin/backup/restore", {"confirm": "RESTORE"}
    assert TestClient(app).post(url, files=up(), data=form).status_code == 401
    for role in ("editor", "sales"):
        c, head = signed_in(role)
        assert c.post(url, files=up(), data=form, headers=head).status_code == 403
    owner, head = signed_in()
    assert owner.post(url, files=up(), data=form).status_code == 403
    assert owner.post(url, files=up(), data={"confirm": "yes"}, headers=head).status_code == 400
    assert content_rows() == ["Kept"]


def test_the_audit_says_what_was_left_out_and_what_was_refused(stores):
    c, head = signed_in()
    url, form = "/api/admin/backup/restore", {"confirm": "RESTORE"}
    ok = c.post(url, headers=head, data=form, files={
        "file": ("b.zip", archive([("overrides/js/site.js", b"x")]), "application/zip")})
    assert ok.status_code == 200 and ok.json()["refused"] == 1
    bad = c.post(url, headers=head, data=form, files={
        "file": ("b.zip", archive(content="nope"), "application/zip")})
    assert bad.status_code == 400
    rows = [(r["action"], json.loads(r["detail"] or "{}")) for r in aa._connect().execute(
        "SELECT action, detail FROM audit WHERE action LIKE 'backup.%' ORDER BY id")]
    assert [a for a, _ in rows] == ["backup.restored", "backup.restore_refused"]
    assert rows[0][1]["refused"] == 1
