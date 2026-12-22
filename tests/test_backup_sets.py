"""A backup this panel makes can be restored by this panel, whatever its size.

One file has a limit, because a request has. What does not fit in one file is
written as several, and the restore takes them one at a time, in any order,
and changes nothing until it has them all. Nothing is ever left out to make a
backup smaller: the last test of an earlier version asserted exactly that,
and a library of 84 MB made a file the restore refused.
"""
from __future__ import annotations

import io
import json
import os
import random
import re
import time
import zipfile
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from server import adminauth as aa
from server import backup, catalogue_share as cs
from server import collections as co
from server import config, content, jobs, media
from server.main import app

from tests.backup_helpers import GLB, PDF, PNG, WEBP, asset_name, library_name, photo, put_shares
from tests.test_backup_restore import (SVG, TOKEN, archive, content_rows, seed_content,  # noqa: F401
                                       share_row, signed_in, snap, stores)

MB = 1024 * 1024


def put(path, body) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


def add_picture(body: bytes) -> str:
    """What the uploader leaves behind: the file and its row."""
    name = library_name(body)
    put(media.MEDIA_DIR / name, body)
    with aa._lock:
        aa._connect().execute(
            "INSERT INTO media (file, name, mime, bytes, width, height, alt, created_at, created_by) "
            "VALUES (?, 'photo', 'image/webp', ?, 64, 64, '', 1, 'x')", (name, len(body)))
        aa._connect().commit()
    return name


def held(root) -> dict:
    """Everything a backup is for, as it is on this server now."""
    runtime = root / "runtime"
    jobs.all_jobs()
    files = {p.relative_to(runtime).as_posix(): p.read_bytes()
             for store in ("media", "overrides", "catalogue-assets", "catalogue-shares")
             for p in sorted((runtime / store).rglob("*")) if p.is_file()}
    db = aa._connect()
    rows = {t: [tuple(r) for r in db.execute(f"SELECT {c} FROM {t} ORDER BY 1, 2")] for t, c in (
        ("content", "page, key, lang, value"), ("media", "file, name, bytes"),
        ("custom_pages", "slug, label"), ("collection_items", "collection, item_id, data"),
        ("catalogue_shares", "id, token_hash, snapshot, pdf_file"),
        ("catalogue_assets", "url_key, hash"), ("job_posts", "id, slug, status, data"))}
    return {**files, **rows, "rentals": content.rentals_load()[0]}


def lose_the_server(monkeypatch, tmp_path) -> None:
    """A new machine: an empty runtime directory and nobody signed in."""
    fresh = tmp_path / "second"
    runtime = fresh / "runtime"
    runtime.mkdir(parents=True)
    monkeypatch.setattr(config, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(media, "MEDIA_DIR", runtime / "media")
    monkeypatch.setattr(media, "GLB_DIR", runtime / "media" / "glb")
    monkeypatch.setattr(media, "OVERRIDES_DIR", runtime / "overrides")
    monkeypatch.setattr(content, "RENTAL_RUNTIME", runtime / "data" / "rental-inventory.json")
    monkeypatch.setattr(aa, "_DB_PATH", runtime / "admin.db")
    if hasattr(aa._local, "conn"):
        del aa._local.conn
    cs.forget_all()
    jobs.all_jobs()


def make(c, head) -> dict:
    r = c.post("/api/admin/backup", headers=head)
    assert r.status_code == 200, r.text
    return r.json()


def fetch(c, made: dict) -> list[bytes]:
    out = []
    for part in made["parts"]:
        r = c.get(part["url"])
        assert r.status_code == 200 and len(r.content) == part["bytes"]
        assert "attachment" in r.headers["content-disposition"]
        assert r.headers["cache-control"] == "no-store"
        out.append(r.content)
    return out


def send(c, head, blob: bytes, route: str = "restore"):
    return c.post(f"/api/admin/backup/{route}", headers=head, data={"confirm": "RESTORE"},
                  files={"file": ("b.zip", blob, "application/zip")})


@pytest.fixture
def small(monkeypatch):
    """The same arithmetic on files a test can afford many of."""
    monkeypatch.setattr(backup, "MAX_RESTORE_BYTES", 1100_000)
    monkeypatch.setattr(backup, "PART_BYTES", 1000_000)
    monkeypatch.setattr(backup, "PIECE_BYTES", 300_000)


# ---------------- the size that was refused ----------------

def test_a_library_larger_than_one_file_comes_back_on_a_new_server(stores, monkeypatch):
    """The independent review's case, at its real size: 84 MB of pictures that
    do not compress, a shared catalogue with its document, out through the
    panel, and back through it on a server that has lost everything."""
    for _ in range(28):
        add_picture(photo(3 * MB))
    seed_content()
    picture = photo(1000)
    put(cs.assets_dir() / asset_name(picture), picture)
    put(cs.pdf_dir() / cs.pdf_name(share_row()), PDF)
    put_shares([{**snap(img=[asset_name(picture)[:-5]]), "pdf_file": cs.pdf_name(share_row())}])
    before = held(stores)
    c, head = signed_in()
    made = make(c, head)
    parts = fetch(c, made)
    assert len(parts) == 2
    names = [part["name"] for part in made["parts"]]
    stamp = re.fullmatch(r"elite-marcom-backup-(\d{8}-\d{4})-file-1-of-2\.zip", names[0])[1]
    assert names[1] == f"elite-marcom-backup-{stamp}-file-2-of-2.zip"
    # with room for what a form adds around a file, behind a proxy set to 80 MB
    assert max(map(len, parts)) < 80 * MB - 64 * 1024 < backup.MAX_RESTORE_BYTES
    assert sum(map(len, parts)) > 84 * MB

    lose_the_server(monkeypatch, stores)
    c, head = signed_in()
    random.shuffle(parts)
    first = send(c, head, parts[0])
    assert first.status_code == 200, first.text
    assert first.json()["waiting"] is True and len(first.json()["missing"]) == 1
    assert content_rows() == [] and not list(media.MEDIA_DIR.glob("*.webp"))
    last = send(c, head, parts[1])
    assert last.status_code == 200, last.text
    assert last.json()["refused"] == 0 and not last.json().get("waiting")
    assert held(stores / "second") == before
    assert TestClient(app).get(f"/catalogue/{TOKEN}/pdf").content == PDF
    assert not list((config.RUNTIME_DIR / "backup-parts" / "in").glob("*"))


@pytest.mark.parametrize("over, parts", [(-20_000, 1), (20_000, 2)])
def test_right_at_the_limit(stores, small, over, parts):
    """Just under is one file, in the format it has always had; just over is
    two, and neither is one the restore would turn away."""
    for size in (400_000, 300_000):
        add_picture(photo(size))
    used = backup.create()[1]["bytes"]
    add_picture(photo(backup.PART_BYTES - backup._SPARE - used - 5_000 + over))
    before = held(stores)
    c, head = signed_in()
    blobs = fetch(c, make(c, head))
    assert len(blobs) == parts and all(len(b) <= backup.PART_BYTES for b in blobs)
    versions = {json.loads(zipfile.ZipFile(io.BytesIO(b)).read("manifest.json"))["version"]
                for b in blobs}
    assert versions == {1 if parts == 1 else 2}
    for path in media.MEDIA_DIR.glob("*.webp"):
        path.unlink()
    answers = [send(c, head, b).json() for b in blobs]
    assert answers[-1]["refused"] == 0 and held(stores) == before


def test_real_photographs_through_the_real_uploader(stores, small):
    """Noisy pictures as a camera makes them, encoded by the panel itself."""
    from PIL import Image

    for n in range(4):
        buf = io.BytesIO()
        Image.effect_noise((1100 + n, 900), 100).convert("RGB").save(buf, "JPEG", quality=92)
        media.ingest_library_image(buf.getvalue(), f"photo {n}.jpg", "A photo", "test")
    before = held(stores)
    c, head = signed_in()
    blobs = fetch(c, make(c, head))
    assert len(blobs) > 1
    for path in media.MEDIA_DIR.glob("*.webp"):
        path.unlink()
    answers = [send(c, head, b).json() for b in reversed(blobs)]
    assert answers[-1]["refused"] == 0 and held(stores) == before


def test_one_file_larger_than_a_whole_part_is_cut_and_joined(stores, small):
    """A 500-product catalogue at high quality is larger than one part."""
    document = PDF + os.urandom(2_900_000)
    put(cs.pdf_dir() / cs.pdf_name(share_row()), document)
    put_shares([share_row(pdf_file=cs.pdf_name(share_row()))])
    c, head = signed_in()
    blobs = fetch(c, make(c, head))
    assert len(blobs) == 4
    (cs.pdf_dir() / cs.pdf_name(share_row())).unlink()
    assert [send(c, head, b).json()["refused"] for b in blobs][-1] == 0
    assert TestClient(app).get(f"/catalogue/{TOKEN}/pdf").content == document


def test_more_text_than_one_part_may_hold_is_spread_over_several(stores, small, monkeypatch):
    """Enough live catalogues of five hundred products would have made a
    backup whose text alone was over the restore's limit."""
    monkeypatch.setattr(backup, "DATA_PART_BYTES", 40_000)
    rows = [share_row(id=n, token_hash=cs.hash_token(str(n)), pdf_file="", allow_pdf=0,
                      snapshot=json.dumps({"products": [{"name": "Bottle", "desc": "x" * 9_000}]}))
            for n in range(1, 13)]
    put_shares(rows)
    before = held(stores)
    c, head = signed_in()
    blobs = fetch(c, make(c, head))
    assert len(blobs) >= 3
    put_shares([])
    assert [send(c, head, b).json()["refused"] for b in blobs][-1] == 0
    assert held(stores) == before


def test_nothing_the_panel_owns_is_left_out(stores):
    """Every store, the vacancies and the earlier 3D models among them, which
    an earlier backup dropped without a word."""
    seed_content()
    add_picture(WEBP)
    content.page_create("our-team", "Our team", "", "", True, "test")
    name = next(n for n in co.SCHEMAS if co.shipped_items(n))
    co.add_item(name, co.shipped_items(name)[0]["values"], "test")
    job = jobs.create({"title": "Event Manager", "location": "Riyadh", "description": "<p>Run events.</p>"},
                      "test", "published")
    jobs.update(job["id"], {"slug": "events-lead"}, "test")
    put(media.GLB_DIR / "1700000000-stand.glb", GLB)
    put(media.OVERRIDES_DIR / "assets" / "logo.svg", SVG)
    before = held(stores)
    blob, manifest = backup.create()
    assert manifest["refused"] == 0 and manifest["missing"] == 0
    with aa._lock:
        for table in ("job_posts", "job_slugs", "media", "content", "custom_pages",
                      "collection_items"):
            aa._connect().execute(f"DELETE FROM {table}")
        aa._connect().commit()
    (media.GLB_DIR / "1700000000-stand.glb").unlink()
    assert backup.restore(blob, "test")["refused"] == 0
    assert held(stores) == before
    page = TestClient(app).get("/careers/event-manager-riyadh", follow_redirects=False)
    assert page.status_code == 301 and page.headers["location"].endswith("/careers/events-lead")


def test_a_file_that_has_gone_from_the_server_is_reported(stores):
    put_shares([{**snap(img=["a" * 64]), "pdf_file": ""}])
    assert backup.create()[1]["missing"] == 1


# ---------------- taking the files back ----------------

@pytest.fixture
def three(stores, small):
    for _ in range(5):
        add_picture(photo(450_000))
    seed_content()
    c, head = signed_in()
    blobs = fetch(c, make(c, head))
    assert len(blobs) == 3
    with aa._lock:
        aa._connect().execute("UPDATE content SET value='Edited since'")
        aa._connect().commit()
    return c, head, blobs


def test_nothing_changes_until_every_file_is_there(stores, three):
    c, head, blobs = three
    before = held(stores)
    r = send(c, head, blobs[2]).json()
    assert (r["waiting"], r["have"], r["missing"], r["parts"]) == (True, [3], [1, 2], 3)
    r = send(c, head, blobs[0]).json()
    assert (r["have"], r["missing"]) == ([1, 3], [2])
    assert send(c, head, blobs[0]).json()["missing"] == [2]          # the same one again
    assert held(stores) == before and content_rows() == ["Edited since"]
    r = send(c, head, blobs[1]).json()
    assert r["refused"] == 0 and content_rows() == ["Kept"]
    done = [r["action"] for r in aa._connect().execute(
        "SELECT action FROM audit WHERE action LIKE 'backup.%' ORDER BY id")]
    assert done.count("backup.restored") == 1 and done.count("backup.part_received") == 3


def test_a_file_from_another_backup_does_not_complete_the_first(stores, three):
    c, head, blobs = three
    other = fetch(c, make(c, head))
    assert send(c, head, blobs[0]).json()["missing"] == [2, 3]
    assert send(c, head, other[1]).json()["missing"] == [1, 3]
    assert send(c, head, other[2]).json()["missing"] == [1]
    assert content_rows() == ["Edited since"]


def test_a_damaged_or_foreign_part_is_refused_and_not_kept(stores, three):
    c, head, blobs = three
    broken = bytearray(blobs[1])
    broken[len(broken) // 2] ^= 0xFF
    assert send(c, head, bytes(broken)).status_code == 400
    for claim in ({"set": "../../x"}, {"set": 5}, {"part": 0}, {"part": 4}, {"part": True},
                  {"parts": 1}, {"parts": 10 ** 9}, {"parts": "3"}):
        manifest = {"version": 2, "set": "a" * 16, "part": 1, "parts": 3, **claim}
        r = send(c, head, archive(manifest=manifest))
        assert r.status_code == 400, claim
    kept = [p for p in (config.RUNTIME_DIR / "backup-parts" / "in").rglob("*") if p.is_file()]
    assert kept == [] and content_rows() == ["Edited since"]


def test_parts_that_are_never_completed_are_not_kept_for_ever(stores, three):
    c, head, blobs = three
    send(c, head, blobs[0])
    folder = next((config.RUNTIME_DIR / "backup-parts" / "in").iterdir())
    backup.sweep(time.time() + 3600)
    assert folder.exists()
    backup.sweep(time.time() + 2 * 86400)
    assert not folder.exists()


def test_checking_a_part_says_which_one_it_is_and_what_the_whole_holds(stores, three):
    c, head, blobs = three
    r = send(c, head, blobs[1], "inspect").json()
    assert (r["manifest"]["part"], r["manifest"]["parts"]) == (2, 3)
    assert r["counts"]["media"] == 5
    assert not (config.RUNTIME_DIR / "backup-parts" / "in").exists() or \
        not list((config.RUNTIME_DIR / "backup-parts" / "in").iterdir())


# ---------------- handing them over ----------------

def test_the_old_single_download_still_answers_and_says_when_it_cannot(stores, small):
    c, head = signed_in()
    r = c.get("/api/admin/backup")
    assert r.status_code == 200 and zipfile.is_zipfile(io.BytesIO(r.content))
    for _ in range(3):
        add_picture(photo(450_000))
    r = c.get("/api/admin/backup")
    assert r.status_code == 409 and "2 files" in r.json()["detail"]


def test_a_backup_waits_a_while_for_its_download_and_no_longer(stores, small):
    c, head = signed_in()
    made = [make(c, head) for _ in range(3)]
    assert c.get(made[0]["parts"][0]["url"]).status_code == 404
    for one in made[1:]:
        assert c.get(one["parts"][0]["url"]).status_code == 200
    listed = c.get("/api/admin/operations").json()["backups"]
    assert [b["set"] for b in listed] == [made[2]["set"], made[1]["set"]]
    backup.sweep(time.time() + 86400)
    assert c.get(made[2]["parts"][0]["url"]).status_code == 404


def test_only_somebody_who_may_make_a_backup_can_have_one(stores, small):
    owner, head = signed_in()
    url = make(owner, head)["parts"][0]["url"]
    assert TestClient(app).get(url).status_code == 401
    assert TestClient(app).post("/api/admin/backup").status_code == 401
    editor, head2 = signed_in("editor")
    assert editor.get(url).status_code == 403
    assert editor.post("/api/admin/backup", headers=head2).status_code == 403
    assert owner.post("/api/admin/backup").status_code == 403            # no CSRF token
    folder = url.rsplit("/", 1)[0]
    for bad in ("0", "2", "99", "x", "..%2f..%2fadmin.db"):
        assert owner.get(f"{folder}/{bad}").status_code in (404, 422), bad
    assert owner.get("/api/admin/backup/%2e%2e/1").status_code in (404, 422)


def test_a_backup_that_could_not_be_restored_is_never_handed_over(stores, monkeypatch):
    monkeypatch.setattr(backup, "MAX_RESTORE_BYTES", 300)
    with pytest.raises(backup.BackupError):
        backup.create()
    assert not list((config.RUNTIME_DIR / "backup-parts").rglob("*.zip"))


def test_the_panel_offers_every_file_and_takes_several(stores):
    js = (config.BASE_DIR / "server" / "adminui" / "assets" / "app.js").read_text(encoding="utf-8")
    assert re.search(r'id="rs-file"[^>]*\bmultiple\b', js)
    assert 'href="/api/admin/backup"' not in js


def test_a_picture_uploaded_while_a_backup_starts_is_in_it_or_not_but_never_by_half(stores, monkeypatch):
    """The database is read as it was at one moment. A picture listed there
    has to be among the files, so they are looked for after that moment."""
    real = backup._one_moment

    @contextmanager
    def and_an_upload_just_before():
        media.ingest_library_image(PNG, "late.png", "", "test")
        with real() as db:
            yield db

    monkeypatch.setattr(backup, "_one_moment", and_an_upload_just_before)
    made = backup.create_set()
    assert made["missing"] == 0 and made["counts"]["media"] == 1
