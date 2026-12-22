"""One shared catalogue, one document, and only the fields a client may read.

A share row can arrive in an uploaded backup, so neither the file name it
carries nor the snapshot inside it proves anything. What is held here is that
a catalogue can only ever serve, delete, carry or replace **its own** document
— in the restore, on the public address, when it is revoked, when it is swept
and when it is backed up — and that a snapshot gives a visitor the fields the
panel writes and nothing else, whatever else it holds.
"""
from __future__ import annotations

import io
import json
import time
import zipfile
import zlib

import pytest
from fastapi.testclient import TestClient

from server import adminauth as aa
from server import backup, catalogue as cat, catalogue_share as cs
from server.main import app

from tests.backup_helpers import carried, drawn, put_shares
from tests.test_backup_restore import (TOKEN, archive, share_row, signed_in,  # noqa: F401
                                       stores)

OTHER = "U" * 22
MINE, THEIRS = b"%PDF-1.4 the first client's", b"%PDF-1.4 the second client's"


def second(**over) -> dict:
    return share_row(**{"id": 8, "token_hash": cs.hash_token(OTHER), "title": "Autumn gifts",
                        "pdf_file": "share-8.pdf", **over})


#: what a document is called on this server: the share's number and its link
SEVEN, EIGHT = cs.pdf_name(share_row()), cs.pdf_name(second())


def documents() -> dict:
    return {p.name: p.read_bytes() for p in cs.pdf_dir().glob("*.pdf")}


def pdf(token: str):
    return TestClient(app).get(f"/catalogue/{token}/pdf")


def put_in_database(share_id: int, **columns) -> None:
    with aa._lock:
        for name, value in columns.items():
            aa._connect().execute(f"UPDATE catalogue_shares SET {name}=? WHERE id=?",
                                  (value, share_id))
        aa._connect().commit()
    cs.forget_all()


@pytest.fixture
def two(stores):
    """Two clients, two links, two documents."""
    info = backup.restore(archive(
        [("catalogue-shares/share-7.pdf", MINE), ("catalogue-shares/share-8.pdf", THEIRS)],
        catalogueShares=[share_row(), second()]), "test")
    assert info["refused"] == 0
    assert pdf(TOKEN).content == MINE and pdf(OTHER).content == THEIRS


# ---------------- on the way in ----------------

@pytest.mark.parametrize("name", ["share-8.pdf", "share-07.pdf", "share-70.pdf", "share-7.pdf ",
                                  "SHARE-7.PDF", "share-७.pdf"])
def test_a_restored_share_may_only_name_its_own_document(stores, name):
    info = backup.restore(archive(
        [("catalogue-shares/share-7.pdf", MINE), ("catalogue-shares/share-8.pdf", THEIRS)],
        catalogueShares=[share_row(pdf_file=name), second()]), "test")
    assert pdf(TOKEN).status_code == 404
    assert pdf(OTHER).content == THEIRS
    assert documents() == {EIGHT: THEIRS}                 # nor is the unclaimed one written
    assert info["refused"] == 2
    index = TestClient(app).get(f"/catalogue/{TOKEN}/index.json").json()
    assert index["allowPdf"] is False                     # no button that would answer 404


def test_a_restored_share_cannot_pick_up_a_document_that_was_already_here(stores, two):
    """Share 7 on this server is one client's; share 7 in the backup is
    another's. Without the document in the archive, the file left on the disk
    under the same number would have answered the wrong link."""
    third = "V" * 22
    info = backup.restore(archive(catalogueShares=[
        share_row(token_hash=cs.hash_token(third), title="Somebody else")]), "test")
    assert info["refused"] == 1
    assert pdf(third).status_code == 404
    assert documents() == {}                              # and nothing is left of the others


@pytest.mark.parametrize("over", [{"revoked_at": 5}, {"expires_at": 5}, {"snapshot": ""},
                                  {"pdf_file": ""}, {"allow_pdf": 0}])
def test_a_document_nobody_may_open_is_not_put_back(stores, over):
    info = backup.restore(archive([("catalogue-shares/share-7.pdf", MINE)],
                                  catalogueShares=[share_row(**over)]), "test")
    assert documents() == {}
    # a link that ran out since the backup was made is not something refused
    assert info["refused"] == 0 if "expires_at" in over else info["refused"] >= 1


def test_a_document_without_a_share_is_not_put_back(stores):
    info = backup.restore(archive([("catalogue-shares/share-7.pdf", MINE)]), "test")
    assert documents() == {} and info["refused"] == 1


@pytest.mark.parametrize("copy", [
    {"token_hash": cs.hash_token(OTHER)},                 # the same number twice
    {"id": 9, "pdf_file": ""},                            # the same link twice
])
def test_a_second_share_cannot_take_the_place_of_the_first(stores, copy):
    info = backup.restore(archive(
        [("catalogue-shares/share-7.pdf", MINE)],
        catalogueShares=[share_row(), share_row(title="Impostor", **copy)]), "test")
    assert info["refused"] == 1
    assert [s["title"] for s in cs.listing()] == ["Summer gifts"]
    assert pdf(TOKEN).content == MINE


@pytest.mark.parametrize("over", [{"token_hash": ""}, {"token_hash": "x"}, {"id": 0},
                                  {"id": -7}, {"market": "mars"}])
def test_a_share_that_is_not_one_of_ours_is_left_out(stores, over):
    assert backup.restore(archive(catalogueShares=[share_row(**over)]), "test")["refused"] >= 1
    assert cs.listing() == []


# ---------------- a row that is already in the database ----------------

def test_one_catalogue_cannot_download_revoke_carry_or_sweep_away_anothers(two):
    # the other share's document, and its own number with the other one's link
    for name in (EIGHT, "share-8.pdf", EIGHT.replace("share-8", "share-7")):
        put_in_database(7, pdf_file=name, expires_at=None, snapshot=json.dumps({"products": []}))
        (cs.pdf_dir() / name).write_bytes(THEIRS)
        assert pdf(TOKEN).status_code == 404

        names = {r["id"]: r["pdf_file"] for r in carried()[0]}
        assert names == {7: "", 8: "share-8.pdf"}

        put_in_database(7, expires_at=5)
        cs.cleanup()
        assert documents()[EIGHT] == THEIRS and pdf(OTHER).content == THEIRS

    put_in_database(7, expires_at=None, pdf_file=EIGHT, snapshot=json.dumps({"products": []}))
    cs.revoke(7, "test")
    assert documents()[EIGHT] == THEIRS and pdf(OTHER).content == THEIRS


def test_revoking_and_expiring_still_remove_its_own(two):
    cs.revoke(7, "test")
    assert SEVEN not in documents() and pdf(TOKEN).status_code == 404
    put_in_database(8, expires_at=int(time.time()) - 5)
    cs.cleanup()
    assert documents() == {}


def test_the_sweep_removes_a_document_no_live_share_owns(two):
    (cs.pdf_dir() / "share-99.pdf").write_bytes(b"%PDF left behind")
    put_in_database(7, pdf_file="")
    cs.cleanup()
    assert len(documents()) == 3              # it may belong to a share being made this minute
    cs.cleanup(grace=0)
    assert documents() == {EIGHT: THEIRS}


# ---------------- while a restore is running ----------------

def before_links_were_in_the_name() -> None:
    """The documents of a server that has not made or restored one since."""
    for share_id, name in ((7, SEVEN), (8, EIGHT)):
        (cs.pdf_dir() / name).rename(cs.pdf_dir() / f"share-{share_id}.pdf")
        put_in_database(share_id, pdf_file=f"share-{share_id}.pdf")


@pytest.mark.parametrize("old_names", [False, True])
def test_a_link_opened_during_a_restore_never_gets_another_clients_document(
        two, monkeypatch, old_names):
    """The files go into place a moment before the database does, and for that
    moment the old rows still answer. A backup of another server can use the
    same numbers for other clients."""
    if old_names:
        before_links_were_in_the_name()
    third = "V" * 22
    blob = archive([("catalogue-shares/share-7.pdf", THEIRS), ("catalogue-shares/share-8.pdf", b"%PDF-1.4 a third")],
                   catalogueShares=[second(id=7, pdf_file="share-7.pdf"),
                                    share_row(id=8, token_hash=cs.hash_token(third), pdf_file="share-8.pdf")])
    seen = []
    real = backup._Swap.put

    def put(self):
        real(self)
        seen.append((pdf(TOKEN).content, pdf(OTHER).content))

    monkeypatch.setattr(backup._Swap, "put", put)
    assert backup.restore(blob, "test")["refused"] == 0
    assert seen == [(MINE, THEIRS)]
    assert pdf(TOKEN).status_code == 404
    assert pdf(OTHER).content == THEIRS and pdf(third).content == b"%PDF-1.4 a third"
    assert len(documents()) == 2                          # the ones from before are gone


def test_documents_from_before_links_were_in_the_name_still_belong_to_their_share(two):
    before_links_were_in_the_name()
    assert pdf(TOKEN).content == MINE and pdf(OTHER).content == THEIRS
    blob, manifest = backup.create()
    assert manifest["refused"] == manifest["missing"] == 0
    cs.cleanup(grace=0)
    assert len(documents()) == 2
    assert backup.restore(blob, "test")["refused"] == 0
    assert documents() == {SEVEN: MINE, EIGHT: THEIRS}
    assert pdf(TOKEN).content == MINE and pdf(OTHER).content == THEIRS
    before_links_were_in_the_name()
    cs.revoke(7, "test")
    assert documents() == {"share-8.pdf": THEIRS}


# ---------------- what a restored document says ----------------

def test_a_restored_document_that_states_a_price_is_not_published(stores):
    clean, priced = drawn("Bottle", "24 units"), drawn("Bottle", "SAR 45")
    info = backup.restore(archive(
        [("catalogue-shares/share-7.pdf", priced), ("catalogue-shares/share-8.pdf", clean)],
        catalogueShares=[share_row(), second()]), "test")
    assert info["refused"] >= 1
    assert pdf(TOKEN).status_code == 404 and documents() == {EIGHT: clean}
    assert TestClient(app).get(f"/catalogue/{TOKEN}").status_code == 200


@pytest.mark.parametrize("body", [
    b"%PDF-1.4 " + b"1 0 obj << >> stream\n" * 200_000,
    b"%PDF-1.4 1 0 obj << >>stream\n" + zlib.compress(b"BT " * 5_000_000) + b"\nendstream",
    b"%PDF-1.4 " + (b"1 0 obj << >>stream\n" + zlib.compress(b"\0" * 60_000_000) + b"\nendstream\n") * 40,
    b"%PDF-1.4 " + (b"1 0 obj << >>stream\n" + zlib.compress(b"\0" * 60_000_000)[:-9] + b"\nendstream\n") * 60,
    b"%PDF-1.4 1 0 obj << >>stream\n" + zlib.compress(b"BT (" + b"\\(" * 3_000_000 + b" ET") + b"\nendstream",
    b"%PDF-1.4 " + b">>stream\nendstream" * 5_000_000,
], ids=["never closed", "a block never closed", "unpacks to gigabytes", "gigabytes that are cut short",
        "a string of brackets never closed", "a million streams with nothing in them"])
def test_a_document_made_to_waste_time_does_not(stores, body):
    began = time.monotonic()
    backup.restore(archive([("catalogue-shares/share-7.pdf", body)],
                           catalogueShares=[share_row()]), "test")
    assert time.monotonic() - began < 6


def page(text: bytes) -> bytes:
    return b"%PDF-1.4 1 0 obj << >>stream\n" + text + b"\nendstream"


def test_a_long_text_in_the_old_packing_does_not_fill_the_memory():
    import tracemalloc

    body = b"Gb" + b"5" * 6_000_000 + b"~>"
    tracemalloc.start()
    try:
        with pytest.raises(cat.CatalogueError, match="too large"):
            cat.extract_text(page(body))
        assert tracemalloc.get_traced_memory()[1] < 8 * len(body)
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("inside", [b"x" * 2_000_000, b"\\(" * 500_000, b"\\(" * 500_000 + b")"],
                         ids=["never closed", "brackets never closed", "a string of brackets"])
def test_a_long_string_does_not_fill_the_memory(inside):
    import tracemalloc

    body = b"BT (" + inside + b" ET"
    tracemalloc.start()
    try:
        cat.extract_text(page(body))
        assert tracemalloc.get_traced_memory()[1] < 8 * len(body)
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("pack", [zlib.compress, bytes], ids=["compressed", "as it is"])
def test_a_document_is_read_up_to_a_limit_and_refused_beyond_it(monkeypatch, pack):
    monkeypatch.setattr(cat, "MAX_TEXT_BYTES", 5_000)
    cat.assert_price_free(page(pack(b"BT (Bottle) Tj ET " * 200)))
    with pytest.raises(cat.CatalogueError, match="too large"):
        cat.assert_price_free(page(pack(b"BT (Bottle) Tj ET " * 300)))


def test_the_limit_does_not_end_where_it_is_used_up_exactly(monkeypatch):
    """One byte below nothing was read as "no limit" by the unpacking."""
    import tracemalloc

    monkeypatch.setattr(cat, "MAX_TEXT_BYTES", 5_000)
    bomb = b">>stream\n" + zlib.compress(b"\0" * 40_000_000) + b"\nendstream"
    for used in range(3_950, 4_050):
        tracemalloc.start()
        try:
            with pytest.raises(cat.CatalogueError, match="too large"):
                cat.assert_price_free(page(b"x" * used) + bomb)
            assert tracemalloc.get_traced_memory()[1] < 5_000_000, used
        finally:
            tracemalloc.stop()


def test_a_stream_costs_at_least_what_it_takes_to_read(monkeypatch):
    """In the old packing one can be long and say nothing."""
    monkeypatch.setattr(cat, "MAX_TEXT_BYTES", 100_000)
    silent = b">>stream\n!" + b" " * 10_000 + b"~>\nendstream"
    assert cat.extract_text(b"%PDF-1.4 " + silent * 9) == ""
    with pytest.raises(cat.CatalogueError, match="too large"):
        cat.extract_text(b"%PDF-1.4 " + silent * 20)
    picture = b"<< /Subtype /Image >>stream\nendstream "
    assert cat.extract_text(b"%PDF-1.4 " + picture * 90) == ""
    with pytest.raises(cat.CatalogueError, match="too large"):
        cat.extract_text(b"%PDF-1.4 " + picture * 110)


def test_the_limit_is_well_above_the_longest_catalogue_and_not_far_above():
    """A catalogue of 500 with every field full comes to 6 MB."""
    assert 12 * 1024 * 1024 <= cat.MAX_TEXT_BYTES <= 32 * 1024 * 1024


def many(text: bytes, total: int = 5) -> bytes:
    rows = [share_row(id=n, token_hash=cs.hash_token(str(n) * 22), pdf_file=f"share-{n}.pdf")
            for n in range(1, total + 1)]
    return archive([(f"catalogue-shares/share-{n}.pdf", page(text)) for n in range(1, total + 1)],
                   catalogueShares=rows)


def documents_with_a_link() -> list:
    return [s for s in cs.listing() if s["pdfBytes"]]


def test_small_files_that_unpack_to_a_lot_share_one_allowance(stores, monkeypatch):
    """Each has its own limit as well; a thousand of them that each unpack to
    that would hold every save up for as long."""
    blown_up = many(zlib.compress(b"BT (Bottle) Tj ET " * 10_000))
    assert backup.restore(blown_up, "test")["refused"] == 0
    backup.restore(archive(catalogueShares=[]), "test")              # or they are here already
    monkeypatch.setattr(backup, "MAX_DOCUMENT_TEXT", 500_000)        # two and a half of them
    info = backup.restore(blown_up, "test")
    assert info["refused"] == 6 and len(documents_with_a_link()) == 2 and len(cs.listing()) == 5


def test_a_tampered_backup_does_not_hold_up_every_save_for_long(stores):
    """The most a document may say, in the slowest way to say it, many times."""
    slow = zlib.compress(b"BT " + b"(a)" * 5_000_000 + b" ET", 9)
    began = time.monotonic()
    backup.restore(many(slow, 24), "test")
    assert time.monotonic() - began < 40
    assert len(documents_with_a_link()) <= 2


def test_padding_a_file_does_not_buy_it_a_larger_allowance(stores, monkeypatch):
    monkeypatch.setattr(backup, "MAX_DOCUMENT_TEXT", 400_000)        # two, and most of a third
    padded = zlib.compress(b"BT (Bottle) Tj ET " * 10_000) + b"\nendstream" + b" " * 1_000_000
    backup.restore(many(padded), "test")
    assert len(documents_with_a_link()) == 2


def test_a_backup_is_never_too_long_for_its_own_documents(stores, monkeypatch):
    """Eighty catalogues of 500 products came back with sixty-nine documents.
    What a real one says is in proportion to its size, however many there are."""
    import random

    words = random.Random(1)
    real = zlib.compress(b"".join(b"BT (%x) Tj ET " % words.getrandbits(64) for _ in range(2_000)))
    monkeypatch.setattr(backup, "MAX_DOCUMENT_TEXT", 0)
    assert backup.restore(many(real, 9), "test")["refused"] == 0
    assert len(documents_with_a_link()) == 9


def test_a_document_no_share_asks_for_is_not_even_read(stores, monkeypatch):
    read = []
    real = cat.assert_price_free
    monkeypatch.setattr(cat, "assert_price_free", lambda pdf, *a: read.append(pdf) or real(pdf, *a))
    info = backup.restore(archive(
        [("catalogue-shares/share-7.pdf", MINE), ("catalogue-shares/share-8.pdf", THEIRS),
         ("catalogue-shares/share-9.pdf", THEIRS)],
        catalogueShares=[share_row(), second(allow_pdf=0)]), "test")
    assert read == [MINE] and documents() == {SEVEN: MINE}
    assert info["refused"] >= 1


@pytest.mark.parametrize("body", [
    b"<html><script>alert(1)</script></html>", b"", b"MZ\x90\0" + MINE,
])
def test_a_document_that_is_not_one_is_not_handed_to_a_client(stores, body):
    info = backup.restore(archive([("catalogue-shares/share-7.pdf", body)],
                                  catalogueShares=[share_row()]), "test")
    assert info["refused"] >= 1 and documents() == {}
    assert pdf(TOKEN).status_code == 404


@pytest.mark.parametrize("shown", [b"SAR 45", b"Bottle"])
def test_a_document_whose_text_is_cut_short_is_not_taken_as_read(stores, shown):
    """Every reader still shows what comes before the cut, and nobody here
    can say what came after it."""
    text = b"BT (" + shown + b") Tj ET\n" + bytes(range(256)) * 40
    broken = b"%PDF-1.4 1 0 obj << /Filter /FlateDecode >>stream\n" + zlib.compress(text)[:-40] + b"\nendstream"
    with pytest.raises(cat.CatalogueError):
        cat.assert_price_free(broken)
    backup.restore(archive([("catalogue-shares/share-7.pdf", broken)],
                           catalogueShares=[share_row()]), "test")
    assert documents() == {}


# ---------------- while somebody else is being served ----------------

def test_a_restore_in_the_middle_of_a_page_does_not_swap_the_catalogue(stores):
    """The link was looked up, then a restore gave its number to somebody
    else, and only then is the catalogue behind that number read."""
    put_shares([share_row(snapshot=snapshot([{**PUBLIC, "name": "Mine"}]))])
    row, _ = cs.resolve(TOKEN)
    put_shares([second(id=7, snapshot=snapshot([{**PUBLIC, "name": "Theirs"}]))])
    assert cs.index_payload(row)["items"] == []
    assert cs.hashes_for(row) == frozenset()


def test_the_website_does_not_wait_for_a_long_catalogue(stores, monkeypatch):
    """Sweeping the store reads every live catalogue, and opening one for the
    first time reads all of it. Neither happens where everybody is served."""
    import asyncio

    where = []

    def off_the_loop(name):
        real = getattr(cs, name)

        def wrapped(*a, **k):
            try:
                asyncio.get_running_loop()
                where.append(name)
            except RuntimeError:
                pass
            return real(*a, **k)
        monkeypatch.setattr(cs, name, wrapped)

    for name in ("cleanup", "snapshot_of"):
        off_the_loop(name)
    put_shares([share_row(snapshot=snapshot([PUBLIC])), second()])
    c, head = signed_in()
    for leaf in ("index.json", "p/0.json", "i/" + "a" * 64 + ".webp"):
        cs.forget_all()
        c.get(f"/catalogue/{TOKEN}/{leaf}")
    monkeypatch.setattr(cs, "_last_cleanup", 0.0)
    assert c.get("/api/admin/jasani/catalogue/shares").status_code == 200
    assert c.post("/api/admin/jasani/catalogue/shares/revoke", json={"id": 8},
                  headers=head).json()["swept"] != {}
    assert where == []


def test_visitors_who_arrive_together_do_not_each_read_the_whole_catalogue(stores, monkeypatch):
    import threading

    put_shares([share_row(snapshot=snapshot([PUBLIC] * 50))])
    row, _ = cs.resolve(TOKEN)
    read, real = [], cs._parse_snapshot

    def slow(raw):
        read.append(1)
        time.sleep(0.1)
        return real(raw)

    monkeypatch.setattr(cs, "_parse_snapshot", slow)
    together = [threading.Thread(target=cs.hashes_for, args=(row,)) for _ in range(8)]
    for t in together:
        t.start()
    for t in together:
        t.join()
    assert len(read) == 1


def test_the_last_catalogues_opened_are_remembered_and_no_more():
    memory = {}
    for n in range(12):
        cs._keep(memory, 8, str(n), n)
        assert [v for _, v in memory.values()] == list(range(max(0, n - 7), n + 1))


def test_a_sweep_only_reads_which_pictures_are_named(stores, monkeypatch):
    """Sixty catalogues of five hundred products are read on every revoke, so
    the sweep does none of the work a page needs. A catalogue that may not be
    shown keeps its pictures: nothing here says it will not be again."""
    named, loose = "a" * 64, "b" * 64
    cs.assets_dir().mkdir(parents=True, exist_ok=True)
    for name in (named, loose):
        (cs.assets_dir() / f"{name}.webp").write_bytes(b"x")
    put_shares([share_row(snapshot=snapshot([PUBLIC])), second(snapshot="not one at all")])

    def not_here(*a, **k):
        raise AssertionError("a sweep does not read the words")

    for name in ("assert_snapshot_price_free", "_unnamed", "_public"):
        monkeypatch.setattr(cs, name, not_here)
    cs.cleanup(grace=0)
    assert [p.stem for p in cs.assets_dir().glob("*.webp")] == [named]


# ---------------- only what a visitor may read ----------------

SECRETS = {"price": 45, "list_price": 45, "retail_price": 60, "blocked_qty": 12,
           "internal": {"price": 45}, "supplierRef": "S-1", "barcode": "x"}
PUBLIC = {"name": "Bottle", "code": "ITGL 1", "desc": "A useful bottle.",
          "specs": [["Colour", "Blue"], ["Options", "Red, Blue"]], "qty": 5, "known": True,
          "stockText": "5 units", "stockState": "in", "stockLabel": "AVAILABLE NOW",
          "stockFigure": "5 units", "cats": ["Bottles"], "img": ["a" * 64]}


def snapshot(products, **top) -> str:
    return json.dumps({"title": "Summer gifts", "market": "ksa", "stockAt": 5, "stockKnown": True,
                       "lowStock": 20, "options": {"code": True}, "products": products, **top})


def answers(token: str = TOKEN) -> str:
    c = TestClient(app)
    return "".join(c.get(f"/catalogue/{token}/{leaf}").text for leaf in ("index.json", "p/0.json"))


def leaked(text: str) -> list[str]:
    return [s for s in [*SECRETS, "S-1", "Cost price", "costs", "priced"] if f'"{s}"' in text]


def test_a_restored_snapshot_keeps_the_public_fields_and_loses_the_rest(stores):
    raw = snapshot([{**PUBLIC, **SECRETS, "specs": [["Cost price", "45"], *PUBLIC["specs"]]}],
                   costs={"a": 45}, options={"code": True, "priced": True})
    info = backup.restore(archive(catalogueShares=[share_row(snapshot=raw, pdf_file="")]), "test")
    assert info["refused"] == 1
    assert leaked(answers()) == []
    product = TestClient(app).get(f"/catalogue/{TOKEN}/p/0.json").json()["product"]
    assert product == {**PUBLIC, "i": 0}
    # nor is it waiting in the database for the next backup to carry on
    stored = aa._connect().execute("SELECT snapshot FROM catalogue_shares").fetchone()[0]
    assert leaked(stored) == []


def test_a_snapshot_already_in_the_database_is_read_the_same_way(stores):
    put_shares([share_row()])
    put_in_database(7, snapshot=snapshot([{**PUBLIC, **SECRETS}], costs=1))
    assert leaked(answers()) == []


@pytest.mark.parametrize("raw", [
    snapshot([{**PUBLIC, "name": "Bottle SAR 45"}]),
    snapshot([{**PUBLIC, "desc": "RRP: 45"}]),
    snapshot([{**PUBLIC, "specs": [["Colour", "AED 45"]]}]),
    snapshot([{**PUBLIC, "cats": ["USD 45"]}]),
    snapshot([{**PUBLIC, "stockFigure": "SAR 45"}]),
    snapshot([{**PUBLIC, "stockText": "SAR 45"}]),
    snapshot([{**PUBLIC, "stockLabel": "Retail price 45"}]),
    snapshot([{**PUBLIC, "name": "Bottle price (Jasani) 45"}]),     # a price once the name is out
    snapshot([PUBLIC], title="Everything at SAR 45"),
])
def test_a_snapshot_that_states_a_price_is_not_published(stores, raw):
    info = backup.restore(archive(catalogueShares=[share_row(snapshot=raw)]), "test")
    assert info["refused"] == 1 and cs.listing() == []
    put_shares([share_row(created_at=1_700_000_000)])        # a clock can say 45 as well
    put_in_database(7, snapshot=raw)
    assert "45" not in answers()


def test_the_allowlist_is_exactly_what_a_new_share_writes():
    """A field added to one and not the other would either disappear from a
    client's page or be refused on the way back in."""
    item = {**{k: "9.5" for k, _ in cat.SPEC_FIELDS}, "unitsPerCarton": 24, "id": "1", "code": "A", "name": "Bottle",
            "description": "Useful.", "categories": ["Bottles"], "options": ["Red"],
            "available": 5, "availableKnown": True}
    written = cs.snapshot_product(cat.to_dto(item), ["a" * 64], {})
    assert set(written) == set(cs.PRODUCT_FIELDS)
    assert {label for label, _ in written["specs"]} == cs.SPEC_LABELS


def test_a_real_share_goes_through_a_backup_byte_for_byte(stores):
    raw = snapshot([PUBLIC, {"name": "Pen"}])
    pictures = [("catalogue-shares/share-7.pdf", MINE)]
    assert backup.restore(archive(pictures, catalogueShares=[share_row(snapshot=raw)]),
                          "test")["refused"] == 0
    before = answers()
    blob, _ = backup.create()
    assert backup.restore(blob, "test")["refused"] == 0
    assert aa._connect().execute("SELECT snapshot FROM catalogue_shares").fetchone()[0] == raw
    assert answers() == before and pdf(TOKEN).content == MINE
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        assert z.read("catalogue-shares/share-7.pdf") == MINE


def test_a_number_given_to_another_client_does_not_open_the_first_ones_catalogue(stores):
    """Another process of the same server restored a backup: this one still
    remembers what number 7 used to be."""
    first = snapshot([{**PUBLIC, "name": "Made for the first client"}])
    put_shares([share_row(snapshot=first)])
    assert "first client" in answers()
    with aa._lock:
        aa._connect().execute("UPDATE catalogue_shares SET token_hash=?, snapshot=?",
                              (cs.hash_token(OTHER), snapshot([PUBLIC])))
        aa._connect().commit()
    assert "first client" not in answers(OTHER)
