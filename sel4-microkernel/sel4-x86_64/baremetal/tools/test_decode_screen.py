#!/usr/bin/env python3
"""Unit tests for decode_screen.py: python3 -I baremetal/tools/test_decode_screen.py"""
import glob
import os
import subprocess
import sys
import tempfile
import unittest

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
DECODE_SCREEN_PY = os.path.join(TOOLS_DIR, "decode_screen.py")
sys.path.insert(0, TOOLS_DIR)
import decode_screen as ds  # noqa: E402

SAMPLE_BOOTPROF = (
    "Boot config: console_port = 0x3f8\r\n"
    "BOOTPROF kernel tsc_mhz=2400 tsc_init_us=5\n"
    "BOOTPROF kernel apic_khz=24000 apic_cal_us=0\n"
    "BOOTPROF kernel entry_us=31000 exit_us=33500 kernel_us=2500\n"
    "BOOTPROF flush bytes=1603 early=0 flush_us=420 done_us=33920\n"
    "BOOTPROF user tsc_mhz=2400 user_us=33950\n"
    "seL4 x86_64 root server started\n"
    "BOOTPROF done\n"
)


def find_patch_0001():
    exact = os.path.normpath(
        os.path.join(TOOLS_DIR, "..", "patches", "0001-bootprof-tsc-checkpoints-and-console.patch")
    )
    if os.path.isfile(exact):
        return exact
    matches = sorted(glob.glob(os.path.join(TOOLS_DIR, "..", "patches", "0001-*.patch")))
    if not matches:
        raise FileNotFoundError("0001-*.patch not found under baremetal/patches/")
    return matches[0]


def extract_font_header_text(patch_path):
    """Extract include/arch/x86/arch/bootprof_font8x8.h from patch 0001 without sel4-kit/."""
    with open(patch_path, encoding="utf-8", errors="replace") as f:
        in_font = False
        out = []
        for line in f:
            if line.startswith("+++ b/include/arch/x86/arch/bootprof_font8x8.h"):
                in_font = True
                continue
            if in_font:
                if line.startswith("diff --git "):
                    break
                if line.startswith("@@"):
                    continue
                if line.startswith("+"):
                    out.append(line[1:])
    if not out:
        raise RuntimeError(f"bootprof_font8x8.h not found in {patch_path}")
    return "".join(out)


def build_char_to_glyph(font_bits_to_char):
    return {ch: bits for bits, ch in font_bits_to_char.items()}


def render_gop_fb(
    text,
    width,
    height,
    char_to_glyph,
    bpp=32,
    pitch=None,
    bgr=True,
    lit_level=0xFF,
    unlit_level=0x00,
    tail_fill=0x00,
    single_channel_red=False,
):
    """Synthesize a raw linear GOP framebuffer matching seL4 0001 io.c console rules."""
    assert bpp in (24, 32)
    bytespp = bpp // 8
    if pitch is None:
        pitch = width * bytespp
    assert pitch >= width * bytespp

    scale = max(1, min(4, width // (80 * 8)))
    cell = 8 * scale
    cols = width // cell
    rows = height // cell

    if tail_fill == 0:
        fb = bytearray(pitch * height)
    else:
        fb = bytearray([tail_fill]) * (pitch * height)

    if single_channel_red:
        if bytespp == 4:
            lit_px = bytes((0, 0, lit_level, 0)) if bgr else bytes((lit_level, 0, 0, 0))
            unlit_px = bytes((0, 0, unlit_level, 0)) if bgr else bytes((unlit_level, 0, 0, 0))
        else:
            lit_px = bytes((0, 0, lit_level)) if bgr else bytes((lit_level, 0, 0))
            unlit_px = bytes((0, 0, unlit_level)) if bgr else bytes((unlit_level, 0, 0))
    else:
        lit_px = bytes([lit_level]) * bytespp
        unlit_px = bytes([unlit_level]) * bytespp

    row_lut = [
        b"".join((lit_px if (bits >> gx) & 1 else unlit_px) * scale for gx in range(8))
        for bits in range(256)
    ]
    clear_scanline = unlit_px * (cols * cell)
    clear_len = len(clear_scanline)
    cell_row_bytes = cell * bytespp

    def clear_row(r):
        y0 = r * cell
        for sy in range(cell):
            off = (y0 + sy) * pitch
            fb[off : off + clear_len] = clear_scanline

    def draw_cell(pos, ch_byte):
        if ch_byte < 0x20 or ch_byte > 0x7E:
            ch = "?"
        else:
            ch = chr(ch_byte)
        glyph = char_to_glyph[ch]
        x_off = (pos % cols) * cell_row_bytes
        y0 = (pos // cols) * cell
        for gy in range(8):
            scan = row_lut[glyph[gy]]
            y_base = y0 + gy * scale
            for sy in range(scale):
                off = (y_base + sy) * pitch + x_off
                fb[off : off + cell_row_bytes] = scan

    # bootprof_flush() clears all 0..rows-1 initially (bytearray is already zeroed when tail_fill==0 and unlit_level==0)
    if tail_fill != 0 or unlit_level != 0:
        for r in range(rows):
            clear_row(r)

    raw_bytes = text.encode("latin1") if isinstance(text, str) else bytes(text)
    pos = 0
    for b in raw_bytes:
        if b == 0x0D:  # '\r'
            continue
        if b == 0x0A:  # '\n'
            pos += cols - (pos % cols)
        else:
            draw_cell(pos, b)
            pos += 1
        if pos >= cols * rows:
            pos = 0
        if pos % cols == 0:
            clear_row(pos // cols)

    return fb, pitch


def fb_to_ppm_bytes(fb, width, height, bpp=32, pitch=None, bgr=True, header=None):
    """Convert a 24bpp/32bpp raw framebuffer (with optional pitch padding) into P6 PPM bytes."""
    bytespp = bpp // 8
    if pitch is None:
        pitch = width * bytespp
    row_bytes = width * bytespp
    if pitch == row_bytes:
        packed = memoryview(fb)[: row_bytes * height]
    else:
        packed = b"".join(fb[y * pitch : y * pitch + row_bytes] for y in range(height))

    if bytespp == 4:
        rgb = bytearray(width * height * 3)
        if bgr:
            rgb[0::3] = packed[2::4]
            rgb[1::3] = packed[1::4]
            rgb[2::3] = packed[0::4]
        else:
            rgb[0::3] = packed[0::4]
            rgb[1::3] = packed[1::4]
            rgb[2::3] = packed[2::4]
    else:
        if bgr:
            rgb = bytearray(width * height * 3)
            rgb[0::3] = packed[2::3]
            rgb[1::3] = packed[1::3]
            rgb[2::3] = packed[0::3]
        else:
            rgb = bytes(packed)

    if header is None:
        header = f"P6\n{width} {height}\n255\n".encode("ascii")
    return header + bytes(rgb)


def render_ega_dump(text, blank_char=0x20, attr=0x07):
    """Synthesize a 4000-byte 80x25 VGA/EGA text buffer matching 0001 io.c rules."""
    cols, rows = 80, 25
    buf = bytearray(cols * rows * 2)

    def clear_row(r):
        for c in range(cols):
            idx = (r * cols + c) * 2
            buf[idx] = blank_char
            buf[idx + 1] = attr

    for r in range(rows):
        clear_row(r)

    raw_bytes = text.encode("latin1") if isinstance(text, str) else bytes(text)
    pos = 0
    for b in raw_bytes:
        if b == 0x0D:
            continue
        if b == 0x0A:
            pos += cols - (pos % cols)
        else:
            idx = pos * 2
            buf[idx] = b
            buf[idx + 1] = attr
            pos += 1
        if pos >= cols * rows:
            pos = 0
        if pos % cols == 0:
            clear_row(pos // cols)
    return bytes(buf)


class FontFixtureMixin:
    @classmethod
    def setUpClass(cls):
        cls.patch_path = find_patch_0001()
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.font_path = os.path.join(cls._tmpdir.name, "bootprof_font8x8.h")
        cls.font_text = extract_font_header_text(cls.patch_path)
        with open(cls.font_path, "w", encoding="utf-8") as f:
            f.write(cls.font_text)
        cls.font = ds.load_font(cls.font_path)
        cls.char_to_glyph = build_char_to_glyph(cls.font)

    @classmethod
    def tearDownClass(cls):
        cls._tmpdir.cleanup()


class TestLoadFont(FontFixtureMixin, unittest.TestCase):
    def test_load_from_extracted_header_and_patch(self):
        from_patch = ds.load_font(self.patch_path)
        self.assertEqual(self.font, from_patch)
        self.assertEqual(len(self.font), 95)
        self.assertEqual(set(self.font.values()), {chr(c) for c in range(0x20, 0x7F)})
        self.assertEqual(self.char_to_glyph[" "], (0, 0, 0, 0, 0, 0, 0, 0))
        self.assertEqual(self.char_to_glyph["?"], (0x1E, 0x33, 0x30, 0x18, 0x0C, 0x00, 0x0C, 0x00))
        self.assertIn(";", self.char_to_glyph)
        self.assertIn("}", self.char_to_glyph)
        self.assertIn("~", self.char_to_glyph)

    def test_load_font_ignores_unrelated_arrays_and_supports_anonymous_fallback(self):
        extra = (
            "static const uint8_t pre_lut[8] = { 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08 };\n"
            + self.font_text
            + "\nstatic const uint8_t post_lut[8] = { 0x10, 0x20, 0x30, 0x40, 0x50, 0x60, 0x70, 0x80 };\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "combined.patch")
            with open(p, "w", encoding="utf-8") as f:
                f.write(extra)
            self.assertEqual(ds.load_font(p), self.font)

            # Fallback when header does not use the identifier "bootprof_font"
            anon = self.font_text.replace("bootprof_font", "custom_8x8_table")
            p_anon = os.path.join(tmp, "anon.h")
            with open(p_anon, "w", encoding="utf-8") as f:
                f.write(anon)
            self.assertEqual(ds.load_font(p_anon), self.font)

    def test_load_font_rejects_wrong_glyph_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            lines = [ln for ln in self.font_text.splitlines(True) if "{ 0x" not in ln or "'~'" not in ln]
            p94 = os.path.join(tmp, "font94.h")
            with open(p94, "w", encoding="utf-8") as f:
                f.write("".join(lines))
            with self.assertRaises(SystemExit):
                ds.load_font(p94)

            extra_row = "    { 0xAA, 0x55, 0xAA, 0x55, 0xAA, 0x55, 0xAA, 0x55 },\n};"
            p96 = os.path.join(tmp, "font96.h")
            with open(p96, "w", encoding="utf-8") as f:
                f.write(self.font_text.replace("};", extra_row, 1))
            with self.assertRaises(SystemExit):
                ds.load_font(p96)

    def test_load_font_challenger_hijack_cases_and_non_utf8_bytes(self):
        with open(self.patch_path, encoding="utf-8", errors="replace") as f:
            patch_text = f.read()

        # Case A: format-patch commit message / C doc comment mentioning bootprof_font
        # above an 8-byte helper LUT before bootprof_font8x8.h
        synth_a = (
            "Subject: [PATCH 1/7] bootprof: coalesce bootprof_font scanline writes\n"
            "+/* 8-byte LUT used alongside bootprof_font */\n"
            "+static const uint8_t pre_lut[8] = { 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88 };\n"
            + patch_text
        )

        # Case B: io.c hunk (referencing glyph = bootprof_font[...]) + 8-byte LUT ordered
        # before bootprof_font8x8.h
        marker = "diff --git a/src/plat/pc99/machine/io.c"
        idx = patch_text.find(marker)
        if idx >= 0:
            synth_b = (
                patch_text[idx:]
                + "+static const uint8_t io_lut[8] = { 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88 };\n"
                + patch_text[:idx]
            )
        else:
            synth_b = (
                "+const uint8_t *glyph = bootprof_font[c - BOOTPROF_FONT_FIRST];\n"
                "+static const uint8_t io_lut[8] = { 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88 };\n"
                + patch_text
            )

        with tempfile.TemporaryDirectory() as tmp:
            for name, content in (("a.patch", synth_a), ("b.patch", synth_b)):
                p = os.path.join(tmp, name)
                with open(p, "w", encoding="utf-8") as f:
                    f.write(content)
                self.assertEqual(ds.load_font(p), self.font)

            # Non-UTF-8 bytes in comments outside bootprof_font must not raise UnicodeDecodeError
            non_utf8 = (
                b"/* non-utf8 comment mentioning bootprof_font: \xff\xfe\x80\x99 */\n"
                b"static const uint8_t pre_lut[8] = { 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88 };\n"
                + self.font_text.encode("utf-8")
            )
            p_raw = os.path.join(tmp, "non_utf8.patch")
            with open(p_raw, "wb") as f:
                f.write(non_utf8)
            self.assertEqual(ds.load_font(p_raw), self.font)


class TestDecodeFb(FontFixtureMixin, unittest.TestCase):
    def _decode_ppm_bytes(self, ppm_bytes):
        ppm_path = os.path.join(self._tmpdir.name, "screen.ppm")
        with open(ppm_path, "wb") as f:
            f.write(ppm_bytes)
        return ds.decode_fb(ppm_path, self.font_path)

    def test_all_95_printable_ascii_glyphs(self):
        # Include a non-space sentinel at the end of row 0 so trailing ' ' isn't rstripped.
        all_chars = "".join(chr(c) for c in range(0x20, 0x7F))
        line0 = all_chars[:48] + "|"
        line1 = all_chars[48:]
        fb, pitch = render_gop_fb(f"{line0}\n{line1}\n", 640, 480, self.char_to_glyph, bpp=32)
        lines = self._decode_ppm_bytes(fb_to_ppm_bytes(fb, 640, 480, bpp=32, pitch=pitch))
        self.assertEqual(lines[0], line0)
        self.assertEqual(lines[1], line1)

    def test_scales_1_to_4_bpp_24_32_pitch_and_tail_margins(self):
        cases = [
            # Scale 1 (cell=8)
            (320, 200, 32, None, True, 0x00, False),
            (640, 480, 32, None, True, 0x00, False),
            (640, 480, 24, 1984, True, 0x00, False),
            (800, 600, 24, None, False, 0x00, True),
            (1024, 768, 32, 4224, True, 0x00, True),
            (1024, 768, 32, None, False, 0x00, True),
            # Scale 2 (cell=16)
            (1280, 800, 32, None, True, 0x00, False),
            (1366, 768, 24, 4112, True, 0xFF, False),   # 6 right tail px filled 0xFF
            (1600, 900, 32, None, False, 0xFF, False),  # 4 bottom tail px filled 0xFF
            # Scale 3 (cell=24)
            (1920, 1080, 32, None, True, 0x00, False),
            (1920, 1080, 24, 5888, True, 0x00, False),
            # Scale 4 (cell=32)
            (2560, 1440, 32, None, True, 0x00, False),
            (3840, 2160, 32, None, True, 0xFF, False),  # 16 bottom tail px filled 0xFF
        ]
        for w, h, bpp, pitch, bgr, tail, red_only in cases:
            with self.subTest(w=w, h=h, bpp=bpp, pitch=pitch, bgr=bgr, tail=tail, red_only=red_only):
                scale = max(1, min(4, w // (80 * 8)))
                cols = w // (8 * scale)
                rows = h // (8 * scale)
                text = SAMPLE_BOOTPROF if cols >= 80 else "BOOTPROF user tsc_mhz=2400\nBOOTPROF done\n"
                fb, actual_pitch = render_gop_fb(
                    text,
                    w,
                    h,
                    self.char_to_glyph,
                    bpp=bpp,
                    pitch=pitch,
                    bgr=bgr,
                    tail_fill=tail,
                    single_channel_red=red_only,
                )
                ppm = fb_to_ppm_bytes(fb, w, h, bpp=bpp, pitch=actual_pitch, bgr=bgr)
                decoded = self._decode_ppm_bytes(ppm)
                self.assertEqual(len(decoded), rows)
                expected = [ln.rstrip() for ln in text.replace("\r", "").splitlines()]
                self.assertEqual(decoded[: len(expected)], expected)
                self.assertTrue(all(ln == "" for ln in decoded[len(expected) :]))

    def test_cursor_wrap_top_wrap_row_clear_and_crlf(self):
        # 320x48 -> scale=1, cell=8 -> cols=40, rows=6
        w, h = 320, 48
        long_line = "A" * 40 + "BC"  # wraps onto row 1 as "BC"
        lines_in = [
            long_line,       # occupies row 0 ("A"*40) and row 1 ("BC")
            "row2",          # row 2
            "row3",          # row 3
            "row4",          # row 4
            "row5",          # row 5 -> newline wraps pos to 0 and clears row 0!
            "TOP_NEW",       # written on row 0; newline advances to row 1 and clears row 1!
        ]
        stream = "\r\n".join(lines_in) + "\r\n"
        fb, pitch = render_gop_fb(stream, w, h, self.char_to_glyph, bpp=32)
        decoded = self._decode_ppm_bytes(fb_to_ppm_bytes(fb, w, h, bpp=32, pitch=pitch))
        self.assertEqual(decoded, ["TOP_NEW", "", "row2", "row3", "row4", "row5"])

    def test_trailing_spaces_and_blank_rows_preserved(self):
        fb, pitch = render_gop_fb("  indented  text   \n\nBOOTPROF done     \n", 640, 240, self.char_to_glyph)
        decoded = self._decode_ppm_bytes(fb_to_ppm_bytes(fb, 640, 240, bpp=32, pitch=pitch))
        self.assertEqual(len(decoded), 240 // 8)
        self.assertEqual(decoded[0], "  indented  text")
        self.assertEqual(decoded[1], "")
        self.assertEqual(decoded[2], "BOOTPROF done")
        self.assertTrue(all(ln == "" for ln in decoded[3:]))

    def test_luminance_threshold_0x80_vs_0x81(self):
        fb_lit, p1 = render_gop_fb("BOOTPROF done\n", 640, 64, self.char_to_glyph, lit_level=0x81)
        self.assertEqual(
            self._decode_ppm_bytes(fb_to_ppm_bytes(fb_lit, 640, 64, pitch=p1))[0],
            "BOOTPROF done",
        )
        fb_dim, p2 = render_gop_fb("BOOTPROF done\n", 640, 64, self.char_to_glyph, lit_level=0x80)
        self.assertEqual(
            self._decode_ppm_bytes(fb_to_ppm_bytes(fb_dim, 640, 64, pitch=p2))[0],
            "",
        )

    def test_out_of_range_c_char_vs_unknown_pixel_bitmap(self):
        # 1. C kernel maps bytes < 0x20 or > 0x7e to '?' glyph -> decodes as '?'
        fb, pitch = render_gop_fb(b"X\x01\x7f\x80\xffY\n", 640, 64, self.char_to_glyph, bpp=32)
        ppm = bytearray(fb_to_ppm_bytes(fb, 640, 64, bpp=32, pitch=pitch))
        self.assertEqual(self._decode_ppm_bytes(ppm)[0], "X????Y")

        # 2. Paint an all-white 8x8 block at row 1, col 0 -> unrecognized bitmap -> "\ufffd"
        hdr_end = ppm.index(b"\n255\n") + len(b"\n255\n")
        for y in range(8, 16):
            for x in range(0, 8):
                off = hdr_end + (y * 640 + x) * 3
                ppm[off : off + 3] = b"\xff\xff\xff"
        decoded = self._decode_ppm_bytes(bytes(ppm))
        self.assertEqual(decoded[0], "X????Y")
        self.assertEqual(decoded[1], "\ufffd")


class TestReadPpm(FontFixtureMixin, unittest.TestCase):
    def test_ppm_comments_and_whitespace_variants(self):
        fb, pitch = render_gop_fb("BOOTPROF done\n", 640, 32, self.char_to_glyph, bpp=32)
        raw_ppm = fb_to_ppm_bytes(fb, 640, 32, bpp=32, pitch=pitch)
        raster = raw_ppm.split(b"\n255\n", 1)[1]
        commented_hdr = (
            b"P6# comment immediately after magic\n"
            b"# Created by QEMU screendump\r\n"
            b"  640\t# width comment\n"
            b"32 # height comment\r\n"
            b"# maxval comment\n"
            b"255# inline maxval comment\r\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "commented.ppm")
            with open(p, "wb") as f:
                f.write(commented_hdr + raster)
            w, h, px = ds.read_ppm(p)
            self.assertEqual((w, h, len(px)), (640, 32, 640 * 32 * 3))
            self.assertEqual(ds.decode_fb(p, self.font_path)[0], "BOOTPROF done")

    def test_binary_raster_starting_with_whitespace_or_hash_bytes(self):
        # Verify single whitespace delimiter after 255 NEVER consumes leading raster bytes.
        for delim in (b"\n", b" ", b"\t", b"\r"):
            for lead in (0x20, 0x0A, 0x09, 0x0D, 0x23):
                with self.subTest(delim=delim, lead=hex(lead)):
                    # Use lead (< 0x80, unlit) in pixel (0, 0) of a 16x8 (2x1 cells) '!' screen
                    fb, pitch = render_gop_fb("!", 16, 8, self.char_to_glyph, bpp=24, bgr=False)
                    # For '!', bit (0, 0) is unlit (0x00), so setting pixel (0, 0) to lead <= 0x23 keeps it unlit
                    fb[0:3] = bytes([lead, lead, lead])
                    ppm_data = b"P6\n# test\n16 8\n255" + delim + bytes(fb)
                    with tempfile.TemporaryDirectory() as tmp:
                        p = os.path.join(tmp, "lead.ppm")
                        with open(p, "wb") as f:
                            f.write(ppm_data)
                        w, h, px = ds.read_ppm(p)
                        self.assertEqual((w, h, len(px)), (16, 8, 16 * 8 * 3))
                        self.assertEqual(px[:3], bytes([lead, lead, lead]))
                        self.assertEqual(ds.decode_fb(p, self.font_path), ["!"])

    def test_rejects_invalid_and_truncated_ppm(self):
        bad_headers = [
            b"P3\n8 8\n255\n" + bytes(8 * 8 * 3),
            b"P68 8 255\n" + bytes(8 * 8 * 3),
            b"P6\n0 8\n255\n",
            b"P6\n8 0\n255\n",
            b"P6\n8 8\n65535\n" + bytes(8 * 8 * 3),
            b"P6\n8 8\n",
            b"P6 8 8 255",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, data in enumerate(bad_headers):
                p = os.path.join(tmp, f"bad_{idx}.ppm")
                with open(p, "wb") as f:
                    f.write(data)
                with self.assertRaises(SystemExit):
                    ds.read_ppm(p)

            trunc = os.path.join(tmp, "trunc.ppm")
            with open(trunc, "wb") as f:
                f.write(b"P6\n16 16\n255\n" + bytes(16 * 16 * 3 - 1))
            with self.assertRaises(SystemExit):
                ds.decode_fb(trunc, self.font_path)

    def test_ppm_over_4300_digit_tokens_and_leading_zeros(self):
        with tempfile.TemporaryDirectory() as tmp:
            for idx, bad_huge in enumerate([
                b"P6 " + b"9" * 5000 + b" 8 255\n" + bytes(8 * 8 * 3),
                b"P6 8 " + b"9" * 5000 + b" 255\n" + bytes(8 * 8 * 3),
                b"P6 8 8 " + b"9" * 5000 + b"\n" + bytes(8 * 8 * 3),
                b"P6 " + b"0" * 5000 + b" 8 255\n" + bytes(8 * 8 * 3),
            ]):
                p_bad = os.path.join(tmp, f"huge_bad_{idx}.ppm")
                with open(p_bad, "wb") as f:
                    f.write(bad_huge)
                with self.assertRaises(SystemExit):
                    ds.read_ppm(p_bad)

            # 5000 leading zeros before valid 8x8 maxval=255 must parse cleanly without ValueError
            p_zeros = os.path.join(tmp, "leading_zeros.ppm")
            raster = bytes(range(192))
            with open(p_zeros, "wb") as f:
                f.write(b"P6 " + b"0" * 5000 + b"8 8 255\n" + raster)
            w, h, px = ds.read_ppm(p_zeros)
            self.assertEqual((w, h, px), (8, 8, raster))


class TestDecodeEga(unittest.TestCase):
    def test_ega_space_and_nul_blank_cells(self):
        for blank, attr in ((0x20, 0x07), (0x00, 0x00), (0x00, 0x07)):
            with self.subTest(blank=blank, attr=attr):
                raw = render_ega_dump(SAMPLE_BOOTPROF, blank_char=blank, attr=attr)
                with tempfile.TemporaryDirectory() as tmp:
                    p = os.path.join(tmp, "ega.bin")
                    with open(p, "wb") as f:
                        f.write(raw)
                    lines = ds.decode_ega(p)
                self.assertEqual(len(lines), 25)
                self.assertIn("BOOTPROF done", lines)
                for ln in lines:
                    self.assertNotIn("\x00", ln)
                expected = [ln.rstrip() for ln in SAMPLE_BOOTPROF.replace("\r", "").splitlines()]
                self.assertEqual(lines[: len(expected)], expected)
                self.assertTrue(all(ln == "" for ln in lines[len(expected) :]))

    def test_ega_attributes_full_80_col_interior_nul_and_25_row_wrap(self):
        # 26 lines wrap row 25 -> row 0 and clear row 0 / row 1 per 0001 io.c
        lines_26 = [f"line-{i:02d}" for i in range(25)] + ["WRAPPED_TOP"]
        raw = bytearray(render_ega_dump("\n".join(lines_26) + "\n", blank_char=0x00, attr=0x1F))
        # Put an exact 80-char line on row 3 with varied attributes and an interior 0x00 cell
        full80 = "A" * 39 + " " + "B" * 40
        for c, ch in enumerate(full80):
            idx = (3 * 80 + c) * 2
            raw[idx] = 0x00 if ch == " " else ord(ch)
            raw[idx + 1] = (c * 7) & 0xFF
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "wrap.ega")
            with open(p, "wb") as f:
                f.write(raw)
            decoded = ds.decode_ega(p)
        self.assertEqual(len(decoded), 25)
        self.assertEqual(decoded[0], "WRAPPED_TOP")
        self.assertEqual(decoded[1], "")  # cleared after newline following WRAPPED_TOP
        self.assertEqual(decoded[2], "line-02")
        self.assertEqual(decoded[3], full80)
        self.assertEqual(decoded[24], "line-24")

    def test_ega_rejects_invalid_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad_len in (0, 100, 3999, 4001, 4096):
                p = os.path.join(tmp, f"bad_{bad_len}.ega")
                with open(p, "wb") as f:
                    f.write(bytes(bad_len))
                with self.assertRaises(SystemExit):
                    ds.decode_ega(p)


class TestCli(FontFixtureMixin, unittest.TestCase):
    def test_cli_ppm_and_ega_and_usage_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            fb, pitch = render_gop_fb(SAMPLE_BOOTPROF, 1280, 800, self.char_to_glyph, bpp=32)
            ppm_path = os.path.join(tmp, "uefi.ppm")
            with open(ppm_path, "wb") as f:
                f.write(fb_to_ppm_bytes(fb, 1280, 800, bpp=32, pitch=pitch))

            res_fb = subprocess.run(
                [sys.executable, "-I", "-B", "-W", "error", DECODE_SCREEN_PY, ppm_path, self.font_path],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_fb.returncode, 0, msg=res_fb.stderr)
            fb_lines = res_fb.stdout.splitlines()
            self.assertEqual(len(fb_lines), 50)
            self.assertIn("BOOTPROF done", fb_lines)
            self.assertIn("BOOTPROF user tsc_mhz=2400 user_us=33950", fb_lines)

            ega_path = os.path.join(tmp, "bios.ega")
            with open(ega_path, "wb") as f:
                f.write(render_ega_dump(SAMPLE_BOOTPROF, blank_char=0x00))

            res_ega = subprocess.run(
                [sys.executable, "-I", "-B", "-W", "error", DECODE_SCREEN_PY, "--ega", ega_path],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_ega.returncode, 0, msg=res_ega.stderr)
            self.assertNotIn("\x00", res_ega.stdout)
            ega_lines = res_ega.stdout.splitlines()
            self.assertEqual(len(ega_lines), 25)
            self.assertIn("BOOTPROF done", ega_lines)

            for bad_args in ([], [ppm_path], ["--ega"], [ppm_path, self.font_path, "extra"]):
                res_bad = subprocess.run(
                    [sys.executable, "-I", "-B", "-W", "error", DECODE_SCREEN_PY, *bad_args],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(res_bad.returncode, 0)
                self.assertIn("usage:", res_bad.stderr)


if __name__ == "__main__":
    unittest.main()
