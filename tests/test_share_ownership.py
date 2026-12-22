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

import pytest
from fastapi.testclient import TestClient

from server import adminauth as aa
from server import backup, catalogue as cat, catalogue_share as cs
from server.main import app

from tests.test_backup_restore import (TOKEN, archive, share_row, signed_in,  # noqa: F401
                                       stores)

OTHER = "U" * 22
MINE, THEIRS = b"%PDF-1.4 the first client's", b"%PDF-1.4 the second client's"


def second(**over) -> dict:
    return share_row(**{"id": 8, "token_hash": cs.hash_token(OTHER), "title": "Autumn gifts",
                        "pdf_file": "share-8.pdf", **over})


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
    assert documents() == {"share-8.pdf": THEIRS}         # nor is the unclaimed one written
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
    put_in_database(7, pdf_file="share-8.pdf")
    assert pdf(TOKEN).status_code == 404

    carried = {r["id"]: r["pdf_file"] for r in cs.backup_state()["shares"]}
    assert carried == {7: "", 8: "share-8.pdf"}

    put_in_database(7, expires_at=5)
    cs.cleanup()
    assert documents()["share-8.pdf"] == THEIRS and pdf(OTHER).content == THEIRS

    put_in_database(7, expires_at=None, pdf_file="share-8.pdf",
                    snapshot=json.dumps({"products": []}))
    cs.revoke(7, "test")
    assert documents()["share-8.pdf"] == THEIRS and pdf(OTHER).content == THEIRS


def test_revoking_and_expiring_still_remove_its_own(two):
    cs.revoke(7, "test")
    assert "share-7.pdf" not in documents() and pdf(TOKEN).status_code == 404
    put_in_database(8, expires_at=int(time.time()) - 5)
    cs.cleanup()
    assert documents() == {}


def test_the_sweep_removes_a_document_no_live_share_owns(two):
    (cs.pdf_dir() / "share-99.pdf").write_bytes(b"%PDF left behind")
    put_in_database(7, pdf_file="")
    cs.cleanup()
    assert len(documents()) == 3              # it may belong to a share being made this minute
    cs.cleanup(grace=0)
    assert documents() == {"share-8.pdf": THEIRS}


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
    cs.restore_state([share_row()], [], "test")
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
    snapshot([PUBLIC], title="Everything at SAR 45"),
])
def test_a_snapshot_that_states_a_price_is_not_published(stores, raw):
    info = backup.restore(archive(catalogueShares=[share_row(snapshot=raw)]), "test")
    assert info["refused"] == 1 and cs.listing() == []
    cs.restore_state([share_row()], [], "test")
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
    cs.restore_state([share_row(snapshot=first)], [], "test")
    assert "first client" in answers()
    with aa._lock:
        aa._connect().execute("UPDATE catalogue_shares SET token_hash=?, snapshot=?",
                              (cs.hash_token(OTHER), snapshot([PUBLIC])))
        aa._connect().commit()
    assert "first client" not in answers(OTHER)
