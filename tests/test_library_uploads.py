"""Pictures are stored on a worker thread. All of it was done where every
request is answered, and a visitor waited up to three seconds for the home
page while somebody uploaded photographs."""
from __future__ import annotations

import asyncio
import gc
import io
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from server import adminauth as aa
from server import apart, main, maintenance, media, memory
from server import rental_import as ri
from server.main import app

client = TestClient(app)
OWNER = "owner@elitemarcom.com"
ARTWORK = "assets/about/creative-collage.webp"


@pytest.fixture(scope="module", autouse=True)
def admin(tmp_path_factory):
    d = tmp_path_factory.mktemp("uploads")
    was = aa._DB_PATH, media.MEDIA_DIR, media.GLB_DIR, media.OVERRIDES_DIR
    aa._DB_PATH, aa._local = d / "admin.db", threading.local()
    media.MEDIA_DIR, media.GLB_DIR, media.OVERRIDES_DIR = d / "media", d / "media" / "glb", d / "overrides"
    client.post("/api/admin/bootstrap", json={"email": OWNER, "name": "Owner",
                                              "password": "correct-horse-battery", "setupCode": ""})
    r = client.post("/api/admin/login", json={"email": OWNER, "password": "correct-horse-battery"}).json()
    client.post("/api/admin/2fa/verify", json={"pending": r["pending"],
                                               "code": aa._totp_at(r["secret"], int(time.time() // 30))})
    yield
    client.post("/api/admin/logout")
    aa._local = threading.local()
    aa._DB_PATH, media.MEDIA_DIR, media.GLB_DIR, media.OVERRIDES_DIR = was


def png(color="red", size=(640, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


GLB = b"glTF" + (2).to_bytes(4, "little") + b"\0" * 200
ROUTES = {
    "library": ("/api/admin/media/upload", {"alt": "x"}, png()),
    "artwork": ("/api/admin/media/replace-asset", {"path": ARTWORK}, png()),
    "logo": ("/api/admin/brand/identity", {"slot": "pdfLogo"}, png()),
    "favicon": ("/api/admin/brand/identity", {"slot": "favicon"}, png()),
    "model": ("/api/admin/glb/upload", {}, GLB),
}


def csrf():
    return {"X-CSRF": client.get("/api/admin/me").json()["csrf"]}


def send(browser, what="library", data=None):
    path, form, file = ROUTES[what]
    return browser.post(path, data=form, files={"file": ("a.png", data or file, "image/png")})


def upload(data) -> dict:
    res = client.post("/api/admin/media/upload", headers=csrf(), files={"file": ("a.png", data, "image/png")})
    assert res.status_code == 200, res.text
    return res.json()["item"]


def at_once(work):
    """Run `work(browser)` with every request on one event loop, as on the server."""
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                     cookies=dict(client.cookies), headers=csrf()) as browser:
            return await work(browser)
    return asyncio.run(run())


async def soon(event):
    for _ in range(500):
        if event.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not begin")


class Held:
    """Storing a file stops at `name`, until it is let go on."""

    def __init__(self, monkeypatch, name="_scan"):
        self.begun, self.go, self.times, real = threading.Event(), threading.Event(), 0, getattr(media, name)

        def held(*args, **kwargs):
            self.times += 1
            self.begun.set()
            assert self.go.wait(3), "nobody let it go on"
            return real(*args, **kwargs)

        monkeypatch.setattr(media, name, held)


@pytest.mark.parametrize("what", list(ROUTES))
def test_visitors_are_answered_while_a_file_is_stored(monkeypatch, what):
    held, given_back = Held(monkeypatch), []
    monkeypatch.setattr(memory, "give_back", lambda: given_back.append(threading.current_thread()))

    async def work(browser):
        first = asyncio.create_task(send(browser, what))
        await soon(held.begun)
        home = await browser.get("/")
        second = asyncio.create_task(send(browser, what))      # waits for its turn, and is not refused
        await asyncio.sleep(0.2)
        assert not first.done() and not second.done() and held.times == 1
        held.go.set()
        return home, await first, await second

    home, first, second = at_once(work)
    assert home.status_code == 200 and b"Elite Marcom" in home.content
    assert first.status_code == second.status_code == 200, first.text + second.text
    assert held.times == 2
    assert len(given_back) == 2 and threading.current_thread() not in given_back


def test_only_two_large_requests_are_taken_in_at_a_time():
    """All of a request is in memory until it is answered. Seventy at once,
    from anybody at all, ended the server in three seconds."""
    reading, go = {"admin": 0, "visitor": 0}, asyncio.Event()

    async def body(who):
        reading[who] += 1
        yield b"{"
        await go.wait()
        yield b" " * 99_999

    async def work(browser):
        post = lambda who, path: asyncio.create_task(browser.post(path, content=body(who), headers={
            "content-length": "100000", "content-type": "application/json"}))
        sent = [post(*to) for to in [("admin", "/api/admin/design/about"), ("visitor", "/api/contact/enquiries")] * 5]
        await asyncio.sleep(0.3)
        first, home = dict(reading), await browser.get("/")
        go.set()
        return first, home.status_code, {r.status_code for r in await asyncio.gather(*sent)}

    # one does not wait for the other: visitors cannot keep the panel from saving
    first, home, answers = at_once(work)
    assert first == {"admin": 2, "visitor": 2} and home == 200
    assert reading == {"admin": 5, "visitor": 5} and answers == {422}, "and everybody has a turn"


@pytest.mark.parametrize("limit", ["TURN_S", "MOST_WAITING"])
def test_who_waits_too_long_for_a_turn_is_told(monkeypatch, limit):
    """Or would be behind too many others: each that waits has sent a part already."""
    monkeypatch.setattr(main, limit, 0.1 if limit == "TURN_S" else 0)
    held = Held(monkeypatch)

    async def work(browser):
        large = png(size=(2000, 2000)) + bytes(100_000)
        sent = [asyncio.create_task(send(browser, data=large)) for _ in range(2)]
        await soon(held.begun)
        await asyncio.sleep(0.2)
        third, small = await send(browser, data=large), await browser.post("/api/admin/media/99999/alt", json={"alt": ""})
        held.go.set()
        return third, small, await asyncio.gather(*sent)

    third, small, others = at_once(work)
    assert third.status_code == 503 and third.headers["retry-after"] and "again" in third.json()["detail"]
    assert small.status_code == 404, "what is small does not wait"
    assert [r.status_code for r in others] == [200, 200]


@pytest.mark.parametrize("path", ["/api/careers/applications", "/api/admin/media/upload"])
def test_what_does_not_arrive_gives_its_turn_back(monkeypatch, path):
    monkeypatch.setattr(main, "ARRIVE_S", 0.2)

    async def body():
        yield b"{"
        await asyncio.sleep(9)

    async def work(browser):
        head = {"content-length": "100000", "content-type": "application/json"}
        stalled = [browser.post(path, content=body(), headers=head) for _ in range(4)]
        return {r.status_code for r in await asyncio.gather(*stalled)}, (await send(browser)).status_code

    began = time.monotonic()
    assert at_once(work) == ({408}, 200) and time.monotonic() - began < 5


def test_what_was_sent_is_gone_with_the_answer():
    """Starlette's request refers to itself, so all of it stayed until the
    collector came by: sixty visitors, one after the other, were 450 MB."""
    async def work(browser):
        cv = {"cv": ("a.pdf", bytes(3_000_000), "application/pdf")}
        assert (await browser.post("/api/careers/applications", files=cv)).status_code == 422
        for _ in range(3):
            assert (await browser.post("/api/careers/applications", files=cv)).status_code == 422
            assert (await send(browser, data=png() + bytes(3_000_000))).status_code == 200
        return sum(len(r._body) for r in gc.get_objects()
                   if type(r).__name__ == "_CachedRequest" and hasattr(r, "_body"))

    gc.collect()
    gc.disable()
    try:
        assert at_once(work) < 100_000
    finally:
        gc.enable()


def test_a_visitor_sends_a_file_only_where_there_is_a_form_for_one():
    stranger, much = TestClient(app), "x" * 300_000
    assert stranger.post("/api/contact/enquiries", json={"message": much}).status_code == 413
    # and in the panel whoever is not signed in any more is told that
    assert stranger.post("/api/admin/login", json={"email": much}).status_code == 401
    for path in ("media/upload", "backup/inspect"):
        res = stranger.post(f"/api/admin/{path}", files={"file": ("a.png", bytes(300_000))})
        assert res.status_code == 401 and "Sign in" in res.json()["detail"], path
    assert client.post("/api/admin/media/upload", headers=csrf(), files={"file": ("a.png", bytes(9_000_000))}).status_code == 413
    # fifty items with as long a note each as there may be
    assert stranger.post("/api/rentals/enquiries", json={"items": ["\u0639" * 740] * 50}).status_code == 422
    for path, name in (("/api/careers/applications", "cv"), ("/api/giveaways/enquiries", "logo")):
        assert stranger.post(path, files={name: ("a.pdf", bytes(5_000_000))}).status_code == 422
    assert client.post("/api/admin/design/about", headers=csrf(), json={"doc": {"x": much}}).status_code != 413


def test_only_one_picture_is_in_memory_whoever_asks(monkeypatch):
    """Each may need half of what there is, and an import that is being
    checked stores pictures as well."""
    here, most, real = [], [], apart.subprocess.run

    def run(*args, **kwargs):
        here.append(1)
        most.append(len(here))
        time.sleep(0.05)
        try:
            return real(*args, **kwargs)
        finally:
            here.pop()

    monkeypatch.setattr(apart.subprocess, "run", run)
    monkeypatch.setattr(ri, "validate_rows", lambda *a: [
        media.ingest_library_image(png((n, 0, 0)), "a.png", "", OWNER) for n in range(5)] and [])

    async def work(browser):
        check = browser.post("/api/admin/rentals/import/validate",
                             files={"file": ("a.csv", b"id,name\nrent-a,A\n", "text/csv")})
        return await asyncio.gather(check, *(send(browser, w) for w in ("library", "artwork", "logo", "favicon")))

    assert [r.status_code for r in at_once(work)] == [200] * 5
    assert len(most) == 9 and max(most) == 1


def test_nor_is_a_workbook_read_beside_it(monkeypatch):
    """Each may need more than half of what there is."""
    held, begun, real = SimpleNamespace(begun=threading.Event(), go=threading.Event()), threading.Event(), apart.subprocess.run

    def run(command, **kwargs):
        if "server.pictures" in command:
            held.begun.set()
            held.go.wait(5)
        else:
            begun.set()
        return real(command, **kwargs)

    monkeypatch.setattr(apart.subprocess, "run", run)
    picture = threading.Thread(target=media.replace_site_asset, args=(ARTWORK, png(), OWNER))
    workbook = threading.Thread(target=ri.parse_sheet, args=(ri.template_xlsx(["Seating"]), "a.xlsx"))
    picture.start()
    assert held.begun.wait(5)
    workbook.start()
    assert not begun.wait(0.3)
    held.go.set()
    assert begun.wait(5)
    picture.join(5), workbook.join(10)


def test_a_restore_waits_for_a_picture_whose_browser_has_gone(monkeypatch):
    held = Held(monkeypatch)

    async def work(browser):
        async with anyio.create_task_group() as them:
            them.start_soon(send, browser)
            await soon(held.begun)
            them.cancel_scope.cancel()
            await_go = asyncio.get_running_loop().call_later
            await_go(0.3, restore)
            await_go(0.4, held.go.set)

    def restore():
        try:
            with maintenance.alone(0):
                said.append("in the middle of it")
        except maintenance.Busy:
            said.append("waits")

    said = []
    at_once(work)
    assert said == ["waits"]


def test_one_that_waits_for_its_turn_lets_a_restore_go_first(monkeypatch):
    held, restored = Held(monkeypatch), []

    def restore():
        with maintenance.alone(8):
            restored.append(held.times)
            time.sleep(0.3)

    async def work(browser):
        first = asyncio.create_task(send(browser))
        await soon(held.begun)
        second = asyncio.create_task(send(browser, data=png("blue")))
        await asyncio.sleep(0.2)
        other = threading.Thread(target=restore)
        other.start()
        await asyncio.sleep(0.3)
        held.go.set()
        answers = await first, await second
        other.join(10)
        return answers

    first, second = at_once(work)
    assert first.status_code == 200 and restored == [1]
    assert second.status_code == 503 and "backup is being restored" in second.json()["detail"]


def test_nobody_is_shown_half_a_file():
    """The website is read while a picture is stored, so the old one stays
    whole until the new one is."""
    for what, path in (("artwork", media.OVERRIDES_DIR / ARTWORK), ("logo", media.OVERRIDES_DIR / "pdf-logo.png"),
                       ("favicon", media.OVERRIDES_DIR / "assets/favicon.png")):
        url, form, _ = ROUTES[what]
        for color in ("red", "blue"):
            before = path.read_bytes() if color == "blue" else b""
            reading = open(path, "rb") if color == "blue" else io.BytesIO()
            res = client.post(url, data=form, headers=csrf(), files={"file": ("a.png", png(color), "image/png")})
            assert res.status_code == 200, res.text
            with reading:
                assert reading.read() == before, what
        assert path.read_bytes() != before
    item = upload(png("green"))
    with open(media.MEDIA_DIR / item["file"], "rb") as reading:
        assert upload(png("green"))["id"] == item["id"]
        assert Image.open(reading).size == (640, 400)
        assert os.fstat(reading.fileno()).st_nlink == 0, "another file has taken its place"
    old, new = media.glb_upload(GLB, "old.glb")["file"], media.glb_upload(GLB + b"new" * 9, "new.glb")["file"]
    media.glb_activate(old)
    with open(media.OVERRIDES_DIR / media.GLB_TARGET, "rb") as reading:
        media.glb_activate(new)
        assert reading.read() == GLB
    with pytest.raises(OSError):
        media._put(media.GLB_DIR, b"there is a folder of that name")
    assert not [p for d in (media.MEDIA_DIR, media.OVERRIDES_DIR) for p in d.rglob("*.part")]


@pytest.mark.parametrize("first", ["upload", "delete"])
def test_a_picture_uploaded_again_while_it_is_deleted_is_there_or_gone(monkeypatch, first):
    """And not in the list without a file."""
    data = png("orange" if first == "upload" else "purple")
    item, other = upload(data), []

    def then(work, *args):                        # as soon as the first has moved its file
        if not other:
            other.append(threading.Thread(target=work, args=args))
            other[0].start()
            other[0].join(0.5)

    replace, unlink = os.replace, Path.unlink

    def replaced(*args):
        replace(*args)
        then(media.library_delete, item["id"])

    def unlinked(self, *args, **kwargs):
        if self.name == item["file"]:
            then(media.ingest_library_image, data, "a.png", "", OWNER)
        unlink(self, *args, **kwargs)

    if first == "upload":
        monkeypatch.setattr(media.os, "replace", replaced)
        media.ingest_library_image(data, "a.png", "", OWNER)
    else:
        monkeypatch.setattr(Path, "unlink", unlinked)
        assert media.library_delete(item["id"])
    other[0].join(5)
    listed = item["file"] in {m["file"] for m in media.library_list()}
    assert (media.MEDIA_DIR / item["file"]).is_file() == listed == (first == "delete")


def test_what_is_refused_is_refused_as_before():
    for what, data, status in (("library", b"no picture" * 20, 400), ("artwork", b"no picture" * 20, 400),
                               ("favicon", png(size=(64, 64)), 400), ("model", b"no model" * 20, 400)):
        url, form, _ = ROUTES[what]
        res = client.post(url, data=form, headers=csrf(), files={"file": ("a.png", data, "image/png")})
        assert res.status_code == status and isinstance(res.json()["detail"], str), what
    assert client.post("/api/admin/media/upload", files={"file": ("a.png", png(), "image/png")}).status_code == 403
    upload(png())                                 # and nothing is left locked
