#!/usr/bin/env python3
"""Cases for tools/sim_uboot_sdtune.sh: one small MBR disk image per case, each with a FAT
partition, and what bootargs must become after boot.ini's SD tuning cache lines.

    python3 -I tools/sim_uboot_sdtune_cases.py OUT_DIR           make the cases
    python3 -I tools/sim_uboot_sdtune_cases.py OUT_DIR --check   compare results.txt

The record is synthetic (made-up CID), in the kernel's layout (patch 0012).
"""
import os
import struct
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repository: image/
from image.boot import bootini as builder  # noqa: E402

BASE = "root=/dev/mmcblk0p2 frontend=x"
CID = (0x1b534d30, 0x30303030, 0x10a0b1c2, 0xd3e4f500)  # made up
RECORD = b"PPST" + struct.pack("<HH", 240, 150) + struct.pack("<4I", *CID)
# Quotes, spaces, a semicolon and a newline: none may reach bootargs as such.
HOSTILE = b'" init=/bin/sh; reset\nbootcmd=reset\n'
assert len(RECORD) == builder.SDTUNE_BYTES


def words(blob):
    """What setexpr.l gives for the three 8-byte words: a little-endian ulong (8 bytes on
    arm64, cmd/setexpr.c get_arg) through env_set_hex, which in U-Boot B prints "0x%lx"
    (cmd/nvedit.c; upstream v2017.09 prints "%lx")."""
    blob = blob[:builder.SDTUNE_BYTES].ljust(builder.SDTUNE_BYTES, b"\0")
    return ",".join(f"0x{struct.unpack('<Q', blob[i:i + 8])[0]:x}" for i in (0, 8, 16))


CASES = [
    # name, file content or None for no file, expected bootargs
    ("missing", None, BASE),
    ("valid", RECORD, f"{BASE} pp_sdtune={words(RECORD)}"),
    ("longer", RECORD + b"X" * 100, f"{BASE} pp_sdtune={words(RECORD)}"),
    ("short", RECORD[:10], f"{BASE} pp_sdtune={words(RECORD[:10])}"),
    ("empty", b"", f"{BASE} pp_sdtune={words(b'')}"),
    ("hostile", HOSTILE, f"{BASE} pp_sdtune={words(HOSTILE)}"),
]


def make(out):
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "lines.txt"), "w") as fh:
        fh.write("\n".join(builder.SDTUNE_BOOT_INI_LINES) + "\n")
    names = []
    for name, content, _expected in CASES:
        part = os.path.join(out, f"{name}.part")
        if os.path.exists(part):
            os.unlink(part)
        with open(part, "wb") as fh:
            fh.truncate(8 * 1024 * 1024)
        subprocess.run(["mformat", "-i", part, "-v", "SIM", "::"], check=True)
        other = os.path.join(out, "other.txt")
        with open(other, "w") as fh:
            fh.write("not the cache\n")
        subprocess.run(["mcopy", "-i", part, other, "::other.txt"], check=True)
        if content is not None:
            src = os.path.join(out, f"{name}.bin")
            with open(src, "wb") as fh:
                fh.write(content)
            subprocess.run(["mcopy", "-i", part, src, f"::{builder.SDTUNE_NAME}"], check=True)
        mbr = bytearray(512)
        mbr[446:462] = struct.pack("<B3sB3sII", 0, b"\0\0\0", 0x06, b"\0\0\0", 2048,
                                   8 * 1024 * 1024 // 512)
        mbr[510:512] = b"\x55\xaa"
        with open(os.path.join(out, f"{name}.img"), "wb") as img, open(part, "rb") as p:
            img.write(bytes(mbr) + bytes(2048 * 512 - 512) + p.read())
        os.unlink(part)
        names.append(name)
    with open(os.path.join(out, "cases.txt"), "w") as fh:
        fh.write("\n".join(names) + "\n")


def check(out):
    with open(os.path.join(out, "results.txt")) as fh:
        got = dict(line.split(": ", 1) for line in fh.read().splitlines() if line.startswith("CASE "))
    bad = 0
    for name, _content, expected in CASES:
        line = got.get(f"CASE {name}", "").strip()
        ok = line == f"BOOTARGS<{expected}>"
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {line}" + ("" if ok else f"\n     expected BOOTARGS<{expected}>"))
    return 1 if bad else 0


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[2] == "--check":
        sys.exit(check(sys.argv[1]))
    make(sys.argv[1])
