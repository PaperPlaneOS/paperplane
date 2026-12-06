#!/usr/bin/env python3
"""Host tests for tools/rk_trustimage.py (the RK3326 trust image) and the image builder's trust check
(image/boot/rockchip.py assemble_loader and trust_report: the BL31-only image of prebuilt/bootloader/).

Run with: python3 -I tests/unit/test_rk_trustimage.py

The pinned trust.img (rkbin BL31 v1.34 in five segments, no BL32) must repack byte for byte, which shows the packer
writes the format as the vendor's binary did; an image with a BL32 added then repacks without it to the same bytes,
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
from image.boot import rockchip  # noqa: E402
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
                          ("BL31", 0x70000)])
        self.assertEqual(struct.unpack_from("<I", data, 12)[0], (5 << 16) | ((0x320 + 5 * 48) >> 2))
        self.assertIn(b"bl31-v1.34", data)
        with self.assertRaises(rt.TrustImageError):
            rt.repack(data, ("BL32",))

    def test_dropping_a_bl32_keeps_every_bl31_byte_in_place(self):
        data = trust()
        parsed = rt.read(data)
        bl32 = {"id": "BL32", "load": 0x08400000, "data": bytes(range(256)) * 8}
        with_bl32 = rt.pack(parsed["version"], parsed["flags"], parsed["components"] + [bl32])
        self.assertEqual([c["id"] for c in rt.read(with_bl32)["components"]], ["BL31"] * 5 + ["BL32"])
        end = 2048 + sum(len(c["data"]) for c in parsed["components"])
        for copy in (0, 2 * MIB):
            self.assertEqual(with_bl32[copy + 2048:copy + end], data[copy + 2048:copy + end])
        self.assertEqual(rt.repack(with_bl32, ("BL32",)), data)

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
    def test_each_variant_assembles_to_its_range_with_the_bl31_only_trust_image(self):
        chip = locks.read(ROOT, "chips/rk3326/chip.json")
        for name, variant in chip["u_boot"]["variants"].items():
            with self.subTest(name):
                files = rockchip.variant_files(name, variant)
                if not os.path.isfile(os.path.join(ROOT, files["slot_pin"]["path"])):
                    self.skipTest(f"no {files['slot_pin']['path']}: tools/build_loader_rk3326.sh {files['loader']}")
                loader = rockchip.assemble_loader(ROOT, chip["loader"], dict(variant, slot_pin=files["slot_pin"]))
                report = rockchip.trust_report(loader)
                self.assertEqual([c["id"] for c in report["components"]], ["BL31"] * 5)
                self.assertEqual(hashlib.sha256(loader).hexdigest(), variant["loader_range_sha256"])

    def test_a_trust_image_with_bl32_is_refused(self):
        parsed = rt.read(trust())
        bl32 = {"id": "BL32", "load": 0x08400000, "data": bytes(2048)}
        loader = bytearray((rockchip.LOADER_END_SECTOR - rockchip.LOADER_FIRST_SECTOR) * 512)
        at = (rockchip.TRUST_SECTOR - rockchip.LOADER_FIRST_SECTOR) * 512
        image = rt.pack(parsed["version"], parsed["flags"], parsed["components"] + [bl32])
        loader[at:at + len(image)] = image
        with self.assertRaisesRegex(common.BuildError, "only BL31"):
            rockchip.trust_report(bytes(loader))


if __name__ == "__main__":
    unittest.main()
