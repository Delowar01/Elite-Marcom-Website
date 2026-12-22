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


def archive(members=(), manifest=None, **data) -> bytes:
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
                                   ("media/0123456789abcdef.webp", b"x")]), "test")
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
    assert not written.is_symlink()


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
    cs.restore_state([share_row()], [], "test")
    with aa._lock:
        aa._connect().execute("UPDATE catalogue_shares SET pdf_file=?", (str(secret),))
        aa._connect().commit()
    assert TestClient(app).get(f"/catalogue/{TOKEN}/pdf").status_code == 404
    assert str(secret) not in json.dumps(cs.backup_state()["pdfs"])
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
        catalogueAssets=[{"url_key": "a", "hash": "a" * 64}, {"url_key": "b", "hash": "../x"}]),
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
])
def test_a_malformed_backup_is_refused_and_leaves_everything_as_it_was(stores, data):
    """It used to delete the content table, trip over the row and leave the
    delete sitting in an open transaction for the next save to commit."""
    seed_content()
    logo = ("overrides/assets/logo.svg", SVG)
    with pytest.raises(backup.BackupError):
        backup.restore(archive([logo], **data), "test")
    assert not aa._connect().in_transaction
    assert content_rows() == ["Kept"]
    assert media.override_for("assets/logo.svg") is None


def test_a_damaged_archive_is_noticed_before_anything_is_written(stores):
    seed_content()
    body = bytes(range(256)) * 40
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("manifest.json", json.dumps({"version": 1}))
        z.writestr("data.json", "{}")
        z.writestr("overrides/assets/logo.svg", SVG)
        z.writestr("media/0123456789abcdef.webp", body)
    blob = bytearray(buf.getvalue())
    blob[blob.index(body) + 100] ^= 0xFF
    with pytest.raises(backup.BackupError):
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
        media.MEDIA_DIR / "0123456789abcdef.webp": b"library picture",
        media.OVERRIDES_DIR / "assets" / "logo.svg": SVG,
        media.OVERRIDES_DIR / "assets" / "gallery" / "deep" / "one.webp": b"nested artwork",
        media.OVERRIDES_DIR / "pdf-logo.png": b"document logo",
        media.OVERRIDES_DIR / media.GLB_TARGET: b"glTF model",
        cs.assets_dir() / ("a" * 64 + ".webp"): b"product picture",
        cs.pdf_dir() / "share-7.pdf": b"%PDF-1.4 the document",
    }
    for path, body in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    snapshot = json.dumps({"products": [{"name": "Bottle", "img": ["a" * 64]}]})
    cs.restore_state([share_row(snapshot=snapshot)], [{"url_key": "u", "hash": "a" * 64}], "test")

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


def test_a_backup_from_before_shared_catalogues_leaves_live_links_alone(stores):
    cs.restore_state([share_row()], [], "test")
    info = backup.restore(archive(content=[]), "test")
    assert info["sharesUntouched"] is True
    assert TestClient(app).get(f"/catalogue/{TOKEN}").status_code == 200


# ---------------- who may, and what is written down ----------------

def test_a_backup_larger_than_an_ordinary_request_can_be_restored(stores):
    """The general cap on a request body is 8 MB and a backup carries the
    media library; without its own allowance a real one was refused with a
    413 before the restore ever saw it."""
    import os

    c, head = signed_in()
    big = archive([("media/0123456789abcdef.webp", os.urandom(9 * 1024 * 1024))])
    assert len(big) > 8 * 1024 * 1024
    for route, form in (("inspect", {}), ("restore", {"confirm": "RESTORE"})):
        r = c.post(f"/api/admin/backup/{route}", headers=head, data=form,
                   files={"file": ("b.zip", big, "application/zip")})
        assert r.status_code == 200, (route, r.text)
    assert (media.MEDIA_DIR / "0123456789abcdef.webp").stat().st_size == 9 * 1024 * 1024


@pytest.mark.parametrize("path", ["/api/admin/backup/restore", "/api/admin/backup/inspect",
                                  "/api/admin/rentals/import/validate"])
def test_the_larger_allowance_is_for_people_who_are_signed_in(stores, path):
    r = TestClient(app).post(path, content=b"0" * (9 * 1024 * 1024),
                             headers={"content-type": "multipart/form-data; boundary=x"})
    assert r.status_code == 413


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
