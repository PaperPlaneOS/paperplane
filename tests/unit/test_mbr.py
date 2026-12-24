#!/usr/bin/env python3
"""Host tests for the image's sector 0 (image/common.py build_mbr).

Run with: python3 -I tests/unit/test_mbr.py

Every family's sector 0, with 1000 random disk signatures and the extremes, must not read as an archive: bsdtar
(libarchive, as Raspberry Pi Imager uses it) tries every format and filter it has. Skipped without bsdtar.

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import importlib.util
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load(name, rel):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rockchip = load("image.boot.rockchip", "image/boot/rockchip.py")
extlinux = load("image.boot.extlinux", "image/boot/extlinux.py")
common = sys.modules["image.common"]
FAMILIES = {"rk3326-extlinux": rockchip, "h700-extlinux": extlinux}
BSDTAR = shutil.which("bsdtar")
OCTAL = set(b"01234567 \0")


def signatures():
    rng = random.Random(0x5050)
    return [0, 0xFFFFFFFF, 0x80808080, 0xEF434EAB] + [rng.getrandbits(32) for _ in range(1000)]


class Marker(unittest.TestCase):
    def test_the_marker_is_ascii_inside_the_unread_bootstrap_area(self):
        marker = common.MBR_MARKER
        self.assertLessEqual(len(marker), 440)
        self.assertTrue(marker.startswith(b"PaperPlane"))
        self.assertTrue(all(b == 0 or 0x20 <= b < 0x7F for b in marker))
        for name, fam in FAMILIES.items():
            with self.subTest(name):
                self.assertGreaterEqual(fam.LOADER_FIRST_SECTOR, 1)

    def test_the_tar_checksum_field_is_not_octal(self):
        # libarchive's tar reader rejects a header whose checksum field (bytes 148-155) holds any other byte.
        mbr = common.build_mbr(0, common.LAYOUT)
        self.assertTrue(set(mbr[148:156]).isdisjoint(OCTAL), mbr[148:156])

    def test_the_marker_is_every_familys_sector_0(self):
        for name, fam in FAMILIES.items():
            for signature in signatures()[:50]:
                mbr = common.build_mbr(signature, fam.LAYOUT)
                with self.subTest(name, signature=hex(signature)):
                    self.assertEqual(len(mbr), 512)
                    self.assertEqual(mbr[:440], common.MBR_MARKER.ljust(440, b"\0"))
                    self.assertEqual(mbr[440:444], struct.pack("<I", signature))
                    self.assertEqual(mbr[510:512], b"\x55\xaa")
                    # U-Boot's part_dos takes a sector with "FAT" here for a volume, not a partition table.
                    self.assertNotEqual(mbr[0x36:0x39], b"FAT")
                    self.assertNotEqual(mbr[0x52:0x57], b"FAT32")


class Entries(unittest.TestCase):
    """The partition table: BOOT (1), SYSTEM-A (2) and SYSTEM-B (4) in the image; entry 3 (GAMES) is empty until the
    first boot adds it."""

    def entries(self, mbr):
        return [struct.unpack_from("<B3sB3sII", mbr, 446 + 16 * n) for n in range(4)]

    def test_entries_1_2_and_4(self):
        for name, fam in FAMILIES.items():
            with self.subTest(name):
                e = self.entries(common.build_mbr(0x12345678, fam.LAYOUT))
                self.assertEqual([(x[0], x[2], x[4], x[5]) for x in e],
                                 [(0, 0x0B, 32768, 524288), (0, 0x83, 557056, 2097152), (0, 0, 0, 0),
                                  (0, 0x83, 2654208, 2097152)])
                self.assertEqual(e[3][1], common.chs(2654208))
                self.assertEqual(e[3][3], common.chs(2654208 + 2097152 - 1))

    def test_the_layout(self):
        lay = common.LAYOUT
        self.assertEqual((lay.p2_fs_sectors, lay.image_sectors, lay.image_sectors * 512), (1310720, 1867776, 956301312))
        self.assertEqual(lay.p3_start, 4751360)
        self.assertEqual(lay.p3_start % 8192, 0, "a 4 MiB boundary")
        self.assertEqual(lay.p3_start - (lay.p4_start + lay.p4_sectors), 0, "SYSTEM-B ends on a 4 MiB boundary")
        lay.check(32768)
        for change, why in (({"p2_fs_sectors": 2097153}, "does not fit p2"),
                            ({"p4_start": 2654207}, "must follow SYSTEM-A"),
                            ({"p4_sectors": 1048576}, "must follow SYSTEM-A"),
                            ({"p3_start": 4743168}, "not a 4 MiB boundary after SYSTEM-B"),
                            ({"p3_start": 4751361}, "not a 4 MiB boundary")):
            with self.subTest(change):
                with self.assertRaisesRegex(common.BuildError, why):
                    common.dataclasses.replace(lay, **change).check(32768)


@unittest.skipUnless(BSDTAR, "bsdtar not found")
class NotAnArchive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pp-mbr-")
        self.addCleanup(shutil.rmtree, self.tmp)

    def bsdtar(self, path):
        r = subprocess.run([BSDTAR, "-tf", path], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout + r.stderr

    def test_the_check_finds_the_case_that_failed(self):
        # The old sector 0 (no marker) of the image Raspberry Pi Imager refused reads as a tar archive.
        mbr = bytearray(common.build_mbr(0xEF434EAB, common.LAYOUT))
        mbr[:len(common.MBR_MARKER)] = bytes(len(common.MBR_MARKER))
        # That image's table: entry 2 of 1048576 sectors (CHS end included), no entry 4.
        mbr[446 + 16 + 5:446 + 16 + 8] = common.chs(557056 + 1048576 - 1)
        mbr[446 + 16 + 12:446 + 16 + 16] = struct.pack("<I", 1048576)
        mbr[446 + 48:446 + 64] = bytes(16)
        path = os.path.join(self.tmp, "old.bin")
        with open(path, "wb") as fh:
            fh.write(mbr)
        rc, out = self.bsdtar(path)
        self.assertNotIn("Unrecognized archive format", out)

    def test_no_signature_makes_sector_0_an_archive(self):
        cases = [(name, s) for name, fam in FAMILIES.items() for s in signatures()]

        def check(case):
            name, signature = case
            path = os.path.join(self.tmp, f"{name}-{signature:08x}.bin")
            with open(path, "wb") as fh:
                fh.write(common.build_mbr(signature, FAMILIES[name].LAYOUT))
            rc, out = self.bsdtar(path)
            os.unlink(path)
            return name, signature, rc, out

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(check, cases))
        bad = [(n, hex(s), rc, out.strip()) for n, s, rc, out in results
               if rc == 0 or "Unrecognized archive format" not in out]
        self.assertEqual(bad, [])
        self.assertEqual(len(results), 2 * len(signatures()))


if __name__ == "__main__":
    unittest.main()
