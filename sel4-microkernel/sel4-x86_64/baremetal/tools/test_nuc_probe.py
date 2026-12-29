#!/usr/bin/env python3
"""Unit tests for nuc_probe.py parsers: python3 -I baremetal/tools/test_nuc_probe.py"""
import io
import os
import signal
import struct
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nuc_probe as np  # noqa: E402

CPUINFO_NUC9 = """processor\t: 0
vendor_id\t: GenuineIntel
cpu family\t: 6
model\t\t: 158
model name\t: Intel(R) Core(TM) i9-9980HK CPU @ 2.40GHz
stepping\t: 13
flags\t\t: fpu tsc constant_tsc nonstop_tsc tsc_adjust x2apic

processor\t: 1
vendor_id\t: GenuineIntel
"""

DMESG = """[    0.000000] BIOS-e820: [mem 0x0000000000000000-0x000000000009efff] usable
[    0.000000] BIOS-e820: [mem 0x000000000009f000-0x00000000000fffff] reserved
[    0.000000] BIOS-e820: [mem 0x0000000000100000-0x000000003fffffff] usable
[    0.000000] BIOS-e820: [mem 0x0000000040000000-0x00000000403fffff] reserved
[    0.000000] tsc: Detected 2400.000 MHz processor
[    0.512000] efifb: framebuffer at 0x4000000000, using 8100k, total 8100k
[    0.512001] efifb: mode is 1920x1080x32, linelength=7680, pages=1
[    2.100000] clocksource: tsc: mask: 0xffffffffffffffff
[    2.200000] tsc: Refined TSC clocksource calibration: 2399.998 MHz
"""


class Cpu(unittest.TestCase):
    def test_cpuinfo(self):
        c = np.parse_cpuinfo(CPUINFO_NUC9)
        self.assertEqual((c["family"], c["model"], c["stepping"]), (6, 0x9E, 13))
        self.assertIn("nonstop_tsc", c["flags"])
        self.assertEqual(c["cpus"], 2)

    def test_sel4_path(self):
        c = np.parse_cpuinfo(CPUINFO_NUC9)
        self.assertEqual(np.sel4_tsc_path(c), "pit")  # Coffee Lake not in seL4's list
        self.assertEqual(np.sel4_tsc_path({**c, "model": 0x5E}), "msr")
        self.assertEqual(np.sel4_tsc_path({**c, "model": 0x5E, "vendor": "AuthenticAMD"}), "pit")
        self.assertEqual(np.sel4_tsc_path({**c, "model": 0x5E, "family": 0xF}), "pit")

    def test_platform_info(self):
        self.assertEqual(np.platform_info_mhz(0x1800, 0x9E), 2400)
        self.assertEqual(np.platform_info_mhz(0x1500, 0x1E), 2799)  # Nehalem 133.33 MHz bus
        self.assertIsNone(np.platform_info_mhz(0, 0x9E))

    def test_apic_timer_hz(self):
        c = np.parse_cpuinfo(CPUINFO_NUC9)
        self.assertEqual(np.apic_timer_hz(c, (2, 200, 0, 0)), 24_000_000)        # table
        self.assertEqual(np.apic_timer_hz(c, (2, 200, 38_400_000, 0)), 38_400_000)  # ECX wins
        self.assertEqual(np.apic_timer_hz({**c, "flags": c["flags"] | {"hypervisor"}}, None), 1_000_000_000)
        self.assertIsNone(np.apic_timer_hz({**c, "model": 0x01}, (0, 0, 0, 0)))
        self.assertIsNone(np.apic_timer_hz({**c, "vendor": "AuthenticAMD"}, (2, 200, 0, 0)))

    def test_cpuid15(self):
        # Coffee Lake reports ECX=0: crystal comes from the model table.
        self.assertEqual(np.cpuid15_tsc_hz(2, 200, 0, 0x9E), 2_400_000_000)
        self.assertEqual(np.cpuid15_tsc_hz(2, 200, 25_000_000, 0x9E), 2_500_000_000)
        self.assertIsNone(np.cpuid15_tsc_hz(2, 200, 0, 0x01))  # unknown crystal
        self.assertIsNone(np.cpuid15_tsc_hz(0, 0, 0, 0x9E))


class Dmesg(unittest.TestCase):
    def test_tsc_prefers_refined(self):
        self.assertEqual(np.parse_dmesg_tsc_mhz(DMESG), 2399.998)
        self.assertEqual(np.parse_dmesg_tsc_mhz("tsc: Detected 2400.000 MHz processor"), 2400.0)
        self.assertIsNone(np.parse_dmesg_tsc_mhz(""))

    def test_efifb(self):
        self.assertEqual(np.parse_efifb(DMESG), {"addr": 0x4000000000, "width": 1920,
                                                 "height": 1080, "bpp": 32, "pitch": 7680})
        self.assertIsNone(np.parse_efifb(""))

    def test_e820_and_usable(self):
        r = np.parse_e820(DMESG)
        self.assertEqual(r[2], (0x100000, 0x40000000, "usable"))
        self.assertTrue(np.region_usable(r, 0x100000, 0x1000000))
        self.assertFalse(np.region_usable(r, 0x9F000, 0x200000))      # starts in reserved
        self.assertFalse(np.region_usable(r, 0x3FF00000, 0x40100000))  # runs into reserved
        self.assertFalse(np.region_usable([], 0x100000, 0x200000))

    def test_usable_across_adjacent_ranges(self):
        r = [(0x100000, 0x800000, "usable"), (0x800000, 0x2000000, "usable")]
        self.assertTrue(np.region_usable(r, 0x100000, 0x1000000))
        gap = [(0x100000, 0x800000, "usable"), (0x801000, 0x2000000, "usable")]
        self.assertFalse(np.region_usable(gap, 0x100000, 0x1000000))


class Simpledrm(unittest.TestCase):
    def test_iomem_bootfb(self):
        iomem = ("00100000-3fffffff : System RAM\n"
                 "4000000000-400fffffff : 0000:00:02.0\n"
                 "  4000000000-40007e8fff : BOOTFB\n")
        self.assertEqual(np.parse_iomem_bootfb(iomem), 0x4000000000)
        self.assertEqual(np.parse_iomem_bootfb("  80000000-807fffff : efifb\n"), 0x80000000)
        self.assertIsNone(np.parse_iomem_bootfb("00100000-3fffffff : System RAM\n"))

    def test_fb0(self):
        self.assertEqual(np.parse_fb0("simpledrmdrmfb", "1920,1080", "32", "7680"),
                         {"width": 1920, "height": 1080, "bpp": 32, "pitch": 7680})
        self.assertIsNotNone(np.parse_fb0("EFI VGA", "1280,800", "32", "5120"))
        self.assertIsNone(np.parse_fb0("i915drmfb", "1920,1080", "32", "7680"))
        self.assertIsNone(np.parse_fb0("", "", "", ""))


class Virtualization(unittest.TestCase):
    @staticmethod
    def allowed1(*bits):
        return sum(1 << (32 + b) for b in bits)

    def test_vmx_caps_coffee_lake_like(self):
        proc = self.allowed1(31)                       # secondary controls available
        proc2 = self.allowed1(1, 5, 7, 14, 17, 25)     # no APICv
        ept = (1 << 6) | (1 << 16) | (1 << 17) | (1 << 21) | (1 << 32)
        c = np.vmx_caps(0, proc, proc2, ept)
        self.assertTrue(c["ept"] and c["vpid"] and c["unrestricted_guest"] and c["pml"])
        self.assertFalse(c["apic_register_virt"] or c["virtual_intr_delivery"] or c["posted_interrupts"])
        self.assertTrue(c["ept_1g"] and c["ept_ad"] and c["invvpid"])

    def test_low_dword_ignored(self):
        # Allowed-0 settings (low dword) must not be read as capabilities.
        c = np.vmx_caps(1 << 7, self.allowed1(31), (1 << 1), 0)
        self.assertFalse(c["posted_interrupts"] or c["ept"])

    def test_no_secondary_controls(self):
        c = np.vmx_caps(0, 0, self.allowed1(1, 5), (1 << 17))
        self.assertFalse(c["ept"] or c["vpid"] or c["ept_1g"])  # also gates EPT caps

    def test_feature_control(self):
        self.assertEqual(np.feature_control_vmx(0b101), "enabled")
        self.assertEqual(np.feature_control_vmx(0b001), "disabled-locked")
        self.assertEqual(np.feature_control_vmx(0b000), "unlocked")

    def test_vtd_bits(self):
        self.assertEqual(np.decode_bits(1 << 59, np.VTD_CAP_BITS), {"posted_interrupts": True})
        self.assertEqual(np.decode_bits(1 << 3, np.VTD_ECAP_BITS),
                         {"interrupt_remapping": True, "pass_through": False})


class Misc(unittest.TestCase):
    def test_console_geometry_matches_kernel(self):
        self.assertEqual(np.console_geometry(1280, 800), (2, 80, 50))
        self.assertEqual(np.console_geometry(1920, 1080), (3, 80, 45))
        self.assertEqual(np.console_geometry(3840, 2160), (4, 120, 67))
        self.assertEqual(np.console_geometry(640, 480), (1, 80, 60))

    def test_mtrr(self):
        t = ("reg00: base=0x000000000 (    0MB), size= 2048MB, count=1: write-back\n"
             "reg01: base=0x080000000 ( 2048MB), size=  256MB, count=1: write-combining\n"
             "reg02: base=0x080000000 ( 2048MB), size=   16MB, count=1: uncachable\n")
        self.assertEqual(np.mtrr_type_at(t, 0x1000), "write-back")
        self.assertEqual(np.mtrr_type_at(t, 0x80000000), "uncachable")  # UC wins
        self.assertEqual(np.mtrr_type_at(t, 0x81000000), "write-combining")
        self.assertIsNone(np.mtrr_type_at(t, 0x4000000000))

    def test_serial(self):
        t = ("serinfo:1.0 driver revision:\n"
             "0: uart:16550A port:000003F8 irq:4 tx:0 rx:0\n"
             "1: uart:unknown port:000002F8 irq:3\n")
        self.assertEqual(np.parse_serial(t), {0: ("16550A", 0x3F8)})

    def test_paddr_top(self):
        self.assertEqual(np.PADDR_TOP, 0x7F80000000)


class CpuidAndCrystal(unittest.TestCase):
    def test_xeon_0x55_crystal_and_apic(self):
        self.assertEqual(np.CRYSTAL_HZ[0x55], 25_000_000)
        self.assertEqual(np.cpuid15_tsc_hz(2, 240, 0, 0x55), 3_000_000_000)
        xeon = {
            "vendor": "GenuineIntel",
            "family": 6,
            "model": 0x55,
            "flags": {"tsc", "constant_tsc", "nonstop_tsc", "pdpe1gb"},
        }
        self.assertEqual(np.apic_timer_hz(xeon, (2, 240, 0, 0)), 25_000_000)

    def test_cpuid_checked_haswell_high_leaf_fallback(self):
        calls = []

        def haswell_reader(leaf, subleaf=0, cpu=0):
            calls.append((leaf, subleaf, cpu))
            if leaf == 0:
                return (0x14, 0x756E6547, 0x6C65746E, 0x49656E69)
            # Hardware fallback: leaf > max_leaf returns leaf 0x14 contents!
            return (1, 0x0F, 0x07, 0)

        self.assertEqual(np.cpuid_checked(0x14, reader=haswell_reader), (1, 0x0F, 0x07, 0))
        calls.clear()
        self.assertIsNone(np.cpuid_checked(0x15, reader=haswell_reader))
        self.assertIsNone(np.cpuid_checked(0x16, reader=haswell_reader))
        self.assertEqual(calls, [(0, 0, 0), (0, 0, 0)])
        self.assertEqual(np.intel_freq_leaves("GenuineIntel", reader=haswell_reader), (None, None))

    def test_cpuid_checked_max_leaf_0x15_and_extended(self):
        table = {
            (0, 0): (0x15, 1, 2, 3),
            (0x15, 0): (2, 200, 24_000_000, 0),
            (0x16, 0): (9999, 9999, 100, 0),  # must not be read when max_leaf == 0x15
            (0x80000000, 0): (0x80000008, 0, 0, 0),
            (0x80000001, 0): (0, 0, 0, 1 << 26),
        }
        seen = []

        def reader(leaf, subleaf=0, cpu=0):
            seen.append(leaf)
            return table.get((leaf, subleaf))

        c15, c16 = np.intel_freq_leaves("GenuineIntel", reader=reader)
        self.assertEqual(c15, (2, 200, 24_000_000, 0))
        self.assertIsNone(c16)
        self.assertNotIn(0x16, seen)
        self.assertEqual(np.cpuid_checked(0x80000001, reader=reader), (0, 0, 0, 1 << 26))
        self.assertIsNone(np.cpuid_checked(0x8000001F, reader=reader))
        self.assertIsNone(np.cpuid_checked(-1, reader=reader))
        self.assertIsNone(np.cpuid_checked(0x15, reader=lambda *a: None))

    def test_amd_epyc_vendor_guard_even_with_high_leaf_and_colliding_model(self):
        calls = []

        def epyc_low_reader(leaf, subleaf=0, cpu=0):
            calls.append(leaf)
            return (0x10, 0, 0, 0) if leaf == 0 else (0, 0, 0, 0)

        def epyc_high_reader(leaf, subleaf=0, cpu=0):
            calls.append(leaf)
            return (0x16, 0, 0, 0) if leaf == 0 else (2, 240, 0, 0)

        self.assertEqual(np.intel_freq_leaves("AuthenticAMD", reader=epyc_low_reader), (None, None))
        self.assertEqual(np.intel_freq_leaves("AuthenticAMD", reader=epyc_high_reader), (None, None))
        self.assertEqual(calls, [])
        self.assertIsNone(np.cpuid_checked(0x15, reader=epyc_low_reader))
        self.assertIsNone(np.cpuid15_tsc_hz(2, 240, 0, 0x55, vendor="AuthenticAMD"))
        self.assertIsNone(np.cpuid15_tsc_hz(2, 200, 24_000_000, 0x9E, vendor="AuthenticAMD"))


class TscRecommendationAndBuildCmd(unittest.TestCase):
    def test_prefers_exact_c15_over_jittery_dmesg(self):
        self.assertEqual(np.recommend_tsc_hz(2_400_000_000, 2399.998, 2400), 2_400_000_000)

    def test_rounds_non_1mhz_multiple_c15(self):
        c15_hz = np.cpuid15_tsc_hz(3, 335, 0, 0x55)  # 2_791_666_666 Hz (~2791.667 MHz)
        self.assertEqual(c15_hz, 2_791_666_666)
        rec = np.recommend_tsc_hz(c15_hz, None, None)
        self.assertEqual(rec, 2_792_000_000)
        self.assertEqual(rec // 1_000_000, 2792)

    def test_rounds_linux_dmesg_without_sel4_truncation(self):
        self.assertEqual(np.parse_dmesg_tsc_mhz(DMESG), 2399.998)
        self.assertEqual(np.recommend_tsc_hz(None, 2399.998, 2300), 2_400_000_000)
        self.assertEqual(np.recommend_tsc_hz(None, 2400.002, None), 2_400_000_000)

    def test_falls_back_to_platform_info_and_handles_invalid(self):
        self.assertEqual(np.recommend_tsc_hz(None, None, 2400), 2_400_000_000)
        self.assertEqual(np.recommend_tsc_hz(None, None, 2799), 2_799_000_000)
        self.assertEqual(np.recommend_tsc_hz(400_000, 2399.998, None), 2_400_000_000)
        self.assertIsNone(np.recommend_tsc_hz(0, 0.2, -5))
        self.assertIsNone(np.recommend_tsc_hz(None, None, None))

    def test_format_build_cmd(self):
        self.assertEqual(
            np.format_build_cmd(2_400_000_000, 24_000_000, False),
            "scripts/build-baremetal.sh --tsc-hz 2400000000 --apic-hz 24000000",
        )
        self.assertEqual(
            np.format_build_cmd(3_000_000_000, 25_000_000, True),
            "scripts/build-baremetal.sh --tsc-hz 3000000000 --apic-hz 25000000 --x2apic",
        )
        self.assertEqual(
            np.format_build_cmd(2_400_000_000, None, True),
            "scripts/build-baremetal.sh --tsc-hz 2400000000 --x2apic",
        )
        self.assertEqual(
            np.format_build_cmd(None, None, True),
            "scripts/build-baremetal.sh --x2apic",
        )
        self.assertIsNone(np.format_build_cmd(None, None, False))

    def test_recommend_tsc_hz_rejects_bool_and_non_finite_floats(self):
        self.assertIsNone(np.recommend_tsc_hz(True, False, True))
        self.assertEqual(np.recommend_tsc_hz(False, True, 2400), 2_400_000_000)
        self.assertIsNone(
            np.recommend_tsc_hz(float("nan"), float("inf"), float("-inf"))
        )
        self.assertEqual(
            np.recommend_tsc_hz(float("nan"), 2399.998, None), 2_400_000_000
        )
        self.assertEqual(
            np.recommend_tsc_hz(float("inf"), None, 2400), 2_400_000_000
        )
        self.assertEqual(np.recommend_tsc_hz(10**400, None, None), 10**400)


class PreflightChecks(unittest.TestCase):
    def test_x2apic_extd_and_bios_vs_os_dmesg(self):
        st = np.check_x2apic_status(0xFEE00D00, "")
        self.assertTrue(st["en"] and st["extd"] and st["bsp"] and st["needs_x2apic"])
        self.assertIn("--x2apic", st["warning"])

        clean = np.check_x2apic_status(0xFEE00900, "")
        self.assertTrue(clean["en"] and clean["bsp"])
        self.assertFalse(clean["extd"] or clean["needs_x2apic"])
        self.assertIsNone(clean["warning"])

        bios = np.check_x2apic_status(None, "[    0.010000] x2apic: enabled by BIOS, switching to x2apic ops")
        self.assertTrue(bios["bios_dmesg"] and bios["needs_x2apic"])
        self.assertIn("--x2apic", bios["warning"])

        bios_old = np.check_x2apic_status(0xFEE00900, "x2apic enabled by BIOS, ignoring nox2apic")
        self.assertTrue(bios_old["bios_dmesg"] and bios_old["needs_x2apic"])

        os_only_dmesg = (
            "[    0.100000] Enabled x2apic\n"
            "[    0.101000] APIC: Switched APIC routing to: physical x2apic\n"
        )
        for msr_val in (None, 0xFEE00900):
            os_sw = np.check_x2apic_status(msr_val, os_only_dmesg)
            self.assertTrue(os_sw["os_switched_dmesg"])
            self.assertFalse(os_sw["bios_dmesg"] or os_sw["needs_x2apic"])
            self.assertIsNone(os_sw["warning"])

    def test_x2apic_rejects_negated_and_cross_clause_bios_and_detects_linux68(self):
        negated_cases = [
            "[    0.010000] x2apic: not enabled by BIOS",
            "[    0.000000] Command line: BOOT_IMAGE=/vmlinuz x2apic_phys sgx=1 ... SGX feature enabled by BIOS",
            "[    0.000000] Command line: BOOT_IMAGE=/vmlinuz x2apic\n[    0.001000] SGX: enabled by BIOS",
        ]
        for msg in negated_cases:
            for msr_val in (None, 0xFEE00900):
                st = np.check_x2apic_status(msr_val, msg)
                self.assertFalse(st["bios_dmesg"], msg=f"false bios_dmesg on {msg!r}")
                self.assertFalse(st["needs_x2apic"], msg=f"false needs_x2apic on {msg!r}")
                self.assertIsNone(st["warning"])

        for msr_val in (None, 0xFEE00900):
            st68 = np.check_x2apic_status(msr_val, "[    1.569868] x2apic enabled\n")
            self.assertTrue(st68["os_switched_dmesg"])
            self.assertFalse(st68["bios_dmesg"])
            self.assertFalse(st68["needs_x2apic"])
            self.assertIsNone(st68["warning"])

        bios_no_colon = np.check_x2apic_status(
            0xFEE00900, "[    0.010000] x2apic enabled by BIOS, ignoring nox2apic\n"
        )
        self.assertTrue(bios_no_colon["bios_dmesg"])
        self.assertFalse(bios_no_colon["os_switched_dmesg"])
        self.assertTrue(bios_no_colon["needs_x2apic"])

    def test_e820_uppercase_and_mutation_lines_ignored(self):
        dmesg = (
            "[ 0.000] BIOS-e820: [mem 0x0000000000100000-0x000000003FFFFFFF] usable\n"
            "[ 0.001] e820: update [mem 0x00000000-0x00000fff] usable ==> reserved\n"
            "[ 0.002] e820: remove [mem 0x000a0000-0x000fffff] usable\n"
            "[ 0.003] efi: [mem 0x0000000100000000-0x000000017FFFFFFF] usable\n"
        )
        self.assertEqual(
            np.parse_e820(dmesg),
            [(0x100000, 0x40000000, "usable"), (0x100000000, 0x180000000, "usable")],
        )

    def test_sysfs_memmap_inclusive_end_and_numeric_directory_ordering(self):
        parsed = np.parse_sysfs_memmap([
            ("0x0\n", "0x9ffff\n", "System RAM\n"),
            ("0x100000\n", "0x7fffff\n", "System RAM\n"),
            ("0x800000\n", "0x1ffffff\n", "System RAM\n"),
            ("0xe8000000\n", "0xf7ffffff\n", "Reserved\n"),
        ])
        self.assertEqual(parsed[0], (0x0, 0xA0000, "usable"))
        self.assertEqual(parsed[3], (0xE8000000, 0xF8000000, "reserved"))
        self.assertTrue(np.region_usable(parsed, 0x100000, 0x1000000))

        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, "not_a_number"))
            for i in range(12):
                d = os.path.join(tmp, str(i))
                os.mkdir(d)
                base = 0x100000 + i * 0x200000
                for name, val in (("start", f"{base:#x}\n"),
                                  ("end", f"{base + 0xFFFFF:#x}\n"),
                                  ("type", "System RAM\n")):
                    with open(os.path.join(d, name), "w") as f:
                        f.write(val)
            got = np.read_sysfs_memmap(tmp)
            self.assertEqual(len(got), 12)
            self.assertEqual(got[2], (0x100000 + 2 * 0x200000, 0x100000 + 2 * 0x200000 + 0x100000, "usable"))
            self.assertEqual(got[10], (0x100000 + 10 * 0x200000, 0x100000 + 10 * 0x200000 + 0x100000, "usable"))

    def test_sysfs_memmap_malformed_entries_unicode_dirs_and_permission_error(self):
        cleaned = np.parse_sysfs_memmap([
            ("   \n", "0x1fffff\n", "System RAM\n"),
            ("0x100000\n", " \t\n", "System RAM\n"),
            ("0x300000\n", "0x3fffff\n", "   \n"),
            ("corrupt\n", "0x1fffff\n", "System RAM\n"),
            ("0x100000\n", "0xZZZZ\n", "System RAM\n"),
            ("-0x1000\n", "0x200000\n", "System RAM\n"),
            ("0x200000\n", "0x100000\n", "System RAM\n"),
            (None, "0x1000", "System RAM"),
            (123, 456, "System RAM"),
            ("0x1000", "0x1000", "System RAM"),
            ("0x100000\n", "0x1fffff\n", "System RAM\n"),
        ])
        self.assertEqual(
            cleaned,
            [(0x1000, 0x1001, "usable"), (0x100000, 0x200000, "usable")],
        )

        with tempfile.TemporaryDirectory() as tmp:
            # Non-ASCII Unicode digits ("\u00b2" == '²', "\uff11" == '１') and regular file "3"
            os.mkdir(os.path.join(tmp, "\u00b2"))
            os.mkdir(os.path.join(tmp, "\uff11"))
            with open(os.path.join(tmp, "3"), "w") as f:
                f.write("regular file named with ASCII digit\n")

            # Dir 0: whitespace-only start
            os.mkdir(os.path.join(tmp, "0"))
            with open(os.path.join(tmp, "0", "start"), "w") as f:
                f.write("   \n")
            with open(os.path.join(tmp, "0", "end"), "w") as f:
                f.write("0x1fffff\n")
            with open(os.path.join(tmp, "0", "type"), "w") as f:
                f.write("System RAM\n")

            # Dir 1: corrupt hex and non-UTF-8 bytes
            os.mkdir(os.path.join(tmp, "1"))
            with open(os.path.join(tmp, "1", "start"), "wb") as f:
                f.write(b"\xff\xfe0xZZZZ\n")
            with open(os.path.join(tmp, "1", "end"), "w") as f:
                f.write("0x2fffff\n")
            with open(os.path.join(tmp, "1", "type"), "w") as f:
                f.write("System RAM\n")

            # Dir 4: valid System RAM entry
            os.mkdir(os.path.join(tmp, "4"))
            with open(os.path.join(tmp, "4", "start"), "w") as f:
                f.write("0x100000\n")
            with open(os.path.join(tmp, "4", "end"), "w") as f:
                f.write("0x1fffff\n")
            with open(os.path.join(tmp, "4", "type"), "w") as f:
                f.write("System RAM\n")

            self.assertEqual(
                np.read_sysfs_memmap(tmp),
                [(0x100000, 0x200000, "usable")],
            )

            with mock.patch("os.listdir", side_effect=PermissionError("denied")):
                self.assertEqual(np.read_sysfs_memmap(tmp), [])

    def test_high_mem_region_boundaries_16_17_64_65(self):
        base_regions = [
            (0x0, 0x9F000, "usable"),          # < 1 MiB -> ignored
            (0x9F000, 0x100000, "usable"),     # ends at 1 MiB -> ignored
            (0xE0000000, 0xF0000000, "reserved"),
        ]
        self.assertEqual(np.count_high_usable_regions(base_regions), 0)
        # Region straddling 1 MiB counts as 1 high region
        self.assertEqual(np.count_high_usable_regions([(0x0, 0x200000, "usable")]), 1)

        mk = lambda n: base_regions + [
            (0x100000 + i * 0x200000, 0x100000 + i * 0x200000 + 0x100000, "usable")
            for i in range(n)
        ]
        c16, w16 = np.check_high_mem_regions(mk(16))
        self.assertEqual((c16, w16), (16, []))

        c17, w17 = np.check_high_mem_regions(mk(17))
        self.assertEqual(c17, 17)
        self.assertEqual(len(w17), 1)
        self.assertFalse(w17[0].startswith("CRITICAL:"))
        self.assertIn("16", w17[0])

        c64, w64 = np.check_high_mem_regions(mk(64))
        self.assertEqual(c64, 64)
        self.assertEqual(len(w64), 1)
        self.assertFalse(w64[0].startswith("CRITICAL:"))

        c65, w65 = np.check_high_mem_regions(mk(65))
        self.assertEqual(c65, 65)
        self.assertEqual(len(w65), 1)
        self.assertTrue(w65[0].startswith("CRITICAL:"))
        self.assertIn("64", w65[0])

    def test_acpi_tables_parsing_and_4g_boundaries(self):
        systab = "ACPI20=0x7bf7e014\nACPI=0x7bf7e000\nSMBIOS3=0x7bed0000\n"
        dmesg = (
            "[ 0.001] ACPI: RSDP 0x000000007BF7E014 000024 (v02 INTEL )\n"
            "[ 0.002] ACPI: XSDT 0x00000000FFFFFFFF 0000AC (v01 INTEL )\n"
            "[ 0.003] ACPI: FACS 0x000000007BF3F000 000040\n"
            "[ 0.004] ACPI: SSDT 0x000000007BF30000 001000 (v02 INTEL )\n"
            "[ 0.005] ACPI: SSDT 0x0000000100020000 001000 (v02 INTEL )\n"
            "[ 0.006] ACPI: DMAR 0x0000000100000000 000080 (v01 INTEL )\n"
            "[ 0.007] ACPI: TPM2 0x000000007BF20000 00004C (v04 INTEL )\n"
            "[ 0.008] ACPI: ASF! 0x000000007BF10000 0000A5 (v32 INTEL )\n"
            "[ 0.009] ACPI: KEY  0x000000007BF00000 000030 (v01 INTEL )\n"
            "[ 0.010] ACPI: Reserving FACP table memory at [mem 0x7bf7c000-0x7bf7c10b]\n"
            "[ 0.011] ACPI: GPE 0x1f dead\n"
            "[ 0.012] ACPI: PM-Timer IO Port: 0x608\n"
        )
        tables = np.parse_acpi_tables(dmesg, systab)
        # ACPI20=0x7bf7e014 and dmesg RSDP 0x7BF7E014 deduplicate; ACPI=0x7bf7e000 is distinct.
        self.assertIn(("RSDP", 0x7BF7E014), tables)
        self.assertIn(("RSDP", 0x7BF7E000), tables)
        self.assertEqual(tables.count(("RSDP", 0x7BF7E014)), 1)
        self.assertIn(("FACS", 0x7BF3F000), tables)
        self.assertIn(("SSDT", 0x7BF30000), tables)
        self.assertIn(("SSDT", 0x100020000), tables)
        self.assertIn(("TPM2", 0x7BF20000), tables)
        self.assertIn(("ASF!", 0x7BF10000), tables)
        self.assertIn(("KEY", 0x7BF00000), tables)

        # XSDT at 0xFFFFFFFF (< 4 GiB) must NOT trigger critical warning; DMAR & 2nd SSDT >= 4 GiB must.
        crit, noncrit, warns = np.check_high_acpi_tables(tables)
        self.assertEqual(crit, [])
        self.assertEqual(noncrit, [("SSDT", 0x100020000), ("DMAR", 0x100000000)])
        self.assertEqual(len(warns), 1)
        self.assertFalse(warns[0].startswith("CRITICAL:"))

        # Below-4G boundary clean check
        self.assertEqual(np.check_high_acpi_tables([("APIC", 0xFFFFFFFF)]), ([], [], []))

        # Every boot-critical table signature at == 4 GiB triggers CRITICAL warning
        for sig in ("RSDP", "RSDT", "XSDT", "APIC", "FACP"):
            c_list, nc_list, c_warns = np.check_high_acpi_tables([(sig, 0x100000000)])
            self.assertEqual(c_list, [(sig, 0x100000000)])
            self.assertEqual(nc_list, [])
            self.assertEqual(len(c_warns), 1)
            self.assertTrue(c_warns[0].startswith("CRITICAL:"))

        # Both critical and non-critical >= 4 GiB emit two distinct warnings
        c_both, nc_both, w_both = np.check_high_acpi_tables(
            [("FACP", 0x100000000), ("MCFG", 0x100010000)]
        )
        self.assertEqual(len(w_both), 2)
        self.assertTrue(w_both[0].startswith("CRITICAL:"))
        self.assertFalse(w_both[1].startswith("CRITICAL:"))

    def test_check_pdpe1gb(self):
        c = np.parse_cpuinfo(CPUINFO_NUC9)
        self.assertNotIn("pdpe1gb", c["flags"])
        w = np.check_pdpe1gb(c["flags"])
        self.assertIsNotNone(w)
        self.assertIn("pdpe1gb", w)
        self.assertIsNone(np.check_pdpe1gb(c["flags"] | {"pdpe1gb"}))

    def test_uarts_pci_serial_and_all_5_preflight_cases(self):
        serial_txt = (
            "serinfo:1.0 driver revision:\n"
            "0: uart:unknown port:000003F8 irq:4\n"
            "1: uart:unknown mmio:0x00000000 irq:0\n"
            "4: uart:16550A mmio:0xFE032000 irq:16 tx:0 rx:0\n"
        )
        dmesg_pnp_only = "[ 0.100] system 00:01: [io 0x03f8-0x03ff]\n"
        u_mmio = np.parse_uarts(serial_txt, dmesg_pnp_only)
        self.assertEqual(u_mmio, {"pio": [], "mmio": [(4, "16550A", 0xFE032000)]})

        # ttyS0 reassignment in dmesg (ISA probe superseded by LPSS MMIO)
        dmesg_reassign = (
            "[ 0.500] serial8250: ttyS0 at I/O 0x3f8 (irq = 4, base_baud = 115200) is a 16550A\n"
            "[ 1.200] dw-apb-uart.1: ttyS0 at MMIO 0x4010002000 (irq = 20, base_baud = 115200) is a 16550A\n"
        )
        self.assertEqual(
            np.parse_uarts("", dmesg_reassign),
            {"pio": [], "mmio": [(0, "16550A", 0x4010002000)]},
        )

        lspci = (
            "00:16.0 Communication controller [0780]: Intel Corporation Cannon Lake PCH HECI Controller [8086:a360]\n"
            "00:16.3 Serial controller [0700]: Intel Corporation Active Management Technology - SOL [8086:a363]\n"
            "00:1f.5 Serial bus controller [0c80]: Intel Corporation Cannon Lake PCH SPI Controller [8086:a324]\n"
        )
        pci = np.parse_pci_serial(lspci)
        self.assertEqual(len(pci), 1)
        self.assertIn("00:16.3", pci[0])

        # Case 1: Only 0x3f8 PIO -> clean
        w1, r1 = np.check_serial_preflight({"pio": [(0, "16550A", 0x3F8)], "mmio": []}, pci)
        self.assertEqual((w1, r1), ([], []))

        # Case 2: 0x3f8 absent + non-0x3f8 PIO (0x3060)
        w2, r2 = np.check_serial_preflight({"pio": [(4, "16550A", 0x3060)], "mmio": []}, pci)
        self.assertEqual(len(w2), 1)
        self.assertIn("0x3060", w2[0])
        self.assertIn("console_port=0x3060 debug_port=0x3060", r2[0])

        # Case 3: 0x3f8 present + extra non-0x3f8 PIO (0x3060)
        w3, r3 = np.check_serial_preflight(
            {"pio": [(0, "16550A", 0x3F8), (4, "16550A", 0x3060)], "mmio": []}, pci
        )
        self.assertEqual(len(w3), 1)
        self.assertIn("0x3060", w3[0])
        self.assertIn("console_port=0x3060 debug_port=0x3060", r3[0])

        # Case 4: MMIO-only UART
        w4, r4 = np.check_serial_preflight(u_mmio)
        self.assertEqual(len(w4), 1)
        self.assertIn("0xfe032000", w4[0])
        self.assertIn("console_port=0 debug_port=0", r4[0])

        # Case 5: Zero active UARTs (with and without PCI [0700])
        w5a, r5a = np.check_serial_preflight({"pio": [], "mmio": []}, pci)
        self.assertIn("00:16.3", w5a[0])
        self.assertIn("console_port=0 debug_port=0", r5a[0])
        w5b, r5b = np.check_serial_preflight({"pio": [], "mmio": []})
        self.assertIn("0x3f8", w5b[0])
        self.assertIn("console_port=0 debug_port=0", r5b[0])


class MainIntegration(unittest.TestCase):
    def test_main_end_to_end_in_tempdir(self):
        xeon_cpuinfo = (
            "processor\t: 0\n"
            "vendor_id\t: GenuineIntel\n"
            "cpu family\t: 6\n"
            "model\t\t: 85\n"
            "model name\t: Intel(R) Xeon(R) Platinum 8275CL CPU @ 3.00GHz\n"
            "stepping\t: 7\n"
            "flags\t\t: fpu tsc constant_tsc nonstop_tsc tsc_adjust x2apic vmx\n"
        )
        # Rotated dmesg without BIOS-e820 so main() exercises sysfs memmap fallback
        fake_dmesg = (
            "[    0.010000] x2apic: enabled by BIOS, switching to x2apic ops\n"
            "[    0.020000] ACPI: XSDT 0x000000007BF7E0E8 0000AC (v01 AWS   )\n"
            "[    0.021000] ACPI: DMAR 0x0000000100000000 000080 (v01 AWS   )\n"
            "[    0.500000] efifb: framebuffer at 0x4000000000, using 8100k, total 8100k\n"
            "[    0.500001] efifb: mode is 1920x1080x32, linelength=7680, pages=1\n"
            "[    1.100000] 0000:00:16.3: ttyS4 at I/O 0x3060 (irq = 19, base_baud = 115200) is a 16550A\n"
            "[    2.000000] tsc: Refined TSC clocksource calibration: 2999.997 MHz\n"
        )
        fake_lspci = "00:16.3 Serial controller [0700]: Intel Corporation AMT SOL [8086:a363]\n"
        sysfs_regions = [(0x0, 0x9F000, "usable"), (0x100000, 0x2000000, "usable")] + [
            (0x2000000 + i * 0x200000, 0x2000000 + i * 0x200000 + 0x100000, "usable")
            for i in range(19)
        ]  # 20 high usable regions (> 16)

        def fake_run(*cmd):
            if cmd == ("dmesg",):
                return fake_dmesg
            if cmd == ("lspci", "-nn"):
                return fake_lspci
            return ""

        def fake_read(path, binary=False):
            if path == "/proc/cpuinfo":
                return xeon_cpuinfo
            if path == "/sys/firmware/efi/systab":
                return "ACPI20=0x7bf7e014\n"
            if path == "/proc/tty/driver/serial":
                return "serinfo:1.0 driver revision:\n"
            return None

        def fake_rdmsr(msr, cpu=0):
            return {
                np.MSR_APIC_BASE: 0xFEE00D00,
                np.MSR_PLATFORM_INFO: 0x1E00,
                np.MSR_TSC_ADJUST: 0,
            }.get(msr)

        def fake_cpuid(leaf, subleaf=0, cpu=0):
            return {
                0: (0x16, 0, 0, 0),
                0x15: (2, 240, 0, 0),  # 25 MHz * 240 / 2 = 3_000_000_000 Hz
                0x16: (3000, 3900, 100, 0),
            }.get(leaf)

        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                buf = io.StringIO()
                with (
                    mock.patch("os.geteuid", return_value=0),
                    mock.patch.object(np, "run", side_effect=fake_run),
                    mock.patch.object(np, "read", side_effect=fake_read),
                    mock.patch.object(np, "rdmsr", side_effect=fake_rdmsr),
                    mock.patch.object(np, "cpuid", side_effect=fake_cpuid),
                    mock.patch.object(np, "efi_var_byte", return_value=0),
                    mock.patch.object(np, "read_sysfs_memmap", return_value=sysfs_regions),
                    mock.patch("os.path.isdir", side_effect=lambda p: p == "/sys/firmware/efi"),
                    mock.patch("os.path.exists", return_value=False),
                    mock.patch("glob.glob", return_value=[]),
                    mock.patch("sys.stdout", buf),
                ):
                    np.main()
                stdout_text = buf.getvalue()
                probe_file = os.path.join(tmp, "sel4-probe.txt")
                self.assertTrue(os.path.isfile(probe_file))
                with open(probe_file) as f:
                    file_text = f.read()
            finally:
                os.chdir(orig_cwd)

        self.assertFalse(os.path.exists(os.path.join(orig_cwd, "sel4-probe.txt")))
        self.assertIn(file_text, stdout_text)
        self.assertIn(
            "- scripts/build-baremetal.sh --tsc-hz 3000000000 --apic-hz 25000000 --x2apic",
            file_text,
        )
        self.assertIn("console_port=0x3060 debug_port=0x3060", file_text)
        self.assertIn("pdpe1gb", file_text)
        self.assertIn("x2APIC", file_text)
        self.assertIn("20 usable memory regions above 1 MiB", file_text)
        self.assertIn("DMAR@0x100000000", file_text)

    def test_main_hostile_container_environment(self):
        fake_dmesg = "[    0.000000] tsc: Detected 2400.000 MHz processor\n"

        def fake_run(*cmd):
            if cmd == ("dmesg",):
                return fake_dmesg
            return ""

        def fake_read(path, binary=False):
            if path == "/proc/cpuinfo":
                return CPUINFO_NUC9
            if path == "/proc/uptime":
                return "   \n"
            if path.endswith("/cap"):
                return "   \n"
            if path.endswith("/ecap"):
                return "not_hex\n"
            return None

        def fake_rdmsr(msr, cpu=0):
            return {
                np.MSR_APIC_BASE: 0xFEE00900,
                np.MSR_TSC: 24_000_000_000,
                np.MSR_TSC_ADJUST: 0,
            }.get(msr)

        def hostile_listdir(path):
            if path in ("/sys/firmware/acpi/tables", "/sys/firmware/acpi/fpdt/boot"):
                raise PermissionError(f"permission denied: {path}")
            return []

        def fake_glob(pat):
            if pat == "/sys/class/iommu/*/intel-iommu":
                return ["/sys/class/iommu/dmar0/intel-iommu"]
            return []

        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                buf = io.StringIO()
                with (
                    mock.patch("os.geteuid", return_value=0),
                    mock.patch.object(np, "run", side_effect=fake_run),
                    mock.patch.object(np, "read", side_effect=fake_read),
                    mock.patch.object(np, "rdmsr", side_effect=fake_rdmsr),
                    mock.patch.object(np, "cpuid", return_value=None),
                    mock.patch.object(np, "efi_var_byte", return_value=None),
                    mock.patch.object(np, "read_sysfs_memmap", return_value=[]),
                    mock.patch(
                        "os.path.isdir",
                        side_effect=lambda p: p in (
                            "/sys/firmware/acpi/tables",
                            "/sys/firmware/acpi/fpdt/boot",
                        ),
                    ),
                    mock.patch("os.listdir", side_effect=hostile_listdir),
                    mock.patch("os.path.exists", return_value=False),
                    mock.patch("glob.glob", side_effect=fake_glob),
                    mock.patch("sys.stdout", buf),
                ):
                    np.main()
                probe_file = os.path.join(tmp, "sel4-probe.txt")
                self.assertTrue(os.path.isfile(probe_file))
                with open(probe_file, encoding="utf-8") as f:
                    file_text = f.read()
            finally:
                os.chdir(orig_cwd)

        self.assertIn("VT-d dmar0:", file_text)
        self.assertIn("posted_interrupts=n", file_text)
        self.assertNotIn("TSC/f - uptime", file_text)


class Round3Hardening(unittest.TestCase):
    def test_fifo_nonblocking_read_and_sysfs_memmap_no_deadlock_or_fd_leak(self):
        class FifoDeadlock(BaseException):
            pass

        def on_alarm(signum, frame):
            raise FifoDeadlock("FIFO blocked inside read() or read_sysfs_memmap()")

        prev_handler = signal.getsignal(signal.SIGALRM)
        signal.signal(signal.SIGALRM, on_alarm)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                fifo = os.path.join(tmp, "fifo_only")
                os.mkfifo(fifo)

                fds_before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
                signal.alarm(2)
                for _ in range(32):
                    self.assertIsNone(np.read(fifo))
                    self.assertIsNone(np.read(fifo, binary=True))
                self.assertIsNone(np.read(tmp))
                self.assertIsNone(np.read(""))
                self.assertIsNone(np.read(None))
                signal.alarm(0)
                if fds_before is not None:
                    self.assertEqual(len(os.listdir("/proc/self/fd")), fds_before)

                memmap_dir = os.path.join(tmp, "memmap")
                os.mkdir(memmap_dir)
                os.mkdir(os.path.join(memmap_dir, "0"))
                os.mkfifo(os.path.join(memmap_dir, "0", "start"))

                signal.alarm(2)
                self.assertEqual(np.read_sysfs_memmap(memmap_dir), [])
                signal.alarm(0)

                os.mkdir(os.path.join(memmap_dir, "1"))
                with open(os.path.join(memmap_dir, "1", "start"), "w") as f:
                    f.write("0x100000\n")
                with open(os.path.join(memmap_dir, "1", "end"), "w") as f:
                    f.write("0x1fffff\n")
                with open(os.path.join(memmap_dir, "1", "type"), "w") as f:
                    f.write("System RAM\n")

                signal.alarm(2)
                self.assertEqual(
                    np.read_sysfs_memmap(memmap_dir),
                    [(0x100000, 0x200000, "usable")],
                )
                signal.alarm(0)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, prev_handler)

    def test_run_handles_non_utf8_stdout_bytes_and_empty_cmd(self):
        out = np.run(
            sys.executable,
            "-I",
            "-B",
            "-c",
            'import sys; sys.stdout.buffer.write(b"\\xff\\xfeok\\n")',
        )
        self.assertTrue(out.endswith("ok\n"))
        self.assertIn("\ufffd", out)
        self.assertEqual(np.run(), "")
        self.assertEqual(np.run("/nonexistent_nuc_probe_cmd_xyz"), "")

    def test_rdmsr_cpuid_cpuid_checked_bounds_bool_and_short_reads(self):
        with mock.patch("os.open") as m_open:
            for bad_msr in (-1, True, False, 1 << 32, 1 << 63, None, "0x10"):
                self.assertIsNone(np.rdmsr(bad_msr))
            for bad_cpu in (-1, True, False, 0x10000, None):
                self.assertIsNone(np.rdmsr(0x1B, cpu=bad_cpu))
            for bad_leaf in (-1, True, False, 1 << 32, 1 << 63, None):
                self.assertIsNone(np.cpuid(bad_leaf))
                self.assertIsNone(np.cpuid(0, subleaf=bad_leaf))
            for bad_cpu in (-1, True, False, 0x10000, None):
                self.assertIsNone(np.cpuid(0, 0, cpu=bad_cpu))
            m_open.assert_not_called()

        with (
            mock.patch("os.open", return_value=99),
            mock.patch("os.close") as m_close,
            mock.patch("os.pread", return_value=b"\x01\x02\x03"),
        ):
            self.assertIsNone(np.rdmsr(0x1B))
            m_close.assert_called_once_with(99)

        with (
            mock.patch("os.open", return_value=99),
            mock.patch("os.close") as m_close,
            mock.patch("os.pread", return_value=struct.pack("<Q", 0xFEE00D00)),
        ):
            self.assertEqual(np.rdmsr(0x1B), 0xFEE00D00)
            m_close.assert_called_once_with(99)

        with (
            mock.patch("os.open", return_value=98),
            mock.patch("os.close") as m_close,
            mock.patch("os.pread", return_value=b"\x00" * 4),
        ):
            self.assertIsNone(np.cpuid(0))
            m_close.assert_called_once_with(98)

        with (
            mock.patch("os.open", return_value=98),
            mock.patch("os.close") as m_close,
            mock.patch("os.pread", side_effect=OverflowError("offset >= 2**63")),
        ):
            self.assertIsNone(np.cpuid(0, subleaf=0x80000000))
            m_close.assert_called_once_with(98)

        with (
            mock.patch("os.open", return_value=98),
            mock.patch("os.close") as m_close,
            mock.patch("os.pread", return_value=struct.pack("<4I", 0x16, 1, 2, 3)),
        ):
            self.assertEqual(np.cpuid(0), (0x16, 1, 2, 3))
            m_close.assert_called_once_with(98)

        reader_calls = []

        def strict_reader(leaf, subleaf=0, cpu=0):
            reader_calls.append((leaf, subleaf, cpu))
            return (0x16, 0, 0, 0)

        for bad in (True, False, -1, 1 << 32, None):
            self.assertIsNone(np.cpuid_checked(bad, reader=strict_reader))
            self.assertIsNone(np.cpuid_checked(0x15, subleaf=bad, reader=strict_reader))
        for bad_cpu in (True, False, -1, 0x10000, None):
            self.assertIsNone(np.cpuid_checked(0x15, 0, cpu=bad_cpu, reader=strict_reader))
        self.assertEqual(reader_calls, [])

        for bad_c0 in ((), (None,), (True,), "not-a-tuple"):
            self.assertIsNone(np.cpuid_checked(0x15, reader=lambda *a, v=bad_c0: v))

    def test_over_4300_digit_tokens_and_malformed_numbers_across_parsers(self):
        huge = "9" * 5000
        zeros_huge = "0" * 5000
        huge_hex = "f" * 30

        self.assertEqual(
            np.parse_uarts(
                f"{huge}: uart:16550A port:000003F8\n"
                f"0: uart:16550A port:0x{huge_hex}\n"
                f"1: uart:16550A mmio:0x{huge_hex}\n"
                f"2: uart:16550A port:0x3F8\n",
                f"[ 0.1] ttyS{huge} at I/O 0x3060 is a 16550A\n"
                f"[ 0.2] ttyS3 at MMIO 0x{huge_hex} is a 16550A\n",
            ),
            {"pio": [(2, "16550A", 0x3F8)], "mmio": []},
        )
        self.assertEqual(
            np.parse_serial(
                f"{huge}: uart:16550A port:000003F8\n"
                f"0: uart:16550A port:{huge_hex}\n"
                f"4: uart:16550A port:0x3060\n"
            ),
            {4: ("16550A", 0x3060)},
        )
        self.assertIsNone(
            np.parse_efifb(
                f"efifb: framebuffer at 0x{huge_hex}\n"
                f"efifb: mode is {huge}x1080x32, linelength=7680\n"
            )
        )
        self.assertIsNone(np.parse_fb0("simpledrm", f"{huge},1080", "32", "7680"))
        self.assertIsNone(np.parse_fb0("simpledrm", "1920,1080", huge, "7680"))
        self.assertIsNone(np.parse_fb0("simpledrm", "bad", "32", "7680"))
        self.assertIsNone(
            np.mtrr_type_at(
                f"reg00: base=0x0 (    0MB), size= {huge}MB, count=1: write-back\n",
                0,
            )
        )
        self.assertIsNone(np.mtrr_type_at("reg00: base=0x0 ( 0MB), size= 16MB, count=1: write-back\n", True))
        self.assertIsNone(np.mtrr_type_at("reg00: base=0x0 ( 0MB), size= 16MB, count=1: write-back\n", -1))

        cpu_bad = np.parse_cpuinfo(
            f"processor\t: 0\ncpu family\t: {huge}\nmodel\t\t: \nstepping\t: abc\n"
        )
        self.assertEqual((cpu_bad["family"], cpu_bad["model"], cpu_bad["stepping"]), (0, 0, 0))

        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, "4"))
            with open(os.path.join(tmp, "4", "start"), "w") as f:
                f.write("0x100000\n")
            with open(os.path.join(tmp, "4", "end"), "w") as f:
                f.write("0x1fffff\n")
            with open(os.path.join(tmp, "4", "type"), "w") as f:
                f.write("System RAM\n")
            with mock.patch("os.listdir", return_value=[huge, zeros_huge, zeros_huge + "4", "4"]):
                self.assertEqual(np.read_sysfs_memmap(tmp), [(0x100000, 0x200000, "usable")])

        # parse_dmesg_tsc_mhz strict float regex & finite positive fallback
        self.assertIsNone(np.parse_dmesg_tsc_mhz("Refined TSC clocksource calibration: ... MHz"))
        self.assertEqual(
            np.parse_dmesg_tsc_mhz(
                "tsc: Detected 2400.000 MHz processor\n"
                "Refined TSC clocksource calibration: 2399..998 MHz\n"
            ),
            2400.0,
        )
        self.assertEqual(
            np.parse_dmesg_tsc_mhz(
                f"tsc: Detected 2100.500 MHz TSC\n"
                f"Refined TSC clocksource calibration: {'9' * 400}.0 MHz\n"
            ),
            2100.5,
        )
        self.assertEqual(
            np.parse_dmesg_tsc_mhz(
                f"Refined TSC clocksource calibration: 2399.998 MHz\n"
                f"Refined TSC clocksource calibration: {'9' * 400} MHz\n"
            ),
            2399.998,
        )

        # parse_e820 inverted range filtering
        self.assertEqual(
            np.parse_e820(
                "[ 0.0] BIOS-e820: [mem 0x200000-0x100000] usable\n"
                "[ 0.0] BIOS-e820: [mem 0x100000-0x1fffff] usable\n"
            ),
            [(0x100000, 0x200000, "usable")],
        )

        # format_build_cmd & cpuid15_tsc_hz bool/negative/non-finite guards
        self.assertIsNone(np.format_build_cmd(True, True, False))
        self.assertIsNone(np.format_build_cmd(-100, float("nan"), False))
        self.assertEqual(
            np.format_build_cmd(float("inf"), False, True),
            "scripts/build-baremetal.sh --x2apic",
        )
        self.assertIsNone(np.cpuid15_tsc_hz(-2, 200, 24_000_000, 0x9E))
        self.assertIsNone(np.cpuid15_tsc_hz(2, -200, 24_000_000, 0x9E))
        self.assertIsNone(np.cpuid15_tsc_hz(2, 200, -1, 0x9E))
        self.assertIsNone(np.cpuid15_tsc_hz(True, 200, 24_000_000, 0x9E))
        self.assertIsNone(np.cpuid15_tsc_hz(2, 200, 0, True))

    def test_none_input_resilience_across_all_helpers(self):
        self.assertEqual(np.parse_cpuinfo(None)["cpus"], 0)
        self.assertEqual(np.sel4_tsc_path(None), "pit")
        self.assertIsNone(np.platform_info_mhz(None, 0x9E))
        self.assertIsNone(np.platform_info_mhz(True, 0x9E))
        self.assertIsNone(np.apic_timer_hz(None, None))
        self.assertIsNone(np.parse_dmesg_tsc_mhz(None))
        self.assertIsNone(np.parse_efifb(None))
        self.assertIsNone(np.parse_iomem_bootfb(None))
        self.assertIsNone(np.parse_fb0(None, None, None, None))
        self.assertEqual(np.parse_e820(None), [])
        self.assertEqual(np.parse_sysfs_memmap(None), [])
        self.assertEqual(np.count_high_usable_regions(None), 0)
        self.assertEqual(np.check_high_mem_regions(None), (0, []))
        self.assertFalse(np.region_usable(None, 0x100000, 0x200000))
        self.assertEqual(np.parse_acpi_tables(None, None), [])
        self.assertEqual(np.check_high_acpi_tables(None), ([], [], []))
        self.assertIsNone(np.mtrr_type_at(None, 0))
        self.assertEqual(np.console_geometry(None, None), (1, 0, 0))
        self.assertEqual(np.parse_serial(None), {})
        self.assertEqual(np.parse_uarts(None, None), {"pio": [], "mmio": []})
        self.assertEqual(np.parse_pci_serial(None), [])
        w_ser, r_ser = np.check_serial_preflight(None, None)
        self.assertEqual(len(w_ser), 1)
        self.assertIn("console_port=0 debug_port=0", r_ser[0])
        self.assertIsNotNone(np.check_pdpe1gb(None))
        st_x2 = np.check_x2apic_status(True, None)
        self.assertFalse(st_x2["needs_x2apic"])

    def test_cross_newline_rejection_and_acpi_leading_letter_rule(self):
        self.assertEqual(
            np.parse_acpi_tables("[ 0.01] PCI/ACPI:\n0000 0x4000000000 (prefetchable)\n", ""),
            [],
        )
        self.assertEqual(
            np.parse_acpi_tables("[ 0.01] PCI/ACPI:\nDMAR 0x4000000000 (prefetchable)\n", ""),
            [],
        )
        self.assertEqual(
            np.parse_acpi_tables("[ 0.01] ACPI: 0000 0x4000000000 000040 (v01 OEM)\n", ""),
            [],
        )
        self.assertEqual(
            np.parse_uarts("", "[ 0.5] console on ttyS0\nat I/O 0x3060 foo is a 16550A\n"),
            {"pio": [], "mmio": []},
        )
        self.assertEqual(
            np.parse_uarts(
                "0:\nuart:16550A port:000003F8\n",
                "[ 0.5] ttyS0 at I/O 0x3060 is a\n16550A\n",
            ),
            {"pio": [], "mmio": []},
        )


if __name__ == "__main__":
    unittest.main()
