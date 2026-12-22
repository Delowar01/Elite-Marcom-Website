"""The approved back cover, as the last page of a price-free catalogue.

The artwork is a finished PDF the owner approved. What is held here is that
the page a client receives *is* that page — same pixels, same text, same
links, same QR code — and that adding it moves nothing else in the document.
"""
from __future__ import annotations

import hashlib
import re

import pytest

from server import back_cover
from server import catalogue as cat

APPROVED_SHA256 = "933435c5e711323f64666f874d634b78360f4b06c95b961c02fbcd1f2858ef6d"
STOCK_AT = 1760000000

try:                                           # a development tool, not a dependency
    import pymupdf
except ImportError:                            # pragma: no cover
    pymupdf = None

measured = pytest.mark.skipif(pymupdf is None, reason="measuring the page needs PyMuPDF")


def catalogue(market: str = "ksa", count: int = 2, **options) -> bytes:
    items = [{"id": str(n), "code": f"ITGL {1000 + n}", "name": f"Item {n}",
              "description": "A useful item.", "available": 4 + n,
              "availableKnown": True} for n in range(count)]
    return cat.build(items, {}, market=market, title="Winter gifts",
                     stock_at=STOCK_AT, stock_is_known=True, options=options)


def page_total(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page\b", pdf))


def opened(pdf: bytes):
    return pymupdf.open(stream=pdf, filetype="pdf")


@pytest.fixture(scope="module")
def ksa():
    return catalogue()


@pytest.fixture(scope="module")
def approved():
    if pymupdf is None:
        pytest.skip("needs PyMuPDF")
    return pymupdf.open(back_cover.ARTWORK["ksa"])


# ---------------- the artwork ----------------

def test_the_artwork_is_the_approved_file_byte_for_byte():
    body = back_cover.ARTWORK["ksa"].read_bytes()
    assert hashlib.sha256(body).hexdigest() == APPROVED_SHA256


# ---------------- where it goes ----------------

@pytest.mark.parametrize("count,contents", [(1, False), (3, False), (2, True), (50, True)])
def test_it_is_one_extra_page_after_everything_else(count, contents):
    pdf = catalogue(count=count, contents=contents)
    listing = (count + 45) // 46 if contents else 0
    assert page_total(pdf) == 1 + listing + count + 1


@measured
def test_it_is_the_last_page_and_moves_no_other(ksa):
    doc = opened(ksa)
    texts = [" ".join(p.get_text().split()) for p in doc]
    assert "THANK YOU" in texts[-1]
    assert not any("THANK YOU" in t for t in texts[:-1])
    assert "CATALOGUE" in texts[0]                       # still opens on the cover
    assert "Item 0" in texts[1] and "Item 1" in texts[2]
    # the numbers printed on the product pages are the pages they are on
    assert re.search(r"\b2\b", texts[1][-60:]) and re.search(r"\b3\b", texts[2][-60:])


# ---------------- it is the same page ----------------

@measured
def test_the_page_renders_exactly_as_the_approved_file_does(ksa, approved):
    ours, theirs = opened(ksa)[-1], approved[0]
    assert tuple(round(v, 2) for v in ours.rect) == tuple(round(v, 2) for v in theirs.rect)
    a, b = ours.get_pixmap(dpi=150), theirs.get_pixmap(dpi=150)
    assert (a.width, a.height) == (b.width, b.height)
    assert a.samples == b.samples


@measured
def test_every_picture_arrives_with_the_pixels_it_left_with(ksa, approved):
    """Re-packed, never re-encoded: the photograph is stored more tightly and
    decompresses to exactly the bytes in the approved file."""
    def pictures(doc, page):
        out = []
        for xref, smask, *_ in page.get_images(full=True):
            out.append((hashlib.sha256(doc.xref_stream(xref)).hexdigest(),
                        hashlib.sha256(doc.xref_stream(smask)).hexdigest()))
        return sorted(out)

    doc = opened(ksa)
    assert pictures(doc, doc[-1]) == pictures(approved, approved[0])
    assert len(pictures(approved, approved[0])) == 3


@measured
def test_the_contact_details_and_the_links_are_the_approved_ones(ksa, approved):
    ours, theirs = opened(ksa)[-1], approved[0]
    assert ours.get_text() == theirs.get_text()
    for line in ("+966 59 925 5995", "info@elitemarcom.com", "www.elitemarcom.com",
                 "Browse gifts online", "Saudi Arabia · KSA"):
        assert line in ours.get_text()

    def links(page):
        return sorted((l["uri"], tuple(round(v, 1) for v in l["from"])) for l in page.get_links())

    assert links(ours) == links(theirs)
    assert {u for u, _ in links(ours)} == {
        "https://www.elitemarcom.com", "tel:+966599255995",
        "mailto:info@elitemarcom.com", "https://www.elitemarcom.com/giveaways"}


# ---------------- a market it was not drawn for ----------------

def test_a_uae_catalogue_does_not_close_on_a_saudi_page():
    """The artwork says "Saudi Arabia · KSA" and gives a Saudi number. Until
    there is approved UAE artwork a UAE catalogue ends as it always has."""
    assert "uae" not in back_cover.ARTWORK
    pdf = catalogue(market="uae")
    assert page_total(pdf) == 1 + 2
    assert b"599255995" not in pdf


# ---------------- and nothing else changes ----------------

def test_the_document_is_still_the_catalogue_and_not_the_artwork(ksa):
    info = ksa[ksa.rindex(b"/Author"):][:600]
    assert b"(Winter gifts)" in info
    assert b"Back Cover" not in ksa


def test_it_costs_its_own_weight_once_whatever_the_length():
    extra = [len(catalogue(count=n)) - len(catalogue(market="uae", count=n)) for n in (1, 6)]
    assert max(extra) < 2_600_000
    assert abs(extra[0] - extra[1]) < 5_000


def test_the_price_guard_still_reads_the_whole_document(ksa, monkeypatch):
    cat.assert_price_free(ksa)
    text = cat.extract_text(ksa)
    assert "Item 0" in text
    monkeypatch.setattr(cat, "to_dto", lambda it, stats=None: {
        **{f: "" for f in cat.DTO_FIELDS}, "id": "1", "code": "A", "name": "RRP SAR 45",
        "categories": [], "options": [], "available": 1})
    with pytest.raises(cat.CatalogueError):
        catalogue(count=1)


# ---------------- a KSA catalogue without it is not a KSA catalogue ----------------

def renamed(pdf: bytes) -> bytes:
    """The approved file with one letter changed, every length as it was."""
    assert pdf.count(b"/Title") == 1
    return pdf.replace(b"/Title", b"/Titel")


@pytest.fixture
def artwork(monkeypatch, tmp_path):
    """Put something else, or nothing, where the approved file should be."""
    approved = back_cover.ARTWORK["ksa"].read_bytes()
    path = tmp_path / "ksa.pdf"
    monkeypatch.setitem(back_cover.ARTWORK, "ksa", path)
    back_cover._CACHE.clear()

    def put(change) -> None:
        path.unlink(missing_ok=True)
        if change is not None:
            path.write_bytes(change(approved))

    yield put
    back_cover._CACHE.clear()


BROKEN = {
    "missing": (None, "is missing"),
    "empty": (lambda pdf: b"", "is not the approved file"),
    "not a PDF": (lambda pdf: b"%PDF-1.7 not really", "is not the approved file"),
    "cut short": (lambda pdf: pdf[:-2000], "is not the approved file"),
    "changed by one letter": (renamed, "is not the approved file"),
}


@pytest.mark.parametrize("what", BROKEN)
def test_no_ksa_catalogue_is_made_without_the_approved_page(artwork, what):
    """It used to come out complete-looking and one page short, with a line in
    a log nobody reads. The admin is told, and told what to do about it."""
    change, reason = BROKEN[what]
    artwork(change)
    with pytest.raises(cat.CatalogueError) as refused:
        catalogue(count=1)
    said = str(refused.value)
    assert reason in said and "server/data/back-cover/ksa.pdf" in said
    assert "UAE" in said and len(said) <= 160          # whole in the panel and in the audit


def test_it_is_refused_before_a_single_picture_is_fetched(artwork):
    artwork(None)
    with pytest.raises(cat.CatalogueError):
        cat.Document(market="ksa", title="T", count=500, stock_at=STOCK_AT, stock_is_known=True)


def test_putting_the_file_back_is_all_it_takes(artwork):
    artwork(None)
    with pytest.raises(cat.CatalogueError):
        catalogue(count=1)
    artwork(lambda pdf: pdf)
    assert page_total(catalogue(count=1)) == 3


def test_a_page_that_cannot_be_placed_stops_the_catalogue_too(monkeypatch):
    """The file is the approved one and drawing it fails all the same."""
    def broken(*_):
        raise ValueError("no")

    monkeypatch.setattr(back_cover, "_Verbatim", broken)
    with pytest.raises(Exception):
        catalogue(count=1)


def test_a_market_without_approved_artwork_is_not_held_up(artwork):
    artwork(None)
    assert page_total(catalogue(market="uae", count=1)) == 2


def test_artwork_nobody_approved_is_not_used(monkeypatch):
    """A file for a market is not enough: its fingerprint is written down when
    the owner approves it."""
    monkeypatch.setitem(back_cover.ARTWORK, "uae", back_cover.ARTWORK["ksa"])
    with pytest.raises(cat.CatalogueError, match="not the approved file"):
        catalogue(market="uae", count=1)
