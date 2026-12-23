"""A small file that would take the whole server.

Every limit in `test_restore_limits` is about how much there is. These are
about files of a few kilobytes that are far more work, or take far more room,
than they are long. The website runs in one process with 512 MB of memory and
half a processor, so one of them would stop it for everybody.
"""
from __future__ import annotations

import gc
import io
import json
import platform
import subprocess
import sys
import threading
import time
import tracemalloc
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image

from server import adminauth as aa
from server import apart, backup, catalogue as cat, catalogue_share as cs, config, content, maintenance, media

from tests.backup_helpers import library_name, photo
from tests.test_backup_restore import (NOTHING, archive, content_rows, seed_content,  # noqa: F401
                                       share_row, signed_in, stores)
from tests.test_backup_sets import send
from tests.test_restore_limits import MB, peak_of, two_files, waiting
from tests.test_restore_preserves import in_files
from tests.test_restore_safety import HIDDEN, JOB, PAGE, PICTURE, TEXT, item
from tests.test_share_ownership import page


def refused(blob: bytes, match: str = "Nothing was changed") -> None:
    """By the check and by the restore alike, and nothing is any different."""
    for work in (backup.inspect, lambda b: backup.restore(b, "test")):
        with pytest.raises(backup.BackupError, match=match):
            work(blob)
    assert content_rows() == ["Kept"] and waiting() == []


def quick(work, most: float = 1.5):
    began = time.perf_counter()
    try:
        return work()
    finally:
        assert time.perf_counter() - began < most


# ---------------- what is kept while the rest is read ----------------

def test_the_name_of_a_list_is_not_as_long_as_the_file(stores):
    """Thirty names of eight million characters each: a file of 239 KB."""
    seed_content()
    blob = archive(**{f"{n}" + "x" * MB: [] for n in range(20)})
    assert len(blob) < 50_000
    assert peak_of(lambda: refused(blob)) < 12 * MB
    assert backup.inspect(archive(something_newer=[1, 2]))["counts"]["content"] == 0


def test_an_old_vacancy_address_leads_to_a_vacancy_and_not_to_a_novel(stores):
    rows = [{"slug": f"old-{n}", "job_id": f"{n}" + "x" * MB, "moved_at": 1} for n in range(20)]
    info = {}
    blob = archive(jobSlugs=rows, jobPosts=[])
    assert peak_of(lambda: info.update(backup.restore(blob, "test"))) < 15 * MB
    assert info["refused"] == 20


INSIDE = {
    "designs": lambda text: {"page": "index", "doc": text},
    "settings": lambda text: {"key": "social.instagram", "value": text},
    "jobPosts": lambda text: {"id": "a", "slug": "a", "status": "draft", "data": text},
    "collections": lambda text: {"collection": "home-hero-stats", "item_id": "a", "data": text},
}


@pytest.mark.parametrize("key", INSIDE)
def test_what_is_written_inside_a_text_is_measured_as_well(stores, key):
    """A row that is one long text, and the text is a million empty lists."""
    text = "[" + "[]," * 700_000 + "[]]"
    blob, info = archive(**{key: [INSIDE[key](text)]}), {}
    assert len(blob) < 20_000
    assert peak_of(lambda: info.update(backup.restore(blob, "test"))) < 20 * MB
    assert info["refused"] == 1


# ---------------- what a file says about itself ----------------

def test_a_file_does_not_say_much_about_itself(stores):
    seed_content()
    refused(archive(manifest={"version": 1, "x": ["y"] * 10_000}), match="not a valid")


def test_only_what_the_panel_reads_of_it_is_kept_and_answered(stores):
    """All two hundred are kept until the last file is there."""
    said = {"version": 1, "createdAt": 1_800_000_000, "createdAtHuman": "2027-01-15 08:00 UTC",
            "contains": ["content"], "mediaFiles": 2, "counts": {"content": 3, "x": 4, "media": "5"},
            "note": {"deep": [[]]}, "part": "1", "catalogueSharesTrimmed": {"pdfs": 2, "assets": [], "z": 1}}
    answer = backup.inspect(archive(manifest=said))
    assert answer["manifest"] == {
        "version": 1, "createdAt": 1_800_000_000, "createdAtHuman": "2027-01-15 08:00 UTC",
        "counts": {"content": 3}, "catalogueSharesTrimmed": {"pdfs": 2}}
    assert answer["leftOut"] == {"photographs": 0, "documents": 2}


@pytest.mark.parametrize("day", ["\ud800", "<b>today</b>", "1" * 50, 7, None, ["x"]])
def test_a_day_that_is_not_one_does_not_spoil_the_answer(stores, day):
    """Half a character came back as an error 500, after the restore."""
    c, head = signed_in()
    answer = send(c, head, archive(manifest={"version": 1, "createdAtHuman": day}))
    assert answer.status_code == 200 and "createdAtHuman" not in answer.json()["manifest"]


def test_what_a_backup_of_ours_says_is_all_still_there(stores):
    seed_content()
    made = backup.create_set()
    manifest = backup.inspect(backup.part_path(made["set"], 1))["manifest"]
    assert manifest["createdAtHuman"] == made["createdAtHuman"]
    assert manifest["counts"] == made["counts"] and manifest["set"] == made["set"]


# ---------------- the list at the end of a zip ----------------

def test_the_lists_of_what_every_file_holds_have_one_limit_together(stores, monkeypatch):
    """Sixty files of 8 MB that hold next to nothing, except comments."""
    seed_content()
    blobs = []
    for blob in two_files():
        buf = io.BytesIO(blob)
        with zipfile.ZipFile(buf, "a") as z:
            info = zipfile.ZipInfo("media/" + library_name(p := photo(100)))
            info.comment = b"x" * 60_000
            z.writestr(info, p)
        blobs.append(buf.getvalue())
    monkeypatch.setattr(backup, "MAX_INDEX", 100_000)
    assert backup.restore(blobs[0], "test")["waiting"]
    with pytest.raises(backup.BackupError, match="too large.*Nothing was changed"):
        backup.restore(blobs[1], "test")
    assert content_rows() == ["Kept"] and waiting() == []
    monkeypatch.setattr(backup, "MAX_INDEX", 130_000)
    assert [backup.restore(b, "test")["refused"] for b in blobs] == [0, 0]


def test_a_backup_with_as_many_files_as_there_may_be_is_inside_that(stores):
    """The longest name there is, written the way `_Part` counts it."""
    longest = "catalogue-assets/" + "a" * 64 + ".webp"
    assert backup.MAX_MEMBERS * (46 + len(longest)) < backup.MAX_INDEX / 2


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_one_name_is_not_there_fifty_thousand_times(stores):
    """Each is read by its name, and so all of them were the one large file
    again: 2.7 MB took six hours."""
    seed_content()
    picture = photo(1000)
    twice = [("media/" + library_name(picture), picture)] * 2
    refused(archive(twice), match="not a valid")


def test_one_file_may_not_hold_more_than_a_whole_backup(stores, monkeypatch):
    seed_content()
    blob = archive([("media/" + library_name(p := photo(100)), p) for _ in range(4)])
    monkeypatch.setattr(backup, "MAX_MEMBERS", 5)
    refused(blob, match="too large")


def test_one_row_may_not_be_longer_than_the_longest_there_is(stores, monkeypatch):
    seed_content()
    refused(archive(content=[{**TEXT, "value": "x" * 2 * backup.MAX_ROW}]), match="too large")


# ---------------- the documents ----------------

@pytest.mark.parametrize("text", [b"(ab)", b"()", b"BT(ab)ET "])
def test_a_document_of_many_small_strings_does_not_fill_the_memory(text):
    """Every one of them was an object of its own: 16 MB became 400."""
    body = page(zlib.compress(b"BT " + text * (3 * MB // len(text)) + b" ET"))
    assert peak_of(lambda: cat.extract_text(body)) < 18 * MB


def test_strings_that_are_drawn_apart_are_still_read_apart():
    assert cat.extract_text(page(b"BT (Bot) Tj (tle\\)) Tj ET BT (\xe9) ET")).split() == ["Bot", "tle)", "é"]
    cat.assert_price_free(page(b"BT (S) (AR) ET"))
    with pytest.raises(cat.CatalogueError, match="price indicator"):
        cat.assert_price_free(page(b"BT (Now) (SAR) ET"))


@pytest.mark.parametrize("shown,kept", [(b"Bottle", 1), (b"SAR 45", 0)])
def test_a_large_document_is_read_from_the_disk(stores, monkeypatch, shown, kept):
    """And judged no differently. Nothing of it stays behind."""
    monkeypatch.setattr(backup, "IN_MEMORY", MB)
    document = page(b"BT (" + shown + b") ET") + b" " * 20 * MB + page(b"BT (End) ET")
    blob = archive([("catalogue-shares/share-7.pdf", document)], catalogueShares=[share_row()])
    assert peak_of(lambda: backup.restore(blob, "test")) < 12 * MB
    assert [p.stat().st_size for p in cs.pdf_dir().glob("*.pdf")] == [len(document)] * kept
    assert not [p.name for p in config.RUNTIME_DIR.iterdir() if p.name.startswith((".", "tmp"))]


# ---------------- text that takes for ever to look through ----------------

@pytest.mark.parametrize("word", ["price", "retail", "sar", "9", "ex", "price:", "incl. of", "recommended"])
@pytest.mark.parametrize("gap", [" ", "\u00a0", "\n"])
def test_a_long_gap_after_a_word_is_not_read_again_for_every_space(word, gap):
    """Fifteen thousand spaces stopped the website for eight seconds, and
    again whenever somebody opened the link."""
    found = quick(lambda: cat.has_price_text(word + gap * 40_000 + "x"))
    assert found == (word in ("sar", "price:"))


@pytest.mark.parametrize("text", [
    "price   45", "Price : SAR", "price:", "price  :  9", "price - on request", "retail   -  price",
    "retail-price", "list price", "SAR . 45", "sar.45", "AED 5", "9   usd", "recommended  retail  price",
    "R.R.P.", "r r p", "excl. of VAT", "ex vat", "wholesale price", "whole sale  -price"])
def test_what_states_a_price_still_does(text):
    assert cat.has_price_text(text)


@pytest.mark.parametrize("text", [
    "a price-conscious design", "low cost", "price", "retail design", "priceless : 9", "unit of 45",
    "Sarong", "exit 5", "net - weight"])
def test_and_what_does_not_still_does_not(text):
    assert not cat.has_price_text(text)


def svg(inside: str) -> bytes:
    return f'<svg xmlns="http://www.w3.org/2000/svg" {inside}/>'.encode()


@pytest.mark.parametrize("inside", ["on" * 300_000, "on" * 300_000 + " " * 300_000, "o" * 600_000,
                                    "ona " * 150_000])
def test_a_drawing_is_looked_through_once(inside):
    """Eighty thousand letters took twenty-five seconds, for the uploader too."""
    with pytest.raises(media.MediaError):
        quick(lambda: media.check_svg(svg(inside)))


@pytest.mark.parametrize("inside", [
    'onload="x()"', 'ONLOAD = "x()"', 'onclick\n\t=\n"x()"', 'id="a"onload="x()"', 'onononload="x()"',
    'onload' + " " * 5000 + '="x()"', 'x-onload="x()"', 'on' + "a" * 400 + '="x()"', 'dononx="1"'])
def test_a_drawing_that_does_something_is_still_refused(inside):
    with pytest.raises(media.MediaError, match="scripting"):
        media.check_svg(svg(inside))


@pytest.mark.parametrize("inside", ['on="1"', 'version="1.1"', 'id="on"', 'width="1" height="1"'])
def test_and_one_that_does_not_is_taken(inside):
    media.check_svg(svg(inside))


LONG = "x" * 20_000


@pytest.mark.parametrize("over", [
    {"title": LONG}, *({"products": [p]} for p in (
        {"name": LONG}, {"name": "a", "desc": LONG}, {"name": "a", "cats": [LONG]},
        {"name": "a", "specs": [["Material", LONG]]}, {"name": "a", "specs": [[LONG, "x"]]},
        {"name": "a", "cats": ["x"] * 30}, {"name": "a", "specs": [["Size", "x"]] * 30},
        {"name": "a", "img": ["a" * 64] * 30}))])
def test_a_shared_catalogue_holds_no_text_a_catalogue_could_not(stores, over):
    """Its page is made of it, for whoever opens the link."""
    row = share_row(pdf_file="", snapshot=json.dumps({"products": [], **over}))
    info = backup.restore(archive(catalogueShares=[row]), "test")
    assert info["refused"] == 1 and cs.listing() == []


def test_no_field_of_a_real_one_is_longer_than_that():
    """However much the supplier wrote into it."""
    text = "word " * 5000
    item = {"id": "1", "available": 5, "categories": [text] * 9, "options": [text] * 40,
            **{key: text for key in ("code", "name", "brand", "color", "material", "size",
                                     "capacity", "description", "cartonDimensions", "hsCode")}}
    product = cs.snapshot_product(cat.to_dto(item), [], {})
    texts = [*product["cats"], *(v for _, v in product["specs"]),
             *(v for v in product.values() if isinstance(v, str))]
    assert len(texts) > 10 and max(map(len, texts)) < cs.MAX_TEXT / 4


def test_a_shared_catalogue_has_no_more_products_than_one_can(stores):
    row = share_row(pdf_file="", snapshot=json.dumps({"products": [{"name": "a"}] * (cat.MAX_ITEMS + 1)}))
    assert backup.restore(archive(catalogueShares=[row]), "test")["refused"] == 1


@pytest.mark.parametrize("key", ["title", "market", "options", "pdf_file", "created_by", "revoked_by"])
def test_nor_does_what_is_written_about_it(stores, key):
    seed_content()
    refused_row = archive(catalogueShares=[share_row(**{key: LONG})])
    with pytest.raises(backup.BackupError, match="not a valid"):
        backup.restore(refused_row, "test")
    assert content_rows() == ["Kept"]


def test_a_backup_that_takes_too_long_to_judge_is_given_up(stores, monkeypatch):
    """Nobody can save while it is read. Sixty thousand rich texts took a
    minute and a half of processor time."""
    seed_content()
    made = backup.create_set()["set"]
    blobs = two_files()
    monkeypatch.setattr(backup, "MAX_WORK_S", -1)
    backup.restore(blobs[0], "test")
    with pytest.raises(backup.BackupError, match="takes too long.*Nothing was changed"):
        backup.restore(blobs[1], "test")
    assert content_rows() == ["Kept"] and waiting() == ["part-1.zip", "set.json"]
    assert not list(config.RUNTIME_DIR.glob(".restoring-*"))
    with pytest.raises(backup.BackupError, match="too large for the panel to restore"):
        backup.create_set()
    assert [m["set"] for m in backup.made()] == [made]


def test_a_logo_that_cannot_be_read_just_now_is_not_left_out(stores, monkeypatch):
    seed_content()
    buf = io.BytesIO()
    Image.new("RGBA", (300, 100)).save(buf, "PNG")
    media.set_identity("pdfLogo", buf.getvalue(), "o@example.com")
    before = (media.OVERRIDES_DIR / "pdf-logo.png").read_bytes()
    monkeypatch.setattr(apart.sys, "executable", "/no/python")
    with pytest.raises(backup.BackupError, match="cannot be read just now.*Nothing was changed"):
        backup.restore(archive([("overrides/pdf-logo.png", before)]), "o@example.com")
    assert (media.OVERRIDES_DIR / "pdf-logo.png").read_bytes() == before and content_rows() == ["Kept"]
    # and a backup is made all the same, with the logo in it
    blob, made = backup.create()
    assert made["refused"] == 0 and zipfile.ZipFile(io.BytesIO(blob)).read("overrides/pdf-logo.png") == before


def test_the_logo_in_the_documents_is_stored_as_an_uploaded_one_is(stores):
    """Every PDF opens it, in the website: one of 273 KB took more than a gigabyte each time."""
    def png(im):
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()

    logo = media.OVERRIDES_DIR / "pdf-logo.png"
    media.set_identity("pdfLogo", png(Image.new("RGBA", (2400, 800), (240, 90, 20, 128))), "o@example.com")
    ours = logo.read_bytes()
    blob, _ = backup.create()
    logo.unlink()
    assert backup.restore(blob, "o@example.com")["refused"] == 0 and logo.read_bytes() == ours
    large = png(Image.new("LA", (4000, 1000)))
    assert backup.restore(archive([("overrides/pdf-logo.png", large)]), "o@example.com")["refused"] == 0
    assert Image.open(logo).size == (1800, 450)
    for bad in (png(Image.new("LA", (12000, 12000))), large[:900]):
        assert backup.restore(archive([("overrides/pdf-logo.png", bad)]), "o@example.com")["refused"] == 1
        assert Image.open(logo).size == (1800, 450)


@pytest.mark.parametrize("what", [{"content": [TEXT]}, {"members": [("overrides/assets/a.webp", photo(100))]}],
                         ids=["rows", "files"])
def test_neither_rows_nor_files_go_on_past_that(stores, monkeypatch, what):
    monkeypatch.setattr(backup, "MAX_WORK_S", -1)
    with pytest.raises(backup.BackupError, match="takes too long"):
        backup.restore(archive(**what), "test")


def test_one_that_is_made_leaves_time_for_a_slower_day(stores, monkeypatch):
    """What takes as long as a restore may is not handed over."""
    given, real = [], backup._Plan
    monkeypatch.setattr(backup, "_Plan", lambda *a, **k: given.append(k.get("most", backup.MAX_WORK_S)) or real(*a, **k))
    seed_content()
    backup.restore(backup.create()[0], "test")
    assert given == [backup.MAX_WORK_S / 2, backup.MAX_WORK_S]


# ---------------- one at a time ----------------

def test_two_backups_are_not_read_or_made_at_once(stores):
    """Each may take what there is. Six checks of a 30 KB file at once were
    too much, and six backups at once each found the room the others filled."""
    seed_content()
    c, head = signed_in()
    blob = archive(content=[{**TEXT, "value": "New"}])
    with maintenance.one_backup():
        for route in ("inspect", "restore"):
            answer = send(c, head, blob, route)
            assert answer.status_code == 409 and "try again in a minute" in answer.json()["detail"]
        assert c.post("/api/admin/backup", headers=head).status_code == 409
        assert c.get("/api/admin/backup").status_code == 409
        assert c.post("/api/admin/settings", headers=head,
                      json={"values": {"announce.enabled": False}}).status_code == 200, "saving goes on"
    assert content_rows() == ["Kept"] and waiting() == []
    assert send(c, head, blob).status_code == 200 and content_rows() == ["New"]


def test_that_holds_between_threads_and_lets_go_after_a_failure(stores):
    with maintenance.one_backup():
        found = []

        def other():
            try:
                backup.inspect(archive())
            except backup.BackupBusy:
                found.append("busy")
        t = threading.Thread(target=other)
        t.start()
        t.join()
        assert found == ["busy"]
    with pytest.raises(backup.BackupError):
        backup.inspect(b"no zip")
    backup.inspect(archive())


# ---------------- what waits ----------------

def test_half_a_file_does_not_stay_on_a_full_disk(stores, monkeypatch):
    def full(source, out, size):
        out.write(b"x" * 1000)
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(backup.shutil, "copyfileobj", full)
    with pytest.raises(backup.BackupNotNow, match="disk"):
        backup.restore(two_files()[0], "test")
    assert waiting() == []


def test_the_files_of_another_backup_go_when_a_new_one_starts(stores):
    """Or several of two gigabytes each could wait there together."""
    backup.restore(two_files()[0], "test")
    other = archive(manifest={"version": 2, "set": "cd" * 8, "part": 2, "parts": 3})
    assert backup.restore(other, "test")["have"] == [2]
    assert waiting() == ["2.zip"] and not (config.RUNTIME_DIR / "backup-parts" / "in" / ("ab" * 8)).exists()


def test_files_that_do_not_agree_how_many_they_are_are_not_put_together(stores):
    seed_content()
    first, _ = in_files({**NOTHING, "content": [{**TEXT, "value": "New"}]}, {})
    of_three = archive(manifest={"version": 2, "set": "ab" * 8, "part": 2, "parts": 3}, bare=True)
    assert backup.restore(of_three, "test")["missing"] == [1, 3]
    with pytest.raises(backup.BackupError, match="not a valid"):
        backup.restore(first, "test")
    assert content_rows() == ["Kept"] and waiting() == []


# ---------------- who may send so much ----------------

@pytest.mark.parametrize("path", ["/api/admin/backup/restore", "/api/admin/backup/inspect",
                                  "/api/admin/rentals/import/validate"])
def test_a_large_upload_is_for_whoever_may_use_it(stores, path):
    """An upload is taken in before the page that wants it can ask who sends
    it, so an editor could fill the memory with a form nobody would read."""
    large = {"content": b"0" * (9 * MB), "headers": {"content-type": "multipart/form-data; boundary=x"}}
    c, head = signed_in("sales")
    assert c.post(path, content=large["content"], headers={**large["headers"], **head}).status_code == 413
    c, head = signed_in()
    assert c.post(path, **large).status_code == 413, "nor without the token of the page"
    assert c.post(path, content=large["content"],
                  headers={**large["headers"], **head}).status_code == 400


@pytest.mark.parametrize("path", ["/api/admin/backup/restore", "/api/admin/backup/inspect",
                                  "/api/admin/rentals/import/validate"])
def test_a_form_around_a_file_is_a_short_one(stores, path):
    seed_content()
    c, head = signed_in()
    blob = {"file": ("b.zip", archive(content=[]), "application/zip")}
    for form in ({"confirm": "x" * 100_000}, {f"f{n}": "x" for n in range(50)}):
        answer = c.post(path, headers=head, data=form, files=blob)
        assert answer.status_code == 400, answer.text
    assert c.post(path, headers=head, data={"confirm": "RESTORE"}).status_code == 400, "no file at all"
    assert c.post(path, headers=head, data={"confirm": "RESTORE", "file": "text"}).status_code == 400
    assert content_rows() == ["Kept"]


@pytest.mark.parametrize("path", ["/api/admin/backup/restore", "/api/admin/backup/inspect",
                                  "/api/admin/rentals/import/validate"])
def test_a_small_upload_asks_who_sends_it_before_it_is_read(stores, path):
    """Under the general cap nobody has been asked yet."""
    seed_content()
    sent = {"files": {"file": ("b.zip", archive(content=[]), "application/zip")},
            "data": {"confirm": "RESTORE"}}
    not_a_form = {"content": b"0" * 1000, "headers": {"content-type": "multipart/form-data; boundary=x"}}
    c, head = signed_in("sales")
    assert c.post(path, headers=head, **sent).status_code == 403
    assert c.post(path, content=not_a_form["content"],
                  headers={**not_a_form["headers"], **head}).status_code == 403
    c, _ = signed_in()
    for answer in (c.post(path, **sent), c.post(path, **not_a_form),
                   c.post(path, headers={"X-CSRF": "x"}, **sent)):
        assert answer.status_code == 403
    c.cookies.clear()
    assert c.post(path, **sent).status_code == c.post(path, **not_a_form).status_code == 401
    assert content_rows() == ["Kept"]


def test_a_long_row_is_not_read_again_for_every_piece_of_it(monkeypatch):
    """Four bytes for a letter: thirty-two pieces for one row, each of them
    another try from the start."""
    row = (json.dumps(["\U0001f600" * 2_700_000], ensure_ascii=False) + "\n").encode()
    text = backup._Json(row[n:n + MB] for n in range(0, len(row), MB))
    tried, real = [], text._read
    monkeypatch.setattr(text, "_read", lambda *a: tried.append(1) or real(*a))
    assert len(text.value()[0]) == 2_700_000 and text.next() == ""
    assert len(tried) < 9


def spelled_out(**data) -> bytes:
    """Four bytes for a letter that takes four, and not twelve."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", '{"version": 1}')
        z.writestr("data.json", json.dumps({**NOTHING, **data}, ensure_ascii=False))
    return buf.getvalue()


def test_a_long_row_is_in_memory_a_few_times_and_not_ten(stores):
    """Its text as it was read, the row, and what is written inside it: each
    was kept until the row had been judged and its document read."""
    product = {"name": "a", "desc": "\U0001f600" * 9000}
    row = share_row(pdf_file="", snapshot=json.dumps({"products": [product] * 330}, ensure_ascii=False))
    blob = spelled_out(catalogueShares=[row])
    once, info = 4 * len(row["snapshot"]), {}
    peak = peak_of(lambda: info.update(backup.restore(blob, "test")))
    assert info["restoredShares"] == 1 and once > 11 * MB
    assert peak < 3.8 * once


def test_a_large_document_and_no_room_to_read_it(stores, monkeypatch):
    """Read back while the backup is made, and before a restore moves anything."""
    def full(**_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backup, "IN_MEMORY", 10)
    monkeypatch.setattr(backup.tempfile, "TemporaryFile", full)
    row = share_row(pdf_file="share-7.pdf")
    blob = archive([("catalogue-shares/share-7.pdf", page(b"BT (Bottle) ET"))], catalogueShares=[row])
    seed_content()
    with pytest.raises(backup.BackupNotNow, match="disk"):
        backup.restore(blob, "test")
    assert content_rows() == ["Kept"] and cs.listing() == []


# ---------------- what is fine to restore and not to read afterwards ----------------

def rows_of(key: str, n: int, text: str = "") -> list[dict]:
    return [{
        "content": lambda i: {**TEXT, "key": f"hero.k{i}", "value": text or "x"},
        "designs": lambda i: {"page": f"page-{i}", "doc": "{}"},
        "customPages": lambda i: {**PAGE, "slug": f"page-{i}", "description": text[:300]},
        "jobPosts": lambda i: {**JOB, "id": f"j{i:010d}", "slug": f"job-{i}", "data": json.dumps(
            {**json.loads(JOB["data"]), "description": f"<p>{text or 'x'}</p>"})},
        "jobSlugs": lambda i: {"slug": f"old-{i}", "job_id": JOB["id"], "moved_at": 1},
        "rentals": lambda i: {"id": f"rent-{i}", "name": "Chair", "category": "Seating",
                              "description": text[:2000]},
        "jasaniHidden": lambda i: {**HIDDEN, "product_id": str(i)},
        "media": lambda i: {**PICTURE, "id": i + 1},
        "collections": lambda i: item(id=i + 1),
    }[key](i) for i in range(n)]


@pytest.mark.parametrize("key", ["content", "designs", "customPages", "jobPosts", "jobSlugs",
                                 "rentals", "jasaniHidden"])
def test_a_list_has_no_more_rows_than_the_website_can_read(stores, monkeypatch, key):
    """A hundred thousand rental items were a file of 864 KB and went back in
    eleven seconds. The first visitor after that took the server down, and
    again every time it started."""
    monkeypatch.setitem(backup.MOST, key, (3, backup.MOST[key][1]))
    more = {"jobPosts": [JOB]} if key == "jobSlugs" else {}
    assert backup.restore(archive(**{**more, key: rows_of(key, 3)}), "test")["refused"] == 0
    not_put_back(blob := archive(**{**more, key: rows_of(key, 4)}))
    with pytest.raises(backup.BackupError, match="more .+ than the panel can work with"):
        backup.inspect(blob)
    first, second = in_files({**NOTHING, **more, key: rows_of(key, 4)[:2]}, {key: rows_of(key, 4)[2:]})
    backup.restore(first, "test")
    not_put_back(second)


#: what the server was measured with. Written out here and not read from
#: `backup.MOST`, or a list that lost its limit would lose its test with it
MEASURED = {"content": (10_000, 10), "designs": (1_000, 10), "collections": (5_000, 10),
            "customPages": (300, 1), "jobPosts": (1_000, 10), "jobSlugs": (5_000, 1),
            "jasaniHidden": (50_000, 20), "media": (20_000, 20), "rentals": (10_000, 10)}


@pytest.mark.parametrize("key", MEASURED)
def test_every_one_of_them_is_as_long_as_was_measured_and_no_longer(stores, key):
    """The real figure, one over: nothing here is set for the test."""
    rows, mb = MEASURED[key]
    with pytest.raises(backup.BackupTooMany):
        backup.inspect(archive(**{key: rows_of(key, rows + 1)}))
    backup.inspect(archive(**{key: rows_of(key, rows)}))
    assert backup.MOST[key][1] == mb * backup.MB, "how much text of one kind was measured too"


@pytest.mark.parametrize("key", ["content", "jobPosts", "rentals", "customPages"])
def test_nor_more_text(stores, monkeypatch, key):
    """Sixty-two thousand long texts were 717 KB, and publishing the end of it."""
    monkeypatch.setitem(backup.MOST, key, (backup.MOST[key][0], 6000))
    assert backup.restore(archive(**{key: rows_of(key, 4, "word " * 50)}), "test")["refused"] == 0
    not_put_back(archive(**{key: rows_of(key, 40, "word " * 50)}))


def not_put_back(blob: bytes) -> None:
    was = in_the_database()
    with pytest.raises(backup.BackupError, match="more .+ than the panel can work with. Nothing was"):
        backup.restore(blob, "test")
    assert in_the_database() == was
    assert not [*config.RUNTIME_DIR.glob(".restoring-*")]


def in_the_database() -> dict:
    conn = aa._connect()
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")]
            for t in ("content", "designs", "custom_pages", "job_posts", "job_slugs", "jasani_hidden",
                      "catalogue_shares")} | {"rentals": content.rentals_load()[0]}


def test_a_backup_nobody_could_restore_is_not_made_and_says_why(stores, monkeypatch):
    backup.restore(archive(rentals=rows_of("rentals", 4)), "test")
    monkeypatch.setitem(backup.MOST, "rentals", (3, 10 ** 9))
    with pytest.raises(backup.BackupError, match="too large.+rental items"):
        backup.create_set()
    assert not backup.made()


def test_a_real_website_is_nowhere_near_that():
    rentals = json.loads((config.BASE_DIR / "server/data/rental-inventory.json").read_text("utf-8"))
    rentals = rentals if isinstance(rentals, list) else rentals["products"]
    assert backup.MOST["rentals"][0] > 100 * len(rentals)
    assert backup.MOST["content"][0] > 100 * len(content.PAGES)
    assert backup.MOST["jobPosts"][0] >= 500 and set(backup.MOST) <= {*backup._LISTS}


def test_a_restore_does_not_read_every_vacancy_to_begin(stores, monkeypatch):
    """Thirteen thousand of them were in the way of the backup that would
    have put it right."""
    from server import jobs

    backup.restore(archive(jobPosts=[JOB]), "test")
    monkeypatch.setattr(jobs, "all_jobs", lambda: pytest.fail("reads every one of them"))
    info = backup.restore(archive(jobSlugs=[{"slug": "old", "job_id": JOB["id"], "moved_at": 1}]), "test")
    assert info["refused"] == 0
    assert backup.create_set()["counts"]["jobSlugs" if "jobSlugs" in backup._COUNTED else "jobPosts"] == 1


def test_the_search_for_pictures_still_shown_remembers_only_ours(stores):
    """Six million names were in the texts of one file, and the library had
    one picture to look for."""
    media.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    (media.MEDIA_DIR / PICTURE["file"]).write_bytes(photo(100))
    backup.restore(archive(media=[PICTURE]), "test")
    many = [{**TEXT, "key": f"hero.k{n}", "value": "".join(f"/media/{n * 1000 + m:x} " for m in range(230))}
            for n in range(1500)]
    many[7]["value"] = "/media/" + PICTURE["file"]
    blob = archive(content=many)
    with aa._lock:
        aa._connect().executemany("INSERT INTO content VALUES (?,?,?,?,1,'x')", [
            (r["page"], r["key"], r["lang"], r["value"]) for r in many])
        aa._connect().commit()
    found: list = []
    assert peak_of(lambda: found.append(media.shown(aa._connect(), {PICTURE["file"], "other.webp"}))) < 2 * MB
    assert found == [{PICTURE["file"]}]
    backup.restore(blob, "test")
    assert [m["file"] for m in media.library_list()] == [PICTURE["file"]]


# ---------------- several of them at once ----------------

def test_many_small_texts_are_as_much_as_many_values(stores):
    """Half a million names with a text each, none of it counted because all of
    it was inside a string."""
    seed_content()
    row = {**TEXT, "more": {f"\U0001f600{n:x}": "\U0001f600" for n in range(150_000)}}
    assert peak_of(lambda: refused(archive(content=[row]), "too large")) < 60 * MB


def test_one_row_is_gone_before_the_next_is_read(stores):
    big = {**TEXT, "more": [[]] * 100_000}
    one = peak_of(lambda: backup.restore(archive(content=[big]), "test"))
    three = peak_of(lambda: backup.restore(archive(content=[big, {**big, "key": "a"}, {**big, "key": "b"}]), "test"))
    assert three < 1.3 * one


@pytest.mark.parametrize("name", ["media/a\0" + "\U0001f600" * 40, "media/" + "a" * 400])
def test_a_name_is_a_name(stores, name):
    """Everything after a NUL is kept twice and shown to nobody."""
    seed_content()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", '{"version": 1}')
        z.writestr("data.json", json.dumps(NOTHING))
        info = zipfile.ZipInfo("x")
        info.filename = name
        z.writestr(info, b"x")
    refused(buf.getvalue(), "valid")


def test_a_file_has_no_more_lists_than_that(stores):
    seed_content()
    refused(archive(**{f"l{n}": [] for n in range(200)}), "valid")


def test_opened_catalogues_are_remembered_by_their_size(stores):
    """Eleven links to catalogues of thirty megabytes each, and the server was
    gone after the fourth."""
    def catalogue(n: int, size: int) -> dict:
        text = json.dumps({"products": [{"name": "a", "desc": "\U0001f600" * 5000}] * size},
                          ensure_ascii=False)
        return share_row(id=n, token_hash=cs.hash_token(f"T{n}"), pdf_file="", snapshot=text)

    assert backup.restore(spelled_out(catalogueShares=[
        catalogue(n, 500 if n < 5 else 1) for n in range(1, 12)]), "test")["refused"] == 0
    cs._SNAPSHOTS.clear()
    for n in range(1, 12):
        row, _ = cs.resolve(f"T{n}")
        assert cs.snapshot_of(row)["products"]
        kept = sum(entry[2] for entry in cs._SNAPSHOTS.values())
        assert kept <= cs._SNAPSHOT_BYTES or len(cs._SNAPSHOTS) == 1
        assert row["token_hash"] in cs._SNAPSHOTS, "the one that was opened last"
    assert len(cs._SNAPSHOTS) == cs._SNAPSHOT_MAX, "small ones as many as before"


def test_one_thread_reads_them_whoever_opens_them(stores, monkeypatch):
    """Each thread keeps some of the memory it has worked in. Eleven visitors
    who opened the heaviest eleven together were eleven threads."""
    backup.restore(archive(catalogueShares=[
        share_row(id=n, token_hash=cs.hash_token(f"T{n}"), pdf_file="",
                  snapshot='{"products": [{"name": "Bottle"}]}') for n in range(1, 9)]), "test")
    readers, real = set(), cs._parse_snapshot
    monkeypatch.setattr(cs, "_parse_snapshot", lambda raw: readers.add(threading.get_ident()) or real(raw))
    cs._SNAPSHOTS.clear()
    rows = [cs.resolve(f"T{n}")[0] for n in range(1, 9)]
    with ThreadPoolExecutor(8) as visitors:
        found = list(visitors.map(cs.index_payload, rows))
    assert len(found) == 8 and all(f["items"] for f in found)
    assert len(readers) == 1 and threading.get_ident() not in readers


@pytest.mark.parametrize("more,whole", [
    ({"name": "n" * 3000}, True), ({"name": "n" * 5000}, False), ({"cats": ["c" * 500] * 10}, False),
    ({"code": "1" * 5000}, False), ({"stockText": "1" * 5000}, False), ({"desc": "d" * 9000}, True)])
def test_the_first_page_of_a_catalogue_is_a_short_one(stores, more, whole):
    """Everybody who opens the link is sent the name and the categories of all
    five hundred at once."""
    row = share_row(pdf_file="", snapshot=json.dumps({"products": [{"name": "a", **more}]}))
    info = backup.restore(archive(catalogueShares=[row]), "test")
    assert info["restoredShares"] == whole and info["refused"] == (not whole)


@pytest.mark.skipif(platform.libc_ver()[0] != "glibc", reason="this is about its memory")
def test_memory_that_is_done_with_goes_back_to_the_system():
    """It was kept for the next time, up to 64 MB for each thread that ever
    read something large. Nothing was wrong with the backup that ended the
    server: the visitors before it were."""
    code = """if True:
        import re, sys, threading
        import server.main

        def used():
            return int(re.search(r"RssAnon:\\s+(\\d+)", open("/proc/self/status").read())[1]) // 1024

        def large():
            for _ in range(3):
                everybody.wait()
                text = bytearray(b"x") * (12 << 20)
                small.append(bytearray(2000))     # what is still in use beside it
                everybody.wait()
                del text

        small, everybody, was = [], threading.Barrier(6), used()
        them = [threading.Thread(target=large) for _ in range(6)]
        [t.start() for t in them]
        [t.join() for t in them]
        print(used() - was)
    """
    done = subprocess.run([sys.executable, "-c", code], cwd=config.BASE_DIR, capture_output=True,
                          text=True, timeout=60)
    assert int(done.stdout) < 15, done.stderr


TOO_LONG = {**TEXT, "value": "x" * (backup.MAX_ROW + MB)}


@pytest.mark.parametrize("row", [TOO_LONG, '{"a": tru' + " " * 2 * MB], ids=["too long", "not JSON"])
@pytest.mark.parametrize("how", ["inspect", "restore", "web inspect", "web restore"])
def test_a_backup_that_was_refused_is_forgotten(stores, how, row):
    """An error keeps every step it came through, and those the text they were
    reading. A file of 112 KB, refused twelve times, ended the server."""
    seed_content()
    blob = archive(content=[row]) if row is TOO_LONG else in_one('{"content": [' + row)
    if how.startswith("web "):
        c, head = signed_in()

        def ask():
            assert send(c, head, blob, how[4:]).status_code == 400
    else:
        def ask():
            with pytest.raises(backup.BackupError):
                getattr(backup, how)(io.BytesIO(blob), *["test"][:how == "restore"])
    ask()
    gc.collect()
    gc.disable()
    tracemalloc.start()
    try:
        for _ in range(6):
            ask()
        assert tracemalloc.get_traced_memory()[0] < 3 * MB
    finally:
        tracemalloc.stop()
        gc.enable()


def test_and_so_is_one_that_could_not_be_made(stores, monkeypatch):
    backup.restore(archive(rentals=rows_of("rentals", 3, "word " * 300)), "test")
    monkeypatch.setitem(backup.MOST, "rentals", (1, 10 ** 9))
    gc.collect()
    with pytest.raises(backup.BackupError) as found:
        backup.create_set()
    names = [f.name for f in found.traceback]
    assert "_finish_set" not in names and found.value.__context__ is None


def in_one(data: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", '{"version": 1}')
        z.writestr("data.json", data)
    return buf.getvalue()


@pytest.mark.skipif(platform.libc_ver()[0] != "glibc", reason="this is about its memory")
@pytest.mark.parametrize("refused", [False, True])
def test_and_so_does_what_was_in_small_pieces(tmp_path, refused):
    """Fifty thousand names are not one large block. Each thread that had read
    such a file kept 40 to 70 MB, and the panel's work goes to any of forty."""
    names = [f"media/{n:05d}\U0001f600" + "a" * 103 for n in range(20_000)]
    names += names[:1] if refused else []         # the same name twice
    (tmp_path / "b.zip").write_bytes(archive([(name, b"") for name in names]))
    code = """if True:
        import re, sys, threading
        import server.main
        from server import backup

        def used():
            return int(re.search(r"RssAnon:\\s+(\\d+)", open("/proc/self/status").read())[1]) // 1024

        def check(turn, after):
            turn.wait()
            try:
                said = bool(backup.inspect(open(sys.argv[1], "rb")))
            except backup.BackupError:
                said = "refused"
            assert said == (sys.argv[2] or True)
            after.set()
            everybody.wait()                      # a thread that has ended gives its own back

        everybody, was = threading.Barrier(7), used()
        turns = [threading.Event() for _ in range(7)]
        them = [threading.Thread(target=check, args=pair) for pair in zip(turns, turns[1:])]
        [t.start() for t in them]
        turns[0].set()
        turns[-1].wait()
        print(used() - was)
        everybody.wait()
    """
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "b.zip"),
                           "refused" if refused else ""], cwd=config.BASE_DIR,
                          capture_output=True, text=True, timeout=100)
    assert int(done.stdout) < 25, done.stderr


def test_only_as_many_files_as_a_form_has(stores):
    c, head = signed_in()
    blob = archive(content=[])
    for path, most in (("/api/admin/backup/inspect", 1), ("/api/admin/rentals/import/validate", 2)):
        files = [("file", (f"{n}.zip", blob, "application/zip")) for n in range(most + 1)]
        assert c.post(path, headers=head, files=files).status_code == 400


@pytest.mark.parametrize("what", ["pictures", "text"])
def test_what_is_too_much_is_not_written_first(stores, monkeypatch, what):
    seed_content()
    media.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    (media.MEDIA_DIR / PICTURE["file"]).write_bytes(photo(5000))
    monkeypatch.setattr(backup, "MAX_SET_BYTES" if what == "pictures" else "MAX_SET_DATA_BYTES", 40)
    monkeypatch.setattr(backup._Part, "add", lambda *a: pytest.fail("written all the same"))
    with pytest.raises(backup.BackupError, match="too large"):
        backup.create_set()
