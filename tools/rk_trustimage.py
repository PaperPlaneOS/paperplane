#!/usr/bin/env python3
"""The Rockchip trust image (trust.img) of the RK3326 loader: read, repack, and repack without the trusted OS (BL32).
Run with python3 -I.

  python3 -I tools/rk_trustimage.py info TRUST_IMG                 components, checked; exit 1 on a bad image
  python3 -I tools/rk_trustimage.py repack TRUST_IMG OUT [--drop BL32]
                                                                  the same components packed again, less any dropped

The format is the vendor's trust_merger (GPL-2.0+ source: tools/rockchip/trust_merger.c and .h of the vendor U-Boot):
COPIES copies of COPY_BYTES each (2 of 2 MiB), every copy a 2048-byte header and then each component's data padded
with zeros to a multiple of 2048 bytes, in header order, from byte 2048 on. Header, little-endian 32-bit words:

  0x000 tag "BL3X"   0x004 version (BCD major << 8 | BCD minor)   0x008 flags (SHA mode | RSA mode << 4)
  0x00c (components << 16) | (sign offset >> 2)   0x010 reserved   0x020 RSA N, E, C (256 bytes each, zero: unsigned)
  0x320 per component: SHA-256 of its padded data (32 bytes), load address, its padded size in 512-byte sectors (the
        vendor binary writes it; its published source leaves the word zero), two zero words
  sign offset (0x320 + 48 * components): signature, 256 bytes (zero)
  sign offset + 256: per component: id ("BL31", "BL32"), storage sector (from the copy's start), size in sectors, 0

The ELF of a BL3x is split into one component per PT_LOAD segment by the packer, so a repack takes each component's
bytes as they are: nothing is rebuilt from an ELF. Standard library only; reads and writes only the named files.
"""

from __future__ import annotations

import argparse
import hashlib
import struct
import sys

TAG = b"BL3X"
HEADER_BYTES = 2048
ALIGN = 2048
SECTOR = 512
COPY_BYTES = 2 * 1024 * 1024
COPIES = 2
COMPONENT_DATA_AT = 0x320  # sizeof(TRUST_HEADER): 4 words, 4 reserved, 3 x 64 RSA words
COMPONENT_DATA_BYTES = 48
SIGNATURE_BYTES = 256
TABLE_ENTRY_BYTES = 16


class TrustImageError(Exception):
    pass


def read(image: bytes) -> dict:
    """{"version", "flags", "components": [{"id", "load", "data"}]}: the image checked (tag, both copies equal, every
    component's hash and sector size, its place in order from 2048, zeros elsewhere in the copy and the header)."""
    if len(image) != COPIES * COPY_BYTES:
        raise TrustImageError(f"{len(image)} bytes, not {COPIES} copies of {COPY_BYTES}")
    copy = image[:COPY_BYTES]
    if any(image[i * COPY_BYTES:(i + 1) * COPY_BYTES] != copy for i in range(1, COPIES)):
        raise TrustImageError("the copies differ")
    tag, version, flags, size = struct.unpack_from("<4sIII", copy, 0)
    if tag != TAG:
        raise TrustImageError(f"tag {tag!r}, not {TAG!r}")
    count, sign_at = size >> 16, (size & 0xFFFF) * 4
    if not 0 < count <= 16 or sign_at != COMPONENT_DATA_AT + count * COMPONENT_DATA_BYTES:
        raise TrustImageError(f"size word {size:#x}: {count} components, signature at {sign_at}")
    table_at = sign_at + SIGNATURE_BYTES
    if table_at + count * TABLE_ENTRY_BYTES > HEADER_BYTES:
        raise TrustImageError("the component table does not fit the header")
    if any(copy[16:COMPONENT_DATA_AT]) or any(copy[sign_at:table_at]) or \
            any(copy[table_at + count * TABLE_ENTRY_BYTES:HEADER_BYTES]):
        raise TrustImageError("reserved, RSA or signature bytes are not zero (a signed image?)")
    components, at = [], HEADER_BYTES
    for i in range(count):
        o = COMPONENT_DATA_AT + i * COMPONENT_DATA_BYTES
        digest, load, sectors, r1, r2 = struct.unpack_from("<32sIIII", copy, o)
        cid, storage, size_sectors, r3 = struct.unpack_from("<4sIII", copy, table_at + i * TABLE_ENTRY_BYTES)
        data = copy[storage * SECTOR:(storage + size_sectors) * SECTOR]
        if storage * SECTOR != at or (r1, r2, r3) != (0, 0, 0) or sectors != size_sectors:
            raise TrustImageError(f"component {i} ({cid!r}): storage {storage}, sectors {sectors}/{size_sectors}, "
                                  "not in order or not as the packer writes it")
        if size_sectors * SECTOR % ALIGN or hashlib.sha256(data).digest() != digest:
            raise TrustImageError(f"component {i} ({cid!r}): size or SHA-256 does not match its data")
        components.append({"id": cid.decode("ascii"), "load": load, "data": data})
        at += len(data)
    if any(copy[at:]):
        raise TrustImageError("bytes after the last component are not zero")
    return {"version": version, "flags": flags, "components": components}


def pack(version: int, flags: int, components: list) -> bytes:
    """A trust image of components [{"id", "load", "data"}], as the vendor's trust_merger lays it out (read)."""
    if not components:
        raise TrustImageError("no components")
    count = len(components)
    sign_at = COMPONENT_DATA_AT + count * COMPONENT_DATA_BYTES
    copy = bytearray(COPY_BYTES)
    struct.pack_into("<4sIII", copy, 0, TAG, version, flags, (count << 16) | (sign_at >> 2))
    at = HEADER_BYTES
    for i, c in enumerate(components):
        data = c["data"] + b"\0" * (-len(c["data"]) % ALIGN)
        if at + len(data) > COPY_BYTES:
            raise TrustImageError("the components do not fit one copy")
        struct.pack_into("<32sIIII", copy, COMPONENT_DATA_AT + i * COMPONENT_DATA_BYTES,
                         hashlib.sha256(data).digest(), c["load"], len(data) // SECTOR, 0, 0)
        struct.pack_into("<4sIII", copy, sign_at + SIGNATURE_BYTES + i * TABLE_ENTRY_BYTES,
                         c["id"].encode("ascii"), at // SECTOR, len(data) // SECTOR, 0)
        copy[at:at + len(data)] = data
        at += len(data)
    return bytes(copy) * COPIES


def repack(image: bytes, drop=()) -> bytes:
    """The image's components packed again, less those whose id is in drop (the BL31-only image: drop=("BL32",))."""
    parsed = read(image)
    kept = [c for c in parsed["components"] if c["id"] not in drop]
    if len(kept) == len(parsed["components"]) and drop:
        raise TrustImageError(f"no component {', '.join(drop)} to drop")
    return pack(parsed["version"], parsed["flags"], kept)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("info")
    i.add_argument("image")
    r = sub.add_parser("repack")
    r.add_argument("image")
    r.add_argument("out")
    r.add_argument("--drop", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        with open(args.image, "rb") as fh:
            image = fh.read()
        if args.cmd == "info":
            parsed = read(image)
            print(f"version {parsed['version']:#06x} flags {parsed['flags']:#04x}")
            for n, c in enumerate(parsed["components"]):
                print(f"{n} {c['id']} load {c['load']:#010x} bytes {len(c['data'])} "
                      f"sha256 {hashlib.sha256(c['data']).hexdigest()}")
        else:
            data = repack(image, tuple(args.drop))
            with open(args.out, "wb") as fh:
                fh.write(data)
            print(f"repacked {args.out}: sha256 {hashlib.sha256(data).hexdigest()}")
    except (OSError, TrustImageError) as exc:
        print(f"rk_trustimage: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
