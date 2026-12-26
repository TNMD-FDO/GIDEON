"""Deliberately regenerate the invented page PDFs and their manifest.

Run `python3 tests/regenerate_pdf_fixtures.py` from the checkout root.

The standard library has no PDF encryption writer or AES cipher. The two
encrypted originals in pdf-encrypted were made once with PdfEditor.encrypt
and to_bytes over invented pages. Copy them because fresh salts and IVs
would change their bytes on every run. test_pdf_fixtures holds their digests.
"""

import json
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "parse" / "pdf"
ENCRYPTED = FIXTURES.with_name("pdf-encrypted")
SCAN = (0, 0, 360, 480)
STAMP_RECT = (48, 360, 288, 400)


@dataclass(frozen=True, slots=True)
class Page:
    words: tuple[str, ...]
    page_class: str = "typed"
    ink: bool = True
    rotation: int = 0
    matrix: str = "1 0 0 1 48 320"
    size: tuple[int, int] = (360, 480)
    annotation: tuple[str, ...] = ()
    image: tuple[int, int, int, int] | None = None
    layer: Literal["painted", "invisible", "covered"] = "painted"
    drawing: str = ""
    corrupt: bool = False
    missing_content: bool = False
    warned: bool = False
    cause: str | None = None
    crop: tuple[int, int, int, int] | None = None


FILES: dict[str, tuple[Page, ...]] = {
    "invented-pages.pdf": (
        Page(("Juniper", "ledger")),
        Page((), page_class="blank", ink=False),
        Page(("Cobalt", "garden"), rotation=90),
        Page(("Willow", "lantern"), matrix="0 1 -1 0 120 48"),
        Page(("Amber", "meadow"), size=(480, 360)),
    ),
    "invented-scans.pdf": (
        Page(("Orchid", "atlas"), page_class="typed-picture", image=(48, 48, 160, 144)),
        Page((), page_class="scan-no-text-layer", image=SCAN),
        Page(
            ("Magnolia", "compass", "velvet", "bridge", "Hazel", "quarry", "crimson", "ripple",
             "Pinecone", "harvest", "silver", "brook", "Acorn", "thunder", "marble", "fountain"),
            page_class="scan-text-layer", image=SCAN, layer="invisible",
        ),
        Page(
            ("Copper", "pencil", "autumn", "harbor", "Birch", "summit", "violet", "orchard",
             "Maple", "balloon", "frozen", "waterfall", "Chestnut", "quartz", "scarlet", "prairie"),
            page_class="scan-text-layer", image=SCAN, layer="covered",
        ),
        Page(("Driftwood", "clock", "pebble"), page_class="scan-no-text-layer", image=SCAN, layer="invisible"),
        Page(("Quartzite", "seal"), page_class="stamp-only", image=SCAN),
        Page((), page_class="stamp-only", image=SCAN, annotation=("Marigold", "receipt")),
        Page((), page_class="scan-no-text-layer", image=(72, 96, 36, 24)),
        Page((), page_class="scan-no-text-layer", drawing="48 48 m 160 192 l 240 48 l h S"),
        Page((), page_class="scan-no-text-layer", drawing="1 g 0 0 360 480 re f", ink=False),
    ),
    "empty-password.pdf": (Page(("Apricot", "harborlight")),),
    # A crop box away from the origin: the parser reports rectangles from its corner.
    "cropped.pdf": (
        Page(
            ("Linden", "furrow"), page_class="stamp-only", image=SCAN,
            matrix="1 0 0 1 200 400", crop=(180, 240, 360, 480),
        ),
    ),
    "rebuilt.pdf": (
        Page(("Indigo", "stream")),
        Page((), page_class="unread", ink=False, cause="doubt"),
        Page(("Teal", "glade")),
    ),
    "corrupt-flate.pdf": (
        Page(("Linen", "almanac")),
        Page((), page_class="unread", ink=False, corrupt=True, warned=True, cause="doubt"),
        Page(("Aster", "beacon")),
    ),
    "lost-text.pdf": (
        Page(("Chestnutwood", "pavilion")),
        Page((), page_class="unread", drawing="0.8 g 0 0 360 480 re f",
             corrupt=True, warned=True, cause="doubt"),
        Page(("Basil", "wren")),
    ),
    "missing-content.pdf": (
        Page(("Mint", "canyon")),
        Page((), page_class="unread", ink=False, missing_content=True, warned=True, cause="doubt"),
        Page(("Silverleaf", "pond")),
    ),
    "missing-image.pdf": (
        Page(("Sparrow", "calendar")),
        Page((), page_class="unread", ink=False, image=SCAN, warned=True, cause="decode"),
        Page(("Dahlia", "violetglass")),
    ),
}


def _stream(data: bytes, attributes: str = "") -> bytes:
    header = f"<<{attributes} /Length {len(data)} >>\nstream\n".encode("ascii")
    return header + data + b"endstream"


def _bad_stream() -> bytes:
    """The stream length is sound. Only the compressed text is broken."""

    data = zlib.compress(b"BT /F1 18 Tf 48 320 Td (Fictitious lost words) Tj ET\n")
    return _stream(b"\x00\x00" + data[2:] + b"\n", " /Filter /FlateDecode")


def _content(page: Page) -> bytes:
    image = ""
    if page.image:
        x, y, width, height = page.image
        image = f"q {width} 0 0 {height} {x} {y} cm /Picture Do Q\n"
    text = ""
    if page.words:
        mode = "3 Tr " if page.layer == "invisible" else ""
        lines = [" ".join(page.words[i:i + 4]) for i in range(0, len(page.words), 4)]
        words = ") Tj 0 -24 Td (".join(lines)
        text = f"BT /F1 18 Tf {mode}{page.matrix} Tm ({words}) Tj ET\n"
    if page.drawing:
        return (page.drawing + "\n").encode("ascii")
    return (text + image if page.layer == "covered" else image + text).encode("ascii")


def _stamp(words: tuple[str, ...], appearance: int) -> tuple[bytes, bytes]:
    left, bottom, right, top = STAMP_RECT
    text = " ".join(words)
    annotation = (
        f"<< /Type /Annot /Subtype /FreeText /Rect [{left} {bottom} {right} {top}] "
        f"/Contents ({text}) /DA (/F1 18 Tf 0 g) /F 4 /AP << /N {appearance} 0 R >> >>"
    )
    form = _stream(
        f"BT /F1 18 Tf 8 12 Td ({text}) Tj ET\n".encode("ascii"),
        f" /Type /XObject /Subtype /Form /BBox [0 0 {right - left} {top - bottom}]"
        " /Resources << /Font << /F1 3 0 R >> >>",
    )
    return annotation.encode("ascii"), form


def _pdf(pages: tuple[Page, ...]) -> bytes:
    """Write a classic cross-reference table over numbered objects."""

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # Fill the page tree after allocating the streams and appearances.
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    if any(page.image for page in pages):
        # The top half stays white beneath the annotation. The lower half has ink.
        pixels = b"\xff" * 32 + b"\x20\xc0" * 16
        objects.append(_stream(
            zlib.compress(pixels),
            " /Type /XObject /Subtype /Image /Width 8 /Height 8 /ColorSpace /DeviceGray"
            " /BitsPerComponent 8 /Filter /FlateDecode",
        ))
    kids = []
    for page in pages:
        number = len(objects) + 1
        kids.append(f"{number} 0 R")
        width, height = page.size
        rotate = f" /Rotate {page.rotation}" if page.rotation else ""
        image = " /XObject << /Picture 4 0 R >>" if page.image else ""
        annotation = f" /Annots [{number + 2} 0 R]" if page.annotation else ""
        contents = f"{number + 1} 0 R"
        if page.missing_content:
            # An array of streams with one dangling reference outside the intact table.
            contents = "[99 0 R]"
        elif page.corrupt and page.drawing:
            contents = f"[{number + 1} 0 R {number + 2} 0 R]"
        crop = f" /CropBox [{' '.join(map(str, page.crop))}]" if page.crop else ""
        objects.append((
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}]{crop}{rotate} "
            f"/Resources << /Font << /F1 3 0 R >>{image} >> /Contents {contents}{annotation} >>"
        ).encode("ascii"))
        if not page.corrupt or page.drawing:
            objects.append(_stream(_content(page)))
        if page.corrupt:
            objects.append(_bad_stream())
        if page.annotation:
            objects.extend(_stamp(page.annotation, number + 3))
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode("ascii")

    data = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    start = len(data)
    size = len(objects) + 1
    data.extend(b"xref\n0 %d\n0000000000 65535 f \n" % size)
    for offset in offsets:
        data.extend(b"%010d 00000 n \n" % offset)
    data.extend(b"trailer\n<< /Root 1 0 R /Size %d >>\nstartxref\n%d\n%%%%EOF\n" % (size, start))
    return bytes(data)


def _remove_object(data: bytes, number: int) -> bytes:
    """Leave a hole at the original offset without shifting any later object."""

    start = data.index(b"\n%d 0 obj\n" % number) + 1
    end = data.index(b"\nendobj\n", start) + len(b"\nendobj\n")
    return data[:start] + b" " * (end - start) + data[end:]


def _refusals() -> dict[str, tuple[str, bytes]]:
    """Cut a three-page file at known boundaries and change one fact per damaged tree."""

    whole = _pdf((Page(("Invented",)), Page(("Paper",)), Page(("Docket",))))
    return {
        "password.pdf": ("encrypted", (ENCRYPTED / "password.pdf").read_bytes()),
        "before-xref.pdf": ("damaged", whole[:whole.index(b"xref\n")]),
        "half.pdf": ("damaged", whole[:len(whole) // 2]),
        # Object 8 is the third page dictionary. Its stream would be object 9.
        "after-dictionaries.pdf": ("damaged", whole[:whole.index(b"9 0 obj\n")]),
        "non-pdf.pdf": ("damaged", b"An invented string of bytes without a PDF header.\n"),
        "broken-page.pdf": ("damaged", _remove_object(whole, 6)),
        "count-high.pdf": ("damaged", whole.replace(b"/Count 3", b"/Count 9")),
        "count-low.pdf": ("damaged", whole.replace(b"/Count 3", b"/Count 1")),
        "images-only.pdf": ("empty", _pdf((Page((), image=SCAN), Page((), image=SCAN)))),
        "lost-text-alone.pdf": ("damaged", _pdf((FILES["lost-text.pdf"][1],))),
    }


def fixtures() -> dict[str, bytes]:
    """Return every committed file, including the independent page expectations."""

    manifest: dict[str, dict[str, object]] = {
        name: {
            "end": "success", "encrypted": name == "empty-password.pdf", "repaired": name == "rebuilt.pdf",
            "pages": [
                {
                    "class": page.page_class, "content": page.words, "annotation": page.annotation,
                    **({"annotation_rect": STAMP_RECT} if page.annotation else {}),
                    "ink": page.ink, "warned": page.warned, "cause": page.cause,
                }
                for page in pages
            ],
        }
        for name, pages in FILES.items()
    }
    manifest["invented-pages.pdf"]["log_pages"] = []
    manifest["corrupt-flate.pdf"]["log_pages"] = [2]
    files = {
        name: (ENCRYPTED / name).read_bytes() if name == "empty-password.pdf" else _pdf(pages)
        for name, pages in FILES.items()
    }
    rebuilt = files["rebuilt.pdf"]
    files["rebuilt.pdf"] = rebuilt[:rebuilt.index(b"xref\n")] + rebuilt[rebuilt.index(b"trailer\n"):]
    # Object 4 is the only image. Its reference remains on the middle page.
    files["missing-image.pdf"] = _remove_object(files["missing-image.pdf"], 4)
    for name, (reason, data) in _refusals().items():
        files[name] = data
        manifest[name] = {"end": reason}
    files["manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    return files


def main() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for name, data in fixtures().items():
        (FIXTURES / name).write_bytes(data)


if __name__ == "__main__":
    main()
