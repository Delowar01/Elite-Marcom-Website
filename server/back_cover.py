"""The approved closing page of a Corporate Gifts catalogue.

Unlike the front cover, which is a translation of its master, this page **is**
its master: `server/data/back-cover/<market>.pdf` is the file the owner
approved, byte for byte, and its one page is carried into the catalogue object
by object — the same content stream, the same fonts, the same gradients, the
same pictures, the same links. Nothing is redrawn, re-typeset or flattened,
so there is no second version of the artwork to drift from the first.

**One thing is re-packed, and it is not re-encoded.** The photograph arrives
as base-85 text over Flate, 3.8 MB of it. The same pixels stored with PNG
prediction are 2.3 MB. They decompress to exactly the bytes in the approved
file — there is a test that hashes both — and a JPEG would not.

**A page belongs to a market.** The approved artwork says "Saudi Arabia · KSA"
and gives a Saudi telephone number, so it closes a KSA catalogue and nothing
else. A UAE catalogue has no back cover until there is approved UAE artwork:
closing one on a Saudi page would tell a client the wrong country, and an
adapted page would be a contact detail nobody approved. Adding one is a file
here, its line in `ARTWORK` and its fingerprint in `APPROVED`.

**Where there is one, it is not optional.** A file that is missing, or is not
the approved one to the last byte, stops the catalogue before any of it is
made (`check`), with a message the administrator can act on. A document that
came out one page short would look finished to everybody, the client included.

The reader below understands the plain PDF these files are — a classic
cross-reference table, one page, no object streams — and nothing more.
"""
from __future__ import annotations

import base64
import hashlib
import io
import pathlib
import re
import threading
import zlib

from reportlab.pdfbase.pdfdoc import PDFObject, PDFObjectReference, xObjectName

from . import config

_DIR = pathlib.Path(__file__).parent / "data" / "back-cover"

#: market -> the approved artwork for it
ARTWORK = {"ksa": _DIR / "ksa.pdf"}
#: and the SHA-256 of the file the owner approved
APPROVED = {"ksa": "933435c5e711323f64666f874d634b78360f4b06c95b961c02fbcd1f2858ef6d"}

_REF = re.compile(rb"\b(\d+) 0 R\b")
_FORM = "EliteMarcomBackCover"

_CACHE: dict[str, dict] = {}
_lock = threading.Lock()


class ArtworkError(Exception):
    """The approved page cannot be used. Says what to do about it."""


class _Verbatim(PDFObject):
    """An object copied from the artwork, with its references renumbered.

    `__RefOnly__` is reportlab's own marker for "write me at the top level and
    refer to me from elsewhere", which a stream has to be.
    """
    __RefOnly__ = 1

    def __init__(self, head: bytes, stream: bytes | None, names: dict[int, str]):
        self.head, self.stream, self.names = head, stream, names

    def format(self, document) -> bytes:
        def ref(m) -> bytes:
            return PDFObjectReference(self.names[int(m.group(1))]).format(document)

        body = _REF.sub(ref, self.head)
        if self.stream is None:
            return body
        return body + b"\nstream\n" + self.stream + b"\nendstream"


# ---------------- reading the approved file ----------------

def _objects(pdf: bytes) -> dict[int, tuple[bytes, bytes | None]]:
    """{number: (dictionary, stream)} from the file's own cross-reference."""
    at = int(re.search(rb"startxref\s+(\d+)\s+%%EOF\s*$", pdf).group(1))
    first, count = map(int, re.match(rb"xref\s+(\d+) (\d+)\s", pdf[at:]).groups())
    rows = re.findall(rb"(\d{10}) \d{5} ([nf])", pdf[at:])
    if first != 0 or len(rows) != count:
        raise ValueError("unexpected cross-reference table")
    out = {}
    for number, (offset, kind) in enumerate(rows):
        if kind == b"f":
            continue
        opening = re.compile(rb"%d 0 obj\s*" % number).match(pdf, int(offset))
        head_end = re.compile(rb"\s*(stream\r?\n|endobj)").search(pdf, opening.end())
        head, stream = pdf[opening.end():head_end.start()], None
        if head_end.group(1) != b"endobj":
            length = int(re.search(rb"/Length (\d+)\b(?! 0 R)", head).group(1))
            stream = pdf[head_end.end():head_end.end() + length]
            if len(stream) != length:
                raise ValueError("a stream is cut short")
        out[number] = (head, stream)
    return out


def _value(head: bytes, key: bytes) -> bytes:
    """The `<< ... >>` that follows `key`, brackets and all."""
    start = head.index(b"<<", head.index(key))
    depth = 0
    for m in re.compile(rb"<<|>>").finditer(head, start):
        depth += 1 if m.group() == b"<<" else -1
        if depth == 0:
            return head[start:m.end()]
    raise ValueError("unbalanced dictionary")


def _repack(head: bytes, stream: bytes) -> tuple[bytes, bytes]:
    """The same picture, losslessly smaller. Anything that is not base-85 over
    Flate in 8-bit grey or RGB is already as it should be and is left alone."""
    if not re.search(rb"/Filter \[ /ASCII85Decode /FlateDecode \]", head):
        return head, stream
    from PIL import Image

    width, height = (int(re.search(rb"/%s (\d+)" % k, head).group(1))
                     for k in (b"Width", b"Height"))
    mode, colours = ("RGB", 3) if b"/DeviceRGB" in head else ("L", 1)
    pixels = zlib.decompress(base64.a85decode(stream.split(b"~>")[0]))
    if len(pixels) != width * height * colours or b"/BitsPerComponent 8" not in head:
        raise ValueError("unexpected picture")
    png = io.BytesIO()
    Image.frombytes(mode, (width, height), pixels).save(png, "PNG", optimize=True)
    raw, packed, at = png.getvalue(), b"", 8
    while at < len(raw):                      # length, type, data, checksum
        size = int.from_bytes(raw[at:at + 4], "big")
        if raw[at + 4:at + 8] == b"IDAT":
            packed += raw[at + 8:at + 8 + size]
        at += size + 12
    head = head.replace(
        b"/Filter [ /ASCII85Decode /FlateDecode ]",
        b"/Filter /FlateDecode\n/DecodeParms << /Predictor 15 /Colors %d "
        b"/BitsPerComponent 8 /Columns %d >>" % (colours, width))
    return re.sub(rb"/Length \d+", b"/Length %d" % len(packed), head), packed


def _load(market: str) -> dict:
    """The page, ready to be written into a document. Read once per process;
    a failure is not remembered, so putting the file back is enough."""
    with _lock:
        if market in _CACHE:
            return _CACHE[market]
        artwork = ARTWORK[market].read_bytes()
        if hashlib.sha256(artwork).hexdigest() != APPROVED.get(market):
            raise ValueError("not the approved file")
        objects = _objects(artwork)
        pages = [h for h, _ in objects.values() if re.search(rb"/Type /Page\b", h)]
        if len(pages) != 1 or b"/Rotate 90" in pages[0]:
            raise ValueError("a back cover is one upright page")
        page = pages[0]
        contents = int(re.search(rb"/Contents (\d+) 0 R", page).group(1))
        resources = _value(page, b"/Resources")
        box = re.search(rb"/MediaBox \[ ([^\]]+) \]", page).group(1)

        # everything the page's resources reach, and nothing else in the file
        wanted, queue = {}, [int(n) for n in _REF.findall(resources)]
        while queue:
            number = queue.pop()
            if number in wanted:
                continue
            head, stream = objects[number]
            if stream is not None and b"/Subtype /Image" in head:
                head, stream = _repack(head, stream)
            wanted[number] = (head, stream)
            queue += [int(n) for n in _REF.findall(head)]

        links = []
        for number in _REF.findall(re.search(rb"/Annots \[([^\]]*)\]", page).group(1)):
            annot = objects[int(number)][0]
            uri = re.search(rb"/URI \(((?:\\.|[^\\()])*)\)", annot).group(1)
            uri = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), uri)
            rect = re.search(rb"/Rect \[ ([^\]]+) \]", annot).group(1)
            links.append((uri.decode("ascii"), tuple(map(float, rect.split()))))

        head, stream = objects[contents]
        form = (b"<<\n/Type /XObject\n/Subtype /Form\n/BBox [ " + box + b" ]\n/Resources "
                + resources + head[head.index(b"<<") + 2:])
        _CACHE[market] = {"form": (form, stream), "objects": wanted, "links": links}
        return _CACHE[market]


def check(market: str) -> None:
    """Raise `ArtworkError` when this market's closing page is not there to be
    used. Asked before a catalogue is started, not after an hour of pictures."""
    if market not in ARTWORK:
        return
    try:
        _load(market)
    except Exception as exc:
        print(f"[catalogue] {market}: no approved back cover, so no catalogue "
              f"({exc.__class__.__name__}: {exc})", flush=True)
        what = "is missing" if isinstance(exc, FileNotFoundError) else (
            "cannot be read" if isinstance(exc, OSError) else "is not the approved file")
        others = " and ".join(m.upper() for m in config.JASANI_HOSTS if m not in ARTWORK)
        raise ArtworkError(
            f"The {market.upper()} back cover {what}, so nothing was made. Put "
            f"server/data/back-cover/{market}.pdf back from the release"
            + (f" ({others} is not affected)." if others else "."))


# ---------------- putting it at the end ----------------

def draw(c, market: str) -> bool:
    """Add the market's closing page to an open canvas. False when it has none;
    raises when it has one that cannot be drawn."""
    if market not in ARTWORK:
        return False
    page = _load(market)
    names = {number: f"{_FORM}.{number}" for number in page["objects"]}
    for number, (head, stream) in page["objects"].items():
        c._doc.Reference(_Verbatim(head, stream, names), names[number])
    c._doc.Reference(_Verbatim(*page["form"], names), xObjectName(_FORM))
    c.doForm(_FORM)
    for uri, rect in page["links"]:
        c.linkURL(uri, rect)
    c.showPage()
    return True
