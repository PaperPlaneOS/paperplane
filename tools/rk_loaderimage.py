#!/usr/bin/env python3
"""The Rockchip U-Boot slot image (uboot.img) of the RK3326 loader: pack, unpack and check. Run with python3 -I.

  python3 -I tools/rk_loaderimage.py pack U_BOOT_BIN OUT [--load 0x00200000] [--copy-kib 1024] [--copies 4]
  python3 -I tools/rk_loaderimage.py unpack IMAGE OUT      the payload of the first copy
  python3 -I tools/rk_loaderimage.py info IMAGE            the header of every copy, checked; exit 1 on a bad one

The format is the one the vendor's loaderimage writes and the RK3326 miniloader reads (GPL-2.0+ source:
tools/rockchip/loaderimage.c and tools/rockchip/crc32_rk.c of the vendor U-Boot, the "--pack --uboot" path with
CONFIG_SECUREBOOT_SHA256 and no --version): COPIES copies of COPY_KIB KiB each, every copy a 2048-byte header and
then the payload, zero-filled to the end of the copy. Header, little-endian 32-bit words:

  0x00 magic "LOADER  "   0x08 version 0   0x0c reserved 0   0x10 load address   0x14 load size (the payload's
  length rounded up to 4)   0x18 CRC (below) of the rounded payload   0x1c hash length 32   0x20 SHA-256 of the
  rounded payload, load address, load size and hash length   0x40 JS hash (below) of the rounded payload
  0x44-0x7ff zero (no signature).

The vendor's x86 loaderimage binary (the one that packed the vendor U-Boot's slot) writes the JS hash at 0x40; its
published source does not, but every slot image of the vendor binary carries it, and this packer matches those bytes.

Rockchip's CRC (crc32_rk): polynomial 0x04c10db7, most significant bit first, initial value 0, no final XOR. Its
table is not the common CRC-32's (0x04c11db7). Rockchip's JS hash (js_hash): start 0x47c6a7e6, for each byte
h ^= (h << 5) + byte + (h >> 2), 32-bit. Standard library only; reads and writes only the named files.
"""

from __future__ import annotations

import argparse
import hashlib
import struct
import sys

MAGIC = b"LOADER  "
HEADER_BYTES = 2048
HASH_LEN = 32
DEFAULT_LOAD = 0x00200000
DEFAULT_COPY_KIB = 1024
DEFAULT_COPIES = 4
CRC_POLY = 0x04C10DB7
JS_HASH_SEED = 0x47C6A7E6
# magic, version, reserved0, load_addr, load_size, crc32, hash_len, hash, js_hash
HEADER = struct.Struct("<8sIIIIII32sI")


class LoaderImageError(Exception):
    pass


def _crc_table() -> tuple:
    table = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ CRC_POLY) if c & 0x80000000 else (c << 1)
        table.append(c & 0xFFFFFFFF)
    return tuple(table)


CRC_TABLE = _crc_table()


def crc32_rk(data: bytes, crc: int = 0) -> int:
    """crc32_rk() of the vendor's tools/rockchip/crc32_rk.c."""
    table = CRC_TABLE
    for byte in data:
        crc = table[((crc >> 24) ^ byte) & 0xFF] ^ ((crc << 8) & 0xFFFFFFFF)
    return crc


def js_hash(data: bytes, h: int = JS_HASH_SEED) -> int:
    """Rockchip's JS hash, as the vendor loaderimage binary stores it at header offset 0x40."""
    for byte in data:
        h = (h ^ ((h << 5) + byte + (h >> 2))) & 0xFFFFFFFF
    return h


def header_hash(payload: bytes, load: int, size: int) -> bytes:
    """The header's SHA-256: the payload, then load address, size and hash length as 32-bit little-endian words."""
    return hashlib.sha256(payload + struct.pack("<III", load, size, HASH_LEN)).digest()


def pack(payload: bytes, load: int = DEFAULT_LOAD, copy_kib: int = DEFAULT_COPY_KIB,
         copies: int = DEFAULT_COPIES) -> bytes:
    """uboot.img from a U-Boot binary: the vendor's `loaderimage --pack --uboot IN OUT LOAD --size COPY_KIB COPIES`."""
    if copy_kib <= 0 or copy_kib % 64:
        raise LoaderImageError(f"copy size {copy_kib} KiB is not a positive multiple of 64 KiB")
    if copies <= 0:
        raise LoaderImageError(f"{copies} copies")
    if not 0 <= load <= 0xFFFFFFFF:
        raise LoaderImageError(f"load address {load:#x} is not 32-bit")
    copy_bytes = copy_kib * 1024
    if not payload:
        raise LoaderImageError("empty payload")
    if len(payload) > copy_bytes - HEADER_BYTES:
        raise LoaderImageError(f"payload is {len(payload)} bytes, more than the {copy_bytes - HEADER_BYTES} a "
                               f"{copy_kib} KiB copy holds after its header")
    size = (len(payload) + 3) & ~3
    body = payload + b"\0" * (size - len(payload))
    header = HEADER.pack(MAGIC, 0, 0, load, size, crc32_rk(body), HASH_LEN, header_hash(body, load, size),
                         js_hash(body))
    copy = header + b"\0" * (HEADER_BYTES - len(header)) + body
    copy += b"\0" * (copy_bytes - len(copy))
    return copy * copies


def read_header(copy: bytes) -> dict:
    """The fields of one copy's header, checked against the payload it describes."""
    if len(copy) < HEADER_BYTES:
        raise LoaderImageError(f"{len(copy)} bytes: shorter than a header")
    magic, version, reserved0, load, size, crc, hash_len, digest, js = HEADER.unpack_from(copy, 0)
    if magic != MAGIC:
        raise LoaderImageError(f"magic {magic!r}, not {MAGIC!r}")
    if size == 0 or size % 4 or HEADER_BYTES + size > len(copy):
        raise LoaderImageError(f"load size {size} does not fit the copy of {len(copy)} bytes")
    body = copy[HEADER_BYTES:HEADER_BYTES + size]
    found_crc = crc32_rk(body)
    if found_crc != crc:
        raise LoaderImageError(f"CRC {crc:08x} in the header, {found_crc:08x} of the payload")
    if hash_len != HASH_LEN or digest != header_hash(body, load, size):
        raise LoaderImageError("SHA-256 in the header does not match the payload")
    if js != js_hash(body):
        raise LoaderImageError(f"JS hash {js:08x} in the header, {js_hash(body):08x} of the payload")
    if version or reserved0:
        raise LoaderImageError(f"version {version} reserved {reserved0}: a versioned image (not written here)")
    if any(copy[HEADER.size:HEADER_BYTES]):
        raise LoaderImageError("header bytes after the JS hash are not zero (a signed image?)")
    return {"load": load, "size": size, "crc32": crc, "sha256_field": digest.hex(),
            "js_hash": js, "payload_sha256": hashlib.sha256(body).hexdigest()}


def info(image: bytes, copy_kib: int = DEFAULT_COPY_KIB) -> list:
    """Every copy's header (read_header); refuses an image that is not whole copies or whose copies differ."""
    copy_bytes = copy_kib * 1024
    if not image or len(image) % copy_bytes:
        raise LoaderImageError(f"{len(image)} bytes is not a whole number of {copy_kib} KiB copies")
    copies = [image[i:i + copy_bytes] for i in range(0, len(image), copy_bytes)]
    headers = [read_header(c) for c in copies]
    if any(c != copies[0] for c in copies[1:]):
        raise LoaderImageError("the copies differ")
    return headers


def unpack(image: bytes, copy_kib: int = DEFAULT_COPY_KIB) -> bytes:
    """The payload of the first copy, as its header's size gives it (rounded up to 4 bytes)."""
    head = info(image, copy_kib)[0]
    return image[HEADER_BYTES:HEADER_BYTES + head["size"]]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pack")
    p.add_argument("payload")
    p.add_argument("out")
    p.add_argument("--load", default=hex(DEFAULT_LOAD))
    p.add_argument("--copy-kib", type=int, default=DEFAULT_COPY_KIB)
    p.add_argument("--copies", type=int, default=DEFAULT_COPIES)
    u = sub.add_parser("unpack")
    u.add_argument("image")
    u.add_argument("out")
    i = sub.add_parser("info")
    i.add_argument("image")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "pack":
            with open(args.payload, "rb") as fh:
                data = pack(fh.read(), int(args.load, 0), args.copy_kib, args.copies)
            with open(args.out, "wb") as fh:
                fh.write(data)
            head = info(data, args.copy_kib)[0]
            print(f"packed {args.out}: load {head['load']:#010x} size {head['size']} crc32 {head['crc32']:08x} "
                  f"sha256 {hashlib.sha256(data).hexdigest()}")
        elif args.cmd == "unpack":
            with open(args.image, "rb") as fh:
                data = unpack(fh.read())
            with open(args.out, "wb") as fh:
                fh.write(data)
        else:
            with open(args.image, "rb") as fh:
                data = fh.read()
            for n, head in enumerate(info(data)):
                print(f"copy {n}: load {head['load']:#010x} size {head['size']} crc32 {head['crc32']:08x} "
                      f"payload_sha256 {head['payload_sha256']}")
    except (OSError, LoaderImageError) as exc:
        print(f"rk_loaderimage: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
