"""Pictures people upload, encoded again as we keep them: by a process of its
own (`apart`), which is why this module needs next to nothing of the server."""
from __future__ import annotations

import io
import json
import sys

from . import apart

MAX_BYTES = 15 * 1024 * 1024
#: What was measured for the largest of each kind, transparent and noisy, with
#: a little on top. The website itself is 90 to 200 MB of the 512 there are.
MAX_MEMORY = 300 * 1024 * 1024
MAX_S = 30                                        # 50 megapixels take three at half a CPU
#: How many pixels may be decoded. An ordinary JPEG can be at half its size,
#: which a phone's 48 megapixels are.
MOST_PIXELS = {"png": 25_000_000, "jpeg": 25_000_000, "webp": 12_500_000}
MOST_PIXELS_JPEG = 60_000_000


class MediaError(apart.Refused):
    """User-facing validation error (message is safe to show)."""


class NotNow(MediaError):
    """Nothing is wrong with the picture."""


def sniff(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def made(data: bytes, fmt: str, *sizes: int) -> list[bytes]:
    """The picture as `fmt`, once for each size: no side longer than that.
    `icon` is a PNG of a picture large enough for one."""
    if len(data) > MAX_BYTES:
        raise MediaError("Images must be 15 MB or smaller.")
    if sniff(data) is None:
        raise MediaError("Please upload a PNG, JPEG or WebP image.")
    try:
        with apart.result("server.pictures", data, fmt, *sizes, seconds=MAX_S) as out:
            return [out.read(n) for n in json.loads(next(out))]
    except apart.TooMuch:
        raise MediaError("That picture takes too much to open. Please save it smaller, "
                         "or again as an ordinary JPEG.")
    except apart.Refused as exc:
        raise MediaError(str(exc))
    except OSError:
        raise NotNow("Pictures cannot be read just now. Please try again in a minute.")


def _open(data: bytes, max_dim: int):
    """The picture, large enough for `max_dim`. Its size is known before it is decoded."""
    from PIL import Image

    kind, pixels = sniff(data), 0
    try:
        im = Image.open(io.BytesIO(data))
        width, height = im.size
        pixels = width * height
        if pixels > MOST_PIXELS[kind]:
            if kind != "jpeg" or pixels > MOST_PIXELS_JPEG:
                raise MediaError(f"That picture has too many pixels ({width} × {height}). Please "
                                 "save it smaller, or as an ordinary JPEG of up to 60 megapixels.")
            smaller = max_dim / max(width, height)
            im.draft(None, (int(width * smaller), int(height * smaller)))
        im.load()
        if kind == "webp":
            im = im.convert(im.mode)              # its decoder keeps two more of it
    except (MediaError, MemoryError):
        raise
    except Exception as exc:
        if pixels > 10_000_000 and "broken data" in str(exc):     # so says libjpeg when it has no room, too
            raise MemoryError from exc
        raise MediaError("That file is not a valid image.")
    if width < 8 or height < 8:
        raise MediaError("Image dimensions are out of range.")
    return im


def _encoded(im, fmt: str, max_dim: int) -> bytes:
    """Without EXIF and the like. `im` itself is made smaller, and no copy of it
    made that is not needed: each would be as large again."""
    if fmt == "icon":
        if im.width < 128 or im.height < 128:
            raise MediaError("Favicon source should be at least 128×128 px.")
        im, fmt = im.convert("RGBA"), "png"       # always another one, for the next size
    if max(im.width, im.height) > max_dim:
        im.thumbnail((max_dim, max_dim))
    mode = "RGBA" if "A" in im.getbands() and fmt != "jpeg" else "RGB"
    how = {"webp": {"quality": 82, "method": 4}, "jpeg": {"quality": 88}}.get(fmt, {})
    buf = io.BytesIO()
    try:
        (im if im.mode == mode else im.convert(mode)).save(buf, format=fmt.upper(), **how)
    except (OSError, ValueError) as exc:          # "encoding error 1" is how libwebp says it
        raise MemoryError from exc
    return buf.getvalue()


def _work(data: bytes, out) -> None:
    fmt, sizes = sys.argv[1], [int(n) for n in sys.argv[2:]]
    im = _open(data, max(sizes) if fmt != "icon" else 2560)
    if fmt == "icon":
        im.thumbnail((2560, 2560))                # every size takes copies of it
    done = [_encoded(im, fmt, n) for n in sizes]
    out.write(json.dumps([len(d) for d in done]).encode() + b"\n")
    out.writelines(done)


if __name__ == "__main__":
    apart.child(_work, MAX_MEMORY, MAX_S, 64 * 1024 * 1024)
