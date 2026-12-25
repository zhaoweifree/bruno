#!/usr/bin/env python3
"""Scan ELF binaries for the highest GLIBC symbol version they require.

UOS 1070 / Kylin V10 (aarch64) ship glibc 2.28, so any aarch64 binary importing
GLIBC_2.3x will fail at load time with "version `GLIBC_2.34' not found". This
script reads the .gnu.version_r section directly, so it works on any host (no
binutils needed) and on cross-arch binaries.

Universal npm packages (e.g. @vscode/ripgrep-universal) bundle ELF binaries for
many architectures; foreign-arch binaries cannot execute on aarch64, so their
GLIBC imports are irrelevant to the baseline. By default only aarch64 ELFs are
checked; use --arch all to scan every architecture.

Usage:
  python scripts/check-glibc-baseline.py <dir-or-file> [--max 2.28] [--arch aarch64]
Exit code 0 = all binaries within baseline, 1 = at least one violation.
"""

import argparse
import os
import struct
import sys

SHT_GNU_VERNEED = 0x6FFFFFFE
SHT_STRTAB = 3
EM_NAMES = {183: "aarch64", 62: "x86-64", 243: "riscv64", 40: "arm", 3: "x86"}
ARCH_CODES = {"aarch64": 183, "x86-64": 62, "riscv64": 243, "arm": 40, "x86": 3}


def parse_verneed(path):
    """Return (arch, e_machine, sorted set of GLIBC versions) or None if not ELF."""
    with open(path, "rb") as fh:
        data = fh.read()

    if len(data) < 64 or data[:4] != b"\x7fELF":
        return None
    if data[4] != 2 or data[5] != 1:
        return None  # only 64-bit little endian (arm64 / x86-64)

    e_machine, = struct.unpack_from("<H", data, 18)
    e_shoff, = struct.unpack_from("<Q", data, 40)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 58)
    arch = EM_NAMES.get(e_machine, hex(e_machine))
    if e_shoff == 0 or e_shnum == 0:
        return (arch, e_machine, [])

    sections = []
    for i in range(e_shnum):
        off = e_shoff + i * e_shentsize
        if off + 64 > len(data):
            break
        sh_type, = struct.unpack_from("<I", data, off + 4)
        sh_offset, sh_size = struct.unpack_from("<QQ", data, off + 24)
        sh_link, = struct.unpack_from("<I", data, off + 40)
        sections.append(
            {"type": sh_type, "offset": sh_offset, "size": sh_size, "link": sh_link}
        )

    def cstr(base, offset):
        end = data.find(b"\x00", base + offset)
        if end < 0:
            return ""
        return data[base + offset:end].decode("latin-1")

    versions = set()
    for sec in sections:
        if sec["type"] != SHT_GNU_VERNEED:
            continue
        if sec["link"] >= len(sections):
            continue
        strtab = sections[sec["link"]]
        str_base = strtab["offset"]
        cur = sec["offset"]
        end = sec["offset"] + sec["size"]
        while cur + 16 <= min(end, len(data)):
            vn_cnt, = struct.unpack_from("<H", data, cur + 2)
            vn_aux, = struct.unpack_from("<I", data, cur + 8)
            vn_next, = struct.unpack_from("<I", data, cur + 12)
            aux = cur + vn_aux
            for _ in range(vn_cnt):
                if aux + 16 > len(data):
                    break
                vna_name, vna_next = struct.unpack_from("<I", data, aux + 8)[0], struct.unpack_from("<I", data, aux + 12)[0]
                name = cstr(str_base, vna_name)
                if name.startswith("GLIBC_"):
                    versions.add(name[len("GLIBC_"):])
                if vna_next == 0:
                    break
                aux += vna_next
            if vn_next == 0:
                break
            cur += vn_next

    return (arch, e_machine, sorted(versions))


def vkey(v):
    parts = []
    for chunk in v.split("."):
        parts.append(int(chunk) if chunk.isdigit() else 0)
    return tuple(parts + [0] * (3 - len(parts)))


def iter_elf(target):
    if os.path.isfile(target):
        yield target
        return
    for root, _dirs, files in os.walk(target):
        for name in files:
            full = os.path.join(root, name)
            if os.path.islink(full):
                continue
            try:
                with open(full, "rb") as fh:
                    if fh.read(4) != b"\x7fELF":
                        continue
            except OSError:
                continue
            yield full


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target")
    ap.add_argument("--max", default="2.28", help="maximum allowed GLIBC version")
    ap.add_argument("--arch", default="aarch64", help="ELF architecture to check (aarch64/x86-64/riscv64/arm/x86/all)")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    target_machine = ARCH_CODES.get(args.arch)
    if args.arch != "all" and target_machine is None:
        ap.error(f"unknown --arch: {args.arch}")

    ceiling = vkey(args.max)
    checked = 0
    skipped_other_arch = 0
    bad = []
    worst = ("0.0", "")

    for path in iter_elf(args.target):
        parsed = parse_verneed(path)
        if parsed is None:
            continue
        arch, e_machine, versions = parsed
        if target_machine is not None and e_machine != target_machine:
            skipped_other_arch += 1
            if args.verbose:
                print(f"  {arch:<8} (ignored, arch != {args.arch})  {os.path.relpath(path, os.path.dirname(args.target) or '.')}")
            continue
        checked += 1
        if not versions:
            if args.verbose:
                print(f"  {arch:<8} (no glibc imports)  {path}")
            continue
        top = versions[-1]
        rel = os.path.relpath(path, os.path.dirname(args.target) or ".")
        if args.verbose:
            print(f"  {arch:<8} max=GLIBC_{top:<7} {rel}")
        if vkey(top) > vkey(worst[0]):
            worst = (top, rel)
        if vkey(top) > ceiling:
            bad.append((top, rel, arch))

    print(f"\nchecked {checked} {args.arch} ELF binaries, baseline ceiling GLIBC_{args.max}")
    if skipped_other_arch:
        print(f"ignored {skipped_other_arch} ELF binary(ies) of other architectures")
    print(f"highest import: GLIBC_{worst[0]}  ({worst[1]})")

    if bad:
        print(f"\n{len(bad)} binary(ies) exceed GLIBC_{args.max}:")
        for top, rel, arch in sorted(bad, key=lambda x: vkey(x[0]), reverse=True):
            print(f"  GLIBC_{top:<7} [{arch}] {rel}")
        return 1
    print("OK - package is compatible with glibc 2.28 (UOS 1070 / Kylin V10)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
