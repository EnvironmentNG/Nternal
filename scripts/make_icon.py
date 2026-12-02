#!/usr/bin/env python3
"""Generate the Nternal icon (PNG + ICO) with no third-party libraries."""

from __future__ import annotations

import math
import struct
import sys
import zlib
from pathlib import Path

SIZE = 128
SS = 4  # supersampling factor

BG_TOP = (94, 234, 212)
BG_BOTTOM = (52, 211, 153)
GLYPH = (4, 18, 13)


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def rounded_rect(x: float, y: float, size: float, radius: float) -> bool:
    if x < 0 or y < 0 or x >= size or y >= size:
        return False
    cx = min(max(x, radius), size - radius)
    cy = min(max(y, radius), size - radius)
    return (x - cx) ** 2 + (y - cy) ** 2 <= radius ** 2


def segment_distance(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    if length == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


# N glyph stroke segments in a 128 unit box.
STROKES = [
    (40, 92, 40, 36),
    (40, 36, 88, 92),
    (88, 92, 88, 36),
]
HALF_WIDTH = 7.0


def render(size: int = SIZE) -> bytes:
    scale = size / 128.0
    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            bg_cov = 0
            glyph_cov = 0
            for sy in range(SS):
                for sx in range(SS):
                    px = (x + (sx + 0.5) / SS) / scale
                    py = (y + (sy + 0.5) / SS) / scale
                    if not rounded_rect(px, py, 128, 30):
                        continue
                    bg_cov += 1
                    for ax, ay, bx, by in STROKES:
                        if segment_distance(px, py, ax, ay, bx, by) <= HALF_WIDTH:
                            glyph_cov += 1
                            break
            total = SS * SS
            if bg_cov == 0:
                row.extend((0, 0, 0, 0))
                continue
            t = lerp(BG_TOP[0], BG_BOTTOM[0], y / max(1, size - 1)), \
                lerp(BG_TOP[1], BG_BOTTOM[1], y / max(1, size - 1)), \
                lerp(BG_TOP[2], BG_BOTTOM[2], y / max(1, size - 1))
            g = glyph_cov / bg_cov
            r = lerp(t[0], GLYPH[0], g)
            gg = lerp(t[1], GLYPH[1], g)
            b = lerp(t[2], GLYPH[2], g)
            alpha = int(255 * bg_cov / total)
            row.extend((int(r), int(gg), int(b), alpha))
        rows.append(bytes(row))
    return encode_png(size, size, rows)


def encode_png(width: int, height: int, rows: list[bytes]) -> bytes:
    raw = b"".join(b"\x00" + row for row in rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def encode_ico(png: bytes, size: int) -> bytes:
    # PNG-compressed icon entry (supported since Windows Vista).
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack(
        "<BBBBHHII",
        size if size < 256 else 0,
        size if size < 256 else 0,
        0,
        0,
        1,
        32,
        len(png),
        22,
    )
    return header + entry + png


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    web = root / "nternal" / "web"
    web.mkdir(parents=True, exist_ok=True)
    png = render(SIZE)
    (web / "icon.png").write_bytes(png)
    (web / "favicon.png").write_bytes(render(64))
    (web / "icon.ico").write_bytes(encode_ico(png, SIZE))
    print(f"wrote icons to {web}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
