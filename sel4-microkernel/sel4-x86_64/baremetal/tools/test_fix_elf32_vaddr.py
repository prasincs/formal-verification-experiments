#!/usr/bin/env python3
"""Unit tests for fix_elf32_vaddr.py: python3 -I baremetal/tools/test_fix_elf32_vaddr.py"""
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fix_elf32_vaddr as fv  # noqa: E402

PHOFF, SHOFF = 52, 0x800


def elf32(phdrs, shdrs, size=0x1000):
    """phdrs: [(type, offset, vaddr, paddr, filesz)]; shdrs: [(type, flags, addr, offset, size)]."""
    img = bytearray(size)
    img[:16] = b"\x7fELF" + bytes([1, 1, 1]) + bytes(9)
    struct.pack_into("<I", img, 28, PHOFF)
    struct.pack_into("<I", img, 32, SHOFF)
    struct.pack_into("<HH", img, 42, 32, len(phdrs))
    struct.pack_into("<HH", img, 46, 40, len(shdrs) + 1)   # + null section
    for i, (t, off, va, pa, fs) in enumerate(phdrs):
        struct.pack_into("<8I", img, PHOFF + 32 * i, t, off, va, pa, fs, fs, 7, 4)
    for i, (t, fl, addr, off, sz) in enumerate(shdrs, start=1):
        struct.pack_into("<10I", img, SHOFF + 40 * i, 0, t, fl, addr, off, sz, 0, 0, 1, 0)
    return bytes(img)


ALLOC_X = fv.SHF_ALLOC | 0x4
# The real kernel32.elf shape: header-carrying segment skewed by 0x60.
SKEWED = elf32(
    phdrs=[(fv.PT_LOAD, 0x0, 0x100060, 0x100000, 0x3A4),
           (fv.PT_LOAD, 0x3A7, 0x8010838F, 0x10838F, 0x100),
           (4, 0x390, 0x100390, 0x100390, 0x14)],                # PT_NOTE: ignored
    shdrs=[(1, ALLOC_X, 0x100120, 0x120, 0x26F),
           (7, fv.SHF_ALLOC, 0x100390, 0x390, 0x14),
           (fv.SHT_NOBITS, fv.SHF_ALLOC | 1, 0x10138F, 0x3A4, 0x6C71),
           (1, ALLOC_X, 0x8010838F, 0x3A7, 0x100)])


class Fixups(unittest.TestCase):
    def test_detects_only_the_skewed_segment(self):
        self.assertEqual(fv.fixups(SKEWED), [(0, 0x100060, 0x100000)])

    def test_fix_rewrites_only_p_vaddr(self):
        out, todo = fv.fix(SKEWED)
        self.assertEqual(len(todo), 1)
        self.assertEqual(struct.unpack_from("<I", out, PHOFF + 8)[0], 0x100000)
        diff = [i for i in range(len(SKEWED)) if SKEWED[i] != out[i]]
        self.assertTrue(all(PHOFF + 8 <= i < PHOFF + 12 for i in diff))
        self.assertEqual(fv.fixups(out), [])

    def test_consistent_image_unchanged(self):
        out, todo = fv.fix(fv.fix(SKEWED)[0])
        self.assertEqual(todo, [])

    def test_nobits_and_empty_segments_ignored(self):
        img = elf32(phdrs=[(fv.PT_LOAD, 0x200, 0x5000, 0x5000, 0)],
                    shdrs=[(fv.SHT_NOBITS, fv.SHF_ALLOC, 0x9999, 0x200, 0x100)])
        self.assertEqual(fv.fixups(img), [])

    def test_segment_without_alloc_section_left_alone(self):
        img = elf32(phdrs=[(fv.PT_LOAD, 0x200, 0x1234, 0x5000, 0x10)],
                    shdrs=[(1, 0, 0x9999, 0x200, 0x10)])    # non-alloc section
        self.assertEqual(fv.fixups(img), [])

    def test_uses_lowest_offset_section(self):
        img = elf32(phdrs=[(fv.PT_LOAD, 0x100, 0xDEAD, 0x2000, 0x200)],
                    shdrs=[(1, fv.SHF_ALLOC, 0x2180, 0x180, 0x10),
                           (1, fv.SHF_ALLOC, 0x2140, 0x140, 0x10)])
        self.assertEqual(fv.fixups(img), [(0, 0xDEAD, 0x2100)])  # 0x2140 - (0x140 - 0x100)


class Errors(unittest.TestCase):
    def test_rejects_elf64(self):
        img = bytearray(SKEWED)
        img[4] = 2
        with self.assertRaisesRegex(ValueError, "ELF32"):
            fv.fix(bytes(img))

    def test_requires_section_headers(self):
        img = bytearray(SKEWED)
        struct.pack_into("<I", img, 32, 0)
        with self.assertRaisesRegex(ValueError, "no section headers"):
            fv.fixups(bytes(img))


if __name__ == "__main__":
    unittest.main()
