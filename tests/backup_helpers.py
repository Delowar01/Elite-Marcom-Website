"""Files the backup tests can put in a store: small, but really what their
names say, because a restore looks."""
from __future__ import annotations

import hashlib
import io
import os
import struct

from PIL import Image


def _image(fmt: str, side: int = 64) -> bytes:
    buf = io.BytesIO()
    Image.effect_noise((side, side), 90).convert("RGB").save(buf, fmt, quality=80)
    return buf.getvalue()


WEBP, PNG, JPEG = _image("WEBP"), _image("PNG"), _image("JPEG")
GLB = b"glTF" + struct.pack("<II", 2, 12)
PDF = b"%PDF-1.4 a document"


def photo(size: int) -> bytes:
    """A WebP of about `size` bytes that no compression makes any smaller: a
    real picture carrying a chunk of noise, so a big library costs no time to
    draw and still opens in every reader."""
    size += size % 2
    body = WEBP[12:] + b"JUNK" + struct.pack("<I", size) + os.urandom(size)
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


def library_name(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16] + ".webp"


def asset_name(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest() + ".webp"


def put_shares(rows: list[dict], assets: list[dict] = ()) -> None:
    """Share rows straight into the database, as if they had always been there."""
    from server import adminauth as aa
    from server import catalogue_share as cs

    with aa._lock:
        cs.write_state(aa._connect(), rows, list(assets))
        aa._connect().commit()
    cs.forget_all()


def carried() -> tuple[list[dict], list]:
    """(the share rows a backup would hold, the documents that go with them)."""
    from server import adminauth as aa
    from server import catalogue_share as cs

    shares = cs.Carried()
    return list(shares.shares(aa._connect())), shares.pdfs


def drawn(*lines: str) -> bytes:
    """A real one-page document with these lines printed on it."""
    from reportlab.pdfgen.canvas import Canvas

    buf = io.BytesIO()
    page = Canvas(buf, pageCompression=1)
    for n, line in enumerate(lines):
        page.drawString(50, 700 - 20 * n, line)
    page.save()
    return buf.getvalue()
