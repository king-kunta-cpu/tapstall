"""Naive PNG cover cards — pure-python PNG writer (stdlib only).

Engines render image cards, never video (video stays a human-fed catalog
rail, STPi pattern). Colour derives deterministically from the title so a
card is stable across runs.
"""
import hashlib
import struct
import zlib


def _chunk(typ, data):
    return struct.pack('>I', len(data)) + typ + data + struct.pack('>I', zlib.crc32(typ + data) & 0xffffffff)


def _png(w, h, pixels):
    raw = b''.join(b'\x00' + row for row in pixels)
    return (b'\x89PNG\r\n\x1a\n'
            + _chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0))
            + _chunk(b'IDAT', zlib.compress(raw))
            + _chunk(b'IEND', b''))


def make_card(title, brand_rgb=(32, 64, 160), w=1200, h=627):
    digest = hashlib.sha256(title.encode()).digest()
    accent = (digest[0], digest[1], digest[2])
    band = max(8, h // 24)
    rows = []
    for y in range(h):
        if y < band:
            px = bytes(accent) * w
        elif y > h - band:
            px = bytes(brand_rgb) * w
        else:
            px = bytes(brand_rgb) * w
        rows.append(px)
    return _png(w, h, rows)
