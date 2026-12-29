#!/usr/bin/env python3
"""Probe an x86_64 machine (from a Linux boot, e.g. an Ubuntu live USB) for
the facts the seL4 BOOTPROF image depends on, and print a report.

    sudo python3 nuc_probe.py            # report on stdout + ./sel4-probe.txt

Read-only: loads the msr/cpuid modules and reads MSRs, CPUID, sysfs, dmesg.
Stdlib only, so it runs on a stock live image.
"""
import glob
import math
import os
import re
import stat
import struct
import subprocess
import sys

# Mirrors seL4 44b2b946 (include/arch/x86/arch/machine.h, tsc_init()):
# display-model IDs for which seL4 reads MSR_PLATFORM_INFO instead of
# calibrating against the PIT (~100 ms).
SEL4_TSC_MSR_MODELS = {
    0x1E, 0x1A, 0x2E,                    # Nehalem (ratio * 133.33 MHz)
    0x2A, 0x2D,                          # Sandy Bridge
    0x3C, 0x3F, 0x45, 0x46,              # Haswell
    0x9A, 0x3E, 0x3A,                    # "Ivy Bridge" (0x9A is really Alder Lake-P)
    0x56, 0x4F, 0x47, 0x3D,              # Broadwell
    0x4E, 0x5E,                          # Skylake
}
NEHALEM_MODELS = {0x1E, 0x1A, 0x2E}
# Crystal clock for CPUID.15H when ECX reports 0 (as Linux native_calibrate_tsc).
CRYSTAL_HZ = {
    **{m: 24_000_000 for m in (0x4E, 0x5E, 0x8E, 0x9E, 0xA5, 0xA6)},  # Skylake..Comet Lake client
    0x55: 25_000_000,                                              # Xeon Skylake-SP / Cascade Lake
    0x5F: 25_000_000,                                              # Denverton
    0x5C: 19_200_000,                                              # Goldmont (Apollo Lake)
}
PADDR_TOP = 0xFFFFFFFF80000000 - 0xFFFFFF8000000000  # seL4 x86_64 kernel window: 510 GiB
SEL4_LOAD_REGION = (0x100000, 0x1000000)  # kernel at 1 MiB + root-task scratch; generous
HIGHMEM_PADDR = 0x100000
SEL4_MAX_FREEMEM_UPSTREAM = 16
SEL4_MAX_FREEMEM_PATCHED = 64
ACPI_4G_LIMIT = 1 << 32
BOOT_CRITICAL_ACPI_TABLES = frozenset({"RSDP", "RSDT", "XSDT", "APIC", "FACP"})
DEFAULT_COM1_PORT = 0x3F8
MSR_TSC, MSR_APIC_BASE, MSR_TSC_ADJUST, MSR_PLATFORM_INFO = 0x10, 0x1B, 0x3B, 0xCE
APIC_BASE_BSP = 1 << 8
APIC_BASE_EXTD = 1 << 10
APIC_BASE_EN = 1 << 11
MSR_FEATURE_CONTROL = 0x3A
MSR_VMX_PINBASED, MSR_VMX_PROCBASED, MSR_VMX_PROCBASED2, MSR_VMX_EPT_VPID = 0x481, 0x482, 0x48B, 0x48C

# VMX capability bits (Intel SDM vol. 3, appendix A), as (name, why it matters).
VMX_PROCBASED2_BITS = {
    1: ("ept", "two-level paging; required"),
    5: ("vpid", "no TLB flush on VM entry/exit"),
    7: ("unrestricted_guest", "guest boots in real mode without emulation"),
    8: ("apic_register_virt", "APICv: fewer interrupt-controller exits"),
    9: ("virtual_intr_delivery", "APICv: interrupt injection without exits"),
    14: ("vmcs_shadowing", "cheap nested virtualization"),
    17: ("pml", "hardware dirty logging: fast diff snapshots"),
    25: ("tsc_scaling", "guest TSC frequency independent of host"),
}
VMX_PINBASED_BITS = {7: ("posted_interrupts", "deliver interrupts to a running guest")}
EPT_VPID_BITS = {
    6: ("ept_4level", "4-level EPT walk"),
    16: ("ept_2m", "2 MiB EPT pages"),
    17: ("ept_1g", "1 GiB EPT pages: fewer EPT misses on populate"),
    21: ("ept_ad", "EPT accessed/dirty bits"),
    32: ("invvpid", "targeted TLB invalidation"),
}
# VT-d capability (CAP) and extended capability (ECAP) register bits.
VTD_CAP_BITS = {59: ("posted_interrupts", "device interrupts straight into guests")}
VTD_ECAP_BITS = {3: ("interrupt_remapping", "safe device passthrough"),
                 7: ("pass_through", "identity domains")}


# ---------------------------------------------------------------- parsers --

def _is_int(v):
    return not isinstance(v, bool) and isinstance(v, int)


def _safe_uint(s, max_digits=20, default=None):
    if not isinstance(s, str):
        return default
    s = s.strip()
    if not s or not (s.isascii() and s.isdigit()):
        return default
    d = s.lstrip("0")
    if not d:
        return 0
    if len(d) > max_digits:
        return default
    return int(d)


def _safe_hex(s, max_digits=16, default=None):
    if not isinstance(s, str):
        return default
    t = s.strip()
    if t.startswith(("0x", "0X")):
        t = t[2:]
    if not t or not t.isascii() or not all(c in "0123456789abcdefABCDEF" for c in t):
        return default
    d = t.lstrip("0")
    if not d:
        return 0
    if len(d) > max_digits:
        return default
    return int(d, 16)


def parse_cpuinfo(text):
    text = text if isinstance(text, str) else ""
    first = text.split("\n\n", 1)[0]
    kv = dict(
        (k.strip(), v.strip())
        for k, _, v in (line.partition(":") for line in first.splitlines())
        if _
    )
    return {
        "vendor": kv.get("vendor_id", ""),
        "name": kv.get("model name", ""),
        "family": _safe_uint(kv.get("cpu family", "0"), max_digits=10, default=0),
        "model": _safe_uint(kv.get("model", "0"), max_digits=10, default=0),
        "stepping": _safe_uint(kv.get("stepping", "0"), max_digits=10, default=0),
        "flags": set(kv.get("flags", "").split()),
        "cpus": text.count("\nprocessor") + text.startswith("processor"),
    }


def sel4_tsc_path(cpu):
    if not isinstance(cpu, dict):
        return "pit"
    if (
        cpu.get("vendor") == "GenuineIntel"
        and _is_int(cpu.get("family"))
        and _is_int(cpu.get("model"))
        and cpu["family"] == 6
        and cpu["model"] in SEL4_TSC_MSR_MODELS
    ):
        return "msr"
    return "pit"


def platform_info_mhz(msr_value, model):
    if not _is_int(msr_value) or msr_value < 0 or isinstance(model, bool):
        return None
    ratio = (msr_value >> 8) & 0xFF
    if ratio == 0:
        return None
    return ratio * 13333 // 100 if model in NEHALEM_MODELS else ratio * 100


def cpuid15_tsc_hz(eax, ebx, ecx, model, vendor="GenuineIntel"):
    """TSC Hz from Intel CPUID.15H (denominator, numerator, crystal Hz)."""
    if (
        vendor != "GenuineIntel"
        or not (_is_int(eax) and _is_int(ebx) and _is_int(ecx))
        or isinstance(model, bool)
        or eax <= 0
        or ebx <= 0
        or ecx < 0
    ):
        return None
    crystal = ecx if ecx > 0 else CRYSTAL_HZ.get(model)
    return crystal * ebx // eax if crystal else None


def _is_pos_num(v):
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return v > 0
    if isinstance(v, float):
        return math.isfinite(v) and v > 0.0
    return False


def recommend_tsc_hz(c15_hz, linux_mhz, pinfo_mhz):
    """Recommend integer --tsc-hz (multiple of 1 MHz, >= 1 MHz) for seL4, or None.

    Prefers architectural CPUID.15H (exact when a 1 MHz multiple, else rounded
    to nearest MHz so seL4's / 1_000_000 integer division does not truncate),
    then Linux dmesg calibration rounded to nearest MHz, then MSR_PLATFORM_INFO.
    """
    if _is_pos_num(c15_hz):
        if isinstance(c15_hz, int):
            hz = c15_hz if c15_hz % 1_000_000 == 0 else round(c15_hz, -6)
        else:
            hz = int(c15_hz) if c15_hz % 1_000_000 == 0 else round(c15_hz / 1_000_000) * 1_000_000
        if hz >= 1_000_000:
            return int(hz)
    if _is_pos_num(linux_mhz):
        hz = round(linux_mhz) * 1_000_000
        if hz >= 1_000_000:
            return int(hz)
    if _is_pos_num(pinfo_mhz):
        hz = round(pinfo_mhz) * 1_000_000
        if hz >= 1_000_000:
            return int(hz)
    return None


def format_build_cmd(tsc_hz, apic_hz=None, x2apic=False):
    """Format recommended scripts/build-baremetal.sh command, or None if no flags apply."""
    tsc_val = int(round(tsc_hz)) if _is_pos_num(tsc_hz) else 0
    apic_val = int(round(apic_hz)) if _is_pos_num(apic_hz) else 0
    use_x2apic = bool(x2apic)
    if tsc_val <= 0 and apic_val <= 0 and not use_x2apic:
        return None
    parts = ["scripts/build-baremetal.sh"]
    if tsc_val > 0:
        parts.append(f"--tsc-hz {tsc_val}")
    if apic_val > 0:
        parts.append(f"--apic-hz {apic_val}")
    if use_x2apic:
        parts.append("--x2apic")
    return " ".join(parts)


def check_x2apic_status(apic_base_msr, dmesg=""):
    """Inspect IA32_APIC_BASE (MSR 0x1B) and dmesg for x2APIC pre-enablement."""
    has_msr = (
        apic_base_msr is not None
        and not isinstance(apic_base_msr, bool)
        and isinstance(apic_base_msr, int)
    )
    en = bool(apic_base_msr & APIC_BASE_EN) if has_msr else None
    extd = bool(apic_base_msr & APIC_BASE_EXTD) if has_msr else None
    bsp = bool(apic_base_msr & APIC_BASE_BSP) if has_msr else None
    bios_dmesg = bool(
        re.search(r"\bx2apic:?[ \t]+enabled[ \t]+by[ \t]+BIOS\b", dmesg or "", re.I)
    )
    os_switched_dmesg = bool(
        re.search(
            r"(?:^|\])[ \t]*(?:APIC:[ \t]*)?\b(?:"
            r"Enabled[ \t]+x2apic\b|"
            r"x2apic[ \t]+enabled(?![ \t]+by[ \t]+BIOS\b)\b|"
            r"Switched[ \t]+APIC[ \t]+routing[ \t]+to:?[ \t]*(?:physical|cluster)[ \t]+x2apic\b"
            r")",
            dmesg or "",
            re.I | re.M,
        )
    )
    needs_x2apic = bool(extd or bios_dmesg)
    warning = None
    if needs_x2apic:
        if bios_dmesg:
            reason = "x2APIC is pre-enabled by BIOS/firmware"
        else:
            reason = "IA32_APIC_BASE.EXTD=1 (x2APIC mode active on CPU 0)"
        warning = (
            f"{reason}: seL4's default KernelLAPICMode=XAPIC fails when firmware hands off "
            f"in x2APIC mode; build with --x2apic."
        )
    return {
        "en": en,
        "extd": extd,
        "bsp": bsp,
        "bios_dmesg": bios_dmesg,
        "os_switched_dmesg": os_switched_dmesg,
        "needs_x2apic": needs_x2apic,
        "warning": warning,
    }


def check_pdpe1gb(flags):
    """Return a preflight warning if 1 GiB page support ('pdpe1gb') is absent, else None."""
    flags = flags or ()
    if "pdpe1gb" not in flags:
        return (
            "CPU lacks 'pdpe1gb' (1 GiB pages): seL4 x86_64 maps its boot/kernel window "
            "with 1 GiB PDPT pages and will fault at boot."
        )
    return None


def apic_timer_hz(cpu, cpuid15):
    """Local APIC timer Hz (divisor 1) for seL4's KernelPC99APICTimerFrequency.
    KVM emulates it at 1 GHz; on Intel Skylake+ it is the core crystal clock
    (CPUID.15H ECX, else the per-model table, as Linux lapic_timer_period).
    None when unknown: leave seL4's PIT measurement on."""
    if not isinstance(cpu, dict):
        return None
    flags = cpu.get("flags") or ()
    if "hypervisor" in flags:
        return 1_000_000_000
    if cpu.get("vendor") != "GenuineIntel" or not _is_int(cpu.get("family")) or cpu.get("family") != 6:
        return None
    ecx = 0
    if isinstance(cpuid15, (tuple, list)) and len(cpuid15) >= 3 and _is_int(cpuid15[2]) and cpuid15[2] > 0:
        ecx = cpuid15[2]
    model = cpu.get("model")
    if isinstance(model, bool):
        return ecx or None
    return ecx or CRYSTAL_HZ.get(model)


def parse_dmesg_tsc_mhz(dmesg):
    """Prefer the refined calibration; fall back to the initial detection."""
    text = dmesg if isinstance(dmesg, str) else ""
    for pat in (
        r"Refined TSC clocksource calibration:[ \t]+(\d+(?:\.\d+)?)[ \t]+MHz",
        r"tsc:[ \t]+Detected[ \t]+(\d+(?:\.\d+)?)[ \t]+MHz[ \t]+processor",
        r"tsc:[ \t]+Detected[ \t]+(\d+(?:\.\d+)?)[ \t]+MHz[ \t]+TSC",
    ):
        matches = re.findall(pat, text)
        for raw in reversed(matches):
            try:
                val = float(raw)
            except ValueError:
                continue
            if math.isfinite(val) and val > 0.0:
                return val
    return None


def parse_efifb(dmesg):
    text = dmesg if isinstance(dmesg, str) else ""
    fb = {}
    for m in re.finditer(r"efifb:[ \t]+framebuffer[ \t]+at[ \t]+(0x[0-9a-fA-F]+)", text):
        addr = _safe_hex(m.group(1), max_digits=16)
        if addr is not None:
            fb["addr"] = addr
            break
    for m in re.finditer(
        r"efifb:[ \t]+mode[ \t]+is[ \t]+(\d+)x(\d+)x(\d+),[ \t]*linelength=(\d+)",
        text,
    ):
        w = _safe_uint(m.group(1))
        h = _safe_uint(m.group(2))
        bpp = _safe_uint(m.group(3))
        pitch = _safe_uint(m.group(4))
        if None not in (w, h, bpp, pitch) and w > 0 and h > 0 and bpp > 0 and pitch > 0:
            fb.update(width=w, height=h, bpp=bpp, pitch=pitch)
            break
    return fb or None


def parse_iomem_bootfb(iomem):
    """Boot framebuffer address from /proc/iomem (sysfb: BOOTFB, or efifb)."""
    text = iomem if isinstance(iomem, str) else ""
    for m in re.finditer(
        r"^[ \t]*([0-9a-fA-F]+)-[0-9a-fA-F]+[ \t]*:[ \t]*(?:BOOTFB|efifb)[ \t\r]*$",
        text,
        re.M,
    ):
        addr = _safe_hex(m.group(1), max_digits=16)
        if addr is not None:
            return addr
    return None


def parse_fb0(name, virtual_size, bpp, stride):
    """/sys/class/graphics/fb0 attributes -> mode dict, for simpledrm/efifb only
    (a native driver such as i915 has already replaced the GOP mode)."""
    name_s = name if isinstance(name, str) else ""
    vs_s = virtual_size if isinstance(virtual_size, str) else ""
    bpp_s = str(bpp) if (_is_int(bpp) and bpp >= 0) else (bpp if isinstance(bpp, str) else "")
    stride_s = str(stride) if (_is_int(stride) and stride >= 0) else (stride if isinstance(stride, str) else "")
    if not name_s or not re.search(r"simple|efi", name_s, re.I):
        return None
    parts = vs_s.split(",")
    if len(parts) != 2:
        return None
    w = _safe_uint(parts[0])
    h = _safe_uint(parts[1])
    b = _safe_uint(bpp_s)
    p = _safe_uint(stride_s)
    if None in (w, h, b, p) or w <= 0 or h <= 0 or b <= 0 or p <= 0:
        return None
    return {"width": w, "height": h, "bpp": b, "pitch": p}


def parse_e820(dmesg):
    text = dmesg if isinstance(dmesg, str) else ""
    out = []
    for s_hex, e_hex, t in re.findall(
        r"(?:BIOS-e820|efi|Xen):[ \t]+\[mem[ \t]+(0x[0-9a-fA-F]+)-(0x[0-9a-fA-F]+)\][ \t]+([^\r\n]+)",
        text,
    ):
        s = _safe_hex(s_hex, max_digits=16)
        e_incl = _safe_hex(e_hex, max_digits=16)
        t_clean = t.strip()
        if s is None or e_incl is None or not t_clean or e_incl < s:
            continue
        out.append((s, e_incl + 1, t_clean))
    return out


def parse_sysfs_memmap(entries):
    """Convert /sys/firmware/memmap (start_hex, end_inclusive_hex, type_str) entries
    into sorted half-open [(start, end_exclusive, normalized_type), ...] tuples."""
    out = []
    for entry in entries or ():
        try:
            s_txt, e_txt, t_txt = entry
        except (TypeError, ValueError):
            continue
        if not (isinstance(s_txt, str) and isinstance(e_txt, str) and isinstance(t_txt, str)):
            continue
        s_str, e_str, raw_t = s_txt.strip(), e_txt.strip(), t_txt.strip()
        if not (s_str and e_str and raw_t):
            continue
        s = _safe_hex(s_str, max_digits=16)
        e_incl = _safe_hex(e_str, max_digits=16)
        if s is None or e_incl is None or s < 0 or e_incl < s:
            continue
        e = e_incl + 1  # sysfs end is inclusive (0x...fff)
        t = "usable" if raw_t.lower() == "system ram" else raw_t.lower()
        out.append((s, e, t))
    return sorted(out)


def count_high_usable_regions(regions, min_addr=HIGHMEM_PADDR):
    """Count usable E820/memmap regions overlapping above min_addr (1 MiB)."""
    return sum(
        1
        for s, e, t in (regions or ())
        if t == "usable" and _is_int(s) and _is_int(e) and s < e and e > min_addr
    )


def check_high_mem_regions(
    regions,
    upstream_limit=SEL4_MAX_FREEMEM_UPSTREAM,
    patched_limit=SEL4_MAX_FREEMEM_PATCHED,
):
    """Return (high_usable_count, warnings_list) for usable RAM regions > 1 MiB."""
    count = count_high_usable_regions(regions or ())
    warnings = []
    if count > patched_limit:
        warnings.append(
            f"CRITICAL: {count} usable memory regions above 1 MiB exceeds both upstream "
            f"seL4 MAX_NUM_FREEMEM_REG={upstream_limit} and patched limit ({patched_limit}); "
            f"boot will fail or drop RAM."
        )
    elif count > upstream_limit:
        warnings.append(
            f"{count} usable memory regions above 1 MiB exceeds upstream seL4 "
            f"MAX_NUM_FREEMEM_REG={upstream_limit} (requires patched kernel limit of {patched_limit})."
        )
    return count, warnings


def region_usable(regions, start, end):
    """True iff [start, end) is fully covered by 'usable' e820 ranges."""
    if not (_is_int(start) and _is_int(end)) or start < 0 or end < start:
        return False
    valid = [
        (s, e, t)
        for s, e, t in (regions or ())
        if _is_int(s) and _is_int(e) and isinstance(t, str) and s < e
    ]
    pos = start
    for s, e, t in sorted(valid):
        if t != "usable" or e <= pos:
            continue
        if s > pos:
            return False
        pos = e
        if pos >= end:
            return True
    return pos >= end


def parse_acpi_tables(dmesg="", systab=""):
    """Return deduplicated [(sig, addr), ...] from EFI systab and dmesg ACPICA table lines."""
    seen = set()
    out = []
    non_table_3char = {"GPE", "IRQ", "SCI", "PIC", "BUS", "CPU", "MEM"}
    dmesg_s = dmesg if isinstance(dmesg, str) else ""
    systab_s = systab if isinstance(systab, str) else ""

    def add(sig, addr):
        key = (sig, addr)
        if key not in seen:
            seen.add(key)
            out.append(key)

    for _, hex_addr in re.findall(
        r"^(ACPI20|ACPI)=(0x[0-9a-fA-F]+)[ \t\r]*$",
        systab_s,
        re.M,
    ):
        addr = _safe_hex(hex_addr, max_digits=16)
        if addr is not None:
            add("RSDP", addr)
    for raw_sig, hex_addr in re.findall(
        r"\bACPI:[ \t]+([A-Z][A-Z0-9!_-]{2,3})[ \t]+(0x[0-9a-fA-F]+)(?:[ \t]+[0-9a-fA-F]{4,8}\b|[ \t]*\(|[ \t\r]*$)",
        dmesg_s,
        re.M,
    ):
        sig = raw_sig.strip()
        if sig in non_table_3char:
            continue
        addr = _safe_hex(hex_addr, max_digits=16)
        if addr is not None:
            add(sig, addr)
    return out


def check_high_acpi_tables(tables, limit=ACPI_4G_LIMIT):
    """Classify ACPI tables >= limit (4 GiB) into (critical, non_critical, warnings)."""
    critical = []
    non_critical = []
    for sig, addr in (tables or ()):
        if not isinstance(sig, str) or not _is_int(addr):
            continue
        if addr >= limit:
            if sig in BOOT_CRITICAL_ACPI_TABLES:
                critical.append((sig, addr))
            else:
                non_critical.append((sig, addr))
    warnings = []
    fmt = lambda items: ", ".join(f"{s}@{a:#x}" for s, a in items)
    if critical:
        warnings.append(
            f"CRITICAL: boot-critical ACPI table(s) at >= 4 GiB ({fmt(critical)}): "
            f"seL4 boot_pml4 only maps < 4 GiB during try_boot_sys(), so boot will fail."
        )
    if non_critical:
        warnings.append(
            f"ACPI table(s) at >= 4 GiB ({fmt(non_critical)}): seL4 skips high tables "
            f"(safe with KernelIOMMU=OFF; requires disable_iommu if KernelIOMMU=ON)."
        )
    return critical, non_critical, warnings


def mtrr_type_at(mtrr_text, addr):
    """Effective variable-MTRR type for addr (UC wins on overlap), or None."""
    if not _is_int(addr) or addr < 0:
        return None
    text = mtrr_text if isinstance(mtrr_text, str) else ""
    types = []
    for base, size_mb, t in re.findall(
        r"base=(0x[0-9a-fA-F]+)[ \t]+\([ \t]*\d+MB\),[ \t]+size=[ \t]*(\d+)MB,[ \t]+count=\d+:[ \t]+(\S+)",
        text,
    ):
        b = _safe_hex(base, max_digits=16)
        mb = _safe_uint(size_mb, max_digits=16)
        if b is None or mb is None:
            continue
        if b <= addr < b + mb * 2**20:
            types.append(t)
    if not types:
        return None
    return "uncachable" if "uncachable" in types else types[0]


def console_geometry(width, height):
    """Mirror of bootprof_screen_map() for an RGB framebuffer."""
    if not (_is_int(width) and _is_int(height)) or width <= 0 or height <= 0:
        return 1, 0, 0
    scale = max(1, min(4, width // (80 * 8)))
    return scale, width // (8 * scale), height // (8 * scale)


def parse_serial(text):
    """/proc/tty/driver/serial -> {line: (uart, port)} for detected UARTs."""
    text_s = text if isinstance(text, str) else ""
    out = {}
    for line_s, uart, port_s in re.findall(
        r"^[ \t]*(\d+):[ \t]+uart:(\S+)[ \t]+port:(?:0x)?([0-9A-Fa-f]+)\b",
        text_s,
        re.M,
    ):
        line = _safe_uint(line_s, max_digits=9)
        port = _safe_hex(port_s, max_digits=16)
        if line is None or port is None:
            continue
        if uart.lower() != "unknown":
            out[line] = (uart, port)
    return out


def parse_uarts(serial_text="", dmesg=""):
    """Collect active PIO and MMIO UARTs from /proc/tty/driver/serial and dmesg.

    Returns {'pio': [(line, uart, port), ...], 'mmio': [(line, uart, addr), ...]},
    excluding uart:unknown and PnP reservation lines.
    """
    serial_s = serial_text if isinstance(serial_text, str) else ""
    dmesg_s = dmesg if isinstance(dmesg, str) else ""
    pio, mmio = [], []
    seen = set()
    serial_active_lines = set()

    for line_s, uart, port_s in re.findall(
        r"^[ \t]*(\d+):[ \t]+uart:(\S+)[ \t]+port:(?:0x)?([0-9A-Fa-f]+)\b",
        serial_s,
        re.M,
    ):
        line = _safe_uint(line_s, max_digits=9)
        port = _safe_hex(port_s, max_digits=16)
        if line is None or port is None:
            continue
        if uart.lower() != "unknown" and port != 0:
            serial_active_lines.add(line)
            if ("pio", port) not in seen:
                seen.add(("pio", port))
                pio.append((line, uart, port))

    for line_s, uart, addr_s in re.findall(
        r"^[ \t]*(\d+):[ \t]+uart:(\S+)[ \t]+mmio:(?:0x)?([0-9A-Fa-f]+)\b",
        serial_s,
        re.M,
    ):
        line = _safe_uint(line_s, max_digits=9)
        addr = _safe_hex(addr_s, max_digits=16)
        if line is None or addr is None:
            continue
        if uart.lower() != "unknown" and addr != 0:
            serial_active_lines.add(line)
            if ("mmio", addr) not in seen:
                seen.add(("mmio", addr))
                mmio.append((line, uart, addr))

    dmesg_by_line = {}
    for line_s, kind_s, addr_s, uart in re.findall(
        r"\bttyS(\d+)[ \t]+at[ \t]+(I/O|MMIO)[ \t]+(0x[0-9a-fA-F]+)\b[^\r\n]*?\bis[ \t]+a[ \t]+([^\s,;)]+)",
        dmesg_s,
        re.I,
    ):
        line = _safe_uint(line_s, max_digits=9)
        addr = _safe_hex(addr_s, max_digits=16)
        if line is None or addr is None:
            continue
        if uart.lower() == "unknown" or addr == 0:
            dmesg_by_line.pop(line, None)
            continue
        kind = "pio" if kind_s.upper() == "I/O" else "mmio"
        dmesg_by_line[line] = (kind, uart, addr)

    for line in sorted(dmesg_by_line):
        if line in serial_active_lines:
            continue
        kind, uart, addr = dmesg_by_line[line]
        if (kind, addr) not in seen:
            seen.add((kind, addr))
            if kind == "pio":
                pio.append((line, uart, addr))
            else:
                mmio.append((line, uart, addr))

    return {"pio": pio, "mmio": mmio}


def parse_pci_serial(lspci_text=""):
    """Return list of lspci lines matching PCI Serial controller (class [0700])."""
    text = lspci_text if isinstance(lspci_text, str) else ""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if s and (re.search(r"\[0700\]", s) or re.search(r"\bSerial controller\b", s, re.I)):
            out.append(s)
    return out


def check_serial_preflight(uarts, pci_serial=()):
    """Check detected PIO/MMIO/PCI UARTs and return (warnings_list, recommendations_list)."""
    uarts_d = uarts if isinstance(uarts, dict) else {}
    pci_list = [s for s in (pci_serial or ()) if isinstance(s, str) and s]
    pio_ports = []
    for _, _, port in (uarts_d.get("pio") or ()):
        if _is_int(port) and 0 < port <= 0xFFFF and port not in pio_ports:
            pio_ports.append(port)
    mmio_addrs = []
    for _, _, addr in (uarts_d.get("mmio") or ()):
        if _is_int(addr) and addr > 0 and addr not in mmio_addrs:
            mmio_addrs.append(addr)

    has_com1 = DEFAULT_COM1_PORT in pio_ports
    alt_pio = [p for p in pio_ports if p != DEFAULT_COM1_PORT]

    if has_com1 and not alt_pio:
        return [], []

    if not has_com1 and alt_pio:
        p0 = alt_pio[0]
        ports_str = ", ".join(f"{p:#x}" for p in alt_pio)
        return (
            [
                f"COM1 (0x3f8) is absent; active PIO UART detected at non-default port(s) "
                f"{ports_str}: seL4 defaults to 0x3f8 unless overridden."
            ],
            [
                f"kernel cmdline: pass console_port={p0:#x} debug_port={p0:#x} in bootloader/GRUB config."
            ],
        )

    if has_com1 and alt_pio:
        p0 = alt_pio[0]
        ports_str = ", ".join(f"{p:#x}" for p in alt_pio)
        return (
            [
                f"Additional non-0x3f8 PIO UART(s) detected at {ports_str} alongside COM1 (0x3f8); "
                f"seL4 defaults to 0x3f8."
            ],
            [
                f"if using serial/SOL port {p0:#x} instead of 0x3f8, pass "
                f"console_port={p0:#x} debug_port={p0:#x} on the seL4 kernel cmdline."
            ],
        )

    if mmio_addrs:
        mmio_str = ", ".join(f"{a:#x}" for a in mmio_addrs)
        return (
            [
                f"COM1 (0x3f8) is absent and detected UART(s) are MMIO-only ({mmio_str}), "
                f"which seL4's x86 PIO UART driver cannot drive."
            ],
            [
                "kernel cmdline: pass console_port=0 debug_port=0 and use the UEFI GOP / VGA screen console."
            ],
        )

    if pci_list:
        warn_msg = (
            f"No active PIO UART detected (COM1 0x3f8 absent; unbound PCI serial controller(s): "
            f"{'; '.join(pci_list)})."
        )
    else:
        warn_msg = "No active UART detected (COM1 0x3f8 absent)."
    return (
        [warn_msg],
        [
            "kernel cmdline: pass console_port=0 debug_port=0 and use the UEFI GOP / VGA screen console."
        ],
    )


def decode_bits(value, table, shift=0):
    """{name: bool} for each bit in table, read from value >> shift."""
    val = value if _is_int(value) else 0
    return {name: bool((val >> (shift + bit)) & 1) for bit, (name, _) in (table or {}).items()}


def vmx_caps(pinbased, procbased, procbased2, ept_vpid):
    """Allowed-1 settings (high dword) of the VMX capability MSRs.
    Secondary controls exist only if primary procbased bit 31 may be 1."""
    pb = procbased if _is_int(procbased) else 0
    caps = decode_bits(pinbased, VMX_PINBASED_BITS, 32)
    has2 = bool((pb >> 63) & 1)
    caps.update(decode_bits(procbased2 if has2 else 0, VMX_PROCBASED2_BITS, 32))
    caps.update(decode_bits(ept_vpid if caps["ept"] else 0, EPT_VPID_BITS))
    return caps


def feature_control_vmx(value):
    """IA32_FEATURE_CONTROL -> 'enabled' | 'disabled-locked' | 'unlocked'."""
    if not _is_int(value):
        return "unknown"
    if not value & 1:
        return "unlocked"  # the kernel may still enable it
    return "enabled" if value & 0b100 else "disabled-locked"


# ------------------------------------------------------------- collectors --

def _safe_listdir(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def read(path, binary=False):
    if not path or not isinstance(path, (str, bytes, os.PathLike)):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        f = os.fdopen(fd, "rb")
        fd_owned = False
        with f:
            data = f.read()
    except OSError:
        return None
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
    return data if binary else data.decode("utf-8", errors="replace")


def run(*cmd):
    if not cmd:
        return ""
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        ).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return ""


def rdmsr(msr, cpu=0):
    if not (_is_int(msr) and _is_int(cpu)):
        return None
    if not (0 <= msr <= 0xFFFFFFFF and 0 <= cpu <= 0xFFFF):
        return None
    try:
        fd = os.open(f"/dev/cpu/{cpu}/msr", os.O_RDONLY)
        try:
            raw = os.pread(fd, 8, msr)
        finally:
            os.close(fd)
        if not isinstance(raw, (bytes, bytearray)) or len(raw) != 8:
            return None
        return struct.unpack("<Q", raw)[0]
    except (OSError, ValueError, OverflowError, struct.error):
        return None


def cpuid(leaf, subleaf=0, cpu=0):
    if not (_is_int(leaf) and _is_int(subleaf) and _is_int(cpu)):
        return None
    if not (0 <= leaf <= 0xFFFFFFFF and 0 <= subleaf <= 0xFFFFFFFF and 0 <= cpu <= 0xFFFF):
        return None
    try:
        fd = os.open(f"/dev/cpu/{cpu}/cpuid", os.O_RDONLY)
        try:
            raw = os.pread(fd, 16, (subleaf << 32) | leaf)
        finally:
            os.close(fd)
        if not isinstance(raw, (bytes, bytearray)) or len(raw) != 16:
            return None
        return struct.unpack("<4I", raw)
    except (OSError, ValueError, OverflowError, struct.error):
        return None


def cpuid_checked(leaf, subleaf=0, cpu=0, reader=None):
    """Read CPUID leaf only if supported according to max-leaf leaf 0x0 (or 0x80000000)."""
    if reader is None:
        reader = cpuid
    if not (_is_int(leaf) and _is_int(subleaf) and _is_int(cpu)):
        return None
    if not (0 <= leaf <= 0xFFFFFFFF and 0 <= subleaf <= 0xFFFFFFFF and 0 <= cpu <= 0xFFFF):
        return None
    base = 0x80000000 if leaf >= 0x80000000 else 0
    c0 = reader(base, 0, cpu)
    if (
        not isinstance(c0, (tuple, list))
        or len(c0) < 1
        or not _is_int(c0[0])
        or c0[0] < base
        or c0[0] < leaf
    ):
        return None
    if leaf == base and subleaf == 0:
        return c0
    return reader(leaf, subleaf, cpu)


def intel_freq_leaves(vendor, cpu=0, reader=None):
    """Return (cpuid_15h, cpuid_16h) for GenuineIntel when supported by max_leaf, else (None, None)."""
    if vendor != "GenuineIntel" or not _is_int(cpu) or not (0 <= cpu <= 0xFFFF):
        return None, None
    return (
        cpuid_checked(0x15, 0, cpu, reader=reader),
        cpuid_checked(0x16, 0, cpu, reader=reader),
    )


def read_sysfs_memmap(root="/sys/firmware/memmap"):
    """Read /sys/firmware/memmap/<N>/{start,end,type} fallback memory map."""
    if not isinstance(root, str) or not os.path.isdir(root):
        return []
    keyed = []
    for d in _safe_listdir(root):
        idx_num = _safe_uint(d, max_digits=12)
        if idx_num is not None and os.path.isdir(os.path.join(root, d)):
            keyed.append((idx_num, d))
    keyed.sort(key=lambda item: item[0])
    raw = []
    for _, idx in keyed:
        base = os.path.join(root, idx)
        s, e, t = read(f"{base}/start"), read(f"{base}/end"), read(f"{base}/type")
        if s and e and t:
            raw.append((s, e, t))
    return parse_sysfs_memmap(raw)


def efi_var_byte(name):
    data = read(next(iter(glob.glob(f"/sys/firmware/efi/efivars/{name}-*")), ""), binary=True)
    return data[-1] if data else None


# ------------------------------------------------------------------ report --

def main():
    if os.geteuid() != 0:
        sys.exit("run as root: sudo python3 nuc_probe.py")
    run("modprobe", "msr")
    run("modprobe", "cpuid")

    lines, warn, rec = [], [], []
    p = lines.append
    dmesg = run("dmesg")
    lspci_text = run("lspci", "-nn")
    cpu = parse_cpuinfo(read("/proc/cpuinfo") or "")

    p("== system")
    dmi = lambda k: (read(f"/sys/class/dmi/id/{k}") or "?").strip()
    p(f"product: {dmi('sys_vendor')} {dmi('product_name')} / board {dmi('board_name')}")
    p(f"firmware: {dmi('bios_vendor')} {dmi('bios_version')} ({dmi('bios_date')})")
    uefi = os.path.isdir("/sys/firmware/efi")
    sb = efi_var_byte("SecureBoot") if uefi else None
    p(f"boot mode: {'UEFI' if uefi else 'legacy BIOS'}; Secure Boot: "
      f"{'n/a' if sb is None else ('ON' if sb else 'off')}")
    if sb:
        warn.append("Secure Boot is on: the GRUB image is unsigned; disable it in firmware setup.")
    p(f"kernel: {os.uname().release}")

    p("\n== cpu")
    p(f"{cpu['name']} ({cpu['vendor']}) family {cpu['family']:#x} model {cpu['model']:#x} "
      f"stepping {cpu['stepping']}, {cpu['cpus']} logical CPUs")
    want = ["constant_tsc", "nonstop_tsc", "tsc_known_freq", "tsc_deadline_timer",
            "x2apic", "pdpe1gb", "fsgsbase", "pcid", "invpcid", "xsave", "hypervisor"]
    p("flags: " + " ".join(f"{f}={'y' if f in cpu['flags'] else 'n'}" for f in want))
    if "hypervisor" in cpu["flags"]:
        warn.append("Running under a hypervisor: TSC/firmware numbers are not bare metal.")
    if not {"constant_tsc", "nonstop_tsc"} <= cpu["flags"]:
        warn.append("TSC is not invariant: BOOTPROF microsecond values are unreliable.")
    pdpe1gb_warn = check_pdpe1gb(cpu["flags"])
    if pdpe1gb_warn:
        warn.append(pdpe1gb_warn)
    apic_base = rdmsr(MSR_APIC_BASE)
    x2apic_info = check_x2apic_status(apic_base, dmesg)
    p(f"IA32_APIC_BASE: {'unreadable' if apic_base is None else hex(apic_base)} "
      f"(EN={x2apic_info['en']}, EXTD={x2apic_info['extd']}, BIOS_x2apic={x2apic_info['bios_dmesg']})")
    if x2apic_info["warning"]:
        warn.append(x2apic_info["warning"])

    p("\n== TSC frequency")
    path = sel4_tsc_path(cpu)
    p(f"seL4 tsc_init path: {'MSR_PLATFORM_INFO' if path == 'msr' else 'PIT calibration (~100 ms)'}")
    pinfo = rdmsr(MSR_PLATFORM_INFO)
    pinfo_mhz = platform_info_mhz(pinfo, cpu["model"]) if pinfo is not None else None
    p(f"MSR_PLATFORM_INFO: {'unreadable' if pinfo is None else hex(pinfo)} -> {pinfo_mhz} MHz")
    c15, c16 = intel_freq_leaves(cpu["vendor"])
    c15_hz = cpuid15_tsc_hz(*c15[:3], cpu["model"], cpu["vendor"]) if (c15 and len(c15) >= 3) else None
    p(f"CPUID.15H: {(c15 and len(c15) >= 3) and tuple(hex(v) for v in c15[:3])} -> "
      f"{c15_hz / 1e6 if c15_hz else None} MHz")
    p(f"CPUID.16H base: {c16[0] if (c16 and len(c16) >= 1) else None} MHz")
    linux_mhz = parse_dmesg_tsc_mhz(dmesg)
    p(f"Linux TSC calibration: {linux_mhz} MHz")
    best_hz = recommend_tsc_hz(c15_hz, linux_mhz, pinfo_mhz)
    apic_hz = apic_timer_hz(cpu, c15)
    p(f"APIC timer: {apic_hz / 1e6 if apic_hz else 'unknown'} MHz")
    build_cmd = format_build_cmd(best_hz, apic_hz, x2apic=x2apic_info["needs_x2apic"])
    if build_cmd:
        rec.append(build_cmd)
    if path == "pit":
        rec.append("without --tsc-hz, seL4 spends ~100 ms calibrating the TSC against the PIT.")
    rec.append("without --apic-hz, seL4 spends 50-100 ms measuring the APIC timer against the PIT"
               + ("." if apic_hz else " (frequency unknown here: read apic_khz from the first boot)."))

    p("\n== time before the Linux kernel (validates BOOTPROF entry_us)")
    adj = rdmsr(MSR_TSC_ADJUST) if "tsc_adjust" in cpu["flags"] else None
    p(f"IA32_TSC_ADJUST: {adj if adj is not None else 'n/a'}")
    if adj:
        warn.append("IA32_TSC_ADJUST != 0: firmware moved the TSC; entry_us is not time since reset.")
    tsc, uptime = rdmsr(MSR_TSC), read("/proc/uptime")
    if tsc is not None and uptime and best_hz:
        try:
            up_s = float(uptime.split()[0])
        except (IndexError, ValueError):
            up_s = None
        if up_s is not None and math.isfinite(up_s) and up_s >= 0.0:
            pre = tsc / best_hz - up_s
            p(f"TSC/f - uptime = {pre:.3f} s  (firmware + boot loader, if TSC counts from reset)")
    fpdt = "/sys/firmware/acpi/fpdt/boot"
    if os.path.isdir(fpdt):
        for f in sorted(_safe_listdir(fpdt)):
            raw_fpdt = read(f"{fpdt}/{f}")
            if raw_fpdt is not None:
                p(f"FPDT {f}: {raw_fpdt.strip()}")
    sa = run("systemd-analyze", "time").strip().splitlines()
    if sa:
        p(f"systemd-analyze: {sa[0]}")

    p("\n== display")
    fb = parse_efifb(dmesg)
    if not fb:  # simpledrm (Ubuntu 24.04+): address from iomem, mode from fb0
        g = lambda k: (read(f"/sys/class/graphics/fb0/{k}") or "").strip()
        fb = parse_fb0(g("name"), g("virtual_size"), g("bits_per_pixel"), g("stride"))
        addr = parse_iomem_bootfb(read("/proc/iomem") or "")
        if fb is not None and addr is not None:
            fb["addr"] = addr
    p(f"boot framebuffer: {fb and {k: (hex(v) if k == 'addr' else v) for k, v in fb.items()}}")
    if fb and {"addr", "width", "height", "pitch"} <= fb.keys():
        scale, cols, rows = console_geometry(fb["width"], fb["height"])
        p(f"BOOTPROF console: {scale}x font -> {cols}x{rows} cells")
        if fb["addr"] + fb["pitch"] * fb["height"] > PADDR_TOP:
            warn.append(f"framebuffer {fb['addr']:#x} is beyond seL4's kernel window; no screen output.")
        if fb.get("bpp") not in (24, 32):
            warn.append(f"framebuffer bpp={fb.get('bpp')}: the console only draws 24/32 bpp.")
        mt = mtrr_type_at(read("/proc/mtrr") or "", fb["addr"])
        p(f"MTRR type at framebuffer: {mt or 'default'}")
    elif uefi:
        warn.append("boot framebuffer not found (GPU driver took over); reboot the live USB "
                    "with 'nomodeset' on the kernel command line and rerun.")
    for l in lspci_text.splitlines():
        if re.search(r"VGA|3D|Display", l):
            p(f"gpu: {l}")

    p("\n== virtualization (microVM host)")
    if "vmx" in cpu["flags"] or rdmsr(MSR_FEATURE_CONTROL) is not None and cpu["vendor"] == "GenuineIntel":
        fc = rdmsr(MSR_FEATURE_CONTROL)
        state = feature_control_vmx(fc) if fc is not None else "unknown"
        p(f"VT-x in firmware: {state}")
        if state == "disabled-locked":
            warn.append("VT-x is disabled in firmware setup; enable Intel Virtualization Technology.")
        regs = [rdmsr(m) for m in (MSR_VMX_PINBASED, MSR_VMX_PROCBASED, MSR_VMX_PROCBASED2, MSR_VMX_EPT_VPID)]
        if None not in regs[:2]:
            caps = vmx_caps(*(r or 0 for r in regs))
            why = {n: w for t in (VMX_PINBASED_BITS, VMX_PROCBASED2_BITS, EPT_VPID_BITS) for n, w in t.values()}
            for n, ok in caps.items():
                p(f"  {'+' if ok else '-'} {n:22} {why[n]}")
            if not caps["ept"] or not caps["unrestricted_guest"]:
                warn.append("missing EPT or unrestricted guest: not a usable microVM host.")
        else:
            p("VMX capability MSRs unreadable")
    elif "svm" in cpu["flags"]:
        p("AMD SVM: " + " ".join(f"{f}={'y' if f in cpu['flags'] else 'n'}"
                                 for f in ("npt", "avic", "vgif", "vmcb_clean", "flushbyasid", "tsc_scale")))
    else:
        warn.append("no VMX/SVM visible: VT-x disabled in firmware, or running nested.")
    p(f"/dev/kvm: {'present' if os.path.exists('/dev/kvm') else 'absent'}")
    kp = "/sys/module/kvm_intel/parameters"
    if os.path.isdir(kp):
        p("kvm_intel: " + " ".join(f"{k}={(read(f'{kp}/{k}') or '?').strip()}"
                                   for k in ("ept", "unrestricted_guest", "vpid", "enable_apicv",
                                             "pml", "enable_shadow_vmcs", "nested")
                                   if os.path.exists(f"{kp}/{k}")))
    iommus = sorted(glob.glob("/sys/class/iommu/*/intel-iommu"))
    if iommus:
        for d in iommus:
            cap = _safe_hex(read(f"{d}/cap") or "", max_digits=16, default=0)
            ecap = _safe_hex(read(f"{d}/ecap") or "", max_digits=16, default=0)
            bits = {**decode_bits(cap, VTD_CAP_BITS), **decode_bits(ecap, VTD_ECAP_BITS)}
            d_parts = d.split("/")
            iommu_name = d_parts[4] if len(d_parts) > 4 else os.path.basename(d)
            p(f"VT-d {iommu_name}: " + " ".join(f"{k}={'y' if v else 'n'}" for k, v in bits.items()))
    else:
        p("VT-d: no active IOMMU (DMAR table present: "
          f"{os.path.exists('/sys/firmware/acpi/tables/DMAR')}; boot Linux with intel_iommu=on to inspect)")
    sriov = [(os.path.basename(os.path.dirname(f)), (read(f) or "0").strip())
             for f in glob.glob("/sys/bus/pci/devices/*/sriov_totalvfs")]
    p(f"SR-IOV devices: {sriov or 'none (microVM I/O will be virtio)'}")
    if os.path.exists("/dev/kvm"):
        rec.append("KVM baseline: sudo python3 baremetal/tools/kvm_bench.py --runs 20")

    p("\n== serial / ACPI / memory")
    serial_text = read("/proc/tty/driver/serial") or ""
    uarts = parse_serial(serial_text)
    all_uarts = parse_uarts(serial_text, dmesg)
    pci_serial = parse_pci_serial(lspci_text)
    pio_summary = {line: (u, hex(port)) for line, u, port in all_uarts["pio"]}
    p(f"UARTs: {pio_summary or ({k: (u, hex(port)) for k, (u, port) in uarts.items()}) or 'none detected'}")
    if all_uarts["mmio"]:
        p("MMIO UARTs: " + ", ".join(f"ttyS{line} ({u} @ {addr:#x})" for line, u, addr in all_uarts["mmio"]))
    for s in pci_serial:
        p(f"PCI serial: {s}")
    if any(port == DEFAULT_COM1_PORT for _, _, port in all_uarts["pio"]):
        p("COM1 (0x3F8) present: seL4's serial output will appear there.")
    serial_warns, serial_recs = check_serial_preflight(all_uarts, pci_serial)
    warn.extend(serial_warns)
    rec.extend(serial_recs)

    tables = (
        sorted(_safe_listdir("/sys/firmware/acpi/tables"))
        if os.path.isdir("/sys/firmware/acpi/tables")
        else []
    )
    p(f"ACPI tables: {' '.join(t for t in tables if t.isupper() or t[:4].isupper())}")
    if "DMAR" in tables:
        p("DMAR present (VT-d); the image builds with KernelIOMMU=OFF.")
    systab = (read("/sys/firmware/efi/systab") or "") if uefi else ""
    acpi_addrs = parse_acpi_tables(dmesg, systab)
    crit_acpi, noncrit_acpi, acpi_warns = check_high_acpi_tables(acpi_addrs)
    if crit_acpi or noncrit_acpi:
        high_str = ", ".join(f"{sig}@{addr:#x}" for sig, addr in crit_acpi + noncrit_acpi)
        p(f"ACPI tables >= 4 GiB: {high_str}")
    elif acpi_addrs:
        p(f"ACPI table addresses: {len(acpi_addrs)} parsed, all < 4 GiB (max {max(a for _, a in acpi_addrs):#x})")
    warn.extend(acpi_warns)

    e820 = parse_e820(dmesg)
    mem_src = "dmesg"
    if not e820:
        e820 = read_sysfs_memmap()
        if e820:
            mem_src = "sysfs"
    ok = region_usable(e820, *SEL4_LOAD_REGION)
    p(f"e820 usable over [{SEL4_LOAD_REGION[0]:#x}, {SEL4_LOAD_REGION[1]:#x}): {ok}")
    if e820 and not ok:
        warn.append("low memory where seL4 loads its kernel/root task is not all usable RAM.")
    if e820:
        high_usable, mem_warns = check_high_mem_regions(e820)
        p(f"usable RAM regions > 1 MiB: {high_usable} (source: {mem_src}, "
          f"upstream limit {SEL4_MAX_FREEMEM_UPSTREAM}, patched {SEL4_MAX_FREEMEM_PATCHED})")
        warn.extend(mem_warns)
    for s, e, t in e820:
        if s < SEL4_LOAD_REGION[1]:
            p(f"  {s:#011x}-{e:#011x} {t}")

    p("\n== warnings")
    lines += [f"! {w}" for w in warn] or ["(none)"]
    p("\n== recommendations")
    lines += [f"- {r}" for r in rec] or ["(none)"]

    report = "\n".join(lines) + "\n"
    try:
        sys.stdout.write(report)
    except UnicodeEncodeError:
        sys.stdout.buffer.write(report.encode("utf-8", errors="replace"))
    with open("sel4-probe.txt", "w", encoding="utf-8", errors="replace") as f:
        f.write(report)
    print("\nwrote ./sel4-probe.txt")


if __name__ == "__main__":
    main()
