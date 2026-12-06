#!/usr/bin/env python3
"""Host tests for tools/rk_loaderimage.py, the packer of the RK3326 U-Boot slot image (uboot.img).

Run with: python3 -I tests/unit/test_rk_loaderimage.py

The format's constants are the vendor's (tools/rockchip/loaderimage.c and crc32_rk.c of the BSP U-Boot pinned in
chips/rk3326/chip.json u_boot.source). The repack of U-Boot D's u-boot.bin must give D's slot image byte for byte
(its SHA-256 in locks/chips/rk3326/chip.json): run when the build cache holds D's build, skipped otherwise (nothing is
built here).

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import hashlib
import importlib.util
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rk = load("rk_loaderimage", "tools/rk_loaderimage.py")
pkg = load("pkg", "tools/pkg.py")
MIB = 1024 * 1024


def crc_bitwise(data: bytes) -> int:
    """crc32_rk one bit at a time, from the polynomial: an independent model of the table-driven code."""
    crc = 0
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C10DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


class Checksums(unittest.TestCase):
    def test_the_crc_table_is_the_vendors(self):
        # The first and last entries of crc_table[] in the vendor's tools/rockchip/crc32_rk.c.
        self.assertEqual(rk.CRC_TABLE[:4], (0x00000000, 0x04C10DB7, 0x09821B6E, 0x0D4316D9))
        self.assertEqual(rk.CRC_TABLE[8], 0x26086DB8)
        self.assertNotEqual(rk.CRC_TABLE[1], 0x04C11DB7)  # not the common CRC-32 polynomial

    def test_crc_matches_a_bitwise_model(self):
        for data in (b"", b"\0", b"123456789", bytes(range(256)) * 3, b"\xff" * 1027):
            with self.subTest(len=len(data)):
                self.assertEqual(rk.crc32_rk(data), crc_bitwise(data))

    def test_js_hash_of_nothing_is_its_seed(self):
        self.assertEqual(rk.js_hash(b""), 0x47C6A7E6)
        h = 0x47C6A7E6
        h = (h ^ ((h << 5) + 0x41 + (h >> 2))) & 0xFFFFFFFF
        self.assertEqual(rk.js_hash(b"A"), h)


class Pack(unittest.TestCase):
    def test_layout_of_a_packed_image(self):
        payload = bytes(range(251)) * 41  # 10291 bytes: not a multiple of 4
        image = rk.pack(payload)
        self.assertEqual(len(image), 4 * MIB)
        copy = image[:MIB]
        self.assertEqual([image[i * MIB:(i + 1) * MIB] for i in range(4)], [copy] * 4)
        magic, version, reserved, load, size, crc, hash_len = struct.unpack_from("<8sIIIIII", copy, 0)
        self.assertEqual((magic, version, reserved, load, hash_len), (b"LOADER  ", 0, 0, 0x00200000, 32))
        self.assertEqual(size, 10292)
        body = payload + b"\0"
        self.assertEqual(crc, crc_bitwise(body))
        self.assertEqual(copy[0x20:0x40], hashlib.sha256(body + struct.pack("<III", load, size, 32)).digest())
        self.assertEqual(struct.unpack_from("<I", copy, 0x40)[0], rk.js_hash(body))
        self.assertFalse(any(copy[0x44:2048]))
        self.assertEqual(copy[2048:2048 + len(payload)], payload)
        self.assertFalse(any(copy[2048 + len(payload):]))
        self.assertEqual(rk.unpack(image), body)
        self.assertEqual(rk.info(image)[0]["load"], 0x00200000)

    def test_size_limits(self):
        room = MIB - 2048
        self.assertEqual(len(rk.pack(b"\x01" * room)), 4 * MIB)
        with self.assertRaises(rk.LoaderImageError):
            rk.pack(b"\x01" * (room + 1))
        with self.assertRaises(rk.LoaderImageError):
            rk.pack(b"")
        with self.assertRaises(rk.LoaderImageError):
            rk.pack(b"x", copy_kib=1000)

    def test_info_refuses_damaged_images(self):
        good = rk.pack(b"U-Boot" * 100)
        cases = {
            "magic": lambda b: b.__setitem__(0, 0x4D),
            "payload byte": lambda b: b.__setitem__(2048 + 10, b[2048 + 10] ^ 1),
            "crc field": lambda b: b.__setitem__(0x18, b[0x18] ^ 1),
            "js hash": lambda b: b.__setitem__(0x40, b[0x40] ^ 1),
            "signature area": lambda b: b.__setitem__(0x400, 1),
            "second copy": lambda b: b.__setitem__(MIB + 3000, 1),
        }
        for name, damage in cases.items():
            with self.subTest(name):
                bad = bytearray(good)
                damage(bad)
                with self.assertRaises(rk.LoaderImageError):
                    rk.info(bytes(bad))
        with self.assertRaises(rk.LoaderImageError):
            rk.info(good[:-1])

    def test_command_line_pack_and_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, out = os.path.join(tmp, "u-boot.bin"), os.path.join(tmp, "uboot.img")
            with open(src, "wb") as fh:
                fh.write(b"\xaa" * 4097)
            tool = [sys.executable, "-I", os.path.join(ROOT, "tools", "rk_loaderimage.py")]
            run = subprocess.run(tool + ["pack", src, out, "--load", "0x00200000"], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            with open(out, "rb") as fh:
                self.assertEqual(fh.read(), rk.pack(b"\xaa" * 4097))
            run = subprocess.run(tool + ["info", out], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout.count("load 0x00200000 size 4100"), 4)
            with open(out, "r+b") as fh:
                fh.seek(5000)
                fh.write(b"\0")
            run = subprocess.run(tool + ["info", out], capture_output=True, text=True)
            self.assertEqual(run.returncode, 1)


class RepackUBootD(unittest.TestCase):
    def test_d_repacks_to_its_slot_image_byte_for_byte(self):
        with open(os.path.join(ROOT, "locks", "chips", "rk3326", "chip.json")) as fh:
            want = json.load(fh)["locked"]["u_boot"]["variants"]["D"]["sha256"]
        try:
            entry = os.path.join(pkg.build_dir(), pkg.key("u-boot-rockchip-bsp", ROOT))
        except Exception as exc:  # noqa: BLE001 (any reason the key cannot be made: no D build to compare)
            self.skipTest(f"no build cache key for u-boot-rockchip-bsp: {exc}")
        if not os.path.isfile(os.path.join(entry, "u-boot.bin")):
            self.skipTest(f"the build cache has no U-Boot D build ({entry})")
        with open(os.path.join(entry, "u-boot.bin"), "rb") as fh:
            payload = fh.read()
        with open(os.path.join(entry, "uboot.img"), "rb") as fh:
            built = fh.read()
        self.assertEqual(hashlib.sha256(built).hexdigest(), want)
        packed = rk.pack(payload, 0x00200000, 1024, 4)
        self.assertEqual(hashlib.sha256(packed).hexdigest(), want)
        self.assertEqual(rk.unpack(built)[:len(payload)], payload)


if __name__ == "__main__":
    unittest.main()
