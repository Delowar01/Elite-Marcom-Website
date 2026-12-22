"""What a restore does when the backup, the moment or the machine is wrong.

Three things are held here. A row goes back only if the panel could have saved
it. Two restores, or a restore and a save, never run into each other. And a
restore that is cut off, by a crash or a power cut, is finished or undone
before the website answers again: the last part is tested by killing a real
process at every step and starting again on what it left.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time

import pytest
from fastapi.testclient import TestClient

from server import adminauth as aa
from server import backup, catalogue_share as cs
from server import collections as co
from server import config, content, jobs, mailer, maintenance, media, rental_import
from server.main import app

from tests.backup_helpers import GLB, PDF, WEBP, _image, library_name, photo, put_shares
from tests.test_backup_restore import (SVG, archive, content_rows, seed_content,  # noqa: F401
                                       share_row, signed_in, stores)

PNG_BIG = _image("PNG", 160)
LIST = next(n for n in co.SCHEMAS if co.shipped_items(n))


def rows(table: str, columns: str) -> list[tuple]:
    return [tuple(r) for r in aa._connect().execute(f"SELECT {columns} FROM {table}")]


# ---------------- the rental inventory: absent is not empty ----------------

def test_an_inventory_that_was_emptied_comes_back_empty(stores):
    for item in content.rentals_load()[0]:
        content.rentals_delete_item(item["id"])
    assert content.rentals_load() == ([], "custom")
    blob, _ = backup.create()
    content.rentals_save_item({"id": "rent-chair", "name": "Chair", "category": "Seating"})
    assert backup.restore(blob, "test")["refused"] == 0
    assert content.rentals_load() == ([], "custom")
    assert TestClient(app).get("/api/rentals/products").json() == {"products": []}


def test_a_backup_that_says_nothing_about_the_inventory_leaves_it_alone(stores):
    content.rentals_save_item({"id": "rent-chair", "name": "Chair", "category": "Seating"})
    before = content.rentals_load()
    backup.restore(archive(content=[]), "test")
    assert content.rentals_load() == before
    backup.restore(archive(content=[], rentals=None), "test")
    assert content.rentals_load() == before


def test_an_inventory_nobody_can_read_does_not_empty_the_one_that_is_here(stores):
    before = content.rentals_load()
    info = backup.restore(archive(rentals=[{"id": "../x", "name": "A", "category": "B"}]), "test")
    assert info["refused"] == 1 and content.rentals_load() == before


# ---------------- a row the panel could not have saved ----------------

def item(**over) -> dict:
    values = co.shipped_items(LIST)[0]["values"]
    return {"collection": LIST, "item_id": "i1", "position": 0, "hidden": 0,
            "data": json.dumps(values), **over}


def field(kind: str) -> tuple[str, str]:
    return next((n, f["key"]) for n, s in co.SCHEMAS.items() for f in s["fields"]
                if f.get("type", "text") == kind and co.shipped_items(n))


def item_with(kind: str, value) -> dict:
    name, key = field(kind)
    values = {**co.shipped_items(name)[0]["values"], key: value}
    return item(collection=name, data=json.dumps(values))


PAGE = {"slug": "our-team", "label": "Our team", "title": "Our team"}
TEXT = {"page": "index", "key": "hero.title1", "lang": "en", "value": "Hello"}
JOB = {"id": "j0123456789", "slug": "event-manager", "status": "published", "sort_order": 1,
       "created_at": 1, "updated_at": 1, "published_at": 1,
       "data": json.dumps({"title": "Event Manager", "location": "Riyadh",
                           "description": "<p>Run events.</p>"})}
PICTURE = {"file": "0123456789abcdef.webp", "name": "a.webp", "mime": "image/webp", "bytes": 5}
HIDDEN = {"market": "ksa", "product_id": "100", "code": "A", "name": "Bottle"}

GOOD = {"collections": item(), "customPages": PAGE, "content": TEXT, "jobPosts": JOB,
        "media": PICTURE, "jasaniHidden": HIDDEN,
        "settings": {"key": "announce.text", "value": '"Hello"'}}
TABLE = {"collections": "collection_items", "customPages": "custom_pages", "content": "content",
         "jobPosts": "job_posts", "media": "media", "jasaniHidden": "jasani_hidden",
         "settings": "settings"}


@pytest.mark.parametrize("key", GOOD)
def test_a_good_row_goes_back(stores, key):
    assert backup.restore(archive(**{key: [GOOD[key]]}), "test")["refused"] == 0
    assert len([r for r in rows(TABLE[key], "*") if backup.MARKER not in r]) == 1


BAD = [
    ("collections", item(collection="nobody.knows")),
    ("collections", item(item_id="../x")),
    ("collections", item(item_id="")),
    ("collections", item(data="[1]")),
    ("collections", item(data="not json")),
    ("collections", item(data=json.dumps({"x": 1}))),                       # nothing required is there
    ("collections", item_with("image", "https://elsewhere.example/x.png")),
    ("collections", item_with("link", "javascript:alert(1)")),
    ("collections", item_with("text", "x" * 5000)),
    ("customPages", {**PAGE, "label": ""}),
    ("customPages", {**PAGE, "label": "x" * 61}),
    ("customPages", {**PAGE, "title": "x" * 201}),
    ("customPages", {**PAGE, "description": "x" * 301}),
    ("content", {**TEXT, "lang": "xx"}),
    ("content", {**TEXT, "page": "../x"}),
    ("content", {**TEXT, "key": "a b<c>"}),
    ("content", {**TEXT, "value": "x" * 4001}),
    ("jobPosts", {**JOB, "slug": "../x"}),
    ("jobPosts", {**JOB, "slug": "apply"}),
    ("jobPosts", {**JOB, "status": "live"}),
    ("jobPosts", {**JOB, "data": "{}"}),
    ("jobPosts", {**JOB, "data": json.dumps({**json.loads(JOB["data"]),
                                             "featuredImage": "https://elsewhere.example/x.png"})}),
    ("media", {**PICTURE, "mime": "text/html"}),
    ("media", {**PICTURE, "bytes": -1}),
    ("media", {**PICTURE, "width": "wide"}),
    ("jasaniHidden", {**HIDDEN, "market": "mars"}),
    ("jasaniHidden", {**HIDDEN, "product_id": ""}),
    ("settings", {"key": "nobody.knows", "value": "1"}),
    ("settings", {"key": "announce.link", "value": '"javascript:alert(1)"'}),
    ("settings", {"key": "announce.style", "value": '"loud"'}),
    ("settings", {"key": "analytics.ga4Id", "value": '"UA-1"'}),
    ("settings", {"key": "social.instagram", "value": '"http://x.example"'}),
    ("settings", {"key": "brand.tokens", "value": '{"orange": "red;}"}'}),
    ("settings", {"key": "brand.tokens", "value": '{"theme": "neon"}'}),
    ("settings", {"key": "hero.config", "value": '{"camz": 900}'}),
    ("settings", {"key": "email.fromEmail", "value": '"x@elsewhere.example"'}),
    ("settings", {"key": "email.websiteUrl", "value": '"javascript:x"'}),
    ("settings", {"key": "email.form.general_inquiry.buttonUrl", "value": '"javascript:x"'}),
    ("settings", {"key": "email.form.general_inquiry.internalOn", "value": '"yes"'}),
    ("settings", {"key": "email.form.nobody.heading", "value": '"x"'}),
    ("settings", {"key": "email.form.general_inquiry.nothing", "value": '"x"'}),
    ("settings", {"key": "jasani.hideZeroStock.mars", "value": "true"}),
    ("settings", {"key": "jasani.hideZeroStock.ksa", "value": '"yes"'}),
    ("settings", {"key": "site.languages", "value": '["en", "../x"]'}),
    ("settings", {"key": "backup.restoreId", "value": '"x"'}),
]


@pytest.mark.parametrize("key, row", BAD, ids=[f"{k}-{n}" for n, (k, _) in enumerate(BAD)])
def test_a_row_the_panel_could_not_have_saved_is_left_out(stores, key, row):
    info = backup.restore(archive(**{key: [row]}), "test")
    assert info["refused"] == 1
    assert [r for r in rows(TABLE[key], "*") if backup.MARKER not in r] == []


def test_two_rows_for_one_thing_are_one_row(stores):
    """Each of these used to stop the whole restore, or replace the first."""
    for key, row in GOOD.items():
        assert backup.restore(archive(**{key: [row, dict(row)]}), "test")["refused"] == 1, key
        assert len([r for r in rows(TABLE[key], "*") if backup.MARKER not in r]) == 1, key


def test_a_list_longer_than_the_panel_allows_is_cut_and_counted(stores):
    many = [item(item_id=f"i{n}", position=n) for n in range(co.MAX_ITEMS + 5)]
    assert backup.restore(archive(collections=many), "test")["refused"] == 5
    assert len(co.items(LIST)) == co.MAX_ITEMS


def test_text_in_a_list_or_a_vacancy_is_cleaned_like_typed_text(stores):
    job = {**json.loads(JOB["data"]), "description": '<p>Run <img src=x onerror=alert(1)>events.</p>'}
    backup.restore(archive(jobPosts=[{**JOB, "data": json.dumps(job)}]), "test")
    assert jobs.get(JOB["id"])["description"] == "<p>Run events.</p>"


def same(row: tuple) -> str:
    """A row with the JSON in its last column read: the order of its keys is
    how it was written, not what it says."""
    return json.dumps([*row[:-1], json.loads(row[-1])], sort_keys=True)


def test_everything_the_panel_can_save_comes_back_without_a_refusal(stores):
    """The other half of being strict: a check that refuses our own data is a
    backup that does not work."""
    for name in co.SCHEMAS:
        shipped = co.shipped_items(name)
        if 0 < len(shipped) < co.MAX_ITEMS:
            co.add_item(name, shipped[0]["values"], "test")
    c, head = signed_in()
    r = c.post("/api/admin/settings", headers=head, json={"values": {
        "announce.enabled": True, "announce.text": "Visit us", "announce.link": "/contact",
        "announce.linkLabel": "Book", "announce.style": "quiet", "announce.startsAt": 5,
        "announce.endsAt": 0, "analytics.enabled": True, "analytics.ga4Id": "G-ABCDEF1234",
        "analytics.retentionDays": 90, "notify.emails": ["a@b.co"], "site.languages": ["en", "ar"],
        "site.defaultLanguage": "en", "social.instagram": "https://www.instagram.com/x"}})
    assert r.status_code == 200, r.text
    mailer.save_general({k: mailer.general_settings()[k] for k in mailer.GENERAL_FIELDS})
    for form in mailer.FORMS:
        now = mailer.form_settings(form)
        mailer.save_form(form, {k: now[k] for k in mailer.FORM_FIELDS if k in now})
    media.save_brand_tokens({"orange": "#ff0000", "radius": 1.2, "motion": False, "theme": "light"})
    media.save_hero_config({"camz": 5})
    aa.setting_set("jasani.hideZeroStock.uae", False)
    backup.set_schedule(int(time.time()) + 3600, "test")
    jobs.all_jobs()                           # the shipped vacancies
    before = {t: rows(t, col) for t, col in (
        ("settings", "key, value"), ("collection_items", "collection, item_id, position, data"),
        ("job_posts", "id, slug, status, data"))}
    assert all(before.values())
    blob, manifest = backup.create()
    assert manifest["refused"] == 0
    with aa._lock:
        for table in before:
            aa._connect().execute(f"DELETE FROM {table}")
        aa._connect().commit()
    assert backup.restore(blob, "test")["refused"] == 0
    after = {t: rows(t, col) for t, col in (
        ("settings", "key, value"), ("collection_items", "collection, item_id, position, data"),
        ("job_posts", "id, slug, status, data"))}
    after["settings"] = [r for r in after["settings"] if r[0] != backup.MARKER]
    for table in before:
        assert sorted(map(same, after[table])) == sorted(map(same, before[table])), table


def test_an_old_schedule_does_not_publish_the_moment_it_is_restored(stores):
    """The screen says "review the pages, then publish"; a schedule that had
    run out by the time of the restore would have published within a minute."""
    backup.restore(archive(settings=[{"key": "publish.scheduledAt", "value": "1000"}]), "test")
    assert backup.get_schedule()["at"] == 0
    assert backup.run_due_publish() is None


@pytest.mark.parametrize("name, body", [
    ("media/0123456789abcdef.webp", b"<html>"),
    ("overrides/assets/a.png", b"<html>"),
    ("overrides/assets/a.jpg", WEBP),
    ("overrides/assets/a.glb", b"<html>"),
    ("catalogue-assets/" + "a" * 64 + ".webp", WEBP),        # not the picture that name means
    ("media/glb/1700000000-x.glb", b"<html>"),
    ("media/glb/../../x.glb", b"glTF"),
])
def test_a_file_that_is_not_what_its_name_says_is_left_out(stores, name, body):
    assert backup.restore(archive([(name, body)]), "test")["refused"] == 1
    assert not [p for p in (stores / "runtime").rglob("*")
                if p.is_file() and p.suffix in (".webp", ".png", ".jpg", ".glb")]


# ---------------- two at once ----------------

def test_a_second_restore_waits_its_turn_or_is_told_to_come_back(stores, monkeypatch):
    seed_content()
    monkeypatch.setattr(maintenance, "WAIT_S", 0.2)
    c, head = signed_in()
    before = content_rows()
    with maintenance.alone():
        r = c.post("/api/admin/backup/restore", headers=head, data={"confirm": "RESTORE"},
                   files={"file": ("b.zip", archive(content=[]), "application/zip")})
    assert r.status_code == 409 and "Nothing was changed" in r.json()["detail"]
    assert content_rows() == before


def test_restores_that_arrive_together_leave_one_backup_and_not_a_mixture(stores):
    """Each carries a row and a picture of its own; whichever is last has both.
    The others are told to come back, and do."""
    pictures = [photo(200_000) for _ in range(4)]
    name = "overrides/assets/shared.webp"
    blobs = [archive([(name, body)], content=[{**TEXT, "value": str(n)}])
             for n, body in enumerate(pictures)]
    backup.restore(blobs[0], "test")
    errors, told = [], []

    def go(blob):
        try:
            while True:
                try:
                    return backup.restore(blob, "test")
                except backup.BackupBusy:
                    told.append(1)
                    time.sleep(0.02)
        except Exception as exc:                      # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            if hasattr(aa._local, "conn"):
                aa._local.conn.close()
                del aa._local.conn

    threads = [threading.Thread(target=go, args=(b,)) for b in blobs * 2]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and told
    winner = int(content_rows()[0])
    assert (media.OVERRIDES_DIR / "assets" / "shared.webp").read_bytes() == pictures[winner]
    assert not list(config.RUNTIME_DIR.glob(".restoring-*"))


def test_nothing_is_saved_into_the_middle_of_a_restore(stores):
    c, head = signed_in()
    body = {"values": {"announce.text": "Saved"}}
    with maintenance.alone():
        r = c.post("/api/admin/settings", headers=head, json=body)
        assert r.status_code == 503 and "being restored" in r.json()["detail"]
        assert c.get("/api/admin/settings").status_code == 200         # reading goes on
        assert TestClient(app).get("/").status_code == 200
        assert backup.run_due_publish() is None
        assert cs.cleanup_due(force=True) is None
        with pytest.raises(backup.BackupError):
            backup.create()
    assert c.post("/api/admin/settings", headers=head, json=body).status_code == 200


def test_a_restore_waits_for_a_save_that_is_already_running(stores, monkeypatch):
    monkeypatch.setattr(maintenance, "WAIT_S", 5)
    order = []

    def save():
        with maintenance.writing():
            time.sleep(0.4)
            order.append("saved")

    t = threading.Thread(target=save)
    t.start()
    time.sleep(0.1)
    backup.restore(archive(content=[]), "test")
    order.append("restored")
    t.join()
    assert order == ["saved", "restored"]


def test_somebody_who_is_not_signed_in_cannot_hold_a_restore_up(stores, monkeypatch):
    """Whoever says "writing" makes a restore wait, so only an admin may."""
    seen = []
    real = maintenance.writing
    monkeypatch.setattr(maintenance, "writing", lambda: seen.append(1) or real())
    TestClient(app).post("/api/admin/settings", json={"values": {}})
    assert seen == []


def test_an_upload_that_stalls_does_not_hold_a_restore_up(stores):
    """Half a picture and then nothing: a laptop that went to sleep. Nothing
    is being saved until all of it is here."""
    import asyncio

    c, head = signed_in()
    cookie = "; ".join(f"{k}={v}" for k, v in c.cookies.items())
    headers = {"cookie": cookie, "host": "testserver", "content-length": "5000",
               "content-type": "application/json", "x-csrf": head["X-CSRF"]}
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": "/api/admin/settings", "raw_path": b"/api/admin/settings",
             "query_string": b"", "root_path": "", "client": ("testclient", 1),
             "server": ("testserver", 80),
             "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}

    async def go() -> list:
        gone, sent = asyncio.Event(), []
        first = [{"type": "http.request", "body": b'{"values": ', "more_body": True}]

        async def receive():
            if first:
                return first.pop()
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        request = asyncio.create_task(app(scope, receive, send))
        await asyncio.sleep(0.3)
        assert not request.done()
        with maintenance.alone(0):
            pass
        gone.set()
        await asyncio.wait_for(request, 5)            # and it ends without an error
        return sent

    assert all(m.get("status", 400) == 400 for m in asyncio.run(go()))


def test_the_website_does_not_wait_while_files_are_moved_or_read(stores, monkeypatch):
    """Counting a view of a catalogue takes the database's lock on the event
    loop, so whoever holds it for seconds stops every page of the site."""
    seen = []

    def free_during(owner, name):
        real = getattr(owner, name)

        def wrapped(*a, **k):
            seen.append((name, not aa._lock.locked()))
            return real(*a, **k)

        monkeypatch.setattr(owner, name, wrapped)

    put_shares([share_row(pdf_file="")])
    free_during(backup._Swap, "put")
    free_during(backup, "_sync")
    free_during(cs, "_loads")                     # reads and judges a whole catalogue
    blob, _ = backup.create()
    backup.restore(blob, "test")
    assert {name for name, _ in seen} == {"put", "_sync", "_loads"}
    assert [name for name, free in seen if not free] == []


@pytest.mark.parametrize("key,over", [
    ("media", {"bytes": 2 ** 70}), ("collections", {"position": -2 ** 70}),
    ("jobPosts", {"sort_order": 2 ** 63}), ("content", {"value": "half a \ud83d character"}),
    ("jasaniHidden", {"name": "\ud83d"}), ("customPages", {"title": "\ud83d"})])
def test_a_value_the_database_cannot_hold_is_noticed_before_a_file_is_moved(stores, monkeypatch, key, over):
    """The database would say so too, but the website has the new files by then."""
    moved = []
    monkeypatch.setattr(backup._Swap, "put", lambda self: moved.append(1))
    with pytest.raises(backup.BackupError, match="Nothing was changed"):
        backup.restore(archive([("media/" + library_name(WEBP), WEBP)], **{key: [{**GOOD[key], **over}]}), "test")
    assert moved == [] and not list(config.RUNTIME_DIR.glob(".restoring-*"))


CHAIRS = b"id,name,category\n" + b"".join(b"rent-c%d,Chair %d,Seating\n" % (n, n) for n in range(60))


def test_an_import_does_not_run_into_a_restore(stores):
    """It goes on after its request has been answered, a batch at a time, so
    a restore between two batches would leave half of each."""
    c, head = signed_in()

    def upload():
        return c.post("/api/admin/rentals/import/validate", headers=head,
                      data={"createCategories": "yes"}, files={"file": ("chairs.csv", CHAIRS, "text/csv")})

    before = content.rentals_load()
    with maintenance.alone():
        r = upload()                                  # it stores the pictures it finds
        assert r.status_code == 503 and "being restored" in r.json()["detail"]
    token = upload().json()["token"]
    by = "owner@elitemarcom.com"
    job = rental_import.get_job(token, by)
    with maintenance.alone():
        assert rental_import.start(job)
        rental_import.run_job(job)
    job = rental_import.job_public(rental_import.get_job(token, by))
    assert job["state"] == "done" and job["counts"]["created"] == 0
    assert "being restored" in job["failures"][-1]["message"]
    assert content.rentals_load() == before


def test_a_restore_waits_for_an_import_that_is_already_running(stores, monkeypatch):
    c, head = signed_in()
    token = c.post("/api/admin/rentals/import/validate", headers=head, data={"createCategories": "yes"},
                   files={"file": ("chairs.csv", CHAIRS, "text/csv")}).json()["token"]
    tried = []
    real = content._write_rentals

    def write(products):
        with pytest.raises(maintenance.Busy):
            with maintenance.alone(0):
                pass
        tried.append(1)
        real(products)

    monkeypatch.setattr(content, "_write_rentals", write)
    job = rental_import.get_job(token, "owner@elitemarcom.com")
    assert rental_import.start(job)
    rental_import.run_job(job)
    assert len(tried) == 3
    assert len([i for i in content.rentals_load()[0] if i["id"].startswith("rent-c")]) >= 60


def test_a_share_is_not_made_in_the_middle_of_a_restore(stores, monkeypatch):
    """Its pictures and its row are what a restore is replacing."""
    from server import catalogue as cat

    built = []

    async def build(job, rows, **kw):
        with pytest.raises(maintenance.Busy):
            with maintenance.alone(0):
                pass
        built.append(1)
        return {"id": 1}

    monkeypatch.setattr(cs, "_build", build)

    def share() -> dict:
        token = cat.start("x@y.z", "ksa", 0)
        cs.spawn(token, [])
        for _ in range(500):
            if cat._jobs[token]["state"] in ("done", "failed"):
                break
            time.sleep(0.01)
        return cat._jobs[token]

    with maintenance.alone():
        job = share()
    assert job["state"] == "failed" and "being restored" in job["error"] and built == []
    assert share()["state"] == "done" and built == [1]


def child(code: str, runtime, **popen):
    env = {**os.environ, "EM_RUNTIME_DIR": str(runtime), "PYTHONPATH": str(config.BASE_DIR)}
    return subprocess.Popen([sys.executable, "-c", textwrap.dedent(code)], env=env,
                            cwd=config.BASE_DIR, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, **popen)


def test_the_lock_holds_between_processes_and_dies_with_its_holder(stores):
    p = child("""
        import time
        from server import maintenance
        with maintenance.alone():
            print("held", flush=True)
            time.sleep(60)
    """, config.RUNTIME_DIR)
    try:
        assert p.stdout.readline().strip() == "held"
        with pytest.raises(maintenance.Busy):
            with maintenance.writing():
                pass
        with pytest.raises(maintenance.Busy):
            with maintenance.alone(0):
                pass
    finally:
        p.kill()
        p.wait()
    with maintenance.alone(5):
        pass


# ---------------- cut off ----------------

#: where the process dies: a name, and what is patched to die there
STEPS = {
    "while files are being staged": "die(backup._Swap, 'add', 2)",
    "before the plan is written down": "die(backup._Swap, 'ready', 1, before=True)",
    "just after the plan is written down": "die(backup._Swap, 'ready', 1)",
    "after the first file": "die(backup.os, 'replace', 1)",
    "between two files": "die(backup.os, 'replace', 2, before=True)",
    "after the last file": "die(backup._Swap, 'put', 1)",
    "after the database": "die(backup, '_after_commit', 1, before=True)",
}
KILLED = """
    import os, signal, sys
    from server import backup

    def die(owner, name, nth, before=False):
        real, calls = getattr(owner, name), []
        def wrapped(*a, **k):
            calls.append(1)
            last = len(calls) == nth
            if last and before:
                os.kill(os.getpid(), signal.SIGKILL)
            out = real(*a, **k)
            if last:
                os.kill(os.getpid(), signal.SIGKILL)
            return out
        setattr(owner, name, wrapped)

    STEP
    backup.restore(open(sys.stdin.readline().strip(), "rb").read(), "test")
    print("not killed", flush=True)
"""


def everything(root) -> dict:
    runtime = root / "runtime"
    files = {p.relative_to(runtime).as_posix(): p.read_bytes()
             for store in ("media", "overrides", "data", "catalogue-shares", "catalogue-assets")
             for p in sorted((runtime / store).rglob("*")) if p.is_file()}
    return {**files, "content": sorted(content_rows()),
            "shares": rows("catalogue_shares", "id, title")}


@pytest.mark.skipif(sys.platform == "win32", reason="kills with a POSIX signal")
@pytest.mark.parametrize("step", STEPS)
def test_a_restore_killed_part_way_is_finished_or_undone(stores, step):
    seed_content()
    replaced = WEBP + b""
    old, new = photo(5_000), photo(6_000)
    (media.OVERRIDES_DIR / "assets").mkdir(parents=True)
    (media.OVERRIDES_DIR / "assets" / "one.webp").write_bytes(old)
    (media.OVERRIDES_DIR / "assets" / "two.webp").write_bytes(old)
    put_shares([share_row(title="Before", pdf_file="")])
    content.rentals_save_item({"id": "rent-chair", "name": "Chair", "category": "Seating"})
    before = everything(stores)
    blob = archive([("overrides/assets/one.webp", new), ("overrides/assets/two.webp", new),
                    ("media/" + library_name(replaced), replaced),
                    ("catalogue-shares/share-7.pdf", PDF)],
                   content=[{**TEXT, "value": "Restored"}], rentals=[],
                   catalogueShares=[share_row(title="After")])
    path = stores / "b.zip"
    path.write_bytes(blob)
    p = child(KILLED.replace("STEP", STEPS[step]), config.RUNTIME_DIR, stdin=subprocess.PIPE)
    out, _ = p.communicate(f"{path}\n", timeout=60)
    assert p.returncode == -9, out

    if hasattr(aa._local, "conn"):
        del aa._local.conn
    cs.forget_all()
    # what a starting server does before it answers anybody
    asyncio.run(app.router.on_startup[0]())
    assert not list(config.RUNTIME_DIR.glob(".restoring-*"))
    now = everything(stores)
    if step == "after the database":
        assert now["content"] == ["Restored"] and now["shares"] == [(7, "After")]
        assert now["overrides/assets/one.webp"] == now["overrides/assets/two.webp"] == new
        assert json.loads(now["data/rental-inventory.json"]) == {"products": []}
        assert now["catalogue-shares/" + cs.pdf_name(share_row())] == PDF
    else:
        assert now == before
    # and the same backup goes in cleanly afterwards
    assert backup.restore(blob, "test")["refused"] == 0
    assert everything(stores)["content"] == ["Restored"]


def interrupted(monkeypatch, blob: bytes) -> None:
    """Leave a restore as a crash after its last file would."""
    class Crash(BaseException):
        pass

    def crash(*_):
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(backup._Swap, "settle", crash)
        real = backup._Swap.put
        m.setattr(backup._Swap, "put", lambda self: (real(self), crash()))
        with pytest.raises(Crash):
            backup.restore(blob, "test")


def test_an_undo_that_is_itself_cut_off_is_finished_the_next_time(stores, monkeypatch):
    seed_content()
    old, new = photo(5_000), photo(6_000)
    for name in ("one", "two", "three"):
        path = media.OVERRIDES_DIR / "assets" / f"{name}.webp"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(old)
    before = everything(stores)
    interrupted(monkeypatch, archive([(f"overrides/assets/{n}.webp", new)
                                      for n in ("one", "two", "three")]))
    assert everything(stores) != before
    calls, real = [], backup.os.replace

    def once(src, dst):
        calls.append(dst)
        if len(calls) == 2:
            raise OSError(5, "Input/output error")
        real(src, dst)

    with monkeypatch.context() as m:
        m.setattr(backup.os, "replace", once)
        backup.recover_interrupted()
    assert list(config.RUNTIME_DIR.glob(".restoring-*"))       # kept, because it is needed
    backup.recover_interrupted()
    assert everything(stores) == before
    assert not list(config.RUNTIME_DIR.glob(".restoring-*"))


def test_undoing_does_not_take_what_was_saved_since(stores, monkeypatch):
    """Another process of the server went on after the crash."""
    path = media.OVERRIDES_DIR / "assets" / "one.webp"
    path.parent.mkdir(parents=True)
    path.write_bytes(photo(5_000))
    interrupted(monkeypatch, archive([("overrides/assets/one.webp", photo(6_000)),
                                      ("overrides/assets/new.webp", photo(6_000))]))
    path.write_bytes(WEBP)
    backup.recover_interrupted()
    assert path.read_bytes() == WEBP
    assert not (path.parent / "new.webp").exists()


def test_a_restore_does_not_start_on_top_of_one_that_cannot_be_undone(stores, monkeypatch):
    path = media.OVERRIDES_DIR / "assets" / "one.webp"
    path.parent.mkdir(parents=True)
    path.write_bytes(photo(5_000))
    interrupted(monkeypatch, archive([("overrides/assets/one.webp", photo(6_000))]))

    def broken(*_):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(backup.os, "replace", broken)
    with pytest.raises(backup.BackupError, match="earlier restore"):
        backup.restore(archive(content=[]), "test")


def test_a_live_restore_is_not_mistaken_for_an_interrupted_one(stores):
    """A second process starting up while the first restores."""
    folder = config.RUNTIME_DIR / ".restoring-0123456789abcdef"
    folder.mkdir()
    with maintenance.alone():
        backup.recover_interrupted(0)
        assert folder.exists()
    backup.recover_interrupted()
    assert not folder.exists()


# ---------------- found while checking the above ----------------

def test_every_kind_of_file_the_panel_can_upload_goes_out_and_comes_back(stores):
    """Through the real uploaders, one of each: what they write is what a
    backup has to carry and a restore has to recognise."""
    source = PNG_BIG
    kinds = {}
    for a in media.site_assets():
        kinds.setdefault(a["ext"], a["path"])
    for ext, path in kinds.items():
        if ext != "glb":
            media.replace_site_asset(path, SVG if ext == "svg" else source, "test")
    for slot, cfg in media.IDENTITY_SLOTS.items():
        media.set_identity(slot, SVG if cfg["kind"] == "svg" else source, "test")
    model = media.glb_upload(GLB + b"\0" * 200, "Tower v2 (final).glb")
    media.glb_activate(model["file"])
    media.ingest_library_image(source, "photo.png", "A photo", "test")
    files = lambda: {p: p.read_bytes() for base in (media.MEDIA_DIR, media.OVERRIDES_DIR)  # noqa: E731
                     for p in base.rglob("*") if p.is_file()}
    before = files()
    assert len(before) >= len(kinds) + 3
    blob, info = backup.create()
    assert (info["refused"], info["missing"]) == (0, 0)
    for path in before:
        path.unlink()
    assert backup.restore(blob, "test")["refused"] == 0
    assert files() == before


def test_a_library_picture_whose_file_is_gone_is_reported_when_the_backup_is_made(stores):
    row = media.ingest_library_image(PNG_BIG, "photo.png", "", "test")
    (media.MEDIA_DIR / row["file"]).unlink()
    assert backup.create()[1]["missing"] == 1


def test_a_rental_item_is_held_to_the_rules_of_a_saved_one(stores):
    chair = {"id": "rent-chair", "name": "Chair", "category": "Seating", "tags": ["x" * 90],
             "image": "https://elsewhere.example/x.png", "images": ["//elsewhere.example/y.png"],
             "stockByMarket": {"ksa": -5, "uae": 3}, "surprise": 1}
    info = backup.restore(archive(rentals=[chair]), "test")
    assert info["refused"] == 1
    assert content.rentals_load()[0] == [content._clean_rental(chair)]
    assert "elsewhere" not in TestClient(app).get("/api/rentals/products").text


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_a_number_that_is_not_one_does_not_reach_a_page(stores, value):
    """Python reads these and no browser does: the answer fails, on a public
    address, long after the restore was reported as good."""
    raw = '{"products":[{"name":"Bottle","known":true,"qty":%s}],"stockAt":%s}' % (value, value)
    info = backup.restore(archive(catalogueShares=[share_row(snapshot=raw, pdf_file="")]), "test")
    assert info["refused"] == 1 and cs.listing() == []


def test_more_text_than_a_restore_will_hold_is_refused_both_ways(stores, monkeypatch):
    """Two hundred files of sixty megabytes of text would be read together."""
    seed_content()
    monkeypatch.setattr(backup, "DATA_PART_BYTES", 2_000)
    rows_ = [{**TEXT, "key": f"hero.k{n}", "value": "x" * 900} for n in range(9)]
    backup.restore(archive(content=rows_), "test")
    parts = backup.create_set()
    assert parts["parts"] > 2
    blobs = [backup.part_path(parts["set"], n).read_bytes() for n in range(1, parts["parts"] + 1)]
    monkeypatch.setattr(backup, "MAX_SET_DATA_BYTES", 5_000)
    with pytest.raises(backup.BackupError, match="too large"):
        [backup.restore(b, "test") for b in blobs]
    with pytest.raises(backup.BackupError, match="too large"):
        backup.create_set()


def test_a_backup_is_not_started_on_a_disk_it_would_fill(stores, monkeypatch):
    """The website writes to the same disk."""
    full = shutil.disk_usage(".")._replace(free=1_000_000)
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _: full)
    with pytest.raises(backup.BackupError, match="not enough room"):
        backup.create()
    assert not list((config.RUNTIME_DIR / "backup-parts").rglob("*.zip"))
