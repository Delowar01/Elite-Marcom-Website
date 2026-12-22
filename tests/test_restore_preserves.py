"""What a restore does with a list the backup does not have.

There are three cases and each has one answer. A list that is **there**
replaces what is on the server, and one that is there and empty empties it,
because somebody emptied it before the backup was made. A list that is
**not there** says nothing: the backup is older than that part of the panel,
and what is on the server stays exactly as it is. And the four lists every
backup ever made has had, back to the first version, cannot be missing from a
real one: without them it is refused, and nothing has been touched.

The restore used to delete six tables whatever the backup said about them, so
an old backup quietly took away everything that had been added since.
"""
from __future__ import annotations

import io
import json
import os
import re
import zipfile

import pytest
from fastapi.testclient import TestClient

from server import adminauth as aa
from server import backup, catalogue_share as cs
from server import config, content, jobs, media
from server.main import app

from tests.backup_helpers import PDF, WEBP, asset_name
from tests.test_backup_restore import (SVG, TOKEN, archive, share_row, signed_in,  # noqa: F401
                                       stores)
from tests.test_backup_sets import send
from tests.test_restore_safety import HIDDEN, JOB, PAGE, PICTURE, TEXT, item, item_with

SHARE = share_row(pdf_file="", pdf_bytes=0, allow_pdf=0,
                  snapshot=json.dumps({"title": "Summer gifts", "products": [{"name": "Bottle"}]}))
CHAIR = {"id": "rent-chair", "name": "Chair", "category": "Seating"}


def design(colour: str) -> str:
    return json.dumps({"elements": {"main": {"styles": {"base": {"color": colour}}}}})


#: one of everything, as the server has it before each restore
HERE = {
    "content": [TEXT, {**TEXT, "page": PAGE["slug"], "value": "About the team"}],
    "designs": [{"page": "index", "doc": design("#112233")},
                {"page": PAGE["slug"], "doc": design("#445566")}],
    "settings": [{"key": "announce.text", "value": '"Hello"'}],
    "media": [PICTURE],
    "collections": [item()],
    "customPages": [PAGE],
    "jobPosts": [JOB],
    "jobSlugs": [{"slug": "events-lead", "job_id": JOB["id"], "moved_at": 5}],
    "jasaniHidden": [HIDDEN],
    "rentals": [CHAIR],
    "catalogueShares": [SHARE],
    "catalogueAssets": [{"url_key": "a" * 64, "hash": "b" * 64, "bytes": 5, "fetched_at": 1,
                         "last_used_at": 1}],
}
MANDATORY = ("content", "designs", "settings", "media")
OPTIONAL = tuple(k for k in HERE if k not in MANDATORY)
TABLE = {"content": "content", "designs": "designs", "settings": "settings", "media": "media",
         "collections": "collection_items", "customPages": "custom_pages", "jobPosts": "job_posts",
         "jobSlugs": "job_slugs", "jasaniHidden": "jasani_hidden",
         "catalogueShares": "catalogue_shares", "catalogueAssets": "catalogue_assets"}
EMPTY = {key: [] for key in HERE}


def now_here() -> dict[str, list]:
    """Everything a restore can replace, list by list, as a backup names them."""
    jobs.all_jobs()
    found = {key: [tuple(r) for r in aa._connect().execute(f"SELECT * FROM {table}")]
             for key, table in TABLE.items()}
    found["settings"] = [r for r in found["settings"] if r[0] != backup.MARKER]
    found["rentals"] = content.rentals_load()[0]
    return found


def on_disk(root) -> dict:
    """The files too, except the database and what a restore works in."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ".db" not in p.name and "backup-parts" not in p.parts}


@pytest.fixture
def full(stores):
    assert backup.restore(archive(**HERE), "before")["refused"] == 0
    before = now_here()
    assert all(before.values()), "one of everything"
    return before


def in_files(*parts: dict) -> list[bytes]:
    """One backup in as many files as there are arguments."""
    return [archive(manifest={"version": 2, "set": "ab" * 8, "part": n, "parts": len(parts)},
                    bare=True, **data) for n, data in enumerate(parts, start=1)]


# ---------------- not there: left alone ----------------

@pytest.mark.parametrize("said", ["absent", "null"])
@pytest.mark.parametrize("key", OPTIONAL)
def test_a_list_the_backup_does_not_have_is_left_as_it_is(full, key, said):
    data = {k: v for k, v in EMPTY.items() if k != key}
    info = backup.restore(archive(**data, **({key: None} if said == "null" else {})), "test")
    after = now_here()
    assert after[key] == full[key]
    assert info["refused"] == 0 and info["untouched"] == [key]


@pytest.mark.parametrize("key", [k for k in OPTIONAL if k != "customPages"])
def test_and_only_that_list_is(full, key):
    """Leaving one alone is no reason to leave another."""
    backup.restore(archive(**{k: v for k, v in EMPTY.items() if k != key}), "test")
    assert [k for k, v in now_here().items() if v] == [k for k in HERE if k in ("settings", key)]


def test_a_backup_with_only_what_every_backup_has_keeps_all_the_rest(full):
    info = backup.restore(archive(**{k: [] for k in MANDATORY}), "test")
    after = now_here()
    assert {k: after[k] for k in OPTIONAL} == {k: full[k] for k in OPTIONAL}
    assert info["untouched"] == list(OPTIONAL)


def test_a_page_the_backup_does_not_know_keeps_its_words_and_its_design(full):
    """The page is a row in one table and what is on it is in two others.
    Keeping the row alone would leave an empty page at a live address."""
    data = {k: v for k, v in EMPTY.items() if k != "customPages"}
    backup.restore(archive(**{**data, "content": [{**TEXT, "value": "From the backup"}]}), "test")
    after = now_here()
    assert after["customPages"] == full["customPages"]
    assert sorted((r[0], r[3]) for r in after["content"]) == [
        ("index", "From the backup"), (PAGE["slug"], "About the team")]
    assert [r[0] for r in after["designs"]] == [PAGE["slug"]]


def test_what_the_backup_says_about_such_a_page_wins(full):
    data = {k: v for k, v in EMPTY.items() if k != "customPages"}
    said = {**TEXT, "page": PAGE["slug"], "value": "From the backup"}
    doc = {"page": PAGE["slug"], "doc": design("#778899")}
    assert backup.restore(archive(**{**data, "content": [said], "designs": [doc]}),
                          "test")["refused"] == 0
    after = now_here()
    assert [r[3] for r in after["content"]] == ["From the backup"]
    assert "#778899" in after["designs"][0][1] and len(after["designs"]) == 1


def test_a_shared_link_goes_on_answering(full):
    backup.restore(archive(**{k: [] for k in MANDATORY}), "test")
    answer = TestClient(app).get(f"/catalogue/{TOKEN}/index.json")
    assert answer.status_code == 200 and answer.json()["items"][0]["name"] == "Bottle"


@pytest.fixture
def with_files(stores):
    """A client's catalogue with a photograph and a document of its own."""
    share = share_row(snapshot=json.dumps({"title": "Summer gifts", "products": [
        {"name": "Bottle", "img": [asset_name(WEBP)[:-5]]}]}))
    blob = archive([("catalogue-shares/share-7.pdf", PDF),
                    ("catalogue-assets/" + asset_name(WEBP), WEBP)], catalogueShares=[share])
    assert backup.restore(blob, "before")["refused"] == 0
    assert answers() == ALL_THERE
    return share


def answers() -> tuple:
    c = TestClient(app)
    page = c.get(f"/catalogue/{TOKEN}/index.json")
    return (page.status_code == 200 and page.json()["allowPdf"],
            c.get(f"/catalogue/{TOKEN}/i/{asset_name(WEBP)}").content == WEBP,
            c.get(f"/catalogue/{TOKEN}/pdf").content == PDF)


ALL_THERE = (True, True, True)


def test_and_so_do_its_pictures_and_its_document(with_files):
    backup.restore(archive(bare=True, **{k: [] for k in MANDATORY}), "test")
    cs.cleanup(grace=0)
    assert answers() == ALL_THERE


@pytest.mark.parametrize("name", [cs.pdf_name, cs._numbered_name])
def test_a_document_the_backup_had_no_room_for_is_not_taken_from_the_client(with_files, name):
    """The version before this one left a document out when its backup got too
    large, and wrote the share down as having none. The document is here."""
    row = aa._connect().execute("SELECT * FROM catalogue_shares").fetchone()
    os.replace(cs.pdf_path(row), cs.pdf_dir() / name(row))      # an older server's name for it
    aa._connect().execute("UPDATE catalogue_shares SET pdf_file=?", (name(row),))
    aa._connect().commit()
    left_out = {**with_files, "pdf_file": "", "pdf_bytes": 0}
    assert backup.restore(archive(catalogueShares=[left_out]), "test")["refused"] == 0
    assert answers() == ALL_THERE
    assert cs.listing()[0]["pdfBytes"] == len(PDF)


@pytest.mark.parametrize("over", [{"token_hash": cs.hash_token("another client")}, {"id": 8},
                                  {"allow_pdf": 0}, {"expires_at": 5}, {"revoked_at": 5}])
def test_only_the_same_live_link_keeps_the_document_that_is_here(with_files, over):
    left_out = {**with_files, "pdf_file": "", "pdf_bytes": 0, **over}
    backup.restore(archive(catalogueShares=[left_out]), "test")
    assert not cs.listing()[0]["pdfBytes"] and not list(cs.pdf_dir().glob("*.pdf"))


SHOWN = "/media/" + PICTURE["file"]


@pytest.mark.parametrize("key,row", [
    ("jobPosts", {**JOB, "data": json.dumps({**json.loads(JOB["data"]), "featuredImage": SHOWN})}),
    ("rentals", {**CHAIR, "image": SHOWN}),
    ("collections", item_with("image", SHOWN)),
    ("customPages", PAGE)])
def test_what_is_left_alone_keeps_its_picture_in_the_library(stores, key, row):
    """Every backup lists the library, and not everything that shows a picture
    from it. The file stays either way: without its row nobody could find it,
    describe it or delete it, and the page would forget its size."""
    media.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    (media.MEDIA_DIR / PICTURE["file"]).write_bytes(WEBP)
    other = {**PICTURE, "file": "f" * 16 + ".webp"}
    (media.MEDIA_DIR / other["file"]).write_bytes(WEBP)
    words = [{**TEXT, "page": PAGE["slug"], "key": "seo.ogImage", "value": SHOWN}]
    backup.restore(archive(**{key: [row]}, media=[{**PICTURE, "alt": "Our stand"}, other],
                           content=words if key == "customPages" else []), "before")
    backup.restore(archive(bare=True, **{k: [] for k in MANDATORY}), "test")
    assert [(m["file"], m["alt"]) for m in media.library_list()] == [(PICTURE["file"], "Our stand")]


@pytest.mark.parametrize("where", ["design", "setting", "no file"])
def test_and_so_does_one_that_a_design_or_a_setting_left_alone_shows(stores, where):
    media.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    if where != "no file":
        (media.MEDIA_DIR / PICTURE["file"]).write_bytes(WEBP)
    look = json.dumps({"elements": {"main": {"styles": {"base": {"background-image": SHOWN}}}}})
    backup.restore(archive(customPages=[PAGE], media=[PICTURE], designs=[] if where == "setting" else [
        {"page": PAGE["slug"], "doc": look}]), "before")
    if where == "setting":
        aa.setting_set("brand.picture", SHOWN)
    backup.restore(archive(bare=True, **{k: [] for k in MANDATORY}), "test")
    assert [m["file"] for m in media.library_list()] == ([] if where == "no file" else [PICTURE["file"]])


def test_a_picture_nothing_shows_any_more_is_not_kept(full):
    """The backup has every list, so it knows about every picture."""
    (media.MEDIA_DIR / PICTURE["file"]).parent.mkdir(parents=True, exist_ok=True)
    (media.MEDIA_DIR / PICTURE["file"]).write_bytes(WEBP)
    backup.restore(archive(**EMPTY), "test")
    assert media.library_list() == []


def test_an_old_address_of_a_vacancy_goes_on_leading_to_it(full):
    """The vacancies are in the backup and the list of moved addresses is not."""
    data = {**EMPTY, "jobPosts": [JOB]}
    del data["jobSlugs"]
    backup.restore(archive(**data), "test")
    assert jobs.resolve_slug("events-lead")[0]["slug"] == JOB["slug"]


def test_moved_addresses_without_vacancies_are_checked_against_the_ones_here(full):
    data = {k: v for k, v in EMPTY.items() if k != "jobPosts"}
    info = backup.restore(archive(**{**data, "jobSlugs": [
        {"slug": "older-name", "job_id": JOB["id"], "moved_at": 1},
        {"slug": "nobody", "job_id": "j9999999999", "moved_at": 1},
        {"slug": JOB["slug"], "job_id": JOB["id"], "moved_at": 1}]}), "test")
    assert [r[0] for r in now_here()["jobSlugs"]] == ["older-name"]
    assert info["refused"] == 2


# ---------------- there and empty: emptied ----------------

@pytest.mark.parametrize("key", [k for k in HERE if k != "settings"])
def test_a_list_that_is_there_and_empty_empties_it(full, key):
    info = backup.restore(archive(**{**HERE, key: []}), "test")
    after = now_here()
    assert after[key] == [] and info["untouched"] == []


def test_no_vacancies_stays_no_vacancies(stores):
    """The three roles that shipped with the website are put there once. They
    used to come back, published, whenever the list was empty."""
    assert len(jobs.all_jobs()) == 3
    for job in jobs.all_jobs():
        jobs.delete(job["id"])
    assert jobs.all_jobs() == [] == jobs.public_jobs()
    blob, info = backup.create()
    assert info["counts"]["jobPosts"] == 0
    backup.restore(archive(**{**EMPTY, "jobPosts": [JOB]}), "test")
    assert len(jobs.all_jobs()) == 1
    backup.restore(blob, "test")
    assert jobs.all_jobs() == [] == jobs.public_jobs()


def test_settings_are_put_back_one_by_one(full):
    """A setting has a name and a value, and a backup speaks for the ones it
    names: one it does not know may be newer than it is."""
    backup.restore(archive(**EMPTY), "test")
    assert now_here()["settings"] == full["settings"]
    backup.restore(archive(**{**EMPTY, "settings": [{"key": "announce.link", "value": '"/contact"'}]}),
                   "test")
    assert aa.setting_get("announce.text") == "Hello"
    assert aa.setting_get("announce.link") == "/contact"


# ---------------- what no backup can be without ----------------

@pytest.mark.parametrize("said", ["absent", "null"])
@pytest.mark.parametrize("key", MANDATORY)
def test_a_backup_without_a_list_every_backup_has_is_refused_whole(full, stores, key, said):
    files = on_disk(stores)
    data = {k: v for k, v in EMPTY.items() if k != key}
    blob = archive([("overrides/assets/logo.svg", SVG), ("media/" + PICTURE["file"], WEBP)],
                   bare=True, **data, **({key: None} if said == "null" else {}))
    for judge in (lambda: backup.restore(blob, "test"), lambda: backup.inspect(blob)):
        with pytest.raises(backup.BackupError, match="incomplete.*Nothing was changed"):
            judge()
    assert now_here() == full
    assert on_disk(stores) == files
    assert not list(config.RUNTIME_DIR.glob(".restoring-*"))


def test_an_empty_object_is_not_a_backup(full, stores):
    with pytest.raises(backup.BackupError, match="incomplete"):
        backup.restore(archive(bare=True), "test")
    assert now_here() == full


# ---------------- the same in several files ----------------

@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_the_files_of_one_backup_are_judged_together(full, order):
    """A list may be in any of them, and one that is in none is not there."""
    files = in_files({"content": [], "designs": [], "jobPosts": []},
                     {"settings": [], "media": [], "collections": []})
    info = [backup.restore(files[n], "test") for n in order][-1]
    after = now_here()
    assert [k for k in OPTIONAL if after[k] != full[k]] == ["collections", "jobPosts"]
    assert info["untouched"] == [k for k in OPTIONAL if k not in ("collections", "jobPosts")]


def test_a_backup_in_several_files_without_a_mandatory_list_is_refused(full, stores):
    files = in_files({"content": [], "designs": [], "jobPosts": []}, {"settings": []})
    assert backup.inspect(files[1])["counts"]["settings"] == 0      # one file cannot tell
    assert backup.restore(files[0], "test")["waiting"]
    with pytest.raises(backup.BackupError, match="incomplete"):
        backup.restore(files[1], "test")
    assert now_here() == full
    # and it does not go on taking up the disk: no other file can complete it
    assert not list((config.RUNTIME_DIR / "backup-parts").rglob("*.zip"))


# ---------------- every backup this panel ever made ----------------

#: the lists each version of `backup.create` wrote, from the history of the file
FIRST = ("content", "designs", "settings", "media", "rentals", "publishes")
VERSIONS = {
    "2026-08-12 d980f5a": FIRST,
    "2026-08-13 d4d56db": (*FIRST, "customPages"),
    "2026-08-14 8a3202b": (*FIRST, "customPages", "jasaniHidden"),
    "2026-08-15 fc7231b": (*FIRST, "customPages", "jasaniHidden", "collections"),
    "2026-10-09 73fec46": (*FIRST, "customPages", "jasaniHidden", "collections", "catalogueShares",
                           "catalogueAssets"),
    "2026-12-22 83a76eb": (*FIRST, "customPages", "jasaniHidden", "collections", "catalogueShares",
                           "catalogueAssets", "jobPosts", "jobSlugs"),
}


@pytest.mark.parametrize("made_by", VERSIONS)
def test_a_backup_from_any_version_restores_and_takes_nothing_it_does_not_know(full, made_by):
    lists = VERSIONS[made_by]
    info = backup.restore(archive(**{k: [] for k in lists}), "test")
    after = now_here()
    kept = [k for k in OPTIONAL if k not in lists]
    assert [k for k in OPTIONAL if after[k]] == kept == info["untouched"]
    assert {k: after[k] for k in kept} == {k: full[k] for k in kept}


def test_this_version_writes_every_list_even_an_empty_one(stores):
    """Or a backup of an empty list would be read as one that says nothing."""
    with zipfile.ZipFile(io.BytesIO(backup.create()[0])) as z:
        data = json.loads(z.read("data.json"))
    assert sorted(k for k in data if k != "publishes") == sorted(HERE)
    assert all(isinstance(v, list) for v in data.values())


# ---------------- and the admin is told ----------------

def test_the_panel_says_what_was_left_alone_before_and_after(full):
    c, head = signed_in()
    blob = archive(**{k: [] for k in MANDATORY}, rentals=[])
    names = ["section items", "pages made in the panel", "vacancies", "old vacancy addresses",
             "hidden gift items", "shared catalogues", "the catalogue picture list"]
    assert send(c, head, blob, "inspect").json()["leftAlone"] == names
    assert send(c, head, blob).json()["leftAlone"] == names
    entry = next(e for e in aa.audit_list(limit=20) if e["action"] == "backup.restored")
    assert json.loads(entry["detail"])["untouched"] == [k for k in OPTIONAL if k != "rentals"]


@pytest.mark.parametrize("said,shown", [({"assets": 2, "pdfs": 1}, [2, 1]), ({"assets": "<b>"}, [0, 0]),
                                        ([5], [0, 0]), (None, [0, 0])])
def test_the_panel_says_what_an_older_backup_had_no_room_for(stores, said, shown):
    """Its manifest does, and nobody could see it."""
    c, head = signed_in()
    blob = archive(manifest={"version": 1, "catalogueSharesTrimmed": said})
    for route in ("inspect", "restore"):
        assert send(c, head, blob, route).json()["leftOut"] == {"photographs": shown[0], "documents": shown[1]}


def test_a_list_that_is_there_twice_is_not_guessed_at(full):
    """Is it the one with everything, or the empty one after it?"""
    lists = json.dumps(HERE)[:-1] + ', "jobPosts": []}'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", '{"version": 1}')
        z.writestr("data.json", lists)
    with pytest.raises(backup.BackupError, match="Nothing was changed"):
        backup.restore(buf.getvalue(), "test")
    assert now_here() == full


def test_the_panel_says_it_before_and_after_and_goes_on_saying_it():
    """The note at the bottom is gone after a few seconds."""
    js = (config.BASE_DIR / "server" / "adminui" / "assets" / "app.js").read_text(encoding="utf-8")
    assert '" media files." + esc(notInIt(r2.data))' in js, "on Check file"
    assert re.search(r'restored = "Backup from ".*?notInIt\(r2\.data\);', js, re.S), "after a restore"
    assert """(restored ? '<p class="admin-inline-note">' + esc(restored)""" in js, "and it is shown"
