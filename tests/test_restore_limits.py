"""What a backup may cost the server it is restored on.

The website runs in a process that may use 512 MB of memory, on a disk it
shares with other systems. Each file of a backup had limits of its own, and
there can be two hundred files: together they could be sixteen gigabytes to
keep and eighty to unpack, and four files of seven kilobytes each could take
almost a gigabyte of memory. So the limits here are about all the files of a
backup together, and about what is in memory at one time.
"""
from __future__ import annotations

import io
import json
import shutil
import struct
import tracemalloc
import zipfile

import pytest
from starlette.datastructures import UploadFile

from server import backup, catalogue_share as cs, config, media
from server.security import MAX_STRUCTURE, json_structure

from tests.backup_helpers import WEBP, library_name, photo, put_shares
from tests.test_backup_restore import (NOTHING, archive, content_rows, seed_content,  # noqa: F401
                                       share_row, signed_in, stores)
from tests.test_backup_sets import send
from tests.test_restore_preserves import in_files
from tests.test_restore_safety import TEXT

MB = 1024 * 1024
GB = 1024 * MB


def waiting() -> list:
    return sorted(p.name for p in (config.RUNTIME_DIR / "backup-parts").rglob("*") if p.is_file())


def peak_of(work) -> int:
    tracemalloc.start()
    try:
        work()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def disk(monkeypatch, free: int, total: int = 96 * GB) -> None:
    found = shutil.disk_usage(".")._replace(total=total, used=total - free, free=free)
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _: found)


# ---------------- memory ----------------

def catalogues(count: int) -> list[dict]:
    """`count` shared catalogues of about 300 KB of text."""
    products = [{"name": f"Bottle {n}", "desc": "A bottle for water. " * 30} for n in range(480)]
    text = json.dumps({"title": "Summer gifts", "products": products})
    return [share_row(id=n, token_hash=cs.hash_token(str(n)), pdf_file="", pdf_bytes=0, allow_pdf=0,
                      snapshot=text) for n in range(1, count + 1)]


def test_the_memory_a_backup_takes_does_not_grow_with_the_backup(stores, monkeypatch):
    monkeypatch.setattr(backup, "DATA_PART_BYTES", MB)
    seed_content()
    made, back, info = [], [], {}

    def restore_all() -> None:
        for n in range(1, info["parts"] + 1):
            with backup.part_path(info["set"], n).open("rb") as f:
                assert backup.restore(f, "test")["refused"] == 0

    for count in (5, 25):
        put_shares(catalogues(count))
        made.append(peak_of(lambda: info.update(backup.create_set())))
        put_shares([])
        back.append(peak_of(restore_all))
        assert len(cs.listing()) == count
    assert 25 * len(catalogues(1)[0]["snapshot"]) > 7 * MB
    assert max(made + back) < 7 * MB
    assert made[1] < made[0] + MB and back[1] < back[0] + MB


def test_one_row_of_a_backup_cannot_be_made_of_millions_of_values(stores):
    """Eight MB to read, and two hundred to hold."""
    blob = archive(x=[[{}] * 2_600_000])
    assert len(blob) < 50_000

    def refused():
        with pytest.raises(backup.BackupError, match="too large"):
            backup.inspect(blob)
    assert peak_of(refused) < 60 * MB


def test_nor_can_a_shared_catalogue_inside_one(stores):
    raw = '{"products":[],"title":[' + "{}," * 900_000 + "{}]}"
    row = share_row(snapshot=raw, pdf_file="")
    blob = archive(catalogueShares=[row])
    info = {}
    assert peak_of(lambda: info.update(backup.restore(blob, "test"))) < 60 * MB
    assert info["refused"] == 1 and cs.listing() == []


@pytest.mark.parametrize("text,outside", [
    ('{"a": "b"}', 4 + 2 * 4), (r'["x\"y,,,,", 1]', 5 + 4), (r'["\\", "\\\"", 2]', 7 + 2 * 4),
    ('["never closed,,,', 1 + 4), ("", 0)])
def test_what_is_text_and_what_is_not(text, outside):
    """And that there is a text at all takes about as much room as four signs."""
    assert json_structure(text) == outside


@pytest.mark.parametrize("words", ["ب, ", "word, ", "😀 ", '5" x 7" tray. ', '12"x4"\\ '])
def test_the_longest_real_catalogue_is_well_inside_the_limits(words):
    """An inch mark is four characters by the time it is in a row: a catalogue
    of trays and screens is twice as long as one of chairs."""
    from server import catalogue

    item = {"id": "1", "code": words * 200, "name": words * 3000, "description": words * 5000,
            "available": 10 ** 9, "availableKnown": True, "categories": [words * 90] * 9,
            "options": [words * 90] * 50, **{k: words * 900 for k, _ in catalogue.SPEC_FIELDS}}
    product = cs.snapshot_product(catalogue.to_dto(item), ["a" * 64] * 3, {})
    text = json.dumps({"title": "x", "products": [product] * catalogue.MAX_ITEMS}, ensure_ascii=False)
    row = json.dumps(share_row(snapshot=text), ensure_ascii=False)
    assert 1.1 * len(row) < backup.MAX_ROW
    assert 2.5 * json_structure(text) < MAX_STRUCTURE


def test_nor_are_they_higher_than_the_server_was_measured_with():
    """At 8 MB and a million values, eleven rows that kept to them ended it."""
    assert backup.MAX_ROW <= 5 * MB and MAX_STRUCTURE <= 500_000


def test_the_longest_real_design_is_inside_them_too():
    from server import design

    look = {"color": "#112233", "background-image": "/media/0123456789abcdef.webp"}
    styles = {"base": {}, "tablet": {}, "mobile": {}}
    for prop in design.STYLE_PROPS:
        for value in ("#112233", "10px", "700", "center", "none", "1.5", "left", "uppercase", "row",
                      "cover", "0.5", "auto", "no-repeat", "solid", "italic", "underline", "flex"):
            try:
                design.validate_doc({"elements": {"main": {"styles": {"base": {prop: value}}}}})
            except design.DesignError:
                continue
            look[prop] = value
            break
    assert len(look) == len(design.STYLE_PROPS) + 1
    doc = {"elements": {f"main>section:nth-of-type({n})>div:nth-of-type(1)": {
        "styles": dict.fromkeys(styles, look), "text": "A " * 1900} for n in range(200)}}
    design.validate_doc(doc)
    text = json.dumps(doc, ensure_ascii=False)
    assert 1.5 * json_structure(text) < MAX_STRUCTURE and 1.4 * len(json.dumps(text)) < backup.MAX_ROW


def test_a_list_of_names_as_long_as_the_file_is_not_read(stores):
    """Seventy-five megabytes that are nothing but the names of files took
    almost a gigabyte before anybody could count them."""
    size = 9 * MB
    blob = b"\0" * size + struct.pack("<4s4H2IH", b"PK\5\6", 0, 0, 9, 9, size, 0, 0)

    def refused():
        with pytest.raises(backup.BackupError, match="too large"):
            backup.inspect(blob)
    assert peak_of(refused) < 20 * MB


def test_an_upload_is_not_read_into_memory(stores, monkeypatch):
    """It is on the disk by then, and goes from there."""
    seed_content()
    c, head = signed_in()

    async def read(self, size=-1):
        raise AssertionError("read whole")
    monkeypatch.setattr(UploadFile, "read", read)
    blob = archive(content=[{**TEXT, "value": "From the backup"}])
    assert send(c, head, blob, "inspect").json()["counts"]["content"] == 1
    assert send(c, head, blob).json()["refused"] == 0
    assert content_rows() == ["From the backup"]


def test_a_document_too_large_to_look_through_costs_its_share_the_download(stores, monkeypatch):
    monkeypatch.setattr(backup, "MAX_DOCUMENT_BYTES", 1000)
    info = backup.restore(archive([("catalogue-shares/share-7.pdf", b"%PDF-1.4" + b"x" * 1000)],
                                  catalogueShares=[share_row(snapshot='{"products": []}')]), "test")
    assert info["restoredShares"] == 1 and info["refused"] == 2
    assert not list(cs.pdf_dir().glob("*.pdf"))


# ---------------- all the files of a backup together ----------------

def two_files(**more) -> list[bytes]:
    """A whole backup in two files, both of them well inside the limits of one."""
    first, second = in_files(
        {**NOTHING, "content": [{**TEXT, "key": f"hero.a{n}", "value": "x" * 500} for n in range(5)]},
        {"content": [{**TEXT, "key": f"hero.b{n}", "value": "x" * 500} for n in range(5)]})
    out = []
    for n, blob in enumerate((first, second)):
        buf = io.BytesIO(blob)
        with zipfile.ZipFile(buf, "a") as z:
            for m in range(3):
                picture = photo(2000)
                z.writestr("media/" + library_name(picture), picture)
        out.append(buf.getvalue())
    return out


def sizes(blobs: list[bytes]) -> dict[str, int]:
    archives = [zipfile.ZipFile(io.BytesIO(b)) for b in blobs]
    return {"MAX_SET_BYTES": sum(m.file_size for z in archives for m in z.infolist()),
            "MAX_SET_DATA_BYTES": sum(z.getinfo("data.json").file_size for z in archives),
            "MAX_MEMBERS": sum(len(z.namelist()) for z in archives),
            "MAX_SET_ROWS": 10}


@pytest.mark.parametrize("limit", ["MAX_SET_BYTES", "MAX_SET_DATA_BYTES", "MAX_MEMBERS", "MAX_SET_ROWS"])
def test_what_is_too_much_together_is_refused_with_nothing_changed(stores, monkeypatch, limit):
    seed_content()
    blobs = two_files()
    monkeypatch.setattr(backup, limit, sizes(blobs)[limit] - 1)
    for blob in blobs:
        backup.inspect(blob)                  # each of them alone is not
    assert backup.restore(blobs[0], "test")["waiting"]
    with pytest.raises(backup.BackupError, match="too large.*Nothing was changed"):
        backup.restore(blobs[1], "test")
    assert content_rows() == ["Kept"] and not list(media.MEDIA_DIR.glob("*.webp"))
    assert waiting() == [], "nor does it stay on the disk"

    monkeypatch.setattr(backup, limit, sizes(blobs)[limit])
    assert [backup.restore(b, "test")["refused"] for b in blobs] == [0, 0]
    assert len(content_rows()) == 10


def test_files_that_are_kept_are_counted_as_they_arrive(stores, monkeypatch):
    """Or two hundred of them would be there before anybody added them up."""
    files = [archive([("media/" + library_name(p := photo(4000)), p)],
                     manifest={"version": 2, "set": "ab" * 8, "part": n, "parts": 200},
                     **NOTHING) for n in range(1, 6)]
    monkeypatch.setattr(backup, "MAX_SET_BYTES", 4 * len(files[0]))
    for f in files[:3]:
        assert backup.restore(f, "test")["waiting"]
    assert backup.restore(files[0], "test")["have"] == [1, 2, 3], "one sent twice is there once"
    with pytest.raises(backup.BackupError, match="too large"):
        [backup.restore(f, "test") for f in files[3:]]
    assert waiting() == []


def test_a_backup_that_would_be_refused_is_not_made(stores, monkeypatch):
    seed_content()
    media.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    for _ in range(4):
        picture = photo(4000)
        (media.MEDIA_DIR / library_name(picture)).write_bytes(picture)
    assert backup.create_set()["refused"] == 0
    for limit, most in (("MAX_SET_BYTES", 14_000), ("MAX_MEMBERS", 5), ("MAX_SET_ROWS", 0)):
        with monkeypatch.context() as limited:
            limited.setattr(backup, limit, most)
            before = waiting()
            with pytest.raises(backup.BackupError, match="too large for the panel to restore"):
                backup.create_set()
            assert waiting() == before


def test_what_the_zip_itself_takes_counts_too(stores, monkeypatch):
    """A restore adds up the files as they were uploaded. Many small pictures
    are more as a zip than they are unpacked."""
    media.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    for _ in range(80):
        picture = photo(100)
        (media.MEDIA_DIR / library_name(picture)).write_bytes(picture)
    made = backup.create_set()["bytes"]
    with zipfile.ZipFile(next((config.RUNTIME_DIR / "backup-parts").rglob("part-1.zip"))) as z:
        assert sum(m.file_size for m in z.infolist()) < made - 1000
    monkeypatch.setattr(backup, "MAX_SET_BYTES", made - 500)
    with pytest.raises(backup.BackupError, match="too large for the panel to restore"):
        backup.create_set()


def test_the_limit_is_two_gigabytes_unless_the_server_says_otherwise():
    assert backup.MAX_SET_BYTES == config.BACKUP_MAX_BYTES == 2 * GB


# ---------------- the disk ----------------

@pytest.mark.parametrize("total,free", [(96 * GB, int(4.8 * GB)), (500 * GB, 5 * GB), (20 * GB, GB)])
def test_what_stays_free_for_everybody_else(total, free):
    assert abs(backup._keep_free(total) - free) < MB


def test_a_restore_is_not_started_on_a_disk_it_would_fill(stores, monkeypatch):
    seed_content()
    blob = archive([("media/" + library_name(WEBP), WEBP)], content=[])
    disk(monkeypatch, free=int(4.8 * GB) + 1000)
    with pytest.raises(backup.BackupNotNow, match="not enough room.*Nothing was changed"):
        backup.restore(blob, "test")
    assert content_rows() == ["Kept"] and not list(media.MEDIA_DIR.glob("*.webp"))
    assert not list(config.RUNTIME_DIR.glob(".restoring-*"))
    disk(monkeypatch, free=5 * GB)
    backup.restore(blob, "test")
    assert content_rows() == []


def test_a_backup_is_not_made_on_a_disk_it_would_fill(stores, monkeypatch):
    media.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    picture = photo(3 * MB)
    (media.MEDIA_DIR / library_name(picture)).write_bytes(picture)
    keep = backup._keep_free(96 * GB)
    disk(monkeypatch, free=keep + 2 * MB)
    with pytest.raises(backup.BackupNotNow, match="not enough room"):
        backup.create_set()
    assert waiting() == []
    disk(monkeypatch, free=keep + 4 * MB)
    assert backup.create_set()["refused"] == 0


def test_a_file_is_not_kept_on_a_disk_it_would_fill(stores, monkeypatch):
    blobs = two_files()
    backup.restore(blobs[0], "test")
    disk(monkeypatch, free=int(4.8 * GB) + len(blobs[1]) + len(blobs[0]))
    with pytest.raises(backup.BackupNotNow, match="not enough room"):
        backup.restore(blobs[1], "test")
    assert waiting() == ["1.zip"], "what is there already stays"
    disk(monkeypatch, free=50 * GB)
    assert backup.restore(blobs[1], "test")["refused"] == 0


def test_no_room_for_another_backup_does_not_cost_the_one_that_waits(stores, monkeypatch):
    first, other = two_files()[0], archive(manifest={"version": 2, "set": "cd" * 8, "part": 1, "parts": 2})
    backup.restore(first, "test")
    disk(monkeypatch, free=GB)
    with pytest.raises(backup.BackupNotNow, match="not enough room"):
        backup.restore(other, "test")
    assert waiting() == ["1.zip"] and backup._held("ab" * 8, 1).is_file()
    # what the waiting one takes is room as well, because it goes
    disk(monkeypatch, free=backup._keep_free(96 * GB) + 2 * len(other) + 10 - len(first))
    assert backup.restore(other, "test")["waiting"]
    assert waiting() == ["1.zip"] and backup._held("cd" * 8, 1).is_file()


def test_a_backup_that_only_lacks_room_can_be_finished_later(stores, monkeypatch):
    """Everything has arrived. Nothing is wrong with it, so it is not thrown away."""
    blobs = two_files()
    backup.restore(blobs[0], "test")
    monkeypatch.setattr(backup, "_check_room", lambda need, seen=[]: seen.append(need) or (
        (_ for _ in ()).throw(backup.BackupNotNow("not enough room")) if len(seen) == 2 else None))
    with pytest.raises(backup.BackupNotNow):
        backup.restore(blobs[1], "test")
    assert waiting() == ["1.zip", "2.zip"]
    assert backup.restore(blobs[0], "test")["refused"] == 0
    assert waiting() == []


def test_the_panel_is_told_that_there_is_no_room(stores, monkeypatch):
    c, head = signed_in()
    disk(monkeypatch, free=GB)
    answer = send(c, head, archive(content=[]))
    assert answer.status_code == 400 and "not enough room" in answer.json()["detail"]


# ---------------- and while it waits ----------------

def test_a_file_that_was_damaged_while_it_waited_is_noticed_before_anything_changes(stores):
    seed_content()
    blobs = two_files()
    backup.restore(blobs[0], "test")
    held = next((config.RUNTIME_DIR / "backup-parts").rglob("1.zip"))
    raw = bytearray(held.read_bytes())
    with zipfile.ZipFile(io.BytesIO(bytes(raw))) as z:
        name = next(n for n in z.namelist() if n.startswith("media/"))
        raw[z.getinfo(name).header_offset + 200] ^= 0xFF
    held.write_bytes(raw)
    with pytest.raises(backup.BackupError, match="damaged. Nothing was changed"):
        backup.restore(blobs[1], "test")
    assert content_rows() == ["Kept"] and not list(media.MEDIA_DIR.glob("*.webp"))
    assert waiting() == [] and not list(config.RUNTIME_DIR.glob(".restoring-*"))
