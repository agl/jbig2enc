#!/usr/bin/env python3
# Copyright 2006 Google Inc.
# Author: agl@imperialviolet.org (Adam Langley)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# JBIG2 Encoder
# https://github.com/agl/jbig2enc

import glob
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# This is a very simple script to make a PDF file out of the output of a
# multipage symbol compression.
# Run ./jbig2 -s -p <other options> image1.jpeg image1.jpeg ...
# python jbig2topdf.py output > out.pdf
#
# Input files may be bare segment streams (as written by `jbig2 -p`) or
# complete T.88 Annex D.2 files (sequential or random-access organization).
# The file header, end-of-page and end-of-file segments are removed, as
# required for streams embedded with /JBIG2Decode.


dpi = 72  # Default DPI value

# ---------------------------------------------------------------------------
# JBIG2 (ITU-T T.88) stream handling
# ---------------------------------------------------------------------------

JBIG2_MAGIC = b"\x97JB2\r\n\x1a\n"
SEG_GENERIC_IMM = (38, 39)  # immediate generic region (lossy / lossless)
SEG_PAGE_INFO = 48
SEG_END_OF_PAGE = 49
SEG_END_OF_STRIPE = 50
SEG_END_OF_FILE = 51
UNKNOWN_LENGTH = 0xFFFFFFFF


class Jbig2Error(ValueError):
    pass


@dataclass(slots=True)
class Segment:
    number: int = 0
    type: int = 0
    page: int = 0
    header: bytes = b""
    assoc_off: int = 0
    assoc_size: int = 0
    length: int = 0
    data: bytes = field(default_factory=bytes)


def _parse_segment_header(buf: bytes, pos: int) -> tuple[Segment, int]:
    """Parse one segment header (T.88 7.2). Returns (Segment, next_pos)."""
    start = pos
    try:
        seg = Segment()
        seg.number, flags = struct.unpack_from(">IB", buf, pos)
        pos += 5
        seg.type = flags & 0x3F

        count = buf[pos] >> 5
        if count == 7:  # long form: 29-bit count + ceil((count+1)/8) retain bytes
            (v,) = struct.unpack_from(">I", buf, pos)
            count = v & 0x1FFFFFFF
            pos += 4 + (count + 8) // 8
        elif count <= 4:
            pos += 1
        else:
            raise Jbig2Error(f"invalid referred-to segment count {count}")

        if seg.number <= 256:
            ref_size = 1
        elif seg.number <= 65536:
            ref_size = 2
        else:
            ref_size = 4
        pos += count * ref_size

        seg.assoc_size = 4 if flags & 0x40 else 1
        seg.assoc_off = pos - start
        seg.page = int.from_bytes(buf[pos : pos + seg.assoc_size], "big")
        pos += seg.assoc_size

        (seg.length,) = struct.unpack_from(">I", buf, pos)
        pos += 4
    except (struct.error, IndexError):
        raise Jbig2Error("truncated segment header") from None

    if pos > len(buf):
        raise Jbig2Error("truncated segment header")
    seg.header = buf[start:pos]
    seg.data = b""
    return seg, pos


def _unknown_length(buf: bytes, start: int, seg: Segment) -> int:
    """Length of an unknown-length immediate generic region (T.88 7.2.7)."""
    if seg.type not in SEG_GENERIC_IMM or start + 18 > len(buf):
        raise Jbig2Error("unknown segment length on unsupported segment type")
    flags = buf[start + 17]  # generic region flags, after 17-byte region info
    mmr = flags & 0x01
    template = (flags >> 1) & 0x03
    if mmr:
        at_size = 0
    elif template:
        at_size = 2
    else:  # template 0: 4 AT pixels, or 12 with EXTTEMPLATE
        at_size = 24 if flags & 0x10 else 8
    marker = b"\x00\x00" if mmr else b"\xff\xac"
    # Skip the AT bytes: they can contain the marker, e.g. (-1, -84) is FF AC
    idx = buf.find(marker, start + 18 + at_size)
    if idx < 0:
        raise Jbig2Error("end marker of unknown-length segment not found")
    return idx + 2 + 4 - start  # marker + 4-byte row count


def _read_data(buf: bytes, pos: int, seg: Segment) -> int:
    n = seg.length
    if n == UNKNOWN_LENGTH:
        n = _unknown_length(buf, pos, seg)
    if pos + n > len(buf):
        raise Jbig2Error("truncated segment data")
    seg.data = buf[pos : pos + n]
    return pos + n


def parse_jbig2_segments(buf: bytes) -> list[Segment]:
    """Return the segments of a JBIG2 stream, in sequential order.

    Accepts a T.88 Annex D.2 file (sequential or random-access organization)
    or a bare sequence of segments (what `jbig2 -p` writes).
    """
    pos = 0
    sequential = True
    if buf.startswith(JBIG2_MAGIC):
        if len(buf) < 9:
            raise Jbig2Error("truncated file header")
        flags = buf[8]
        sequential = bool(flags & 0x01)
        pos = 9
        if not flags & 0x02:  # number of pages is known -> 4-byte count
            pos += 4
        if pos > len(buf):
            raise Jbig2Error("truncated file header")

    segs = []
    if sequential:
        while pos < len(buf):
            seg, pos = _parse_segment_header(buf, pos)
            pos = _read_data(buf, pos, seg)
            segs.append(seg)
    else:  # random access: all headers (up to end-of-file), then all data
        while pos < len(buf):
            seg, pos = _parse_segment_header(buf, pos)
            segs.append(seg)
            if seg.type == SEG_END_OF_FILE:
                break
        for seg in segs:
            pos = _read_data(buf, pos, seg)
    return segs


def jbig2_to_pdf_stream(
    buf: bytes,
) -> tuple[bytes, tuple[int, int, int, int] | None]:
    """Convert a JBIG2 file/stream into headerless data for /JBIG2Decode.

    Returns (stream_bytes, page_info) where page_info is
    (width, height, xres, yres) or None if there is no page-information
    segment (e.g. a global symbol dictionary).
    """
    segs = parse_jbig2_segments(buf)

    pages = {s.page for s in segs if s.page != 0}
    if len(pages) > 1:
        raise Jbig2Error(
            f"file contains {len(pages)} pages; split it into one file per page"
        )

    page_info = None
    last_stripe_row = None
    out = bytearray()
    for s in segs:
        if s.type in (SEG_END_OF_PAGE, SEG_END_OF_FILE):
            continue  # not allowed in PDF-embedded streams
        if s.type == SEG_PAGE_INFO and page_info is None:
            if len(s.data) < 16:
                raise Jbig2Error("page information segment too short")
            page_info = struct.unpack(">IIII", s.data[:16])
        elif s.type == SEG_END_OF_STRIPE and len(s.data) >= 4:
            (last_stripe_row,) = struct.unpack(">I", s.data[:4])

        header = s.header
        if s.page not in (0, 1):  # PDF streams use page association 1
            o, n = s.assoc_off, s.assoc_size
            header = header[:o] + (1).to_bytes(n, "big") + header[o + n :]
        out += header + s.data

    if page_info is not None and page_info[1] == UNKNOWN_LENGTH:
        if last_stripe_row is None:
            raise Jbig2Error("unknown page height and no end-of-stripe segment")
        w, _, xr, yr = page_info
        page_info = (w, last_stripe_row + 1, xr, yr)

    return bytes(out), page_info


# ---------------------------------------------------------------------------
# PDF writing
# ---------------------------------------------------------------------------


class Ref:
    def __init__(self, x: int):
        self.x = x

    def __str__(self) -> str:
        return f"{self.x} 0 R"


class Dict:
    def __init__(self, values: Optional[dict[str, Any]] = None):
        if values is None:
            values = {}
        self.d = values.copy()

    def __str__(self) -> str:
        entries = [f"/{key} {value}" for key, value in self.d.items()]
        return f"<< {' '.join(entries)} >>\n"


class Obj:
    next_id = 1

    def __init__(self, d: dict[str, Any] | None = None, stream: str | None = None):
        if d is None:
            d = {}
        if stream is not None:
            d["Length"] = str(len(stream))
        self.d = Dict(d)
        self.stream = stream
        self.id = Obj.next_id
        Obj.next_id += 1

    def __str__(self) -> str:
        result = [str(self.d)]
        if self.stream is not None:
            result.append(f"stream\n{self.stream}\nendstream\n")
        result.append("endobj\n")
        return "".join(result)


class Doc:
    def __init__(self):
        self.objs = []
        self.pages = []

    def add_object(self, obj: Obj) -> Obj:
        """Adds an object to the document."""
        self.objs.append(obj)
        return obj

    def add_page(self, page: Obj) -> Obj:
        """Adds a page to the document and the list of objects."""
        self.pages.append(page)
        return self.add_object(page)

    def __str__(self) -> str:
        output = []
        offsets = []
        current_offset = 0

        def add_line(line: str):
            nonlocal current_offset
            output.append(line)
            current_offset += len(line) + 1  # Adding 1 for the newline character

        # PDF header
        add_line("%PDF-1.4")

        # Add each object and track its byte offset
        for obj in self.objs:
            offsets.append(current_offset)
            add_line(f"{obj.id} 0 obj")
            add_line(str(obj))

        # Cross-reference table
        xref_start = current_offset
        add_line("xref")
        add_line(f"0 {len(offsets) + 1}")
        add_line("0000000000 65535 f ")
        for offset in offsets:
            add_line(f"{offset:010} 00000 n ")

        # Trailer and EOF
        add_line("trailer")
        add_line(f"<< /Size {len(offsets) + 1}\n/Root 1 0 R >>")
        add_line("startxref")
        add_line(str(xref_start))
        add_line("%%EOF")

        return "\n".join(output)


def ref(x: int) -> str:
    """Creates a PDF reference string."""
    return f"{x} 0 R"


def create_pdf(
    symboltable: str = "symboltable", pagefiles: Optional[list[str]] = None
) -> bool:
    """Creates a PDF document from a symbol table and a list of page files.

    Returns True only if every page file made it into the PDF. If some were
    skipped, the PDF holds the remaining pages and False is returned. If no
    PDF could be made, nothing is written to stdout.
    """
    pagefiles = pagefiles or glob.glob("page-*")
    doc = Doc()

    # Add catalog and outlines objects
    catalog_obj = Obj({"Type": "/Catalog", "Outlines": ref(2), "Pages": ref(3)})
    outlines_obj = Obj({"Type": "/Outlines", "Count": "0"})
    pages_obj = Obj({"Type": "/Pages"})

    doc.add_object(catalog_obj)
    doc.add_object(outlines_obj)
    doc.add_object(pages_obj)

    # Read symbol table if it exists
    symd = None
    if symboltable:
        try:
            sym_file = Path(symboltable).read_bytes()
            sym_stream, _ = jbig2_to_pdf_stream(sym_file)
        except (OSError, Jbig2Error) as e:
            sys.stderr.write(f"Error reading symbol table: {symboltable}: {e}\n")
            return False
        symd = doc.add_object(Obj({}, sym_stream.decode("latin1")))

    page_objs = []
    pagefiles.sort()

    for p in pagefiles:
        try:
            contents, info = jbig2_to_pdf_stream(Path(p).read_bytes())
        except (OSError, Jbig2Error) as e:
            sys.stderr.write(f"Error reading page file: {p}: {e}\n")
            continue

        if info is None:
            sys.stderr.write(f"No page information segment in: {p}\n")
            continue
        width, height, xres, yres = info

        # Set default resolution if missing
        # The header stores pixels per metre; PDF sizing below needs dpi
        xres = round(xres * 0.0254) or dpi
        yres = round(yres * 0.0254) or dpi

        # Create XObject (image) for the page
        lexicon = {
            "Type": "/XObject",
            "Subtype": "/Image",
            "Width": str(width),
            "Height": str(height),
            "ColorSpace": "/DeviceGray",
            "BitsPerComponent": "1",
            "Filter": "/JBIG2Decode",
        }
        if symd:
            lexicon["DecodeParms"] = f"<< /JBIG2Globals {symd.id} 0 R >>"
        xobj = Obj(
            lexicon,
            contents.decode("latin1"),
        )

        # Create content stream for the page
        contents_obj = Obj(
            {},
            f"q {float(width * 72) / xres} 0 0 {float(height * 72) / yres} 0 0 cm /Im1 Do Q",
        )

        # Create resource dictionary for the page
        resources_obj = Obj(
            {"ProcSet": "[/PDF /ImageB]", "XObject": f"<< /Im1 {xobj.id} 0 R >>"}
        )

        # Create the page object
        page_obj = Obj(
            {
                "Type": "/Page",
                "Parent": "3 0 R",
                "MediaBox": f"[ 0 0 {float(width * 72) / xres} {float(height * 72) / yres} ]",
                "Contents": ref(contents_obj.id),
                "Resources": ref(resources_obj.id),
            }
        )

        # Add objects to the document
        for obj in (xobj, contents_obj, resources_obj, page_obj):
            doc.add_object(obj)

        page_objs.append(page_obj)

        # Update pages object
        pages_obj.d.d["Count"] = str(len(page_objs))
        pages_obj.d.d["Kids"] = "[" + " ".join([ref(x.id) for x in page_objs]) + "]"

    if not page_objs:
        sys.stderr.write("No usable pages, not writing a PDF\n")
        return False

    # Output the final PDF document to stdout
    sys.stdout.buffer.write(str(doc).encode("latin1"))

    skipped = len(pagefiles) - len(page_objs)
    if skipped:
        sys.stderr.write(
            f"Warning: PDF is incomplete, skipped {skipped} of {len(pagefiles)} pages\n"
        )
    return not skipped


def usage(script, msg):
    """Display usage information and an optional error message."""
    if msg:
        sys.stderr.write(f"{script}: {msg}\n")
    sys.stderr.write(f"""
Usage:
  {script} [basename] > out.pdf
  {script} -s [page.jb2]... > out.pdf

  Read symbol table from `basename.sym` and pages from `basename.[0-9]*`
    if basename not given: symbol table from `symboltable`, pages from `page-*`

  -s: standalone mode (no global symbol table)

  Page files may be bare segment streams (`jbig2 -p`) or T.88 Annex D.2
  files with one page each.
""")
    sys.exit(1)


def validate_file_exists(file_path: str, script: str, error_msg: str) -> None:
    """Validates that a file exists, otherwise exits with usage error."""
    if not Path(file_path).exists():
        usage(script, error_msg)


def parse_args(script: str) -> tuple:
    """Parses command-line arguments and returns the symbol table and page files."""
    if "-s" in sys.argv:
        # Standalone mode, no global symbol table
        pages = [arg for arg in sys.argv[1:] if arg != "-s"]
        return "", pages
    elif len(sys.argv) == 2:
        base_name = sys.argv[1]
        sym = f"{base_name}.sym"
        pages = glob.glob(f"{base_name}.[0-9]*")
    elif len(sys.argv) == 1:
        sym = "symboltable"
        pages = glob.glob("page-*")
    else:
        usage(script, "wrong number of arguments!")

    # Validate that the symbol table and pages exist
    validate_file_exists(sym, script, f"symbol table '{sym}' not found!")
    if not pages:
        usage(script, "no pages found!")

    return sym, pages


if __name__ == "__main__":
    sym, pages = parse_args(sys.argv[0])
    if not create_pdf(sym, pages):
        sys.exit(1)
