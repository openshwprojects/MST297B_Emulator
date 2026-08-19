#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Carve the graphics out of the flash dump: boot logo and eCos artwork.

    python extract_images.py

The boot logo sits uncompressed in the flash at 0x2D000, where binwalk finds
it. The rest is inside the packed application, so that has to be unpacked first.
"""
import lzma
import os
import re
import struct
import zlib

IMG, OUT = "Manta_DVBT2_DVBT018.bin", "images"


def jpeg_size(b):
    """Width and height, taken from the SOF marker."""
    i = 2
    while i + 9 < len(b):
        if b[i] != 0xFF:
            i += 1
            continue
        m = b[i + 1]
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB):
            h, w = struct.unpack(">HH", b[i + 5:i + 9])
            return w, h
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
        else:
            i += 2 + struct.unpack(">H", b[i + 2:i + 4])[0]
    return None, None


def find_images(blob):
    """Return [(kind, start, end)] for the images that pass validation.

    The signature alone is not enough: across 6 MB of application there are
    plenty of stray ff d8 ff runs and PNG headers sitting in the middle of
    ordinary data. A JPEG must carry a readable size marker (SOF), and a PNG
    a well-formed IHDR chunk whose CRC matches.
    """
    out = []
    for m in re.finditer(rb"\xff\xd8\xff", blob):
        s = m.start()
        if any(a <= s < b for _, a, b in out):
            continue
        e = blob.find(b"\xff\xd9", s)
        if e < 0 or e - s < 512:
            continue
        w, h = jpeg_size(blob[s:e + 2])
        if w and h and 8 <= w <= 8192 and 8 <= h <= 8192:
            out.append(("jpg", s, e + 2))
    for m in re.finditer(rb"\x89PNG\r\n\x1a\n", blob):
        s = m.start()
        if blob[s + 12:s + 16] != b"IHDR":
            continue
        if zlib.crc32(blob[s + 12:s + 29]) & 0xFFFFFFFF != \
           struct.unpack(">I", blob[s + 29:s + 33])[0]:
            continue
        e = blob.find(b"IEND", s)
        if e > 0:
            out.append(("png", s, e + 8))
    return sorted(out, key=lambda t: t[1])


def dump(blob, items, prefix):
    for kind, s, e in items:
        data = blob[s:e]
        name = "%s_0x%06X.%s" % (prefix, s, kind)
        open(os.path.join(OUT, name), "wb").write(data)
        dim = ""
        if kind == "jpg":
            w, h = jpeg_size(data)
            if w:
                dim = "  %dx%d" % (w, h)
        print("   %-28s %7d B%s" % (name, len(data), dim))


def main():
    os.makedirs(OUT, exist_ok=True)
    d = open(IMG, "rb").read()

    print("boot logo (straight out of the flash):")
    dump(d, find_images(d), "logo")

    app = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE).decompress(d[0x3201C:])
    found = find_images(app)
    print("\ngraphics inside the eCos application (after unpacking):")
    if found:
        dump(app, found, "app")
    else:
        print("   (none - the signature hits all turned out to be coincidental)")


if __name__ == "__main__":
    main()
