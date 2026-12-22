"""Bulk import for rental items.

The importer is only allowed to be a faster way of doing what the Add Rental
Item form already does, so these tests care about two things: that a
spreadsheet ends up as exactly the item the form would have saved, and that
an untrusted file cannot talk the server into anything — a path out of a ZIP,
a request to a private address, a formula in a downloaded report.
"""
from __future__ import annotations

import asyncio
import csv
import gc
import io
import os
import re
import subprocess
import sys
import threading
import time
import tracemalloc
import zipfile

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageFile

from server import adminauth as aa
from server import backup, config, content, maintenance, media
from server import rental_import as ri
from server.main import app

client = TestClient(app)

#: the signed-in owner's 2FA secret, so a test may sign out and back in
TOTP: dict[str, str] = {}


def sign_in() -> None:
    r = client.post("/api/admin/login", json={"email": "owner@elitemarcom.com",
                                              "password": "correct-horse-battery"}).json()
    client.post("/api/admin/2fa/verify",
                json={"pending": r["pending"],
                      "code": aa._totp_at(TOTP["secret"], int(time.time() // 30))})


@pytest.fixture(scope="module", autouse=True)
def admin(tmp_path_factory):
    """An isolated admin database, media store and rental file for this module."""
    runtime = tmp_path_factory.mktemp("rental-import")
    # the admin connection is cached per thread, and the import runs on a
    # worker thread — so the cache has to be dropped, not just the path
    # swapped, or the two threads open two different databases
    old_db = aa._DB_PATH
    aa._DB_PATH = runtime / "admin.db"
    if hasattr(aa._local, "conn"):
        del aa._local.conn
    old_media = (media.MEDIA_DIR, media.OVERRIDES_DIR)
    old_rentals = content.RENTAL_RUNTIME
    media.MEDIA_DIR = runtime / "media"
    media.OVERRIDES_DIR = runtime / "overrides"
    content.RENTAL_RUNTIME = runtime / "data" / "rental-inventory.json"
    client.post("/api/admin/bootstrap", json={"email": "owner@elitemarcom.com", "name": "Owner",
                                              "password": "correct-horse-battery",
                                              "setupCode": ""})
    r = client.post("/api/admin/login", json={"email": "owner@elitemarcom.com",
                                              "password": "correct-horse-battery"}).json()
    TOTP["secret"] = r["secret"]
    client.post("/api/admin/2fa/verify", json={"pending": r["pending"],
                                               "code": aa._totp_at(r["secret"],
                                                                   int(time.time() // 30))})
    yield
    client.post("/api/admin/logout", headers=csrf())
    media.MEDIA_DIR, media.OVERRIDES_DIR = old_media
    content.RENTAL_RUNTIME = old_rentals
    aa._DB_PATH = old_db
    if hasattr(aa._local, "conn"):
        del aa._local.conn


def csrf():
    return {"X-CSRF": client.get("/api/admin/me").json()["csrf"]}


# ---------------- helpers ----------------

def png_bytes(color="red", size=(80, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def sheet_csv(rows: list[dict], columns: list[str] | None = None) -> bytes:
    cols = columns or ri.COLUMN_NAMES
    out = [",".join(cols)]
    for row in rows:
        out.append(",".join('"' + str(row.get(c, "")).replace('"', '""') + '"' for c in cols))
    return ("\r\n".join(out)).encode("utf-8")


def sheet_xlsx(rows: list[dict]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Items"
    ws.append(ri.COLUMN_NAMES)
    for row in rows:
        ws.append([row.get(c, "") for c in ri.COLUMN_NAMES])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def images_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def validate(sheet: bytes, name="items.csv", zip_bytes: bytes | None = None, **options):
    files = {"file": (name, sheet, "text/csv")}
    if zip_bytes is not None:
        files["images"] = ("images.zip", zip_bytes, "application/zip")
    data = {"onDuplicate": options.get("onDuplicate", "skip"),
            "imageMode": options.get("imageMode", "append"),
            "createCategories": options.get("createCategories", "no")}
    return client.post("/api/admin/rentals/import/validate", files=files, data=data,
                       headers=csrf())


def run_import(token: str) -> dict:
    res = client.post("/api/admin/rentals/import/run", json={"token": token}, headers=csrf())
    assert res.status_code == 200, res.text
    for _ in range(200):
        job = client.get("/api/admin/rentals/import/status",
                         params={"token": token}).json()["job"]
        if job["state"] == "done":
            return job
        time.sleep(0.05)
    raise AssertionError("import did not finish")


def rentals() -> dict[str, dict]:
    return {p["id"]: p for p in client.get("/api/admin/rentals").json()["products"]}


def a_category() -> str:
    return sorted(ri._existing_categories(content.rentals_load()[0]))[0]


def base_row(**over) -> dict:
    row = {"id": "rent-test-1", "name": "Test Item", "category": a_category()}
    row.update(over)
    return row


# ---------------- the template ----------------

def test_the_template_is_built_from_the_rental_item_itself():
    """A column here that the item does not have is a column an admin fills in
    for nothing, so the template is generated rather than typed out."""
    res = client.get("/api/admin/rentals/import/template", params={"format": "xlsx"})
    assert res.status_code == 200
    assert "spreadsheetml" in res.headers["content-type"]
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(res.content))
    assert wb.sheetnames == ["Items", "Instructions"]
    header = [c.value for c in next(wb["Items"].iter_rows(max_row=1))]
    assert header == ri.COLUMN_NAMES
    assert "id" in header and "name" in header and "category" in header
    assert "image_1" in header and "image_5" in header
    # one example row, and the instructions name the categories that exist
    assert wb["Items"].max_row == 2
    notes = "\n".join(str(c.value or "") for row in wb["Instructions"].iter_rows()
                      for c in row)
    assert a_category() in notes and "image_1" in notes and ri.CLEAR_TOKEN in notes

    csv_res = client.get("/api/admin/rentals/import/template", params={"format": "csv"})
    assert csv_res.status_code == 200 and b"id,code,name,category" in csv_res.content


def test_the_template_round_trips_through_the_parser():
    for fmt, name in (("xlsx", "t.xlsx"), ("csv", "t.csv")):
        body = client.get("/api/admin/rentals/import/template",
                          params={"format": fmt}).content
        rows = ri.parse_sheet(body, name)
        assert len(rows) == 1, fmt
        assert rows[0]["id"] == "rent-led-wall-3x2", fmt


# ---------------- valid imports ----------------

def test_a_csv_row_becomes_exactly_the_item_the_form_would_have_saved():
    row = base_row(id="rent-csv-1", code="EM-R-900", name="CSV Chair",
                   description="A chair.", specifications="Steel frame|Stackable",
                   search_tags="chair, seating", stock_ksa="7", stock_uae="3",
                   featured="yes")
    r = validate(sheet_csv([row])).json()
    assert r["summary"]["create"] == 1 and r["summary"]["errors"] == 0
    job = run_import(r["token"])
    assert job["counts"] == {"created": 1, "updated": 0, "skipped": 0, "failed": 0}
    item = rentals()["rent-csv-1"]
    assert item["name"] == "CSV Chair" and item["code"] == "EM-R-900"
    assert item["specs"] == ["Steel frame", "Stackable"]
    assert item["tags"] == ["chair", "seating"]
    assert item["stockByMarket"] == {"ksa": 7, "uae": 3}
    assert item["featured"] is True
    # the same dict the single-item cleaner produces, field for field
    assert item == content._clean_rental(item)


def test_an_xlsx_row_imports_the_same_way():
    r = validate(sheet_xlsx([base_row(id="rent-xlsx-1", name="XLSX Table")]),
                 name="items.xlsx").json()
    assert r["summary"]["create"] == 1
    run_import(r["token"])
    assert rentals()["rent-xlsx-1"]["name"] == "XLSX Table"


def test_a_mixed_sheet_imports_the_good_rows_and_reports_the_bad_ones():
    rows = [base_row(id="rent-mix-ok", name="Fine"),
            base_row(id="NOT A SLUG", name="Bad id"),
            base_row(id="rent-mix-nocat", name="Bad category", category="Nonexistent Cat"),
            base_row(id="rent-mix-ok2", name="Also fine")]
    r = validate(sheet_csv(rows)).json()
    assert r["summary"]["create"] == 2 and r["summary"]["errors"] == 2
    job = run_import(r["token"])
    assert job["counts"]["created"] == 2 and job["counts"]["failed"] == 2
    got = rentals()
    assert "rent-mix-ok" in got and "rent-mix-ok2" in got and "rent-mix-nocat" not in got


def test_the_result_counts_add_up_to_the_rows_that_were_offered():
    rows = [base_row(id="rent-count-1"), base_row(id="rent-count-2"),
            base_row(id="rent-count-bad", category="Missing Cat")]
    job = run_import(validate(sheet_csv(rows)).json()["token"])
    c = job["counts"]
    assert c["created"] + c["updated"] + c["skipped"] + c["failed"] == len(rows)


# ---------------- images ----------------

def test_images_arrive_from_a_zip_in_order_with_the_first_as_the_card_image():
    z = images_zip({"photos/chair-1.png": png_bytes("red"),
                    "photos/chair-2.png": png_bytes("green"),
                    "photos/chair-3.png": png_bytes("blue")})
    row = base_row(id="rent-zip-1", name="Zipped Chair", image_1="chair-1.png",
                   image_2="chair-2.png", image_3="chair-3.png")
    r = validate(sheet_csv([row]), zip_bytes=z).json()
    assert r["hasZip"] is True and r["rows"][0]["images"] == 3
    run_import(r["token"])
    item = rentals()["rent-zip-1"]
    assert len(item["images"]) == 3
    assert all(p.startswith("/media/") and p.endswith(".webp") for p in item["images"])
    assert item["image"] == item["images"][0], "image_1 is the card image"
    # stored through the library, so they are real rows a person can find again
    files = {m["file"] for m in media.library_list()}
    assert all(p[len("/media/"):] in files for p in item["images"])


def test_a_missing_zip_image_is_an_error_on_that_row_only():
    z = images_zip({"there.png": png_bytes()})
    rows = [base_row(id="rent-zip-ok", image_1="there.png"),
            base_row(id="rent-zip-miss", image_1="absent.png")]
    r = validate(sheet_csv(rows), zip_bytes=z).json()
    verdicts = {x["id"]: x for x in r["rows"]}
    assert verdicts["rent-zip-ok"]["action"] == "create"
    assert verdicts["rent-zip-miss"]["action"] == "error"
    assert "not in the images ZIP" in verdicts["rent-zip-miss"]["errors"][0]["message"]


def test_an_invalid_image_is_refused_by_the_media_validator():
    z = images_zip({"fake.png": b"not an image at all, just bytes"})
    r = validate(sheet_csv([base_row(id="rent-badimg", image_1="fake.png")]),
                 zip_bytes=z).json()
    assert r["rows"][0]["action"] == "error"
    assert r["summary"]["create"] == 0


def test_the_same_picture_named_twice_is_stored_once():
    same = png_bytes("purple", (120, 90))
    z = images_zip({"a.png": same, "b.png": same})
    before = len(media.library_list())
    r = validate(sheet_csv([base_row(id="rent-dedupe", image_1="a.png", image_2="b.png")]),
                 zip_bytes=z).json()
    run_import(r["token"])
    item = rentals()["rent-dedupe"]
    # identical bytes are one library file, so the item holds it once
    assert len(item["images"]) == 1
    assert len(media.library_list()) == before + 1


def test_an_existing_site_path_may_be_reused_and_a_made_up_one_may_not():
    ok = validate(sheet_csv([base_row(id="rent-path-ok",
                                      image_1="/assets/services/led-display.webp")])).json()
    assert ok["rows"][0]["action"] == "create"
    bad = validate(sheet_csv([base_row(id="rent-path-bad",
                                       image_1="/media/does-not-exist.webp")])).json()
    assert bad["rows"][0]["action"] == "error"


def test_an_image_url_is_downloaded_rather_than_hotlinked(monkeypatch):
    captured = {}

    def fake_fetch(url):
        captured["url"] = url
        return png_bytes("orange")

    monkeypatch.setattr(ri, "fetch_image_url", fake_fetch)
    r = validate(sheet_csv([base_row(id="rent-url-1",
                                     image_1="https://cdn.example.com/chair.jpg")])).json()
    assert captured["url"] == "https://cdn.example.com/chair.jpg"
    run_import(r["token"])
    stored = rentals()["rent-url-1"]["images"][0]
    assert stored.startswith("/media/") and "example.com" not in stored


def test_a_broken_image_link_is_an_error_not_a_silent_skip(monkeypatch):
    def boom(url):
        raise ri.ImportError_("That image link answered 404.")

    monkeypatch.setattr(ri, "fetch_image_url", boom)
    r = validate(sheet_csv([base_row(id="rent-url-bad",
                                     image_1="https://cdn.example.com/gone.jpg")])).json()
    assert r["rows"][0]["action"] == "error"
    assert "404" in r["rows"][0]["errors"][0]["message"]


# ---------------- duplicates ----------------

def test_an_existing_item_is_skipped_by_default():
    first = base_row(id="rent-dup-1", name="Original Name")
    run_import(validate(sheet_csv([first])).json()["token"])
    again = base_row(id="rent-dup-1", name="Changed Name")
    r = validate(sheet_csv([again])).json()
    assert r["summary"]["duplicates"] == 1 and r["summary"]["skip"] == 1
    job = run_import(r["token"])
    assert job["counts"]["skipped"] == 1 and job["counts"]["created"] == 0
    assert rentals()["rent-dup-1"]["name"] == "Original Name", "nothing overwritten by default"


def test_update_existing_changes_only_the_columns_that_were_filled_in():
    start = base_row(id="rent-dup-2", name="Keep Me", code="EM-KEEP",
                     description="Original description.", stock_ksa="5")
    run_import(validate(sheet_csv([start])).json()["token"])
    # a sheet with only the name filled in
    thin = {"id": "rent-dup-2", "name": "New Name"}
    r = validate(sheet_csv([thin]), onDuplicate="update").json()
    assert r["summary"]["update"] == 1
    run_import(r["token"])
    item = rentals()["rent-dup-2"]
    assert item["name"] == "New Name"
    assert item["code"] == "EM-KEEP", "a blank cell must not erase a value"
    assert item["description"] == "Original description."
    assert item["stockByMarket"]["ksa"] == 5


def test_a_field_is_only_emptied_when_the_sheet_asks_for_it():
    run_import(validate(sheet_csv([base_row(id="rent-clear-1", code="EM-GONE",
                                            description="Bye.")])).json()["token"])
    r = validate(sheet_csv([{"id": "rent-clear-1", "code": ri.CLEAR_TOKEN}]),
                 onDuplicate="update").json()
    run_import(r["token"])
    item = rentals()["rent-clear-1"]
    assert item["code"] == "" and item["description"] == "Bye."


def test_duplicate_rows_inside_one_sheet_are_caught_before_anything_is_written():
    rows = [base_row(id="rent-same", name="First"), base_row(id="rent-same", name="Second")]
    r = validate(sheet_csv(rows)).json()
    assert r["summary"]["create"] == 1 and r["summary"]["errors"] == 1
    assert "row" in r["rows"][1]["errors"][0]["message"]


def test_a_code_already_in_use_is_a_warning_not_a_block():
    run_import(validate(sheet_csv([base_row(id="rent-code-a",
                                            code="EM-SHARED")])).json()["token"])
    r = validate(sheet_csv([base_row(id="rent-code-b", code="EM-SHARED")])).json()
    assert r["rows"][0]["action"] == "create"
    assert any(w["field"] == "code" for w in r["rows"][0]["warnings"])


# ---------------- images on update ----------------

def test_updating_keeps_the_existing_pictures_and_adds_the_new_one_by_default():
    z1 = images_zip({"one.png": png_bytes("red")})
    run_import(validate(sheet_csv([base_row(id="rent-img-merge", image_1="one.png")]),
                        zip_bytes=z1).json()["token"])
    before = rentals()["rent-img-merge"]["images"]
    assert len(before) == 1
    z2 = images_zip({"two.png": png_bytes("green")})
    r = validate(sheet_csv([{"id": "rent-img-merge", "image_1": "two.png"}]),
                 zip_bytes=z2, onDuplicate="update").json()
    run_import(r["token"])
    after = rentals()["rent-img-merge"]["images"]
    assert len(after) == 2 and after[0] == before[0], "the card image stays put"


def test_replace_images_swaps_the_gallery_when_that_is_asked_for():
    z1 = images_zip({"old.png": png_bytes("red")})
    run_import(validate(sheet_csv([base_row(id="rent-img-replace", image_1="old.png")]),
                        zip_bytes=z1).json()["token"])
    old = rentals()["rent-img-replace"]["images"]
    z2 = images_zip({"new.png": png_bytes("blue")})
    r = validate(sheet_csv([{"id": "rent-img-replace", "image_1": "new.png"}]),
                 zip_bytes=z2, onDuplicate="update", imageMode="replace").json()
    run_import(r["token"])
    after = rentals()["rent-img-replace"]["images"]
    assert len(after) == 1 and after[0] != old[0]
    # the picture that was dropped is still in the library — nothing is deleted
    assert old[0][len("/media/"):] in {m["file"] for m in media.library_list()}


# ---------------- categories ----------------

def test_a_category_that_exists_is_mapped_and_an_unknown_one_stops_the_row():
    ok = validate(sheet_csv([base_row(id="rent-cat-ok")])).json()
    assert ok["rows"][0]["action"] == "create"
    bad = validate(sheet_csv([base_row(id="rent-cat-bad",
                                       category="Banquet FurnitureX")])).json()
    assert bad["rows"][0]["action"] == "error"
    assert 'does not exist' in bad["rows"][0]["errors"][0]["message"]


def test_a_new_category_is_only_created_when_the_admin_asks_for_it():
    r = validate(sheet_csv([base_row(id="rent-cat-new", category="Staging & Rigging")]),
                 createCategories="yes").json()
    assert r["rows"][0]["action"] == "create"
    assert any(w["field"] == "category" for w in r["rows"][0]["warnings"])
    run_import(r["token"])
    assert rentals()["rent-cat-new"]["category"] == "Staging & Rigging"
    # ...and now it counts as an existing category for the next import
    nxt = validate(sheet_csv([base_row(id="rent-cat-new2",
                                       category="Staging & Rigging")])).json()
    assert nxt["rows"][0]["action"] == "create"


# ---------------- field validation ----------------

@pytest.mark.parametrize("field,value,word", [
    ("stock_ksa", "many", "whole number"),
    ("stock_ksa", "-4", "between 0 and 100000"),
    ("stock_uae", "999999999", "between 0 and 100000"),
    ("featured", "maybe", "yes or no"),
])
def test_a_bad_value_names_its_own_column(field, value, word):
    r = validate(sheet_csv([base_row(id="rent-bad-value", **{field: value})])).json()
    row = r["rows"][0]
    assert row["action"] == "error"
    assert row["errors"][0]["field"] == field
    assert word in row["errors"][0]["message"]


def test_a_missing_required_field_is_reported_rather_than_guessed():
    r = validate(sheet_csv([{"id": "rent-noname", "category": a_category()}])).json()
    assert r["rows"][0]["action"] == "error"
    assert {e["field"] for e in r["rows"][0]["errors"]} == {"name"}


def test_html_in_a_cell_never_reaches_the_stored_item():
    """A spreadsheet cell is text. The public pages escape what they render, so
    a stored tag was never executable — but it would have shown as literal
    markup on the rental card, and a supplier's sheet is the least trustworthy
    input the panel takes."""
    row = base_row(id="rent-html", name="<script>alert(1)</script>Chair",
                   description="<img src=x onerror=alert(1)>Sturdy.")
    r = validate(sheet_csv([row])).json()
    assert any(w["message"] == "formatting or HTML removed" for w in r["rows"][0]["warnings"]), \
        "the preview says the cell was changed"
    run_import(r["token"])
    item = rentals()["rent-html"]
    assert "<script>" not in item["name"] and "<" not in item["description"]
    assert item["description"] == "Sturdy."
    public = client.get("/api/rentals/products").text
    assert "<script>" not in public and "onerror=" not in public
    assert item == content._clean_rental(item), "still exactly what the form would store"


def test_a_description_that_merely_contains_an_angle_bracket_keeps_its_wording():
    row = base_row(id="rent-angle", name='55" LED display',
                   description="Fits spaces < 3m wide & over 1m deep.")
    run_import(validate(sheet_csv([row])).json()["token"])
    item = rentals()["rent-angle"]
    assert item["name"] == '55" LED display'
    assert item["description"] == "Fits spaces < 3m wide & over 1m deep."


def test_an_over_long_value_is_trimmed_and_the_preview_says_so():
    r = validate(sheet_csv([base_row(id="rent-long", name="N" * 400)])).json()
    row = r["rows"][0]
    assert row["action"] == "create"
    assert any(w["field"] == "name" for w in row["warnings"]), "normalisation is shown"
    run_import(r["token"])
    assert len(rentals()["rent-long"]["name"]) == 160


def test_an_unknown_column_is_ignored_with_a_warning():
    sheet = sheet_csv([{"id": "rent-extra", "name": "Extra", "category": a_category(),
                        "colour": "blue"}],
                      columns=["id", "name", "category", "colour"])
    r = validate(sheet).json()
    assert r["rows"][0]["action"] == "create"
    assert any("colour" in w["field"] for w in r["rows"][0]["warnings"])


# ---------------- malformed files ----------------

def test_a_malformed_workbook_is_refused_with_a_readable_message():
    res = validate(b"PK\x03\x04 this is not really a workbook", name="broken.xlsx")
    assert res.status_code == 400
    assert "workbook" in res.json()["detail"].lower()


def test_a_file_with_no_header_row_is_refused():
    assert validate(b"", name="empty.csv").status_code == 400
    assert validate(b"\n\n\n", name="blank.csv").status_code == 400


def test_an_unsupported_file_type_is_refused():
    res = validate(b"%PDF-1.4 ...", name="catalogue.pdf")
    assert res.status_code == 400 and ".xlsx" in res.json()["detail"]


def test_a_sheet_longer_than_the_ceiling_is_refused():
    rows = [base_row(id=f"rent-many-{i}") for i in range(ri.MAX_ROWS + 5)]
    res = validate(sheet_csv(rows))
    assert res.status_code == 400 and "rows" in res.json()["detail"]


def test_an_oversized_spreadsheet_is_refused_before_it_is_parsed():
    with pytest.raises(ri.ImportError_):
        ri.parse_sheet(b"x" * (ri.MAX_SHEET_BYTES + 1), "big.csv")


# ---------------- ZIP safety ----------------

def test_a_zip_entry_can_only_ever_name_a_file_inside_the_archive():
    """Traversal is not "detected", it is impossible: an entry is addressed by
    its own name with every directory part removed, and nothing is written to
    disk at all."""
    z = images_zip({"../../../etc/passwd.png": png_bytes("red"),
                    "/absolute/root.png": png_bytes("green"),
                    "..\\..\\windows\\win.png": png_bytes("blue")})
    zi = ri.ZipImages(z)
    assert zi.names() == {"passwd.png", "root.png", "win.png"}
    assert zi.read("passwd.png").startswith(b"\x89PNG")
    with pytest.raises(ri.ImportError_):
        zi.read("../../../etc/passwd")


def test_an_executable_inside_the_zip_is_never_offered_to_a_row():
    z = images_zip({"ok.png": png_bytes(), "payload.sh": b"#!/bin/sh\nrm -rf /",
                    "macro.exe": b"MZ\x90\x00", "notes.txt": b"hello"})
    zi = ri.ZipImages(z)
    assert zi.names() == {"ok.png"}
    r = validate(sheet_csv([base_row(id="rent-exe", image_1="payload.sh")]),
                 zip_bytes=z).json()
    assert r["rows"][0]["action"] == "error"


def test_a_zip_bomb_is_refused():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("huge.png", b"\0" * (40 * 1024 * 1024))
    with pytest.raises(ri.ImportError_):
        ri.ZipImages(buf.getvalue())


def test_something_that_is_not_a_zip_is_refused():
    res = validate(sheet_csv([base_row()]), zip_bytes=b"definitely not a zip")
    assert res.status_code == 400 and "ZIP" in res.json()["detail"]


# ---------------- SSRF ----------------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x.png", "https://localhost/x.png",
    "http://169.254.169.254/latest/meta-data/x.png",
    "http://10.0.0.5/x.png", "https://192.168.1.10/x.png", "http://[::1]/x.png",
])
def test_an_image_url_may_not_reach_a_private_address(url):
    with pytest.raises(ri.ImportError_):
        ri.fetch_image_url(url)


@pytest.mark.parametrize("url", ["ftp://example.com/a.png", "file:///etc/passwd",
                                 "gopher://example.com/a", "not a url at all"])
def test_only_web_addresses_are_accepted(url):
    with pytest.raises(ri.ImportError_):
        ri.fetch_image_url(url)


def test_a_redirect_is_refused_rather_than_followed(monkeypatch):
    """A permitted host that redirects is the usual way into a private
    network, so the importer stops at the first hop."""
    class FakeResponse:
        status_code = 302
        headers = {"location": "http://169.254.169.254/"}

        def iter_bytes(self):
            return iter(())

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeClient:
        def __init__(self, **kw):
            assert kw.get("follow_redirects") is False, "redirects must stay off"
            assert kw.get("trust_env") is False, "no proxy inheritance"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, method, url):
            return FakeResponse()

    import httpx

    monkeypatch.setattr(ri, "_public_ip", lambda host: None)
    monkeypatch.setattr(httpx, "Client", FakeClient)
    with pytest.raises(ri.ImportError_) as exc:
        ri.fetch_image_url("https://cdn.example.com/a.png")
    assert "redirect" in str(exc.value)


# ---------------- formula injection ----------------

def test_a_downloaded_report_cannot_carry_a_formula_into_excel():
    assert ri.csv_safe("=cmd|'/c calc'!A1").startswith("'=")
    assert ri.csv_safe("+1+1").startswith("'+")
    assert ri.csv_safe("@SUM(A1)").startswith("'@")
    assert ri.csv_safe("-2+3") .startswith("'-")
    assert ri.csv_safe("Black Chair") == "Black Chair"
    report = ri.error_report_csv([{"row": 3, "id": "=HYPERLINK(1)", "name": "x",
                                   "field": "id", "message": "bad"}])
    assert b",'=HYPERLINK(1)," in report


def test_the_template_example_row_is_not_executable():
    body = client.get("/api/admin/rentals/import/template", params={"format": "csv"}).content
    for line in body.decode("utf-8-sig").splitlines():
        for cell in line.split(","):
            assert not cell.startswith("="), line


# ---------------- the error report ----------------

def test_the_error_report_names_the_row_the_item_the_field_and_the_reason():
    rows = [base_row(id="rent-report-ok"),
            base_row(id="rent-report-bad", name="Round Table",
                     category="Banquet FurnitureX")]
    token = validate(sheet_csv(rows)).json()["token"]
    run_import(token)
    res = client.get("/api/admin/rentals/import/errors", params={"token": token})
    assert res.status_code == 200
    body = res.content.decode("utf-8-sig")
    assert "row,id,name,field,problem" in body
    assert "rent-report-bad" in body and "Round Table" in body
    assert "category" in body and "Banquet FurnitureX" in body
    assert "attachment" in res.headers["content-disposition"]


# ---------------- history and audit ----------------

def test_an_import_is_recorded_in_the_history_and_in_the_audit_log():
    before = client.get("/api/admin/rentals/import/history").json()["imports"]
    token = validate(sheet_csv([base_row(id="rent-hist-1")]), name="my-items.csv").json()["token"]
    run_import(token)
    entries = client.get("/api/admin/rentals/import/history").json()["imports"]
    # newest first, and the listing is capped rather than unbounded
    assert entries and (not before or entries[0]["id"] > before[0]["id"])
    assert len(entries) <= 20
    latest = entries[0]
    assert latest["filename"] == "my-items.csv"
    assert latest["user_email"] == "owner@elitemarcom.com"
    assert latest["created"] == 1 and latest["total"] == 1 and latest["ts"] > 0
    actions = {a["action"] for a in aa.audit_list(40)}
    assert {"rental.import.validated", "rental.import.started"} <= actions


def test_an_old_import_can_still_hand_over_its_error_report():
    token = validate(sheet_csv([base_row(id="rent-hist-bad",
                                         category="No Such Cat")])).json()["token"]
    run_import(token)
    entry = client.get("/api/admin/rentals/import/history").json()["imports"][0]
    assert entry["failed"] == 1
    res = client.get("/api/admin/rentals/import/errors", params={"entry": entry["id"]})
    assert res.status_code == 200 and b"No Such Cat" in res.content


def test_a_staged_upload_does_not_outlive_its_welcome():
    token = validate(sheet_csv([base_row(id="rent-stale")])).json()["token"]
    job = ri.get_job(token, "owner@elitemarcom.com")
    assert job is not None
    job["created"] -= ri.STAGE_TTL_S + 5
    assert ri.get_job(token, "owner@elitemarcom.com") is None, "the staged copy is dropped"
    assert client.post("/api/admin/rentals/import/run", json={"token": token},
                       headers=csrf()).status_code == 404


def test_the_same_import_cannot_be_run_twice_by_a_double_click():
    token = validate(sheet_csv([base_row(id="rent-twice")])).json()["token"]
    run_import(token)
    created_once = rentals()["rent-twice"]
    again = client.post("/api/admin/rentals/import/run", json={"token": token},
                        headers=csrf())
    assert again.status_code == 200 and again.json()["started"] is False
    assert rentals()["rent-twice"] == created_once
    begun = aa._connect().execute("SELECT COUNT(*) FROM audit WHERE action='rental.import.started' AND "
                                  "id > (SELECT MAX(id) FROM audit WHERE action='rental.import.validated')")
    assert begun.fetchone()[0] == 1


# ---------------- what a check leaves behind ----------------

OWNER = "owner@elitemarcom.com"
MB = 1024 * 1024


def heavy_zip(mb: int = 12) -> bytes:
    """An archive as a photographer sends it: one picture a row asks for, and a lot beside it."""
    return images_zip({"chair.png": png_bytes(), "others.jpg": os.urandom(mb * MB)})


def test_a_check_does_not_keep_the_archive():
    """Its pictures are in the library before the preview is shown and nothing
    reads it again, but it stayed in memory for half an hour: the same 84 MB
    checked seven times ended the server."""
    archive, sheet = heavy_zip(), sheet_csv([base_row(id="rent-heavy", image_1="chair.png")])
    for _ in range(2):
        assert validate(sheet, zip_bytes=archive).json()["summary"]["images"] == 1
    gc.collect()
    tracemalloc.start()
    try:
        for _ in range(3):
            d = validate(sheet, zip_bytes=archive).json()
        gc.collect()
        assert tracemalloc.get_traced_memory()[0] < 4 * MB
    finally:
        tracemalloc.stop()
    assert d["hasZip"] and d["zipImages"] == ["chair.png", "others.jpg"]
    run_import(d["token"])
    picture = rentals()["rent-heavy"]["images"][0]
    assert client.get(picture["src"] if isinstance(picture, dict) else picture).status_code == 200


def test_nor_is_it_in_memory_while_it_is_checked(tmp_path):
    path = tmp_path / "images.zip"
    path.write_bytes(heavy_zip())
    with path.open("rb") as fh:
        tracemalloc.start()
        try:
            assert ri.ZipImages(fh).read("chair.png") == png_bytes()
            assert tracemalloc.get_traced_memory()[1] < 2 * MB
        finally:
            tracemalloc.stop()


def test_an_archive_of_half_a_million_names_is_refused_before_they_are_read():
    """46 MB of nothing but names, and 600 MB to find out how many there are."""
    archive = images_zip({f"{n:06d}.png": b"" for n in range(60_000)})
    tracemalloc.start()
    try:
        with pytest.raises(ri.ImportError_, match="more than 4000 files"):
            ri.ZipImages(archive)
        assert tracemalloc.get_traced_memory()[1] < 6 * MB
    finally:
        tracemalloc.stop()


def test_an_archive_over_the_limit_is_refused(monkeypatch):
    archive = heavy_zip(1)
    monkeypatch.setattr(ri, "MAX_ZIP_BYTES", len(archive))
    assert ri.ZipImages(archive).names()
    monkeypatch.setattr(ri, "MAX_ZIP_BYTES", len(archive) - 1)
    with pytest.raises(ri.ImportError_, match="96 MB or smaller"):
        ri.ZipImages(archive)


def test_as_many_pictures_as_there_may_be_are_all_offered():
    """With the long names a camera and three folders give them."""
    names = [f"{'Riyadh showroom ' * 6}/2026-12/{'chair ' * 12}{n:04d}.jpg" for n in range(ri.MAX_ZIP_ENTRIES)]
    assert len(ri.ZipImages(images_zip(dict.fromkeys(names, b""))).names()) == ri.MAX_ZIP_ENTRIES
    with pytest.raises(ri.ImportError_, match="names are too long"):     # and not that there are more of them
        ri.ZipImages(images_zip({"x" * 600 + name: b"" for name in names}))


def test_a_large_photograph_that_is_not_compressed_is_read_whole():
    photo, buf = os.urandom(14 * MB), io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("a.jpg", photo)
    assert ri.ZipImages(buf.getvalue()).read("a.jpg") == photo


def test_a_sheet_that_is_too_large_is_not_read_to_the_end(monkeypatch):
    """The upload may be 110 MB, the sheet 12."""
    from starlette.datastructures import UploadFile

    taken, read = [], UploadFile.read

    async def counted(self, size=-1):
        data = await read(self, size)
        taken.append(len(data))
        return data

    monkeypatch.setattr(UploadFile, "read", counted)
    monkeypatch.setattr(ri, "MAX_SHEET_BYTES", 1000)
    res = validate(b"id,name,category\n" + b"x" * 3 * MB)
    assert res.status_code == 400 and "12 MB" in res.json()["detail"]
    assert max(taken) <= 1001


MAIN = b'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def a_workbook(sheet: bytes = b"", strings: bytes = b"", styles: bytes = b"", more: dict | None = None,
               says: bytes = b"") -> bytes:
    """The template with its rows, its shared texts or its styles written by hand."""
    parts = zipfile.ZipFile(io.BytesIO(ri.template_xlsx(["Seating"])))
    parts = {name: parts.read(name) for name in parts.namelist()} | (more or {})
    if sheet:
        parts["xl/worksheets/sheet1.xml"] = b"<worksheet %s>%s<sheetData>%s</sheetData></worksheet>" % (MAIN, says, sheet)
    if strings:
        parts["xl/sharedStrings.xml"] = b"<sst %s>%s</sst>" % (MAIN, strings)
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(b"</Types>", (
            b'<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-'
            b'officedocument.spreadsheetml.sharedStrings+xml"/></Types>'))
    parts["xl/styles.xml"] = parts["xl/styles.xml"].replace(b"</styleSheet>", styles + b"</styleSheet>")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        [z.writestr(name, body) for name, body in parts.items()]
    return out.getvalue()


def hostile(kind: str) -> bytes:
    """6 to 700 KB each. One sheet named 50,000 times took hours, and the others all the memory there is."""
    book = zipfile.ZipFile(io.BytesIO(a_workbook())).read("xl/workbook.xml")
    return a_workbook(**{
        "styles": lambda: dict(styles=b"<a/>" * 600_000),
        "attributes": lambda: dict(styles=b"<a " + b" ".join(b"a%x=''" % n for n in range(900_000)) + b"/>"),
        "one row": lambda: dict(sheet=b"<row>" + b"<c/>" * 1_000_000 + b"</row>"),
        "begins like a picture": lambda: dict(more={"xl/theme/theme1.xml": b"\x89PNG\r\n\x1a\n" + bytes(300 * MB)}),
        "styles that call themselves a sheet": lambda: dict(more={"xl/styles.xml": (
            b"<worksheet %s><cellXfs>" % MAIN + b"<xf/>" * 600_000 + b"</cellXfs></worksheet>")}),
        "names of 2,000 letters": lambda: dict(
            sheet=b"<row>" + b"".join(b'<c t="inlineStr"><is><t>%d%s</t></is></c>' % (n, b"a" * 2000) for n in range(250))
            + b"</row>" + (b"<row>" + b"<c><v>1</v></c>" * 250 + b"</row>") * 2000),
        "one sheet named 50,000 times": lambda: dict(sheet=b"<row><c><v>1</v></c></row>" * 500, more={
            "xl/workbook.xml": re.sub(rb"(<sheet [^>]*/>)", rb"\1" * 25_000, book)}),
    }[kind]())


@pytest.mark.parametrize("kind", ["styles", "attributes", "one row", "begins like a picture",
                                  "styles that call themselves a sheet", "names of 2,000 letters", "one sheet named 50,000 times"])
def test_a_workbook_cannot_take_more_than_its_own_process_may(tmp_path, kind):
    """There is always one more way to make openpyxl take everything: three
    rounds of rules for what a workbook may hold were each got round. So it
    is read by a process that is given so much memory and time and no more."""
    (tmp_path / "a.xlsx").write_bytes(hostile(kind))
    code = """if True:
        import re, resource, sys, time
        from server import rental_import as ri

        def peak():
            return int(re.search(r"VmHWM:\\s+(\\d+)", open("/proc/self/status").read())[1]) // 1024

        data, ri.SHEET_MAX_S = open(sys.argv[1], "rb").read(), 8
        was, began = peak(), time.monotonic()
        try:
            said = str(len(ri.parse_sheet(data, "a.xlsx")))
        except ri.ImportError_ as exc:
            said = str(exc)
        print(peak() - was, resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024,
              int(time.monotonic() - began), said)
    """
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "a.xlsx")], cwd=config.BASE_DIR,
                          capture_output=True, text=True, timeout=40,
                          env={**os.environ, "EM_RUNTIME_DIR": str(tmp_path / "rt")})
    here, there, seconds, said = done.stdout.split(" ", 3)
    assert int(here) < (60 if said == "2000\n" else 20) and int(there) < 230 and int(seconds) < 12, done.stdout
    assert "holds too much" in said or said in ("1\n", "2000\n"), "refused, or read within the limits"


def test_the_name_of_a_column_is_not_repeated_at_any_length():
    """The preview names four columns it does not know in every row: of
    100,000 letters each that was 800 MB, out of a CSV of 400 KB."""
    names = [f"{c}{'x' * 5000}" for c in "abcd"]
    rows = [{**base_row(id=f"rent-long-{n}"), **dict.fromkeys(names, "1")} for n in range(50)]
    res = validate(sheet_csv(rows, columns=[*rows[0]]))
    assert res.json()["summary"]["create"] == 50 and "not recognised" in res.text
    assert len(res.content) < 50_000


def test_nor_can_what_is_read_fill_the_disk(tmp_path):
    code = """if True:
        import os
        from server import rental_import as ri
        ri.MAX_SHEET_BYTES = 100_000
        ri._workbook_rows = lambda data: [{"_row": 1, "a": "x" * 1000}] * 10_000
        os._exit(ri._reader())
    """
    with open(tmp_path / "out", "wb") as out:
        done = subprocess.run([sys.executable, "-c", code], cwd=config.BASE_DIR, input=b"", stdout=out,
                              stderr=subprocess.DEVNULL, timeout=40)
    with open("/dev/full", "wb") as out:             # and that is not the workbook's fault
        assert subprocess.run([sys.executable, "-c", code], cwd=config.BASE_DIR, input=b"", stdout=out,
                              stderr=subprocess.DEVNULL, timeout=40).returncode not in (0, ri._REFUSED, ri._TOO_MUCH)
    assert done.returncode == ri._TOO_MUCH and 0 < (tmp_path / "out").stat().st_size <= 1_300_000


def test_a_workbook_that_cannot_be_read_at_all_says_so(monkeypatch):
    with pytest.raises(ri.ImportError_, match="could not be opened as an Excel workbook"):
        ri.parse_sheet(a_workbook(more={"xl/workbook.xml": b"<a"}), "a.xlsx")
    assert ri.parse_sheet(a_workbook(b"<row><c t='str'><v>id</v></c></row>"), "a.xlsx") == []


def test_a_reading_that_is_stopped_from_outside_is_too_much(monkeypatch, tmp_path):
    """As by the limit of its processor time, or by a system that needs the memory."""
    (tmp_path / "python").write_text("#!/bin/sh\nkill -9 $$\n")
    (tmp_path / "python").chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    with pytest.raises(ri.ImportError_, match="holds too much"):
        ri.parse_sheet(a_workbook(), "a.xlsx")


@pytest.mark.parametrize("why", ["no python", "fails to start", "no room"])
def test_it_is_not_the_workbook_s_fault_when_it_cannot_be_read_here(monkeypatch, tmp_path, why):
    if why == "no python":
        monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    elif why == "fails to start":
        monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    else:
        monkeypatch.setattr(ri.tempfile, "TemporaryFile", lambda: open(tmp_path / "no" / "room", "wb"))
    with pytest.raises(ri.ImportError_, match="cannot be read just now"):
        ri.parse_sheet(a_workbook(), "a.xlsx")


def test_the_longest_honest_workbook_is_read():
    """2,000 rows with every cell as long as the form takes it, formatted as far as column Z, and
    photographs in the sheet, which are not read."""
    from openpyxl import Workbook

    long = {"description": 2000, "specifications": 1500}
    wb = Workbook()
    wb.active.append(ri.COLUMN_NAMES)
    for n in range(ri.MAX_ROWS):
        wb.active.append([f"rent-{n}" if c == "id" else "كرسي فاخر " * (long.get(c, 200) // 10) for c in ri.COLUMN_NAMES])
    buf = io.BytesIO()
    wb.save(buf)
    with zipfile.ZipFile(buf, "a") as z:
        z.writestr("xl/media/image1.png", b"\x89PNG\r\n\x1a\n" + os.urandom(8 * MB))
    rows = ri.parse_sheet(buf.getvalue(), "a.xlsx")
    assert len(rows) == ri.MAX_ROWS and len(rows[-1]["description"]) == 1999


def test_rows_that_are_left_out_are_counted_and_not_made(monkeypatch):
    """4.6 KB that say they are a million rows of 16,384 cells held the website for 17 minutes."""
    sheet = (b'<row r="1"><c r="A1" t="str"><v>id</v></c><c r="C1" t="str"><v>name</v></c></row>'
             b'<row r="1048576"><c r="A1048576" t="str"><v>a</v></c><c r="XFD1048576"><v>1</v></c></row>')
    widest, rows = [], ri._rows
    with monkeypatch.context() as m:
        m.setattr(ri, "_rows", lambda sheet: rows([(n, widest.append(len(raw)) or raw) for n, raw in sheet]))
        ri._workbook_rows(a_workbook(sheet.replace(b"1048576", b"9"), says=b'<dimension ref="A1:XFD9"/>'))
    assert max(widest) == ri.MAX_COLUMNS + 1
    began = time.process_time()
    assert ri._workbook_rows(a_workbook(sheet, says=b'<dimension ref="A1:XFD1048576"/>')) == [
        {"_row": 1048576, "id": "a", "name": ""}]
    assert time.process_time() - began < 4
    with pytest.raises(ri.ImportError_, match="too many rows"):
        ri.parse_sheet(a_workbook(sheet.replace(b"1048576", b"99999999")), "a.xlsx")


def test_one_long_text_in_every_cell_is_not_read_that_often():
    cells = b"<row>" + b'<c t="s"><v>0</v></c>' * 70 + b"</row>"
    blob = a_workbook(cells * 1000, b"<si><t xml:space='preserve'>" + b"a" * 5 * MB + b" </t></si>")
    tracemalloc.start()
    try:
        with pytest.raises(ri.ImportError_, match="too much text"):
            ri.parse_sheet(blob, "a.xlsx")
        assert tracemalloc.get_traced_memory()[1] < 60 * MB
    finally:
        tracemalloc.stop()


def test_a_csv_nobody_can_read_says_where(monkeypatch):
    for bad in (b'id,name\na,"' + b"x" * 200_000, b'id,name\n"a,b\n' + b"c,d\n" * 50_000):
        with pytest.raises(ri.ImportError_, match="near line [2-9]"):
            ri.parse_sheet(bad, "a.csv")
    # as an old Mac writes it
    assert ri.parse_sheet(b"id,name\ra,b\r", "a.csv") == [{"_row": 2, "id": "a", "name": "b"}]


def test_a_csv_is_not_in_memory_four_times():
    """One emoji made every letter of it four bytes."""
    data = "id,name,description\n".encode() + ("a,\U0001f600," + "x" * 5000 + "\n").encode() * 1500
    tracemalloc.start()
    try:
        assert len(ri.parse_sheet(data, "a.csv")) == 1500
        assert tracemalloc.get_traced_memory()[1] < 14 * MB
    finally:
        tracemalloc.stop()


def test_a_new_check_replaces_the_one_before_it():
    first, second = (validate(sheet_csv([base_row(id=f"rent-check-{n}")])).json()["token"] for n in "ab")
    assert ri.get_job(first, OWNER) is None and ri.get_job(second, OWNER)
    res = client.post("/api/admin/rentals/import/run", json={"token": first}, headers=csrf())
    assert res.status_code == 404 and "checked another sheet since" in res.json()["detail"]
    assert run_import(second)["counts"]["created"] == 1


def test_but_not_somebody_else_s():
    mine = validate(sheet_csv([base_row(id="rent-mine-2")])).json()["token"]
    theirs = ri.stage([], "b.csv", {}, "someone.else@example.com")
    validate(sheet_csv([base_row(id="rent-mine-3")]))
    assert ri.get_job(theirs, "someone.else@example.com") and ri.get_job(mine, OWNER) is None


def test_however_many_people_check_only_the_latest_are_kept():
    held = [ri.stage([], "a.csv", {}, f"person{n}@example.com") for n in range(ri.MAX_STAGED + 3)]
    kept = [bool(ri.get_job(token, f"person{n}@example.com")) for n, token in enumerate(held)]
    assert kept == [False] * 3 + [True] * ri.MAX_STAGED


def test_nor_does_it_take_the_result_of_the_last_import_away():
    """Its list of errors is opened from the window that is still showing it."""
    token = validate(sheet_csv([base_row(id="rent-was"), base_row(id="Not An Id")])).json()["token"]
    assert run_import(token)["counts"] == {"created": 1, "updated": 0, "skipped": 0, "failed": 1}
    assert not ri.get_job(token, OWNER)["results"], "they are written, and need not wait"
    validate(sheet_csv([base_row(id="rent-now")]))
    [ri.stage([], "a.csv", {}, f"person{n}@example.com") for n in range(ri.MAX_STAGED)]
    res = client.get("/api/admin/rentals/import/errors", params={"token": token})
    assert res.status_code == 200 and "not an id" in res.text.lower()


@pytest.mark.parametrize("why", ["disk", "restore"])
def test_an_import_that_stops_half_way_says_what_it_did_not_write(monkeypatch, why):
    """It said "complete" and that nothing had failed, and the reason was
    behind a button that is only there when something has."""
    from server import content

    token = validate(sheet_csv([base_row(id=f"rent-{why}-{n}") for n in range(60)])).json()["token"]
    write, times = content._write_rentals, []

    def full(products):
        times.append(1)
        if len(times) > 1:
            raise OSError("No space left on device")
        write(products)

    job = ri.get_job(token, OWNER)
    ri.start(job)
    if why == "disk":
        monkeypatch.setattr(content, "_write_rentals", full)
        clean = content._clean_rental             # and one of those would have failed by itself
        monkeypatch.setattr(content, "_clean_rental", lambda p: 1 / 0 if p["id"] == "rent-disk-25" else clean(p))
        written, said = 25, "import stopped"
        ri.run_job(job)
    else:
        written, said = 0, "being restored"
        with maintenance.alone():
            ri.run_job(job)
    job = client.get("/api/admin/rentals/import/status", params={"token": token}).json()["job"]
    assert job["counts"] == {"created": written, "updated": 0, "skipped": 0, "failed": 60 - written}
    assert job["state"] == "done" and job["total"] == 60
    assert [f["row"] for f in job["failures"]] == list(range(2 + written, 62))
    assert all(said in f["message"] and f["id"] for f in job["failures"] if f["id"] != "rent-disk-25")
    assert ri.history(1)[0]["failed"] == 60 - written
    assert sum(name.startswith(f"rent-{why}-") for name in rentals()) == written


def test_a_long_import_can_show_its_result_for_half_an_hour(monkeypatch):
    begun = []
    monkeypatch.setattr(ri, "run_job", begun.append)
    token = validate(sheet_csv([base_row(id="rent-slow")])).json()["token"]
    client.post("/api/admin/rentals/import/run", json={"token": token}, headers=csrf())
    monkeypatch.undo()
    begun[0]["created"] -= ri.STAGE_TTL_S + 5
    ri.run_job(begun[0])
    assert ri.get_job(token, OWNER)["counts"]["created"] == 1


def test_no_pictures_and_an_empty_field_for_them_are_the_same():
    assert validate(sheet_csv([base_row(id="rent-none")]), zip_bytes=b"").json()["hasZip"] is False


def test_an_import_that_has_begun_is_not_let_go(monkeypatch):
    """Not by the next check, not by the half hour, and not in the moment
    between its request and the thread that writes it."""
    begun = []
    monkeypatch.setattr(ri, "run_job", begun.append)
    token = validate(sheet_csv([base_row(id="rent-begun")])).json()["token"]
    res = client.post("/api/admin/rentals/import/run", json={"token": token}, headers=csrf())
    assert res.json()["started"] and res.json()["job"]["state"] == "running"
    monkeypatch.undo()
    begun[0]["created"] -= ri.STAGE_TTL_S + 5
    validate(sheet_csv([base_row(id="rent-next")]))
    for n in range(ri.MAX_STAGED):
        ri.stage([], "a.csv", {}, f"person{n}@example.com")
    assert ri.get_job(token, OWNER)["state"] == "running"
    ri.run_job(begun[0])
    assert "rent-begun" in rentals()
    begun[0]["created"] -= ri.STAGE_TTL_S + 5
    assert ri.get_job(token, OWNER) is None, "over, and more than half an hour old"


def test_one_that_could_not_begin_can_be_run_again(monkeypatch):
    """The entry in the log comes first, and that can fail: marked as running
    by then, it would never run and never go."""
    token = validate(sheet_csv([base_row(id="rent-again")])).json()["token"]
    monkeypatch.setattr(aa, "audit", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        client.post("/api/admin/rentals/import/run", json={"token": token}, headers=csrf())
    monkeypatch.undo()
    assert run_import(token)["counts"]["created"] == 1


def test_one_that_is_run_at_the_last_minute_can_still_show_its_result():
    token = validate(sheet_csv([base_row(id="rent-late")])).json()["token"]
    ri.get_job(token, OWNER)["created"] -= ri.STAGE_TTL_S - 1
    assert run_import(token)["counts"]["created"] == 1
    assert time.time() - ri.get_job(token, OWNER)["created"] < 60


# ---------------- the website goes on meanwhile ----------------

class Held:
    """A check that stops half way, until it is let go on."""

    def __init__(self, monkeypatch):
        self.begun, self.go, self.results, real = threading.Event(), threading.Event(), [], ri.validate_rows

        def validate_rows(*args):
            self.begun.set()
            assert self.go.wait(8), "nobody let it go on"
            self.results = real(*args)
            return self.results

        monkeypatch.setattr(ri, "validate_rows", validate_rows)


def at_once(work):
    """Run `work(browser)` with every request on one event loop, as on the server."""
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                     cookies=dict(client.cookies), headers=csrf()) as browser:
            return await work(browser)
    return asyncio.run(run())


def a_check(browser, sheet, zip_bytes=None):
    files = {"file": ("items.csv", sheet, "text/csv")}
    if zip_bytes:
        files["images"] = ("images.zip", zip_bytes, "application/zip")
    return browser.post("/api/admin/rentals/import/validate", files=files)


async def soon(event):
    for _ in range(500):
        if event.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not begin")


def test_visitors_are_answered_while_a_sheet_is_checked(monkeypatch):
    """All of it was done where every request is answered: a visitor waited
    34 seconds for the home page, for a file of 119 KB."""
    held = Held(monkeypatch)

    async def work(browser):
        check = asyncio.create_task(a_check(browser, sheet_csv([base_row(id="rent-beside")])))
        await soon(held.begun)
        home = await browser.get("/")
        second = await a_check(browser, sheet_csv([base_row(id="rent-second")]))
        assert not check.done()
        held.go.set()
        return home, second, await check

    home, second, first = at_once(work)
    assert home.status_code == 200 and b"Elite Marcom" in home.content
    assert second.status_code == 409 and "try again in a minute" in second.json()["detail"]
    assert first.json()["summary"]["create"] == 1
    assert run_import(first.json()["token"])["counts"]["created"] == 1
    assert validate(sheet_csv([base_row(id="rent-second")])).status_code == 200


def test_a_browser_that_goes_away_does_not_take_the_files_with_it(monkeypatch):
    held = Held(monkeypatch)
    sheet, pictures = sheet_csv([base_row(id="rent-gone", image_1="a.png")]), images_zip({"a.png": png_bytes()})

    async def work(browser):
        async with anyio.create_task_group() as them:
            them.start_soon(a_check, browser, sheet, pictures)
            await soon(held.begun)
            them.cancel_scope.cancel()
            asyncio.get_running_loop().call_later(0.2, held.go.set)

    at_once(work)
    assert held.results[0]["errors"] == [] and held.results[0]["images"] == 1
    assert validate(sheet).status_code == 200, "and nothing is left locked"


def restoring(monkeypatch, wait):
    """A restore that comes while a sheet is checked: (the check, what became of the restore)."""
    monkeypatch.setattr(maintenance, "WAIT_S", wait)
    held, blob, said = Held(monkeypatch), backup.create()[0], []

    def restore():
        try:
            said.append(backup.restore(blob, OWNER)["refused"])
        except backup.BackupError as exc:
            said.append(exc)

    check = threading.Thread(target=validate, args=(sheet_csv([base_row(id="rent-first")]),))
    check.start()
    assert held.begun.wait(5)
    other = threading.Thread(target=restore)
    other.start()
    return held, check, other, said


def test_a_restore_waits_for_the_check(monkeypatch):
    held, check, other, said = restoring(monkeypatch, 8)
    time.sleep(0.5)
    assert said == [] and not held.results
    with pytest.raises(backup.BackupBusy, match="Another backup"):
        backup.create()                           # and only one of them waits
    held.go.set()
    check.join(10), other.join(10)
    assert held.results[0]["action"] == "create" and said == [0]


def test_but_not_for_ever(monkeypatch):
    held, check, other, said = restoring(monkeypatch, 0.2)
    other.join(5)
    assert isinstance(said[0], backup.BackupBusy) and "import is being checked" in str(said[0])
    held.go.set()
    check.join(10)
    assert backup.create()


def test_nor_is_a_sheet_checked_while_there_is_a_backup(monkeypatch):
    """Each may need most of the memory there is."""
    with maintenance.one_backup():
        res = validate(sheet_csv([base_row(id="rent-meanwhile")]))
    assert res.status_code == 409 and "try again in a minute" in res.json()["detail"]


def test_a_check_answers_before_the_browser_gives_up(monkeypatch):
    """Two thousand links that answer nothing were 20 seconds each."""
    monkeypatch.setattr(ri, "CHECK_MAX_S", 0)
    monkeypatch.setattr(ri, "fetch_image_url", lambda *a: pytest.fail("too late for that"))
    d = validate(sheet_csv([base_row(id="rent-late-1", image_1="https://example.com/a.png"),
                            base_row(id="rent-late-2")])).json()
    assert "smaller files" in d["rows"][0]["errors"][0]["message"]
    assert d["rows"][1]["errors"] == []


def test_nor_can_one_link_hold_it_a_few_bytes_at_a_time(monkeypatch):
    class Drip:
        status_code, headers = 200, {"content-type": "image/png"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def iter_bytes(self):
            for _ in range(1000):
                yield b"x"
            pytest.fail("nobody stopped it")

    monkeypatch.setattr(httpx.Client, "stream", lambda *a, **k: Drip())
    monkeypatch.setattr(ri, "_public_ip", lambda host: None)
    monkeypatch.setattr(ri, "IMAGE_URL_TIMEOUT_S", 0)
    with pytest.raises(ri.ImportError_, match="too long"):
        ri.fetch_image_url("https://example.com/a.png")


@pytest.mark.parametrize("name", ["good", "refused"])
def test_what_a_check_needed_goes_back_whichever_thread_it_was(tmp_path, name):
    """It is one of forty threads now, and each kept what it had used."""
    cells = [base_row(id=f"rent-{n}", **{f"c{i}": f"{n} {i}" for i in range(180)}) for n in range(1500)]
    wide = io.StringIO()
    rows = csv.DictWriter(wide, list(cells[0]))
    rows.writeheader()
    rows.writerows(cells + [cells[0]] * (600 if name == "refused" else 0))
    (tmp_path / "a.csv").write_text(wide.getvalue())
    code = """if True:
        import gc, re, sys, threading
        import server.main
        from server import rental_import as ri

        def used():
            return int(re.search(r"RssAnon:\\s+(\\d+)", open("/proc/self/status").read())[1]) // 1024

        def check(turn, after):
            turn.wait()
            try:
                said = ri.check(open(sys.argv[1], "rb").read(), "a.csv", None, {}, "a") and "good"
            except ri.ImportError_:
                said = "refused"
            finally:
                after.set()
            assert (said == "refused") == (sys.argv[2] == "refused")
            everybody.wait()                      # a thread that has ended gives its own back

        gc.freeze()                               # or it is luck when Python tidies up
        everybody, was = threading.Barrier(7), used()
        turns = [threading.Event() for _ in range(7)]
        [threading.Thread(target=check, args=pair).start() for pair in zip(turns, turns[1:])]
        turns[0].set()
        turns[-1].wait()
        print(used() - was)
        everybody.wait()
    """
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "a.csv"), name], cwd=config.BASE_DIR,
                          capture_output=True, text=True, timeout=100,
                          env={**os.environ, "EM_RUNTIME_DIR": str(tmp_path / "rt")})
    assert int(done.stdout) < (12 if name == "refused" else 35), done.stderr


def test_a_sheet_of_thousands_of_columns_is_refused():
    """11 MB of them took 270."""
    row = base_row(**{f"c{i}": "x" for i in range(ri.MAX_COLUMNS)})
    names = ",".join(row)
    with pytest.raises(ri.ImportError_, match="columns"):
        ri.parse_sheet(f"{names}\n{','.join(row.values())}\n".encode(), "a.csv")
    # empty ones are what a spreadsheet leaves behind on the right
    assert ri.parse_sheet(("id,name" + "," * 5000 + "\na,b\n").encode(), "a.csv")


# ---------------- a large photograph ----------------

def a_photo(w, h, quality=88) -> bytes:
    buf = io.BytesIO()
    Image.effect_noise((w // 8, h // 8), 60).resize((w, h)).convert("RGB").save(buf, "JPEG", quality=quality)
    return buf.getvalue()


@pytest.mark.parametrize("w, h, kind, how", [
    (5100, 5000, "PNG", {}), (6000, 4300, "JPEG", {"progressive": True}), (8000, 7600, "JPEG", {}),
    (4000, 3300, "WEBP", {})])
def test_a_picture_that_is_too_large_is_refused_before_it_is_decoded(monkeypatch, w, h, kind, how):
    """A few hundred KB can be 500 MB of nothing. What is too large depends on
    the kind: only an ordinary JPEG can be decoded at half its size."""
    buf = io.BytesIO()
    Image.new("L", (w, h)).save(buf, kind, **how)
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda self: pytest.fail("decoded"))
    with pytest.raises(media.MediaError, match=f"{w} × {h}"):
        media._open_image(buf.getvalue())


@pytest.mark.parametrize("size, most, stored", [((8000, 6000), 120, (2560, 1920)), ((6000, 4000), 195, (2560, 1707))])
def test_a_photograph_from_a_phone_does_not_take_the_server(tmp_path, size, most, stored):
    """48 megapixels were 370 MB of the 512, beside whatever else goes on."""
    (tmp_path / "a.jpg").write_bytes(a_photo(*size))
    code = """if True:
        import re, sys
        import server.main
        from PIL import Image, WebPImagePlugin
        from server import media

        def peak():
            return int(re.search(r"VmHWM:\\s+(\\d+)", open("/proc/self/status").read())[1]) // 1024

        data, was = open(sys.argv[1], "rb").read(), peak()
        im = media._open_image(data)              # which whoever stores it still has
        open(sys.argv[2], "wb").write(media._encode(im, "webp"))
        print(peak() - was)
    """
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "a.jpg"), str(tmp_path / "a.webp")],
                          cwd=config.BASE_DIR, capture_output=True, text=True, timeout=100,
                          env={**os.environ, "EM_RUNTIME_DIR": str(tmp_path / "rt")})
    assert int(done.stdout) < most, done.stderr
    assert Image.open(tmp_path / "a.webp").size == stored


def test_a_large_photograph_for_the_site_keeps_the_size_the_site_has(monkeypatch, tmp_path):
    monkeypatch.setattr(media, "OVERRIDES_DIR", tmp_path)
    media.replace_site_asset("assets/about/creative-collage.webp", a_photo(8000, 3500), "a@example.com")
    assert Image.open(tmp_path / "assets/about/creative-collage.webp").size == (4096, 1792)


def test_and_an_ordinary_one_is_stored_exactly_as_before():
    """Its name in the library is what is in it: a picture that came out
    differently would be a second one when its sheet is imported again."""
    data = a_photo(4000, 3000)
    before = Image.open(io.BytesIO(data)).convert("RGB")
    before.thumbnail((2560, 2560))
    buf = io.BytesIO()
    before.save(buf, "WEBP", quality=82, method=4)
    assert media._encode(media._open_image(data), "webp") == buf.getvalue()


def a_jpeg_in_passes(size, mode, extra=0) -> bytes:
    """Not progressive, and still one colour after the other: libjpeg then
    keeps all of it, however small it is asked to make the picture. With
    `extra`, progressive, and the last pass that many times more."""
    buf = io.BytesIO()
    Image.new(mode, size).save(buf, "JPEG", **({"progressive": True} if extra else {}))
    data = buf.getvalue()
    if extra:
        last = data[data.rindex(b"\xff\xda"):-2]
        return data[:-2] + last * extra + b"\xff\xd9"
    head = data[:data.index(b"\xff\xda")]
    n, body = len(mode), data[data.index(b"\xff\xda"):]
    first = body[2 + int.from_bytes(body[2:4], "big"):-2]
    one = lambda c: b"\xff\xda\x00\x08\x01" + body[5 + 2 * c:7 + 2 * c] + b"\x00\x3f\x00"
    return head + b"".join(one(c) + first for c in range(n)) + b"\xff\xd9"


def test_a_jpeg_that_has_to_be_kept_whole_may_not_be_that_large(monkeypatch):
    """915 KB took more than the 512 MB there are."""
    ordinary = io.BytesIO()
    Image.new("CMYK", (6000, 5000)).save(ordinary, "JPEG")
    assert media._open_image(ordinary.getvalue()).size == (3000, 2500)
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda self: pytest.fail("decoded"))
    for mode in ("RGB", "CMYK"):
        with pytest.raises(media.MediaError, match="6000 × 5000"):
            media._open_image(a_jpeg_in_passes((6000, 5000), mode))


def test_a_jpeg_of_a_thousand_passes_is_not_decoded(monkeypatch):
    """136 KB took 16 seconds, and 15 MB may be uploaded."""
    assert media._open_image(a_jpeg_in_passes((640, 480), "RGB", 5)).size == (640, 480)
    # what a phone puts behind the picture is a film, and in the picture a small one of it
    small, film = a_jpeg_in_passes((160, 120), "RGB"), b"\0\0\0\x18ftypmp42" + b"\xff\xda\x00\x01" * 500
    photo = io.BytesIO()
    Image.new("RGB", (640, 480)).save(photo, "JPEG", exif=b"Exif\0\0" + small + film)
    assert media._open_image(photo.getvalue() + film).size == (640, 480)
    # one with marks inside its passes, to find the way again after a damaged part
    marked = io.BytesIO()
    Image.new("RGB", (64, 64)).save(marked, "JPEG", restart_marker_blocks=1, progressive=True)
    marked = marked.getvalue()
    assert media._open_image(marked).size == (64, 64)
    # of those, libjpeg steps over a mark that is none, and there is no length after it
    last = marked[marked.rindex(b"\xff\xda"):-2]
    hidden = marked[:-2] + b"\xff\x02\xff" + last * (60_000 // len(last)) + b"\xff\xd9"
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda self: pytest.fail("decoded"))
    many = a_jpeg_in_passes((640, 480), "RGB", 1000)
    at = many.index(b"\xff\xda", many.index(b"\xff\xda") + 2)
    for data in (many, hidden, many[:at] + b"\xff\xfe\x00\x04\xff\xd9" + many[at:]):      # an end that is none
        with pytest.raises(media.MediaError, match="ordinary JPEG"):
            media._open_image(data)


def test_a_photograph_with_a_second_one_inside_is_an_ordinary_jpeg():
    """As many phones save them. Pillow calls that MPO and not JPEG."""
    for size in ((640, 480), (7000, 5000)):
        buf = io.BytesIO()
        Image.new("RGB", size, "navy").save(buf, "MPO", save_all=True, append_images=[Image.new("RGB", (320, 240))])
        assert Image.open(io.BytesIO(buf.getvalue())).format == "MPO"
        stored = Image.open(io.BytesIO(media._encode(media._open_image(buf.getvalue()), "webp")))
        assert stored.size == (size if size[0] < 2560 else (2560, 1829)), size


# ---------------- permissions and CSRF ----------------

def test_every_import_endpoint_needs_the_rentals_permission(monkeypatch):
    """Checked on the server, not merely hidden in the panel."""
    import server.admin_api as api_mod

    routes = [(method, r.path) for r in api_mod.router.routes
              if getattr(r, "path", "").startswith("/api/admin/rentals/import")
              for method in r.methods]
    assert len(routes) >= 5
    monkeypatch.setitem(aa.ROLES, "owner", set(aa.PERMISSIONS) - {"rentals.manage"})
    files = {"file": ("items.csv", sheet_csv([base_row(id="rent-nope")]), "text/csv")}
    for method, path in routes:
        sent = ({"files": files} if path.endswith("/validate") else {"json": {"token": "x"}}
                ) if method == "POST" else {"params": {"token": "x"}}
        r = client.request(method, path, headers=csrf(), **sent)
        assert (r.status_code, r.json()["detail"]) == (
            403, "You do not have permission for this action."), path


def test_a_signed_out_visitor_cannot_import_anything():
    """Every import endpoint, with no session at all — including the two that
    only read, because a template lists the categories and the history lists
    who imported what."""
    assert client.post("/api/admin/logout", headers=csrf()).status_code == 200
    try:
        files = {"file": ("items.csv", sheet_csv([base_row(id="rent-nope")]), "text/csv")}
        assert client.post("/api/admin/rentals/import/validate", files=files,
                           data={"onDuplicate": "skip"}).status_code == 401
        assert client.get("/api/admin/rentals/import/template").status_code == 401
        assert client.get("/api/admin/rentals/import/history").status_code == 401
        assert client.get("/api/admin/rentals/import/status",
                          params={"token": "x"}).status_code == 401
        assert client.post("/api/admin/rentals/import/run",
                           json={"token": "x"}).status_code == 401
        assert client.get("/api/admin/rentals/import/errors",
                          params={"token": "x"}).status_code == 401
    finally:
        sign_in()


def test_an_import_without_the_csrf_header_is_refused():
    files = {"file": ("items.csv", sheet_csv([base_row(id="rent-csrf")]), "text/csv")}
    assert client.post("/api/admin/rentals/import/validate", files=files,
                       data={"onDuplicate": "skip"}).status_code == 403
    assert client.post("/api/admin/rentals/import/run",
                       json={"token": "whatever"}).status_code == 403


def test_one_admin_cannot_run_another_admin_s_staged_import():
    token = validate(sheet_csv([base_row(id="rent-mine")])).json()["token"]
    assert ri.get_job(token, "someone.else@example.com") is None


# ---------------- the single-item workflow is untouched ----------------

def test_the_single_item_form_still_works_exactly_as_before():
    item = {"id": "rent-manual-1", "code": "EM-M-1", "name": "Hand Made",
            "category": a_category(), "description": "Typed in by a person.",
            "images": ["/assets/services/led-display.webp"],
            "image": "/assets/services/led-display.webp",
            "specs": ["One", "Two"], "tags": ["manual"],
            "featured": True, "stockByMarket": {"ksa": 2, "uae": 1}}
    res = client.post("/api/admin/rentals/save", json={"product": item}, headers=csrf())
    assert res.status_code == 200
    saved = res.json()["product"]
    assert saved["name"] == "Hand Made" and saved["stockByMarket"] == {"ksa": 2, "uae": 1}
    assert client.get("/api/admin/rentals").json()["products"]
    # editing and deleting still behave
    item["name"] = "Hand Edited"
    assert client.post("/api/admin/rentals/save", json={"product": item},
                       headers=csrf()).status_code == 200
    assert rentals()["rent-manual-1"]["name"] == "Hand Edited"
    assert client.post("/api/admin/rentals/delete", json={"id": "rent-manual-1"},
                       headers=csrf()).status_code == 200
    assert "rent-manual-1" not in rentals()


def test_an_import_leaves_the_items_that_were_already_there_alone():
    keep = {"id": "rent-bystander", "code": "EM-B", "name": "Bystander",
            "category": a_category(), "images": [], "image": "",
            "description": "Do not touch me.", "specs": [], "tags": [],
            "featured": False, "stockByMarket": {"ksa": 9, "uae": 9}}
    client.post("/api/admin/rentals/save", json={"product": keep}, headers=csrf())
    before = rentals()["rent-bystander"]
    run_import(validate(sheet_csv([base_row(id="rent-neighbour")])).json()["token"])
    assert rentals()["rent-bystander"] == before


def test_imported_items_show_up_on_the_public_rental_feed():
    z = images_zip({"public.png": png_bytes("teal")})
    run_import(validate(sheet_csv([base_row(id="rent-public-1", name="Public Item",
                                            image_1="public.png")]),
                        zip_bytes=z).json()["token"])
    products = client.get("/api/rentals/products").json()["products"]
    mine = [p for p in products if p["id"] == "rent-public-1"]
    assert len(mine) == 1 and mine[0]["name"] == "Public Item"
    assert mine[0]["image"].startswith("/media/")


# ---------------- scale ----------------

def test_a_large_import_is_processed_in_batches_without_losing_a_row():
    rows = [base_row(id=f"rent-bulk-{i:04d}", name=f"Bulk Item {i}", stock_ksa=str(i % 50))
            for i in range(500)]
    r = validate(sheet_csv(rows)).json()
    assert r["summary"]["create"] == 500 and r["summary"]["errors"] == 0
    job = run_import(r["token"])
    assert job["counts"]["created"] == 500 and job["counts"]["failed"] == 0
    got = rentals()
    assert all(f"rent-bulk-{i:04d}" in got for i in range(500))
    assert got["rent-bulk-0499"]["stockByMarket"]["ksa"] == 499 % 50
