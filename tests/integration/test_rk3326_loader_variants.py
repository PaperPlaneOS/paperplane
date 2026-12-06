#!/usr/bin/env python3
"""The RK3326 loader comparison images: the test kits uboot-d and uboot-db (U-Boot D with today's trust image or the
BL31-only one) and uboot-t1, uboot-t2 and uboot-t3 (the mainline U-Boot builds with the BL31-only trust image) built for
the R36S into a scratch folder.

Run with: python3 -I tests/integration/test_rk3326_loader_variants.py

Each image carries its variant's U-Boot slot and trust image and is byte for byte the same as the others outside
sectors 16384-32767, so a card takes another variant by those sectors alone. The mainline images carry the extlinux
files, their boot command reads what the builder wrote, and no load address touches BL31. Skipped when the mainline U-Boot builds are not in work/ (tools/build_loader_rk3326.sh).

Host only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402
from image.boot import bootini  # noqa: E402

SECTOR = 512
SWAP = (16384 * SECTOR, 32768 * SECTOR)
VARIANTS = ("D", "DB", "T1", "T2", "T3")
MAINLINE = ("T1", "T2", "T3")


class LoaderVariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        chip = locks.read(ROOT, "chips/rk3326/chip.json")
        cls.variants = chip["u_boot"]["variants"]
        for name in MAINLINE:
            v = cls.variants[name]
            if not os.path.isfile(os.path.join(ROOT, v["default_dir"], v["loader"], "uboot.img")):
                raise unittest.SkipTest(f"no mainline U-Boot build {v['loader']} in {v['default_dir']}")
        cls.tmp = tempfile.mkdtemp(prefix="pp-loader-variants-")
        cls.images, cls.manifests = {}, {}
        for name in VARIANTS:
            out, work = os.path.join(cls.tmp, name), os.path.join(cls.tmp, name + "-work")
            run = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "build_image.py"), "--device", "r36s",
                                  "--test", os.path.join(ROOT, "tests", "kits", f"uboot-{name.lower()}"),
                                  "--out", out, "--work-dir", work], capture_output=True, text=True)
            if run.returncode:
                raise AssertionError(f"uboot-{name.lower()}: {run.stdout}{run.stderr}")
            image = glob.glob(os.path.join(out, "*.img"))[0]
            with open(image, "rb") as fh:
                cls.images[name] = fh.read()
            with open(glob.glob(os.path.join(out, "*.manifest.json"))[0]) as fh:
                cls.manifests[name] = json.load(fh)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_images_differ_only_in_the_u_boot_slot_and_trust_image(self):
        base = self.images["D"]
        for name in VARIANTS:
            with self.subTest(name):
                image = self.images[name]
                self.assertEqual(len(image), len(base))
                self.assertEqual(image[:SWAP[0]], base[:SWAP[0]])
                self.assertEqual(image[SWAP[1]:], base[SWAP[1]:])
        self.assertEqual(len({self.images[n][SWAP[0]:SWAP[1]] for n in VARIANTS}), len(VARIANTS))
        self.assertEqual(len({m["build_id"] for m in self.manifests.values()}), 1)

    def test_each_image_has_its_variants_slot_and_trust(self):
        for name in VARIANTS:
            with self.subTest(name):
                v, m, image = self.variants[name], self.manifests[name], self.images[name]
                slot = image[16384 * SECTOR:24576 * SECTOR]
                self.assertEqual(hashlib.sha256(slot).hexdigest(), v["sha256"])
                self.assertEqual(hashlib.sha256(image[64 * SECTOR:32768 * SECTOR]).hexdigest(),
                                 v["loader_range_sha256"])
                ids = [c["id"] for c in m["u_boot"]["trust"]["components"]]
                self.assertEqual(ids, ["BL31"] * 5 + (["BL32"] if bootini.variant_trust(v) == "optee" else []))
                self.assertEqual(m["u_boot"]["variant"], name)

    def test_mainline_images_boot_command_and_memory(self):
        for name in MAINLINE:
            with self.subTest(name):
                m = self.manifests[name]["u_boot_mainline"]
                self.assertIn("sysboot mmc 0:1 any ${scriptaddr} /extlinux/extlinux.conf", m["command"])
                forbidden = [w for _a, _b, w in m["memory"]["forbidden"]]
                self.assertEqual(forbidden, ["BL31"])
                files = self.manifests[name]["extlinux"]["files"]
                self.assertEqual(sorted(files), ["extlinux/extlinux.conf", "extlinux/fallback.conf"])
                self.assertIn("pp_testlog=1 ${pp_sdtune} pp_lz=1", files["extlinux/extlinux.conf"]["text"])
        self.assertIsNone(self.manifests["D"]["u_boot_mainline"])
        self.assertEqual(self.manifests["D"]["extlinux"], self.manifests["T1"]["extlinux"])


if __name__ == "__main__":
    unittest.main()
