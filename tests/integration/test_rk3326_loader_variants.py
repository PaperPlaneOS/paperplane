#!/usr/bin/env python3
"""The RK3326 U-Boot variants in an image: the testlog kit's R36S image (variant T4, every device's U-Boot) and the
same kit naming variant T5 (the early data cache option), built into a scratch folder.

Run with: python3 -I tests/integration/test_rk3326_loader_variants.py

Each image carries its variant's U-Boot slot and the BL31-only trust image and is byte for byte the same as the other
outside the U-Boot slot (sectors 16384-24575), so a card takes the other variant by its slot alone. Both carry the
extlinux files, their boot command reads what the builder wrote, and no load address touches BL31. Skipped when the
U-Boot builds are not in work/ (tools/build_loader_rk3326.sh).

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

SECTOR = 512
SLOT = (16384 * SECTOR, 24576 * SECTOR)
VARIANTS = ("T4", "T5")
KIT = os.path.join(ROOT, "tests", "kits", "testlog")


class LoaderVariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        chip = locks.read(ROOT, "chips/rk3326/chip.json")
        cls.variants = chip["u_boot"]["variants"]
        for name in VARIANTS:
            v = cls.variants[name]
            if not os.path.isfile(os.path.join(ROOT, v["default_dir"], v["loader"], "uboot.img")):
                raise unittest.SkipTest(f"no U-Boot build {v['loader']} in {v['default_dir']}")
        cls.tmp = tempfile.mkdtemp(prefix="pp-loader-variants-")
        t5_kit = os.path.join(cls.tmp, "kit-t5")
        os.makedirs(t5_kit)
        with open(os.path.join(KIT, "kit.json")) as fh:
            spec = json.load(fh)
        with open(os.path.join(t5_kit, "kit.json"), "w") as fh:
            json.dump(dict(spec, name="testlog-t5", u_boot_variant="T5"), fh)
        cls.images, cls.manifests = {}, {}
        for name, kit in (("T4", KIT), ("T5", t5_kit)):
            out, work = os.path.join(cls.tmp, name), os.path.join(cls.tmp, name + "-work")
            run = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "build_image.py"), "--device", "r36s",
                                  "--test", kit, "--out", out, "--work-dir", work], capture_output=True, text=True)
            if run.returncode:
                raise AssertionError(f"{name}: {run.stdout}{run.stderr}")
            image = glob.glob(os.path.join(out, "*.img"))[0]
            with open(image, "rb") as fh:
                cls.images[name] = fh.read()
            with open(glob.glob(os.path.join(out, "*.manifest.json"))[0]) as fh:
                cls.manifests[name] = json.load(fh)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_images_differ_only_in_the_u_boot_slot(self):
        """And in BOOT's card.txt, which names the loader (LOADER=t4 or t5, the same length): the root and the build
        id are the same."""
        t4, t5 = self.images["T4"], self.images["T5"]
        self.assertEqual(len(t4), len(t5))
        self.assertEqual(t4[:SLOT[0]], t5[:SLOT[0]])
        self.assertEqual(t4[SLOT[1]:].count(b"\nLOADER=t4\n"), 1)
        self.assertEqual(t4[SLOT[1]:].replace(b"\nLOADER=t4\n", b"\nLOADER=t5\n"), t5[SLOT[1]:])
        self.assertNotEqual(t4[SLOT[0]:SLOT[1]], t5[SLOT[0]:SLOT[1]])
        self.assertEqual(len({m["build_id"] for m in self.manifests.values()}), 1)

    def test_each_image_has_its_variants_slot_and_the_bl31_only_trust_image(self):
        for name in VARIANTS:
            with self.subTest(name):
                v, m, image = self.variants[name], self.manifests[name], self.images[name]
                self.assertEqual(hashlib.sha256(image[SLOT[0]:SLOT[1]]).hexdigest(), v["sha256"])
                self.assertEqual(hashlib.sha256(image[64 * SECTOR:32768 * SECTOR]).hexdigest(),
                                 v["loader_range_sha256"])
                self.assertEqual([c["id"] for c in m["u_boot"]["trust"]["components"]], ["BL31"] * 5)
                self.assertEqual(m["u_boot"]["variant"], name)
        self.assertEqual(self.manifests["T4"]["u_boot"]["chosen_by"], "devices/r36s/device.json boot")
        self.assertEqual(self.manifests["T5"]["u_boot"]["chosen_by"], "the test kit")

    def test_boot_command_and_memory(self):
        for name in VARIANTS:
            with self.subTest(name):
                m = self.manifests[name]["u_boot"]["boot_command"]
                self.assertIn("sysboot mmc 0:1 any ${scriptaddr} /extlinux/extlinux.conf", m["command"])
                self.assertEqual([w for _a, _b, w in m["memory"]["forbidden"]], ["BL31"])
                files = self.manifests[name]["extlinux"]["files"]
                self.assertEqual(sorted(files), ["extlinux/extlinux.conf", "extlinux/fallback.conf"])
                self.assertIn("pp_testlog=1 ${pp_sdtune} pp_lz=1", files["extlinux/extlinux.conf"]["text"])
        self.assertEqual(self.manifests["T4"]["extlinux"], self.manifests["T5"]["extlinux"])


if __name__ == "__main__":
    unittest.main()
