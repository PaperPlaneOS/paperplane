#!/usr/bin/env python3
"""Host tests for tools/rk_trustimage.py (the RK3326 trust image) and the image builder's trust variants
(image/boot/bootini.py assemble_loader: "bl31" is the pinned trust.img without its BL32 component).

Run with: python3 -I tests/unit/test_rk_trustimage.py

The pinned trust.img (prebuilt/bootloader/trust.img: rkbin BL31 v1.34 in five segments and BL32 OP-TEE) must repack
byte for byte, which shows the packer writes the format as the vendor's binary did; the BL31-only image then keeps
every BL31 byte at the same place. Host only, standard library only; no bytecode.
"""

import hashlib
import json
import os
import struct
import sys
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import rk_trustimage as rt  # noqa: E402
import locks  # noqa: E402
from image.boot import bootini  # noqa: E402
from image import common  # noqa: E402

TRUST = os.path.join(ROOT, "prebuilt", "bootloader", "trust.img")
MIB = 1024 * 1024


def trust():
    with open(TRUST, "rb") as fh:
        return fh.read()


class Format(unittest.TestCase):
    def test_pinned_trust_image_repacks_byte_for_byte(self):
        data = trust()
        with open(os.path.join(ROOT, "prebuilt", "PREBUILT.json")) as fh:
            listing = json.load(fh)["files"]["bootloader/trust.img"]
        self.assertEqual(hashlib.sha256(data).hexdigest(), listing["sha256"])
        self.assertEqual(rt.repack(data), data)
        parsed = rt.read(data)
        self.assertEqual((parsed["version"], parsed["flags"]), (0x0100, 0x33))
        self.assertEqual([(c["id"], c["load"]) for c in parsed["components"]],
                         [("BL31", 0x40000), ("BL31", 0x66000), ("BL31", 0x6A000), ("BL31", 0x6C000),
                          ("BL31", 0x70000), ("BL32", 0x08400000)])

    def test_bl31_only_keeps_every_bl31_byte_in_place(self):
        data = trust()
        bl31 = rt.repack(data, ("BL32",))
        self.assertEqual(len(bl31), len(data))
        parsed = rt.read(bl31)
        self.assertEqual([c["id"] for c in parsed["components"]], ["BL31"] * 5)
        # Same data from sector 4 to the end of the last BL31 segment; the BL32 bytes are gone; only the header
        # (count, signature offset, table) differs.
        end = 2048 + sum(len(c["data"]) for c in parsed["components"])
        for copy in (0, 2 * MIB):
            self.assertEqual(bl31[copy + 2048:copy + end], data[copy + 2048:copy + end])
            self.assertFalse(any(bl31[copy + end:copy + 2 * MIB]))
        self.assertEqual(struct.unpack_from("<I", bl31, 12)[0], (5 << 16) | ((0x320 + 5 * 48) >> 2))
        self.assertEqual(bl31[:0x320 + 5 * 48], data[:12] + struct.pack("<I", (5 << 16) | 260) + data[16:0x320 + 5 * 48])
        self.assertIn(b"bl31-v1.34", bl31)
        with self.assertRaises(rt.TrustImageError):
            rt.repack(bl31, ("BL32",))

    def test_damaged_images_are_refused(self):
        data = trust()
        cases = {"tag": 0, "header hash": 0x320, "a BL31 byte": 2048 + 100, "signature area": 0x320 + 6 * 48 + 5,
                 "second copy": 2 * MIB + 5000, "after the data": 2048 + 663552}
        for name, at in cases.items():
            with self.subTest(name):
                bad = bytearray(data)
                bad[at] ^= 1
                with self.assertRaises(rt.TrustImageError):
                    rt.read(bytes(bad))
        with self.assertRaises(rt.TrustImageError):
            rt.read(data[:-1])


class Variants(unittest.TestCase):
    def test_each_variant_assembles_to_its_range_with_its_trust(self):
        chip = locks.read(ROOT, "chips/rk3326/chip.json")
        for name in ("D", "DB"):
            with self.subTest(name):
                variant = chip["u_boot"]["variants"][name]
                loader = bootini.assemble_loader(ROOT, chip["loader"], variant)
                report = bootini.trust_report(loader)
                ids = [c["id"] for c in report["components"]]
                self.assertEqual("BL32" in ids, bootini.variant_trust(variant) == "optee")
                self.assertEqual(hashlib.sha256(loader).hexdigest(), variant["loader_range_sha256"])
        with self.assertRaises(common.BuildError):
            bootini.assemble_loader(ROOT, chip["loader"], dict(chip["u_boot"]["variants"]["D"], trust="bl31"))
        with self.assertRaises(common.BuildError):
            bootini.variant_trust({"trust": "none"})


if __name__ == "__main__":
    unittest.main()
