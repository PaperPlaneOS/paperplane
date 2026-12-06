#!/usr/bin/env python3
"""Every package's patches as one flat, numbered series: no topic folders; NNNN-<what>.patch applied in number
order; a package's own series 0001-0999, the RK3326's 1001-1999 (U-Boot D's 1001-1099, the mainline U-Boot's
1101-1199), the H700's 2001-2999; each patch's first line
(Origin:) and its recipe entry say where it comes from, so THIRD_PARTY.md can be made from them. The kernels'
series are read by tools/kernel_recipe.py (tests/
test_kernels.py); this checks every series of every package the same way, and that each recipe's source pin is the
one its builder uses.

Run with: python3 -I tests/unit/test_patch_series.py
"""

import hashlib
import json
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
NAME = re.compile(r"([0-9]{4})-[A-Za-z0-9._-]+\.patch")
# (folder, recipe, the recipe's key path to the list, first number, last number)
SERIES = (
    ("packages/linux/patches", "packages/linux/package.json", 1, 999),
    ("chips/rk3326/kernel/patches", "chips/rk3326/kernel/kernels.json", 1001, 1999),
    ("chips/h700/kernel/patches", "chips/h700/kernel/kernels.json", 2001, 2999),
    ("packages/u-boot-sunxi/patches", "packages/u-boot-sunxi/package.json", 1, 999),
    ("packages/tf-a/patches", "packages/tf-a/package.json", 1, 999),
    ("chips/h700/loader/patches", "chips/h700/loader/loader.json", 2001, 2999),
    ("chips/rk3326/loader/patches", "chips/rk3326/loader/loader.json", 1001, 1999),
    ("chips/rk3326/loader-mainline/patches", "chips/rk3326/loader-mainline/loader.json", 1001, 1999),
    ("packages/sdl2/patches", "packages/sdl2/package.json", 1, 999),
    ("packages/mesa/patches", "packages/mesa/package.json", 1, 999),
    ("packages/retroarch/patches", "packages/retroarch/package.json", 1, 999),
    ("packages/libretro-flycastvl/patches", "packages/libretro-flycastvl/package.json", 1, 999),
    ("packages/libretro-ppsspp/patches", "packages/libretro-ppsspp/package.json", 1, 999),
    ("packages/ppsspp-standalone/patches", "packages/ppsspp-standalone/package.json", 1, 999),
)


def read(rel, mode="r"):
    with open(os.path.join(ROOT, rel), mode) as fh:
        return fh.read()


def load(rel):
    """A JSON file of the repository; a pins file with its lock (tools/locks.py)."""
    return locks.merged(json.loads(read(rel)), ROOT, rel)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Series(unittest.TestCase):
    def test_every_patch_folder_is_one_of_the_series(self):
        """No patch lives anywhere else in chips/ and packages/ (no topic or variant folders, no unapplied copies)."""
        folders = {s[0] for s in SERIES}
        for top in ("chips", "packages"):
            for dp, dn, fs in os.walk(os.path.join(ROOT, top)):
                rel = os.path.relpath(dp, ROOT)
                if [f for f in fs if f.endswith(".patch")]:
                    self.assertIn(rel, folders, rel)
                if rel in folders:
                    self.assertEqual(dn, [], rel)
        self.assertFalse(os.path.exists(os.path.join(ROOT, "chips", "h700", "loader", "variants")))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "chips", "rk3326", "loader", "variants")))

    def test_flat_numbered_listed_in_order(self):
        for folder, recipe, lo, hi in SERIES:
            with self.subTest(folder=folder):
                names = sorted(os.listdir(os.path.join(ROOT, folder)))
                self.assertTrue(names)
                for n in names:
                    m = NAME.fullmatch(n)
                    self.assertTrue(m, n)
                    self.assertTrue(lo <= int(m.group(1)) <= hi, n)
                listed = [e["file"] for e in load(recipe)["patches"]]
                self.assertEqual(listed, names, "the recipe lists the folder's files, in number order")
                self.assertEqual(len({n[:4] for n in names}), len(names), "one number per patch")

    def test_origin_lines_and_records(self):
        """Every patch starts with its Origin: line, and its recipe entry names the same origin: ours, or the project,
        commit and path; an imported file kept unchanged (sha256_as_published) is that file minus its Origin: line."""
        imported = 0
        for folder, recipe, _lo, _hi in SERIES:
            for e in load(recipe)["patches"]:
                with self.subTest(patch=f"{folder}/{e['file']}"):
                    data = read(f"{folder}/{e['file']}", "rb")
                    first, _, rest = data.partition(b"\n")
                    first = first.decode()
                    self.assertTrue(first.startswith("Origin: "), first)
                    o = e["origin"]
                    self.assertNotIn("url", o, "an origin record has no url (tools/fetch.py would take it as a download)")
                    if o["by"] == "ours":
                        self.assertTrue(first.startswith("Origin: ours (PaperPlane)"), first)
                        self.assertEqual(e.get("fuzz", 0), 0)
                        continue
                    imported += 1
                    self.assertIn(f"{o['project']} commit {o['commit']}", first)
                    self.assertTrue(o["path"].split("/")[-1] in first or o["path"] in first, first)
                    if "sha256_as_published" in o:
                        self.assertEqual(sha(rest), o["sha256_as_published"])
        self.assertEqual(imported, 21)

    def test_imported_patches_name_their_licence_and_project(self):
        """Every imported patch's Origin: line names its licence, and THIRD_PARTY.md names every project patches are
        imported from: with the recipe's origin record, that is what the notice is made from."""
        third = read("THIRD_PARTY.md")
        licence = re.compile(r"\b(L?GPL-[0-9.]+(-only|-or-later)?|BSD-[23]-Clause|MIT)\b")
        for folder, recipe, _lo, _hi in SERIES:
            for e in load(recipe)["patches"]:
                if e["origin"]["by"] != "ours":
                    with self.subTest(patch=f"{folder}/{e['file']}"):
                        first = read(f"{folder}/{e['file']}", "rb").partition(b"\n")[0].decode()
                        self.assertRegex(first, licence)
                        self.assertIn(e["origin"]["by"], third)
        # The unapplied upstream files are not kept; their credit stays.
        self.assertIn("fa0c8ef3cf", read("chips/h700/kernel/dts/sun50i-h700-pp-hdmi-audio.dtsi"))
        self.assertIn("cbc3b96a8b07063dcb341ce6b4dbc6f2bc3c1134f3a66ce9fd9e463270576283",
                      read("chips/h700/kernel/dts/sun50i-h700-pp-hdmi-audio.dtsi"))
        self.assertIn("0204-dts-Enable-hdmi-sound.patch (tiopex", read("chips/h700/kernel/dts/sun50i-h700-pp-hdmi-audio.dtsi"))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "chips", "h700", "kernel", "originals")))

    def test_the_rocknix_loader_files_are_as_pinned(self):
        """ROCKNIX's U-Boot defconfigs (packages/u-boot-sunxi/configs/) are its files byte for byte."""
        for e in load("packages/u-boot-sunxi/package.json")["configs"]:
            self.assertEqual(sha(read(f"packages/u-boot-sunxi/configs/{e['file']}", "rb")), e["origin"]["sha256_as_published"])
        self.assertEqual(sorted(e["file"] for e in load("packages/u-boot-sunxi/package.json")["configs"]),
                         sorted(os.listdir(os.path.join(ROOT, "packages", "u-boot-sunxi", "configs"))))


class SourcePins(unittest.TestCase):
    """Each recipe records its source pin; the builder that builds it uses the same one."""

    def test_linux(self):
        src = load("packages/linux/package.json")["source"]
        self.assertEqual(src["sha256"], "f9fef3d14c0df53819026f4be74459835c2a0b0dcbf5b5bbd9ea19f0829402b3")
        for chip in ("rk3326", "h700"):
            self.assertNotIn("linux_source", load(f"chips/{chip}/chip.json")["kernel"], "one pin: the package's")

    def test_u_boot_tf_a_and_the_stub(self):
        script = read("tools/build_loader_h700.sh")
        self.assertEqual([h for h in re.findall(r"\b[0-9a-f]{64}\b", script) if not h.startswith("a72b4433")], [],
                         "the archives' pins are the recipe's, not the script's")
        for key in ("u-boot", "tf-a", "suspend-stub"):
            self.assertIn(f"$(recipe source {key} sha256)", script)
        loader = load("chips/h700/loader/loader.json")
        self.assertEqual(loader["sources"]["u-boot"], "packages/u-boot-sunxi/package.json")
        self.assertEqual(loader["sources"]["tf-a"], "packages/tf-a/package.json")

    def test_sdl2(self):
        # The Ports build reads the four recipes' source pins (one source of truth); its record took the same.
        script = read("tools/build_ports.sh")
        self.assertEqual([h for h in re.findall(r"\b[0-9a-f]{64}\b", script) if not h.startswith("a72b4433")], [],
                         "the archives' pins are the recipes', not the script's")
        self.assertIn("for pkg in sdl2 sdl2-image sdl2-ttf sdl2-mixer; do", script)
        built = load("manifest/ports-build.json")
        pins = [load(f"packages/{p}/package.json")["source"] for p in ("sdl2", "sdl2-image", "sdl2-ttf", "sdl2-mixer")]
        self.assertEqual([(s["name"], s["version"], s["url"], s["sha256"]) for s in built["sources"]],
                         [(s["name"], s["version"], s["url"], s["sha256"]) for s in pins])
        # The build's record names the patch files it took, with their bytes' hashes.
        for e in built["sdl2_patches"]:
            self.assertEqual(sha(read(e["path"], "rb")), e["sha256"], e["path"])

    def test_mesa(self):
        pkg = load("packages/mesa/package.json")["source"]
        script = read("tools/build_mesa.sh")
        self.assertEqual([h for h in re.findall(r"\b[0-9a-f]{64}\b", script) if not h.startswith("a72b4433")], [],
                         "the source pins are the recipe's, not the script's")
        for key in ("source.sha256", "source.cross_check.sha256", "source.signature.sha256"):
            self.assertIn(f"$(recipe {key})", script)
        rec = load("packages/mesa/pins.json")
        self.assertEqual((rec["source"]["url"], rec["source"]["sha256"]), (pkg["url"], pkg["sha256"]))
        for key in ("cross_check", "signature"):
            self.assertEqual((rec["source"][key]["url"], rec["source"][key]["sha256"]),
                             (pkg[key]["url"], pkg[key]["sha256"]), key)
        for e in rec["patches"]:
            self.assertEqual(sha(read(e["file"], "rb")), e["sha256"], e["file"])

    def test_rk3326_mainline_u_boot(self):
        """The mainline U-Boot's source is the H700 loader's pin (one U-Boot version for both chips), and its builder
        reads every pin from the recipe; U-Boot D's series and the mainline series never share a number."""
        loader = load("chips/rk3326/loader-mainline/loader.json")
        self.assertEqual(loader["sources"]["u-boot"], load("chips/h700/loader/loader.json")["sources"]["u-boot"])
        script = read("tools/build_loader_rk3326.sh")
        self.assertEqual([h for h in re.findall(r"\b[0-9a-f]{64}\b", script)], [],
                         "the archive's pin is the recipe's, not the script's")
        self.assertIn("$(recipe source sha256)", script)
        self.assertIn("patch -p1 --fuzz=0", script)
        d = {n[:4] for n in os.listdir(os.path.join(ROOT, "chips/rk3326/loader/patches"))}
        m = {n[:4] for n in os.listdir(os.path.join(ROOT, "chips/rk3326/loader-mainline/patches"))}
        self.assertFalse(d & m)
        self.assertTrue(all(1101 <= int(n) <= 1199 for n in m))

    def test_rk3326_u_boot(self):
        loader = load("chips/rk3326/loader/loader.json")
        self.assertEqual(loader["source"], "chips/rk3326/chip.json u_boot.source")
        self.assertRegex(load("chips/rk3326/chip.json")["u_boot"]["source"]["tree"], r"^[0-9a-f]{40}$")
        # The build: packages/u-boot-rockchip-bsp, its source the chip's pin, its inputs the series and
        # fragment, applied from /in by its script in number order.
        recipe = load("packages/u-boot-rockchip-bsp/package.json")
        self.assertEqual(recipe["sources"], [{"from": "chips/rk3326/chip.json", "key": "u_boot.source"}])
        self.assertEqual(recipe["build"]["inputs"], ["chips/rk3326/loader/patches", "chips/rk3326/loader/u-boot.fragment"])
        script = read("packages/u-boot-rockchip-bsp/build.sh")
        self.assertIn("for p in /in/chips/rk3326/loader/patches/*.patch; do", script)
        self.assertIn("patch -p1 --fuzz=0", script)
        self.assertIn("merge_config.sh -m .config /in/chips/rk3326/loader/u-boot.fragment", script)


if __name__ == "__main__":
    unittest.main()
