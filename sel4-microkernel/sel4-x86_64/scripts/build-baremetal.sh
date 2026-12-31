#!/usr/bin/env bash
# Build a bootable GRUB image (legacy BIOS and UEFI): patched seL4 kernel + Rust root
# task, instrumented to print boot timestamps (BOOTPROF lines) to COM1 and to
# the screen (VGA text on BIOS, GOP framebuffer on UEFI).
#
#   scripts/build-baremetal.sh [--tsc-hz HZ] [--apic-hz HZ] [--x2apic]
#
# seL4 measures two clocks against the PIT at boot, ~100 ms each:
#   --tsc-hz  TSC frequency (first boot prints tsc_mhz)
#   --apic-hz local APIC timer frequency (first boot prints apic_khz;
#             24000000 on Skylake+ client CPUs, 25000000 on Xeon-SP,
#             1000000000 under KVM/QEMU)
#   --x2apic  build with KernelLAPICMode=X2APIC (default XAPIC also has a
#             runtime MSR fallback for firmware-enabled x2APIC via patch 0006)
# 0 (default) keeps the measurement.
#
# Output in build/baremetal/tsc-<HZ>-apic-<HZ>[-x2apic]/:
#   sel4-bootprof.iso  GRUB image, BIOS + UEFI (dd it to a USB stick)
#   kernel64.elf       ELF64 kernel, multiboot2 + PVH note (Cloud Hypervisor, Firecracker:
#                      their linux-loader requires ELF64 and ignores multiboot)
#   kernel32.elf       ELF32 kernel, multiboot + PVH (QEMU -kernel uses multiboot)
#   kernel-pvh.elf     ELF32 PVH-only copy (QEMU pc/microvm via PVH)
#   rootserver.elf     root task (-initrd / boot module)
set -euo pipefail

TSC_HZ=0
APIC_HZ=0
LAPIC_MODE=XAPIC
while [ $# -gt 0 ]; do
    case "$1" in
        --tsc-hz) TSC_HZ="${2:?--tsc-hz needs a value}"; shift 2 ;;
        --apic-hz) APIC_HZ="${2:?--apic-hz needs a value}"; shift 2 ;;
        --x2apic) LAPIC_MODE=X2APIC; shift ;;
        *) echo "usage: $0 [--tsc-hz HZ] [--apic-hz HZ] [--x2apic]" >&2; exit 2 ;;
    esac
done
for v in "$TSC_HZ" "$APIC_HZ"; do
    [[ "$v" =~ ^[0-9]+$ ]] || { echo "frequencies must be integers (Hz)" >&2; exit 2; }
done

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BM="$PROJECT_DIR/baremetal"
cd "$PROJECT_DIR"

# seL4 commit pinned by the rust-sel4 revision in Cargo.lock (968090ce);
# bump both together.
SEL4_REV=44b2b946fc51fc6ebdaf126ff72b9e073575dc81
SEL4_SRC="$PROJECT_DIR/sel4-kit/seL4-$SEL4_REV"
OUT_SUFFIX=""
if [ "$LAPIC_MODE" = "X2APIC" ]; then
    OUT_SUFFIX="-x2apic"
fi
OUT="$PROJECT_DIR/build/baremetal/tsc-$TSC_HZ-apic-$APIC_HZ$OUT_SUFFIX"
TOOLCHAIN="+$(sed -n 's/^channel = "\(.*\)"/\1/p' ../rust-toolchain.toml)"

for cmd in git cmake ninja gcc objcopy python3 cargo grub-mkrescue xorriso mformat mcopy; do
    command -v "$cmd" >/dev/null || { echo "missing: $cmd" >&2; exit 1; }
done
for d in /usr/lib/grub/i386-pc /usr/lib/grub/x86_64-efi; do
    [ -d "$d" ] || { echo "missing $d (grub-pc-bin / grub-efi-amd64-bin)" >&2; exit 1; }
done
python3 -c 'import ply, jinja2, yaml' 2>/dev/null \
    || { echo "missing python modules: pip3 install ply jinja2 pyyaml" >&2; exit 1; }

# --- seL4 source at the pinned commit, with the BOOTPROF patch ---
if [ ! -d "$SEL4_SRC/.git" ]; then
    git init -q "$SEL4_SRC"
    git -C "$SEL4_SRC" fetch -q --depth 1 https://github.com/seL4/seL4.git "$SEL4_REV"
    git -C "$SEL4_SRC" checkout -q FETCH_HEAD
fi
[ "$(git -C "$SEL4_SRC" rev-parse HEAD)" = "$SEL4_REV" ] \
    || { echo "seL4 checkout is not at $SEL4_REV" >&2; exit 1; }
# Always start from the pristine pinned tree so patch edits take effect.
git -C "$SEL4_SRC" checkout -q -- .
git -C "$SEL4_SRC" clean -fdq
for patch in "$BM"/patches/0*.patch; do
    git -C "$SEL4_SRC" apply "$patch"
done

# --- kernel ---
cmake -G Ninja -S "$SEL4_SRC" -B "$OUT/kernel" \
    -DCMAKE_TOOLCHAIN_FILE="$SEL4_SRC/gcc.cmake" -DCROSS_COMPILER_PREFIX= \
    -DCMAKE_INSTALL_PREFIX="$OUT/sel4-prefix" \
    -C "$BM/kernel-settings.cmake" \
    -DKernelLAPICMode="$LAPIC_MODE" \
    -DKernelPC99TSCFrequency="$TSC_HZ" \
    -DKernelPC99APICTimerFrequency="$APIC_HZ" >/dev/null
# Quiet on success; on failure show the compiler/linker errors instead of
# exiting silently (callers such as test-baremetal.sh discard stdout).
ninja -C "$OUT/kernel" all > "$OUT/kernel/ninja.log" 2>&1 || {
    grep -E "error|FAILED|undefined|relocation" "$OUT/kernel/ninja.log" | head -20 >&2
    echo "kernel build failed; full log: $OUT/kernel/ninja.log" >&2
    exit 1
}
ninja -C "$OUT/kernel" install >/dev/null
# QEMU's multiboot1 -kernel loader only accepts ELF32; GRUB takes either.
cp "$OUT/sel4-prefix/bin/kernel.elf" "$OUT/kernel64.elf"
objcopy -O elf32-i386 "$OUT/sel4-prefix/bin/kernel.elf" "$OUT/kernel32.elf.tmp"
# objcopy (binutils 2.42) mis-sets the header-carrying segment's p_vaddr when
# shrinking to ELF32 (0x100060 vs 0x100000), breaking multiboot loaders.
python3 -I "$BM/tools/fix_elf32_vaddr.py" "$OUT/kernel32.elf.tmp" "$OUT/kernel32.elf" >/dev/null
rm -f "$OUT/kernel32.elf.tmp"
python3 -I "$BM/tools/pvh_only.py" "$OUT/kernel32.elf" "$OUT/kernel-pvh.elf" >/dev/null

# --- root task ---
SEL4_PREFIX="$OUT/sel4-prefix" cargo "$TOOLCHAIN" build --release --locked \
    --target "$BM/x86_64-sel4-roottask.json" \
    --target-dir "$OUT/target" \
    -Z build-std=core,alloc,compiler_builtins \
    -Z build-std-features=compiler-builtins-mem \
    -Zjson-target-spec
ROOTTASK="$OUT/target/x86_64-sel4-roottask/release/sel4-x86-rootserver.elf"
cp "$ROOTTASK" "$OUT/rootserver.elf"

# --- GRUB image ---
rm -rf "$OUT/iso"
mkdir -p "$OUT/iso/boot/grub"
cp "$OUT/sel4-prefix/bin/kernel.elf" "$OUT/iso/boot/kernel.elf"
cp "$ROOTTASK" "$OUT/iso/boot/rootserver.elf"
cp "$BM/grub.cfg" "$OUT/iso/boot/grub/grub.cfg"
grub_err="$(mktemp)"
if ! grub-mkrescue -o "$OUT/sel4-bootprof.iso" "$OUT/iso" 2>"$grub_err"; then
    cat "$grub_err" >&2
    rm -f "$grub_err"
    exit 1
fi
rm -f "$grub_err"

echo "kernel:    $OUT/sel4-prefix/bin/kernel.elf"
echo "roottask:  $ROOTTASK"
echo "image:     $OUT/sel4-bootprof.iso"
echo "pvh:       $OUT/kernel-pvh.elf"
echo "lapic:     $LAPIC_MODE"
(cd "$OUT" && sha256sum sel4-bootprof.iso kernel64.elf kernel32.elf kernel-pvh.elf rootserver.elf)
