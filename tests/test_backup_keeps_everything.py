"""What the panel lets somebody save, a backup brings back.

The checks on the way in are strict because a backup file is untrusted. The
risk of that is a check that turns away our own data, so everything here is
saved through the panel's own functions at the longest and strangest it
allows, and has to come back without a single entry refused.
"""
from __future__ import annotations

import json
import time

import pytest

from server import adminauth as aa
from server import backup, collections as co, content, design, jasani, jobs, mailer, media

from tests.backup_helpers import PNG
from tests.test_backup_restore import signed_in, stores  # noqa: F401

#: every character that grows when it is escaped, and a space wherever a
#: limit may happen to cut
AWKWARD = 'Plan & "build" <b>it\'s</b> \u0645\u0631\u062d\u0628\u0627 \u2014 '

TABLES = {
    "settings": "key, value",
    "content": "page, key, lang, value",
    "designs": "page, doc",
    "collection_items": "collection, item_id, position, hidden, data",
    "custom_pages": "slug, label, title, description, nav",
    "job_posts": "id, slug, status, data",
    "job_slugs": "slug, job_id",
    "media": "file, name, mime, bytes, width, height, alt",
    "jasani_hidden": "market, product_id, code, name",
}


def filled(limit: int) -> str:
    """Awkward text of exactly `limit` characters, with no space at the end."""
    return (AWKWARD * (limit // len(AWKWARD) + 1))[:limit - 1] + "x"


def cut_at_a_space(limit: int) -> str:
    """One character too long, and the last one that fits is a space."""
    return "x" * (limit - 1) + " yz"


def longest(field: dict) -> str:
    kind, limit = field.get("type", "text"), int(field.get("max") or 300)
    if kind == "link":
        return ("https://example.com/" + "a" * 300)[:min(limit, 280)]
    if kind == "image":
        return ("/media/" + "a" * 300)[:limit]
    if kind == "slug":
        return "a" * limit
    if kind == "select":
        return str(field["options"][0]["value"] if isinstance(field["options"][0], dict)
                   else field["options"][0])
    if kind == "lines":
        return "\n".join([filled(limit // 24 - 1)] * 24)
    return filled(limit)


def tables() -> dict:
    db = aa._connect()
    out = {t: sorted(json.dumps([_read(v) for v in row], sort_keys=True)
                     for row in db.execute(f"SELECT {columns} FROM {t}")
                     if row[0] != backup.MARKER)
           for t, columns in TABLES.items()}
    out["rentals"] = content.rentals_load()[0]
    return out


def _read(value):
    """JSON as what it says, because the order of its keys is not part of it."""
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def there_and_back() -> None:
    jobs.all_jobs()                           # makes sure the table is there
    before = tables()
    blob, manifest = backup.create()
    assert manifest["refused"] == 0
    with aa._lock:
        for table in TABLES:
            aa._connect().execute(f"DELETE FROM {table}")
        aa._connect().commit()
    assert backup.restore(blob, "test")["refused"] == 0
    after = tables()
    for name in before:
        assert after[name] == before[name], name


def test_every_list_at_its_longest_and_copied(stores):
    for name, spec in co.SCHEMAS.items():
        values = {f["key"]: longest(f) for f in spec["fields"]}
        for key in (*spec.get("carry", ()), *spec.get("carryText", ())):
            values[key] = "123456" if key in spec.get("carry", ()) else "a"
        made = co.add_item(name, values, "test")
        copy = co.duplicate_item(name, made["id"], "test")
        co.duplicate_item(name, copy["id"], "test")
        co.set_hidden(name, copy["id"], True, "test")
        co.duplicate_item(name, co.items(name)[0]["id"], "test")
    there_and_back()


def test_a_copy_is_still_something_the_form_will_save(stores):
    """The name of a copy used to run past the field's own limit, so opening
    it and pressing Save was refused."""
    name = "services-spaces"
    values = {**co.items(name)[0]["values"], "name": filled(120)}
    made = co.add_item(name, values, "test")
    copy = co.duplicate_item(name, made["id"], "test")
    assert copy["values"]["name"].endswith(" (copy)")
    assert copy["values"] == co.update_item(name, copy["id"], copy["values"], "test")["values"]


def test_a_copy_never_shares_the_address_of_the_original(stores):
    name = next(n for n, s in co.SCHEMAS.items() for f in s["fields"] if f["type"] == "slug")
    key = next(f["key"] for f in co.SCHEMAS[name]["fields"] if f["type"] == "slug")
    made = co.add_item(name, {**co.items(name)[0]["values"], key: "a" * 60}, "test")
    copy = co.duplicate_item(name, made["id"], "test")
    assert copy["values"][key] != made["values"][key]
    assert copy["values"][key].endswith("-copy")


def test_vacancies_full_of_characters_that_grow(stores):
    body = "<p>" + ("&\"'" * jobs.RICH_MAX)[:jobs.RICH_MAX - 7] + "</p>"
    links = '<p><a href="/x">y</a></p>' * (jobs.RICH_MAX // 25)
    for n, text in enumerate((body, links, "<h3>" + filled(5000) + "</h3>")):
        values = {key: cut_at_a_space(limit) for key, limit in jobs._TEXT_FIELDS.items()}
        values.update({key: text for key in jobs.RICH_FIELDS}, applyEmail="jobs@example.com",
                      featuredImage="/media/0123456789abcdef.webp", vacancies=500,
                      closingDate="2030-01-31", featured=True,
                      employmentType=jobs.EMPLOYMENT_TYPES[0])
        made = jobs.create(values, "test", "published")
        jobs.update(made["id"], {"slug": f"moved-{n}"}, "test")
        jobs.create(values, "test")            # the same title again: a numbered address
    there_and_back()


def test_pages_cut_at_a_space(stores):
    content.page_create("our-team", cut_at_a_space(60), cut_at_a_space(200),
                        cut_at_a_space(300), True, "test")
    content.page_create("our-work", "Our work", "", "", False, "test")
    content.page_update("our-work", cut_at_a_space(60), cut_at_a_space(200),
                        cut_at_a_space(300), None)
    content.page_create("x" * 40, filled(60), filled(200), filled(300), False, "test")
    there_and_back()


def test_texts_and_designs_at_their_longest(stores):
    keys = [r["key"] for r in content.PAGES["index"]["regions"]][:4]
    awkward = ["&" * 2000, filled(2000), cut_at_a_space(2000), "<b>" + "&" * 700 + "</b>"]
    for lang in content.LANGS:
        content.set_values("index", dict(zip(keys, awkward)), lang, "test")
        content.set_values("index", {f["key"]: filled(300) for f in content.SEO_FIELDS}, lang, "test")
    design.set_doc("index", {"elements": {"main": {"text": "<b>" + "&" * 700 + "</b>"},
                                          "main>p:nth-of-type(1)": {"text": filled(design.MAX_TEXT // 4)}},
                             "sections": {}}, "test")
    there_and_back()


def test_settings_at_their_longest(stores):
    c, head = signed_in()
    values = {"announce.text": filled(300), "announce.linkLabel": cut_at_a_space(200),
              "announce.link": "https://example.com/" + "a" * 300,
              "social.instagram": "https://www.instagram.com/" + "a" * 100,
              "notify.emails": [f"person{n}@example.com" for n in range(30)],
              "analytics.retentionDays": 5}
    assert c.post("/api/admin/settings", headers=head, json={"values": values}).status_code == 200
    mailer.save_general({"fromName": cut_at_a_space(300), "footerText": filled(400)})
    for form in mailer.FORMS:
        mailer.save_form(form, {"internalSubject": cut_at_a_space(200), "customerSubject": filled(200),
                                "heading": filled(4000), "body": cut_at_a_space(4000), "closing": "",
                                "buttonText": "\r\n" + AWKWARD, "buttonUrl": "https://example.com/" + "a" * 400})
    media.save_brand_tokens({**{k: "#ABCDEF" for k in media.TOKEN_DEFS}, "radius": "2", "motion": False,
                             "theme": "dark"})
    media.save_hero_config({k: hi for k, (_, hi) in media.HERO_RANGES.items()})
    there_and_back()


def test_pictures_products_and_rentals_at_their_longest(stores):
    picture = media.ingest_library_image(PNG, cut_at_a_space(120) + ".png", filled(300), "test")
    media.library_set_alt(picture["id"], cut_at_a_space(300))
    jasani.set_item_hidden("ksa", "a.b-c_1", True, filled(200), cut_at_a_space(200), "test")
    content.rentals_save_item({
        "id": "rent-a", "code": cut_at_a_space(40), "name": cut_at_a_space(160),
        "category": cut_at_a_space(80), "description": cut_at_a_space(2000),
        "images": ["/media/" + "a" * 300] * 12, "tags": [cut_at_a_space(40), filled(60)] * 9,
        "specs": [cut_at_a_space(200)] * 20, "stockByMarket": {"ksa": 10 ** 9, "uae": -5}})
    there_and_back()


# ---------------- what an earlier version of the panel has already stored ----------------

def test_a_long_copy_or_a_trailing_space_from_before_is_kept(stores):
    """Rows the panel wrote before the limits above were tidied: a copied
    title could be 300 characters long and a cut text could end in a space."""
    values = {**co.items("services-spaces")[0]["values"], "name": "N" * 290 + " (copy)"}
    co._write("services-spaces", [{"id": "i1", "hidden": False, "values": values}], "test")
    now = int(time.time())
    with aa._lock:
        aa._connect().execute(
            "INSERT INTO custom_pages (slug, label, title, description, nav, created_at, created_by)"
            " VALUES (?,?,?,?,?,?,?)", ("our-team", "L" * 59 + " ", "T" * 199 + " ", "D" * 299 + " ",
                                        1, now, "test"))
        aa._connect().commit()
    content._write_rentals([{**content.rentals_load()[0][0], "name": "R" * 159 + " ",
                             "tags": ["t" * 39 + " "]}])
    blob, manifest = backup.create()
    assert manifest["refused"] == 0
    assert backup.restore(blob, "test")["refused"] == 0
    assert co.items("services-spaces")[0]["values"]["name"] == values["name"]
    assert content.custom_pages()[0]["title"] == "T" * 199
    assert content.rentals_load()[0][0]["tags"] == ["t" * 39]


@pytest.mark.parametrize("length, kept", [(300, 1), (301, 0)])
def test_the_allowance_for_an_old_copy_has_an_end(stores, length, kept):
    values = {**co.items("services-spaces")[0]["values"], "name": "N" * length}
    co._write("services-spaces", [{"id": "i1", "hidden": False, "values": values}], "test")
    assert backup.create()[1]["refused"] == 1 - kept


@pytest.mark.parametrize("tail", ["<strong>important</strong>", "Fish &amp; chips", "<ul><li>one</li></ul>",
                                  "<u>a<strong>b</strong></u>"])
def test_a_text_cut_at_its_limit_is_not_cut_inside_a_tag(tail):
    """Half a tag in a page takes what follows it along, and a restore would
    have written something else than was saved."""
    for short in range(1, len(tail) + 3):
        text = "a" * (design.MAX_TEXT - short) + tail
        kept = content.fit_rich(text, design.MAX_TEXT)
        assert design.MAX_TEXT - 40 < len(kept) <= design.MAX_TEXT and set(kept[:3950]) == {"a"}
        assert whole(kept) and content.fit_rich(kept, design.MAX_TEXT) == kept
        assert words(text).startswith(words(kept))


def words(text: str) -> str:
    import html
    import re

    return html.unescape(re.sub(r"<[^>]*>", "", text))


def whole(text: str) -> bool:
    """Every tag that is opened is closed, and there is no half of one."""
    import re

    opened = []
    for close, tag in re.findall(r"<(/?)(\w+)[^>]*>", text):
        if close and (not opened or opened.pop() != tag):
            return False
        if not close and tag != "br":
            opened.append(tag)
    rest = re.sub(r"<[^<>]*>|&#?\w+;", "", text)
    return not opened and "<" not in rest and "&" not in rest


@pytest.mark.parametrize("text", [
    "a" * 3000 + '<a href="/contact">' + "b" * 2000 + "</a> after",
    "<ul>" + "<li><strong>" * 400, "<b>" * 4000, "<b>" + "&" * 1990, "<u>" + "a<em>b</em>" * 900,
])
def test_a_long_text_does_not_leave_a_tag_open(text):
    """An open link made a link of everything after it, to the next section."""
    kept = content.fit_rich(text, 4000)
    assert whole(kept) and len(kept) <= 4000 and words(text).startswith(words(kept))
    assert content.fit_rich(kept, 4000) == kept


def test_every_text_the_panel_cuts_is_cut_like_that(stores):
    link = "a" * 3000 + '<a href="/contact">' + "b" * 2000 + "</a>"
    doc = design.validate_doc({"elements": {"main>p:nth-of-type(1)": {"text": link}}})
    assert whole(doc["elements"]["main>p:nth-of-type(1)"]["text"])
    key = next(k for k in content._valid_keys("index") if not k.startswith("seo."))
    content.set_values("index", {key: "<b>" + "&" * 1990}, "en", "test")
    saved = [r["value"] for r in content._all_content_rows() if r["key"] == key]
    assert len(saved) == 1 and whole(saved[0])
    blob, _ = backup.create()
    assert backup.restore(blob, "test")["refused"] == 0
    assert [r["value"] for r in content._all_content_rows() if r["key"] == key] == saved


@pytest.mark.parametrize("unit, end", [("<p> ", ""), ("<p>&nbsp;", ""), ("<li>", "</em>"), ("<script>", "")])
def test_a_text_made_to_waste_time_does_not(unit, end):
    text = unit * (jobs.STORED_MAX // len(unit) // 2) + end * (jobs.STORED_MAX // 10)
    began = time.monotonic()
    jobs.sanitize_body(text)
    content.sanitize_rich(text)
    assert time.monotonic() - began < 3


@pytest.mark.parametrize("clean", [content.sanitize_rich, jobs.sanitize_body])
def test_a_tag_that_is_closed_twice_is_closed_once(clean):
    assert clean("<ul><li>a</li></li>b</ul>") == "<ul><li>a</li>b</ul>"
