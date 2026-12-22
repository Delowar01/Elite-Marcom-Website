"""The supplier's name is ours to know and nobody's to read.

The integration keeps every identifier it has — the module, the permission
names, the API paths, the environment variables, the log tags, the image
hosts. What a person reads does not: not a label, a heading, a message, a
file name, a column, a document or its properties, and not a product whose
own text happens to mention it.
"""
from __future__ import annotations

import asyncio
import io
import json
import pathlib
import re
import time
import zipfile

import pytest

from server import adminauth as aa
from server import catalogue as cat
from server import catalogue_share as cs
from server import config, jasani

from tests.test_catalogue_share import (STOCK_AT, admin, clean_store, client,  # noqa: F401
                                        csrf, make_share, no_network, photos)

ROOT = pathlib.Path(__file__).parents[1]
NAME = re.compile(r"jasani|giftsksa", re.I)
#: a picture's address is where the supplier hosts it, not something we say
PICTURE = re.compile(r"https://(?:www\.)?(?:giftsksa\.com|jasani\.ae)/[^\s\"'<>]*")


def said(text: str) -> list[str]:
    """Every place the name is readable in `text`, with a little around it."""
    text = PICTURE.sub("", text)
    return [text[max(0, m.start() - 40):m.end() + 40] for m in NAME.finditer(text)]


@pytest.fixture
def named(tmp_path, monkeypatch):
    """A snapshot written before any of this, whose own text names the supplier
    everywhere a supplier can write it."""
    monkeypatch.setattr(jasani, "_CACHE_DIR", tmp_path)
    products = [{
        "id": "2000", "code": "ITGL 2000", "name": "JASANI - Eco Bottle - Navy Blue",
        "brand": "Jasani", "color": "Navy Blue", "market": "ksa", "configurable": False,
        "categories": ["Drinkware", "Jasani Exclusive"], "tags": ["jasani", "Eco"],
        "options": ["Size: M", "Jasani LLC"], "material": "Stainless steel",
        "description": ("A bottle that keeps water cold all day. Designed by Jasani in Dubai. "
                        "See www.jasani.ae/shop/eco-bottle or write to info@jasani.ae for more.\n"
                        "Capacity 500 ml."),
        "colorOptions": [{"id": "2001", "name": "Jasani Eco Bottle - Red", "color": "Red",
                          "image": "https://www.giftsksa.com/web/image/2.jpg"}],
        "image": "https://www.giftsksa.com/web/image/1.jpg",
        "images": ["https://www.giftsksa.com/web/image/1.jpg"], "videos": [],
        "unitsPerCarton": 24, "stock": {"available": 40, "known": True, "incoming": 0},
    }, {
        "id": "2001", "code": "ITGL 2001", "name": "Eco Bottle - Red", "brand": "Giftology",
        "color": "Red", "market": "ksa", "configurable": False, "categories": ["Drinkware"],
        "tags": [], "options": [], "description": "A plain bottle.", "colorOptions": [],
        "image": "https://www.giftsksa.com/web/image/2.jpg",
        "images": ["https://www.giftsksa.com/web/image/2.jpg"], "videos": [],
        "stock": {"available": 5, "known": True, "incoming": 0},
    }]
    (tmp_path / "giveaways-ksa.json").write_text(json.dumps(
        {"fetchedAt": STOCK_AT, "stockAt": STOCK_AT, "products": products,
         "internal": {"2000": {"price": 12.5, "currency": "SAR"}}}), encoding="utf-8")
    monkeypatch.setattr(config, "JASANI_TOKENS", {"ksa": "", "uae": ""})
    return products


# ---------------- a product's own text ----------------

@pytest.mark.parametrize("raw, shown", [
    ("JASANI - Eco Bottle - Navy Blue", "Eco Bottle - Navy Blue"),
    ("Eco Bottle by Jasani", "Eco Bottle"),
    ("Eco Bottle (Jasani)", "Eco Bottle"),
    ("Jasani's Eco Bottle", "Eco Bottle"),
    ("Jasani LLC", ""), ("Jasani", ""), ("www.jasani.ae", ""),
    ("Jasani / Giftology", "Giftology"),
    ("NAPIER - MagCase - Navy Blue", "NAPIER - MagCase - Navy Blue"),
    ("Pen, 24-pack (blue)", "Pen, 24-pack (blue)"), ("", ""),
    # what stands at either end of the value is the product's, not a joiner
    ("JASANI - Power Bank 10000", "Power Bank 10000"),
    ("JASANI - Set of 24", "Set of 24"), ("JASANI - Diary 2027", "Diary 2027"),
    ("Jasani USB Hub", "USB Hub"), ("blue bottle by Jasani", "blue bottle"),
    ("Jasani umbrella", "umbrella"), ("Notebook A4 Jasani", "Notebook A4"),
    ("JASANI \u2013 Eco Bottle", "Eco Bottle"), ("Eco Bottle \u00b7 Jasani", "Eco Bottle"),
    ("Jasani -5\u00b0C Cool Bag", "-5\u00b0C Cool Bag"), ("Cooler: -5 to 40, Jasani", "Cooler: -5 to 40"),
    ("Bottle - Jasani - Red", "Bottle - Red"), ("Bottle, Jasani, Red", "Bottle, Red"),
    ("Bottle - JasaniJasani Jasani Red Jasani", "Bottle - Red"),
    ("Bottle (Jasani, Dubai)", "Bottle (Dubai)"), ("Brand: Jasani / Giftology", "Brand: Giftology"),
    # however it is written, and however it is joined to something else
    ("AlJasani Bottle", "Bottle"), ("Al-Jasani Bottle", "Bottle"), ("_Jasani_ Bottle", "Bottle"),
    ("ByJasani Bottle", "Bottle"), ("JASANI\u00ae Bottle", "Bottle"), ("jasani_uae bottle", "bottle"),
    ("Eco Bottle for Jasani", "Eco Bottle"), ("Eco Bottle (by Jasani LLC)", "Eco Bottle"),
    # an address goes whole, never leaving half of itself behind
    ("https://www.jasani.ae/shop/eco", ""), ("Bottle https://www.jasani.ae/x", "Bottle"),
    ("sales@uae.jasani.ae", ""), ("Bottle (www.giftsksa.com)", "Bottle"),
])
def test_a_short_value_loses_the_name_and_nothing_else(raw, shown):
    assert jasani.without_supplier_name(raw) == shown


def test_a_description_loses_the_sentence_and_keeps_the_rest():
    raw = ("Keeps water cold all day. Designed by Jasani in Dubai. See www.jasani.ae/shop/x "
           "for more!\nCapacity 500 ml. Weighs 0.5 kg.")
    assert jasani.without_supplier_name(raw, prose=True) == (
        "Keeps water cold all day.\nCapacity 500 ml. Weighs 0.5 kg.")


@pytest.mark.parametrize("text", ["a." * 40_000, "jasani" + " " * 80_000 + "x", "- " * 40_000 + "jasani",
                                  "(" * 80_000 + "jasani", "jasani " * 12_000, "a" * 80_000 + "@"])
@pytest.mark.parametrize("prose", [False, True])
def test_no_text_is_slow_to_clean(text, prose):
    """A link sent earlier is cleaned while its reader waits."""
    started = time.perf_counter()
    jasani.without_supplier_name(text, prose=prose)
    assert time.perf_counter() - started < 0.5


def test_a_snapshot_is_cleaned_once_and_not_on_every_read(named, monkeypatch):
    products = jasani._read_cache("ksa")["products"]
    jasani._write_cache("ksa", products, STOCK_AT, STOCK_AT)
    monkeypatch.setattr(jasani, "_unname", lambda p: pytest.fail("cleaned again"))
    assert jasani._read_cache("ksa")["products"][0]["name"] == "Eco Bottle - Navy Blue"


def test_the_first_answer_after_a_cold_start_does_not_say_it(named, tmp_path, monkeypatch):
    """Nothing is stored yet, so this one does not come through the snapshot."""
    (tmp_path / "giveaways-ksa.json").unlink()

    async def products(market, manual=False):
        return [dict(p) for p in named]

    async def stock(market, rows, manual=False):
        return None

    monkeypatch.setattr(jasani, "_fetch_products", products)
    monkeypatch.setattr(jasani, "_apply_stock", stock)
    res = client.get("/api/giveaways/products?country=ksa")
    assert res.json()["state"] == "live" and len(res.json()["products"]) == 2
    assert not said(res.text)


def test_an_item_hidden_before_this_does_not_say_it_either(named):
    jasani.set_item_hidden("ksa", "2000", True, code="ITGL 2000", name="JASANI - Eco Bottle", by="x")
    try:
        assert jasani.hidden_items("ksa")[0]["name"] == "Eco Bottle"
    finally:
        jasani.set_item_hidden("ksa", "2000", False, by="x")


def test_a_product_always_keeps_a_name(named):
    """A name that was only the supplier's becomes the code, never a blank."""
    p = {"id": "1", "code": "ITGL 1", "name": "Jasani"}
    jasani._unname(p)
    assert p["name"] == "ITGL 1"


def test_reading_the_snapshot_keeps_every_identifier(named):
    p = jasani.all_products("ksa")[0]
    assert (p["id"], p["code"]) == ("2000", "ITGL 2000")
    assert p["image"] == named[0]["image"] and p["images"] == named[0]["images"]
    assert p["name"] == "Eco Bottle - Navy Blue" and p["brand"] == ""
    assert p["categories"] == ["Drinkware", "Exclusive"] and p["tags"] == ["Eco"]
    assert p["options"] == ["Size: M"]
    assert p["description"] == "A bottle that keeps water cold all day.\nCapacity 500 ml."
    assert p["colorOptions"][0]["name"] == "Eco Bottle - Red"


# ---------------- what the public can read ----------------

def test_no_public_page_script_or_document_says_it():
    for path in (ROOT / "public").rglob("*"):
        if path.suffix in (".html", ".js", ".css", ".json", ".xml", ".txt", ".svg", ".webmanifest"):
            assert not said(path.read_text(encoding="utf-8")), path


def test_the_public_catalogue_does_not_say_it(named):
    res = client.get("/api/giveaways/products?country=ksa")
    assert res.status_code == 200 and len(res.json()["products"]) == 2
    assert not said(res.text)
    for path in ("/api/giveaways/stock?country=ksa",
                 "/api/giveaways/manual?country=ksa&product_id=nope"):
        assert not said(client.get(path).text), path


# ---------------- what an administrator can read ----------------

#: names a program uses: a path, a permission, the old address of a screen
INTERNAL = re.compile(r"/api/admin/jasani\b|(?:can\(|data-perm=)\"jasani\.\w+\""
                      r"|OLD_VIEWS = \{ jasani:|replace\(/\^jasani")


def test_the_admin_panel_has_no_visible_supplier_name():
    for name in ("app.html", "login.html", "assets/app.js"):
        text = (ROOT / "server/adminui" / name).read_text(encoding="utf-8")
        text = re.sub(r"/\*.*?\*/|<!--.*?-->|(?m:^\s*//.*$)", "", text, flags=re.S)
        assert not said(INTERNAL.sub("", text)), name


def test_the_activity_log_shows_our_words_for_the_integration():
    script = (ROOT / "server/adminui/assets/app.js").read_text(encoding="utf-8")
    assert script.count("esc(auditName(a.action))") == 2
    assert "esc(auditName(a.module))" in script


def test_admin_answers_and_messages_do_not_say_it(named):
    head = csrf()
    for path in ("/api/admin/jasani/items?market=ksa", "/api/admin/jasani/items/ksa/2000",
                 "/api/admin/jasani/products?market=ksa&q=bottle",
                 "/api/admin/operations", "/api/admin/jasani/visibility?market=ksa"):
        res = client.get(path)
        assert res.status_code == 200, (path, res.text)
        assert not said(res.text), path
    failed = client.post("/api/admin/jasani/refresh", headers=head,
                         json={"market": "ksa", "what": "products"})
    assert not said(failed.text)


def test_no_message_the_server_can_raise_says_it():
    """Read from the source, because most of them need a failure to appear."""
    import ast

    for path in (ROOT / "server").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            texts = []
            if isinstance(node, ast.Raise) and node.exc is not None:
                texts = [n.value for n in ast.walk(node.exc)
                         if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "check":
                texts = [n.value for n in ast.walk(node)
                         if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            for text in texts:
                assert not NAME.search(text), (path.name, node.lineno, text)


# ---------------- what leaves as a file ----------------

def named_file(res) -> str:
    return re.search(r'filename="([^"]+)"', res.headers["content-disposition"]).group(1)


def pdf_says(blob: bytes) -> list[str]:
    """The drawn words, and the properties and links, which are plain text."""
    return said(cat.extract_text(blob)) + said(blob.decode("latin-1"))


@pytest.mark.parametrize("fmt", ["csv", "xlsx", "pdf"])
def test_an_items_export_does_not_say_it(named, fmt):
    res = client.post("/api/admin/jasani/items-export", headers=csrf(),
                      json={"market": "ksa", "format": fmt})
    assert res.status_code == 200
    assert named_file(res).startswith("elite-marcom-corporate-gifts-items-ksa-filtered-")
    if fmt == "csv":
        assert not said(res.text)
    elif fmt == "xlsx":
        with zipfile.ZipFile(io.BytesIO(res.content)) as z:
            for part in z.namelist():
                assert not said(part) and not said(z.read(part).decode("utf-8")), part
    else:
        assert not pdf_says(res.content)


def test_a_product_sheet_does_not_say_it(named):
    res = client.get("/api/admin/jasani/items/ksa/2000/sheet")
    assert res.status_code == 200
    assert not said(named_file(res)) and not pdf_says(res.content)


def test_a_catalogue_and_its_file_name_do_not_say_it(named, photos):
    token = cat.start("owner@elitemarcom.com", "ksa", 2)
    assert re.fullmatch(r"Elite-Marcom-Corporate-Gifts-Catalogue-KSA-\d{4}-\d\d-\d\d\.pdf",
                        cat.get(token, "owner@elitemarcom.com")["filename"])
    share = make_share(allowPdf=True, contents=True)
    res = client.get(share["url"] + "/pdf")
    assert res.status_code == 200
    assert not said(named_file(res)) and not pdf_says(res.content)


# ---------------- a shared catalogue ----------------

def share_says(url: str) -> list[str]:
    index = client.get(url + "/index.json")
    assert index.status_code == 200, index.text
    out = said(client.get(url).text) + said(index.text)
    for n in range(index.json()["count"]):
        one = client.get(f"{url}/p/{n}.json")
        assert one.status_code == 200
        out += said(one.text)
    return out


def test_a_shared_catalogue_does_not_say_it(named, photos):
    assert not share_says(make_share()["url"])


def test_a_link_sent_before_this_is_cleaned_as_it_is_read(named, photos):
    """The frozen record is read to render, never edited to render."""
    share = make_share()
    row = aa._connect().execute("SELECT snapshot FROM catalogue_shares WHERE id=?",
                                (share["id"],)).fetchone()
    old = json.loads(row["snapshot"])
    old["products"][0].update(
        name="Jasani Eco Bottle", desc="Made by Jasani. Holds 500 ml.",
        specs=[["Brand", "Jasani"], ["Material", "Steel"]], cats=["Jasani", "Drinkware"])
    frozen = json.dumps(old)
    with aa._lock:
        aa._connect().execute("UPDATE catalogue_shares SET snapshot=? WHERE id=?",
                              (frozen, share["id"]))
        aa._connect().commit()
    cs._SNAPSHOTS.clear()
    assert not share_says(share["url"])
    first = client.get(share["url"] + "/p/0.json").json()["product"]
    assert first["name"] == "Eco Bottle" and first["desc"] == "Holds 500 ml."
    assert first["specs"] == [["Material", "Steel"]] and first["cats"] == ["Drinkware"]
    kept = aa._connect().execute("SELECT snapshot FROM catalogue_shares WHERE id=?",
                                 (share["id"],)).fetchone()["snapshot"]
    assert kept == frozen


def test_the_title_of_a_link_made_before_this_does_not_say_it_to_an_admin(named, photos):
    """Neither in the list, nor in the answer to a revoke; and the stored title
    is read to show it, not rewritten."""
    share = make_share()
    with aa._lock:
        aa._connect().execute("UPDATE catalogue_shares SET title=? WHERE id=?",
                              ("Jasani Winter Gifts 2026", share["id"]))
        aa._connect().commit()
    listed = client.get("/api/admin/jasani/catalogue/shares")
    assert not said(listed.text)
    assert [s["title"] for s in listed.json()["shares"] if s["id"] == share["id"]] \
        == ["Winter Gifts 2026"]
    assert cs.revoke(share["id"], "test")["title"] == "Winter Gifts 2026"
    gone = client.post("/api/admin/jasani/catalogue/shares/revoke", headers=csrf(),
                       json={"id": share["id"]})
    assert gone.status_code == 200 and not said(gone.text)
    assert aa._connect().execute("SELECT title FROM catalogue_shares WHERE id=?",
                                 (share["id"],)).fetchone()[0] == "Jasani Winter Gifts 2026"


# ---------------- printing areas and methods ----------------

BRANDING = [{"name": "Jasani Front Area", "pricing_products": ["Jasani Laser Engraving", "Screen Print"],
             "area_width": 50, "area_height": 20},
            {"name": "Back", "pricing_products": ["JASANI", "UV Print (Jasani)"]}]
CLEAN = [("Front Area", ["Laser Engraving", "Screen Print"]), ("Back", ["UV Print"])]


@pytest.fixture
def printing(named, monkeypatch):
    calls = []

    async def fetch(url, host, market, primary=True):
        calls.append(url)
        return json.dumps(BRANDING).encode(), "application/json"

    monkeypatch.setattr(jasani, "_fetch", fetch)
    monkeypatch.setattr(jasani, "_token", lambda market: "t")
    monkeypatch.setattr(jasani, "_fetch_image_bytes", nothing)
    return calls


async def nothing(url):
    return None


def areas_of() -> list[tuple]:
    got = asyncio.run(jasani.get_branding_areas("ksa", "2000"))
    return [(a["name"], a["methods"]) for a in got]


def test_printing_areas_and_methods_do_not_say_it(printing):
    assert areas_of() == CLEAN
    res = client.get("/api/giveaways/branding?country=ksa&product_id=2000")
    assert res.status_code == 200 and not said(res.text)
    assert [b["area"] for b in res.json()["branding"]] == ["Front Area", "Back"]


def test_printing_details_cached_before_this_are_cleaned_as_they_are_read(printing):
    """The cache is kept for a day, and is not worth asking the supplier again."""
    jasani._branding_cache_path("ksa", "2000").write_text(json.dumps({
        "fetchedAt": time.time(), "decoder": jasani.BRANDING_DECODER_VERSION,
        "areas": [{"name": a["name"], "methods": a["pricing_products"]} for a in BRANDING]}))
    assert areas_of() == CLEAN and printing == []


def test_an_area_with_nothing_but_the_name_is_not_an_area(printing):
    BRANDING.append({"name": "Jasani", "pricing_products": ["JASANI"]})
    try:
        assert areas_of() == CLEAN
        jasani._branding_cache_path("ksa", "2000").write_text(json.dumps({
            "fetchedAt": time.time(), "decoder": jasani.BRANDING_DECODER_VERSION,
            "areas": [{"name": a["name"], "methods": a["pricing_products"]} for a in BRANDING]}))
        assert areas_of() == CLEAN
    finally:
        BRANDING.pop()


def test_site_insights_does_not_say_it_for_products_seen_before_this(monkeypatch, tmp_path):
    """A visit is recorded with the product's name as the page showed it."""
    import threading

    from server import analytics

    monkeypatch.setattr(analytics, "_DB_PATH", tmp_path / "analytics.db")
    monkeypatch.setattr(analytics, "_local", threading.local())
    for _ in range(4):
        analytics.record("product_view", meta="Atlas Pen")
    for kind, count in (("product_view", 5), ("add_to_request", 2), ("manual_download", 1)):
        for n in range(count):
            analytics.record(kind, meta="JASANI - Zephyr Bottle" if n % 2 else "Zephyr Bottle")
    analytics.record("filter_use", meta="brand: Jasani")
    analytics.record("catalog_search", meta="jasani zephyr")      # a visitor's own words
    res = client.get("/api/admin/insights")
    assert res.status_code == 200
    got = res.json()
    atlas = {"label": "Atlas Pen", "views": 4, "adds": 0, "rate": 0.0}
    assert got["products"] == [{"label": "Zephyr Bottle", "count": 5}, {"label": "Atlas Pen", "count": 4}]
    assert got["productFlow"] == [{"label": "Zephyr Bottle", "views": 5, "adds": 2, "rate": 40.0}, atlas]
    assert got["addToRequest"] == [{"label": "Zephyr Bottle", "count": 2}]
    assert got["manuals"] == [{"label": "Zephyr Bottle", "count": 1}]
    assert not any(NAME.search(r["label"]) for r in got["filters"])


def test_a_printing_manual_we_draw_does_not_say_it(printing):
    """Nor is yesterday's copy, drawn with the name in it, handed out again."""
    old = jasani._manual_paths("ksa", "gen2-2000")
    old[0].write_bytes(b"%PDF the old one")
    old[1].write_text(json.dumps({"checkedAt": time.time(), "valid": True}))
    res = client.get("/api/giveaways/manual?country=ksa&product_id=2000")
    assert res.status_code == 200 and res.content != b"%PDF the old one"
    assert not said(named_file(res)) and not pdf_says(res.content)
    assert "Laser Engraving" in cat.extract_text(res.content)


# ---------------- a request a customer sent before this ----------------

SENT = {"fullName": "Dana", "email": "d@example.com", "company": "Jasani Trading Est.",
        "message": "Same as the Jasani sample please.", "productName": "Jasani Eco Bottle",
        "items": [{"productId": "2000", "code": "JASANI-2000", "name": "Jasani Eco Bottle",
                   "quantity": 2, "brandingPreference": {
                       "area": "Jasani Front Area", "method": "Jasani Laser Engraving",
                       "note": "Like the Jasani one"}}]}


def test_a_stored_request_shows_our_words_and_keeps_the_customers():
    """What the supplier wrote is cleaned as it is read. What a customer wrote
    is theirs, and a code is an identifier."""
    from server import mailer, storage

    ref = storage.save_record("giveaway_enquiry", SENT, "", 1)
    try:
        shown = client.get(f"/api/admin/requests/{ref}").json()["payload"]
        emailed = mailer._load_submission(ref)[0]
    finally:
        storage.delete_record(ref)
    item = shown["items"][0]
    assert (item["name"], shown["productName"]) == ("Eco Bottle", "Eco Bottle")
    assert item["brandingPreference"] == {"area": "Front Area", "method": "Laser Engraving",
                                          "note": "Like the Jasani one"}
    assert (item["code"], shown["company"], shown["message"]) == (
        "JASANI-2000", SENT["company"], SENT["message"])
    assert emailed == shown


def test_a_new_request_stores_our_words(named, monkeypatch):
    from server import main

    item = main.RequestItem(productId="2000", quantity=1, branding={
        "area": "Jasani Front Area", "method": "Laser by Jasani", "note": "Jasani sample"})
    stored = asyncio.run(main.canonical_giveaway_items([item], "ksa"))[0]["brandingPreference"]
    assert (stored["area"], stored["method"], stored["note"]) == ("Front Area", "Laser", "Jasani sample")


# ---------------- and the integration is where it was ----------------

def test_the_integration_keeps_its_own_names():
    assert config.JASANI_HOSTS == {"ksa": "www.giftsksa.com", "uae": "www.jasani.ae"}
    assert {"jasani.view", "jasani.refresh", "jasani.prices",
            "jasani.visibility"} <= set(aa.PERMISSIONS)
    assert {"/api/admin/jasani", "/api/admin/jasani/items",
            "/api/admin/jasani/refresh"} <= set(client.app.openapi()["paths"])
