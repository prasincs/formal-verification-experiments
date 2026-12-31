#!/usr/bin/env python3
"""Decode text from a QEMU screendump (PPM, P6) of the BOOTPROF console.

Text mode (720x400 VGA): pass --ega with a 4000-byte dump of 0xB8000 instead.
Framebuffer mode: glyphs are matched exactly against the kernel's font table
(bootprof_font8x8.h), using the kernel's scale rule. Prints one line per row.
"""
import re
import sys


_PPM_WS = frozenset(b" \t\r\n\x0b\x0c")
_ROW_RE = r"\{\s*((?:0x[0-9A-Fa-f]{2},\s*){7}0x[0-9A-Fa-f]{2})\s*\}"


def load_font(header):
    with open(header, encoding="utf-8", errors="replace") as f:
        text = f.read()
    if "bootprof_font" in text:
        matches = [
            m.group(0)
            for m in re.finditer(
                r"bootprof_font\b\s*(?:\[[^;\n{}]*\]\s*)+\s*=\s*\{.*?\}\s*;",
                text,
                re.DOTALL,
            )
        ]
        if matches:
            for blk in matches:
                if len(re.findall(_ROW_RE, blk)) == 0x7F - 0x20:
                    text = blk
                    break
            else:
                text = next((blk for blk in matches if re.search(_ROW_RE, blk)), matches[0])
    rows = re.findall(_ROW_RE, text)
    if len(rows) != 0x7F - 0x20:
        sys.exit(f"{header}: expected 95 glyphs, got {len(rows)}")
    return {tuple(int(v, 16) for v in r.split(",")): chr(0x20 + i) for i, r in enumerate(rows)}


def read_ppm(path):
    with open(path, "rb") as f:
        data = f.read()
    n = len(data)
    if n < 7 or data[:2] != b"P6" or (data[2] not in _PPM_WS and data[2] != 0x23):
        sys.exit(f"{path}: not a binary PPM")
    i = 2
    tokens = []
    while len(tokens) < 3:
        while i < n:
            b = data[i]
            if b in _PPM_WS:
                i += 1
            elif b == 0x23:
                i += 1
                while i < n and data[i] not in (0x0A, 0x0D):
                    i += 1
            else:
                break
        start = i
        while i < n and 0x30 <= data[i] <= 0x39:
            i += 1
        if i == start:
            sys.exit(f"{path}: not a binary PPM")
        digits = data[start:i].lstrip(b"0")
        if len(digits) > 10:
            sys.exit(f"{path}: not a binary PPM")
        tokens.append(int(digits) if digits else 0)
    if i < n and data[i] == 0x23:
        i += 1
        while i < n and data[i] not in (0x0A, 0x0D):
            i += 1
        if i + 1 < n and data[i] == 0x0D and data[i + 1] == 0x0A:
            i += 1
    if i >= n or data[i] not in _PPM_WS:
        sys.exit(f"{path}: not a binary PPM")
    i += 1
    w, h, maxval = tokens
    if w <= 0 or h <= 0 or maxval != 255:
        sys.exit(f"{path}: not a binary PPM")
    return w, h, data[i:]


def decode_fb(ppm, header):
    font = load_font(header)
    w, h, px = read_ppm(ppm)
    if len(px) < w * h * 3:
        sys.exit(f"{ppm}: truncated PPM (expected {w * h * 3} bytes, got {len(px)})")
    scale = max(1, min(4, w // (80 * 8)))  # must match bootprof_screen_map()
    cell = 8 * scale
    w3 = w * 3
    s3 = scale * 3
    s3_2, s3_3, s3_4, s3_5, s3_6, s3_7 = s3 * 2, s3 * 3, s3 * 4, s3 * 5, s3 * 6, s3 * 7
    cell3 = cell * 3
    out = []
    for r in range(h // cell):
        ry = r * cell
        row_offs = [(ry + y * scale) * w3 for y in range(8)]
        line = []
        for c in range(w // cell):
            cx = c * cell3
            bits = tuple(
                (px[ro + cx] > 0x80)
                | ((px[ro + cx + s3] > 0x80) << 1)
                | ((px[ro + cx + s3_2] > 0x80) << 2)
                | ((px[ro + cx + s3_3] > 0x80) << 3)
                | ((px[ro + cx + s3_4] > 0x80) << 4)
                | ((px[ro + cx + s3_5] > 0x80) << 5)
                | ((px[ro + cx + s3_6] > 0x80) << 6)
                | ((px[ro + cx + s3_7] > 0x80) << 7)
                for ro in row_offs
            )
            line.append(font.get(bits, "\ufffd"))
        out.append("".join(line).rstrip())
    return out


def decode_ega(raw):
    with open(raw, "rb") as f:
        b = f.read()
    if len(b) != 80 * 25 * 2:
        sys.exit(f"{raw}: expected 4000-byte EGA dump, got {len(b)}")
    return ["".join(chr(b[(r * 80 + c) * 2] or 0x20) for c in range(80)).rstrip() for r in range(25)]


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--ega":
        lines = decode_ega(sys.argv[2])
    elif len(sys.argv) == 3:
        lines = decode_fb(sys.argv[1], sys.argv[2])
    else:
        sys.exit("usage: decode_screen.py SCREEN.ppm FONT.h | --ega DUMP.bin")
    print("\n".join(lines))
