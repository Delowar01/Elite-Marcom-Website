"""Uploaded pictures are opened by a process of its own (`server/pictures.py`).

A picture says itself how much memory it takes. Limits for what it may hold were
got round four times, once by 1.4 MB with a thousand notes that all pointed at the
same megabyte, and the website ended with it. Now only that process does."""
from __future__ import annotations

import io
import os
import struct
import subprocess
import sys
import zlib

import pytest
from PIL import Image, ImageFile

from server import apart, config, media, pictures


def saved(im, kind, **how) -> bytes:
    buf = io.BytesIO()
    im.save(buf, kind, **how)
    return buf.getvalue()


def noise(w, h, alpha=False, step=1):
    grain = lambda: Image.effect_noise((w // step, h // step), 70).resize((w, h), 0)
    im = grain().convert("RGB")
    if alpha:
        im.putalpha(grain() if alpha == "noise" else Image.radial_gradient("L").resize((w, h)))
    return im


def with_notes(jpeg: bytes) -> bytes:
    """EXIF whose six hundred entries all are the same megabyte."""
    much, n = 1_000_000, 600
    tiff = b"II*\0\x08\0\0\0" + struct.pack("<H", n) + b"".join(
        struct.pack("<HHII", 0x9000 + i, 7, much, 8) for i in range(n))
    tiff += bytes(much + 8 - len(tiff))
    parts = [b"Exif\0\0" + tiff[i:i + 65_000] for i in range(0, len(tiff), 65_000)]
    return jpeg[:2] + b"".join(b"\xff\xe1" + struct.pack(">H", len(p) + 2) + p for p in parts) + jpeg[2:]


def with_profiles(png: bytes) -> bytes:
    data = b"a\0\0" + zlib.compress(bytes(1_000_000))
    chunk = struct.pack(">I", len(data)) + b"iCCP" + data + struct.pack(">I", zlib.crc32(b"iCCP" + data))
    return png[:33] + chunk * 14_000 + png[33:]


def in_passes(size, times) -> bytes:
    """Progressive, and the last pass that many times more: libjpeg goes over
    the whole picture for every one."""
    data = saved(Image.new("RGB", size), "JPEG", progressive=True)
    return data[:-2] + data[data.rindex(b"\xff\xda"):-2] * times + b"\xff\xd9"


HOSTILE = {
    "notes": lambda: with_notes(saved(Image.new("RGB", (640, 480)), "JPEG")),
    "profiles": lambda: with_profiles(saved(Image.new("RGB", (64, 64)), "PNG")),
    "passes": lambda: in_passes((5000, 5000), 3000),
    "dense": lambda: saved(noise(3535, 3535, True, 5), "WEBP", lossless=True, quality=0, method=0),
    "grainy": lambda: saved(noise(4990, 4990, "noise", 5), "PNG", compress_level=1),
    "transparent": lambda: saved(noise(4990, 4990, True, 5), "PNG", compress_level=1),
}


@pytest.mark.parametrize("kind", list(HOSTILE))
def test_what_a_picture_asks_for_is_not_taken_from_the_website(tmp_path, kind):
    data = HOSTILE[kind]()
    assert len(data) <= pictures.MAX_BYTES
    (tmp_path / "a").write_bytes(data)
    code = """if True:
        import re, resource, sys, time
        from server import media, pictures

        def peak():
            return int(re.search(r"VmHWM:\\s+(\\d+)", open("/proc/self/status").read())[1]) // 1024

        data, pictures.MAX_S = open(sys.argv[1], "rb").read(), 6
        was, began = peak(), time.monotonic()
        try:
            said = f"stored {len(media._picture(data, 'webp'))}"
        except media.MediaError as exc:
            said = str(exc)
        print(peak() - was, resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024,
              int(time.monotonic() - began), said)
    """
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "a")], cwd=config.BASE_DIR,
                          capture_output=True, text=True, timeout=40,
                          env={**os.environ, "EM_RUNTIME_DIR": str(tmp_path / "rt")})
    here, there, seconds, said = done.stdout.split(" ", 3)
    assert int(here) < 40 and int(there) < 330 and int(seconds) < 9, done.stdout
    assert said.startswith("stored") or "too much to open" in said or "not a valid image" in said, said
    if kind in ("transparent", "dense"):
        assert said.startswith("stored"), "nobody has to mean harm to have one like this"


def as_before(data, fmt, max_dim=2560) -> bytes:
    im = Image.open(io.BytesIO(data))
    im.load()
    im.thumbnail((max_dim, max_dim))
    if fmt == "jpeg":
        return saved(im.convert("RGB"), "JPEG", quality=88)
    im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
    return saved(im, "PNG") if fmt == "png" else saved(im, "WEBP", quality=82, method=4)


def with_a_film() -> bytes:
    """As phones save them: a small picture in front, and a film behind."""
    small = saved(Image.new("RGB", (160, 120)), "JPEG")
    photo = saved(noise(640, 480), "JPEG", exif=b"Exif\0\0" + small)
    return photo + b"\0\0\0\x18ftypmp42" + b"\xff\xda\x00\x01" * 500


ORDINARY = {
    "photograph": lambda: saved(noise(4000, 3000, step=8), "JPEG", quality=90),
    "progressive": lambda: saved(noise(900, 700), "JPEG", progressive=True),
    "marked": lambda: saved(noise(300, 200), "JPEG", restart_marker_blocks=1),
    "print": lambda: saved(noise(900, 700).convert("CMYK"), "JPEG"),
    "two in one": lambda: saved(noise(640, 480), "MPO", save_all=True, append_images=[Image.new("RGB", (320, 240))]),
    "with a film": with_a_film,
    "cut out": lambda: saved(noise(3000, 1000, True, 4), "PNG"),
    "palette": lambda: saved(noise(700, 500).quantize(64), "PNG", transparency=3),
    "grey": lambda: saved(noise(700, 500).convert("L"), "PNG"),
    "web": lambda: saved(noise(2700, 900, True, 3), "WEBP"),
}


@pytest.mark.parametrize("kind", list(ORDINARY))
def test_an_ordinary_one_is_stored_exactly_as_before(kind):
    """Its name in the library is what is in it: a picture that came out
    differently would be a second one when its sheet is imported again."""
    data = ORDINARY[kind]()
    for fmt, most in (("webp", 2560), ("png", 1800), ("jpeg", 2560)):
        assert media._picture(data, fmt, most) == as_before(data, fmt, most), fmt


def test_a_site_icon_is_in_its_four_sizes_as_before(monkeypatch, tmp_path):
    monkeypatch.setattr(media, "OVERRIDES_DIR", tmp_path)
    data = saved(noise(700, 500, True, 5), "PNG")
    media.set_identity("favicon", data, "a@example.com")
    for name, size in media._FAVICON_SIZES.items():
        im = Image.open(io.BytesIO(data)).convert("RGBA")
        im.thumbnail((size, size))
        assert (tmp_path / name).read_bytes() == saved(im, "PNG")
    with pytest.raises(media.MediaError, match="128×128"):
        media.set_identity("favicon", saved(noise(100, 200), "PNG"), "a@example.com")


def test_a_site_icon_may_be_as_large_as_any_picture(monkeypatch, tmp_path):
    monkeypatch.setattr(media, "OVERRIDES_DIR", tmp_path)
    for data in (saved(Image.new("RGB", (5000, 5000), "red"), "JPEG"), saved(Image.new("RGBA", (5000, 5000), "red"), "PNG")):
        media.set_identity("favicon", data, "a@example.com")
        assert Image.open(tmp_path / "assets/favicon-64.png").size == (64, 64)


def test_a_progressive_one_that_does_not_fit_is_not_called_damaged():
    """libjpeg keeps all of it, whatever size it is asked for, and says "broken
    data" when it has no room. As a phone saves one, 48 megapixels do fit."""
    how = {"progressive": True, "quality": 50}
    with pytest.raises(media.MediaError, match="ordinary JPEG"):
        media._picture(saved(Image.new("RGB", (7700, 7700)), "JPEG", subsampling=0, **how), "webp")
    assert media._picture(saved(Image.new("RGB", (8000, 6000)), "JPEG", **how), "webp")


def test_a_large_one_for_print_is_decoded_at_half_its_size():
    data = saved(Image.new("CMYK", (8800, 6600), (9, 90, 200, 30)), "JPEG")
    im = pictures._open(data, 2560)
    assert im.size == (4400, 3300)
    assert Image.open(io.BytesIO(media._picture(data, "webp"))).size == (2560, 1920)


def test_a_large_photograph_is_kept_as_large_as_it_is_shown(monkeypatch, tmp_path):
    """48 megapixels, as a phone has. For the site as for the library: the
    largest picture that came with the site is 2473 pixels long."""
    data = saved(noise(8000, 6000, step=10), "JPEG", quality=88)
    assert Image.open(io.BytesIO(media._picture(data, "webp"))).size == (2560, 1920)
    monkeypatch.setattr(media, "OVERRIDES_DIR", tmp_path)
    media.replace_site_asset("assets/about/creative-collage.webp", data, "a@example.com")
    assert Image.open(tmp_path / "assets/about/creative-collage.webp").size == (2560, 1920)


@pytest.mark.parametrize("w, h, kind", [(5100, 5000, "PNG"), (8000, 7600, "JPEG"), (4000, 3300, "WEBP")])
def test_one_with_too_many_pixels_is_refused_before_it_is_decoded(monkeypatch, w, h, kind):
    data = saved(Image.new("L", (w, h)), kind)
    with pytest.raises(media.MediaError, match=f"{w} × {h}"):
        media._picture(data, "webp")
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda self: pytest.fail("decoded"))
    with pytest.raises(media.MediaError, match=f"{w} × {h}"):
        pictures._open(data, 2560)


def test_what_is_no_picture_does_not_need_a_process(monkeypatch):
    cut = saved(noise(640, 480), "PNG")[:5000]
    with pytest.raises(media.MediaError, match="not a valid image"):
        media._picture(cut, "webp")
    with pytest.raises(media.MediaError, match="out of range"):
        media._picture(saved(Image.new("RGB", (4, 4)), "PNG"), "webp")
    monkeypatch.setattr(apart.subprocess, "run", lambda *a, **k: pytest.fail("started one"))
    for data, why in ((b"no picture" * 9, "PNG, JPEG or WebP"), (cut + bytes(pictures.MAX_BYTES), "15 MB or smaller")):
        with pytest.raises(media.MediaError, match=why):
            media._picture(data, "webp")


@pytest.mark.parametrize("how", ["not there", "broken", "ended by the system"])
def test_when_it_cannot_do_its_work_the_picture_is_not_blamed(monkeypatch, tmp_path, how):
    (tmp_path / "python").write_text("#!/bin/sh\n" + ("exit 1" if how == "broken" else "kill -9 $$"))
    (tmp_path / "python").chmod(0o755)
    monkeypatch.setattr(apart.sys, "executable", str(tmp_path / ("none" if how == "not there" else "python")))
    with pytest.raises(media.MediaError, match="cannot be read just now"):
        media._picture(saved(noise(64, 64), "PNG"), "webp")
