#!/usr/bin/env python3
"""Repair PT_LOAD p_vaddr in an ELF32 image produced by `objcopy -O elf32-i386`.

    fix_elf32_vaddr.py IN.elf OUT.elf   # prints each corrected segment

Converting the ELF64 seL4 kernel to ELF32 shrinks the headers (64+4*56 ->
52+4*32 bytes). When the first PT_LOAD carries FILEHDR/PHDRS and its sections
are allocatable (patch 0000 gives head.S's .phys.* sections "ax"/"aw"),
binutils 2.42 recomputes that segment's p_vaddr as 0x100060 while its sections
still say file offset 0 maps to 0x100000. Loaders that honour p_vaddr (QEMU's
multiboot loader) then jump into garbage; PVH loaders use p_paddr and the note,
so they were unaffected.

Invariant enforced: for every PT_LOAD, p_vaddr == sh_addr - (sh_offset - p_offset)
for the first SHF_ALLOC section whose file offset lies in the segment. A
segment with no such section is left alone. Anything else malformed is an error.
"""
import struct
import sys

PT_LOAD = 1
SHF_ALLOC = 0x2
SHT_NOBITS = 8


def _check_elf32(elf):
    if elf[:4] != b"\x7fELF" or elf[4] != 1 or elf[5] != 1:
        raise ValueError("not an ELF32 little-endian image")


def sections(elf):
    """[(sh_type, sh_flags, sh_addr, sh_offset, sh_size)] from the section table."""
    _check_elf32(elf)
    shoff, = struct.unpack_from("<I", elf, 32)
    shentsize, shnum = struct.unpack_from("<HH", elf, 46)
    if shoff == 0 or shnum == 0:
        raise ValueError("no section headers: cannot derive segment addresses")
    out = []
    for i in range(shnum):
        _, sh_type, sh_flags, sh_addr, sh_offset, sh_size = struct.unpack_from("<6I", elf, shoff + i * shentsize)
        out.append((sh_type, sh_flags, sh_addr, sh_offset, sh_size))
    return out


def fixups(elf):
    """[(phdr_index, old_vaddr, new_vaddr)] needed to restore the invariant."""
    _check_elf32(elf)
    phoff, = struct.unpack_from("<I", elf, 28)
    phentsize, phnum = struct.unpack_from("<HH", elf, 42)
    secs = [s for s in sections(elf) if s[1] & SHF_ALLOC and s[0] != SHT_NOBITS and s[4] > 0]
    out = []
    for i in range(phnum):
        p_type, p_offset, p_vaddr, _p_paddr, p_filesz = struct.unpack_from("<5I", elf, phoff + i * phentsize)
        if p_type != PT_LOAD or p_filesz == 0:
            continue
        inside = sorted((s for s in secs if p_offset <= s[3] < p_offset + p_filesz), key=lambda s: s[3])
        if not inside:
            continue
        _, _, sh_addr, sh_offset, _ = inside[0]
        expected = (sh_addr - (sh_offset - p_offset)) & 0xFFFFFFFF
        if expected != p_vaddr:
            out.append((i, p_vaddr, expected))
    return out


def fix(elf):
    """(fixed image, fixups applied)."""
    todo = fixups(elf)
    out = bytearray(elf)
    phoff, = struct.unpack_from("<I", elf, 28)
    phentsize, = struct.unpack_from("<H", elf, 42)
    for i, _, new in todo:
        struct.pack_into("<I", out, phoff + i * phentsize + 8, new)
    assert not fixups(bytes(out))
    return bytes(out), todo


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    data, todo = fix(open(sys.argv[1], "rb").read())
    open(sys.argv[2], "wb").write(data)
    for i, old, new in todo:
        print(f"phdr {i}: p_vaddr {old:#x} -> {new:#x}")
