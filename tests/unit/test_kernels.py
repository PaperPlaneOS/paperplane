#!/usr/bin/env python3
"""The kernels' one recipe model: packages/linux/package.json (the source and the shared series) and
chips/<chip>/kernel/kernels.json (each chip's series, values and kernels), read by tools/kernel_recipe.py for the one
builder, tools/build_kernel.sh. g7 (the RK3326's) and h1 (the H700's); their pinned configs and keep lists; the trees
they build and their pins; the 4.4 trees the RK3326's generated includes are made from. No Docker: the recipe reader
runs on the tree and on copies.

Run with: python3 -I tests/unit/test_kernels.py
"""

import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
import kernel_recipe as kr  # noqa: E402

CHIPS = {"rk3326": "g7", "h700": "h1"}


def read(*parts):
    with open(os.path.join(ROOT, *parts)) as fh:
        return fh.read()


def load(*parts):
    """A JSON file of the repository; a pins file with its lock (tools/locks.py)."""
    return locks.merged(json.loads(read(*parts)), ROOT, "/".join(parts))


def words(chip, kernel=None, root=ROOT):
    return [line.split(" ") for line in kr.plan(chip, kernel or CHIPS[chip], root)]


def family_devices(chip):
    return kr.family_devices(ROOT, load("chips", chip, "kernel", "kernels.json")["chip"]["family"])


def copy_tree(tmp):
    """The recipe's inputs in a scratch root: packages/linux, chips/*/kernel, devices/*/{device.json,dts,firmware}."""
    shutil.copytree(os.path.join(ROOT, "packages", "linux"), os.path.join(tmp, "packages", "linux"))
    for chip in CHIPS:
        shutil.copytree(os.path.join(ROOT, "chips", chip, "kernel"), os.path.join(tmp, "chips", chip, "kernel"))
        # The chip's family (a device names its chip, chips/<chip>/chip.json the family), with its lock.
        shutil.copy(os.path.join(ROOT, "chips", chip, "chip.json"), os.path.join(tmp, "chips", chip))
        lock = locks.lock_path(f"chips/{chip}/chip.json")
        os.makedirs(os.path.dirname(os.path.join(tmp, lock)), exist_ok=True)
        shutil.copy(os.path.join(ROOT, lock), os.path.join(tmp, lock))
    for dev in os.listdir(os.path.join(ROOT, "devices")):
        src = os.path.join(ROOT, "devices", dev)
        if not os.path.isfile(os.path.join(src, "device.json")):
            continue
        os.makedirs(os.path.join(tmp, "devices", dev))
        shutil.copy(os.path.join(src, "device.json"), os.path.join(tmp, "devices", dev))
        for sub in ("dts", "firmware"):
            if os.path.isdir(os.path.join(src, sub)):
                shutil.copytree(os.path.join(src, sub), os.path.join(tmp, "devices", dev, sub))


class Recipes(unittest.TestCase):
    def test_one_model_for_both_chips(self):
        """Each chip: format 2, the same chip keys, one kernel, its resolved config chips/<chip>/kernel/linux.config
        with the kernel's release name; the plan reads the one source pin."""
        pkg = load("packages", "linux", "package.json")
        for chip, kernel in CHIPS.items():
            data = load("chips", chip, "kernel", "kernels.json")
            self.assertEqual(data["format"], 2, chip)
            self.assertEqual(set(data["chip"]), kr.CHIP_KEYS, chip)
            self.assertEqual(list(data["kernels"]), [kernel], chip)
            self.assertEqual(data["kernels"][kernel]["config"], f"chips/{chip}/kernel/linux.config", chip)
            cfg = kr.config_values(os.path.join(ROOT, data["kernels"][kernel]["config"]))
            self.assertEqual(cfg["CONFIG_LOCALVERSION"], f'"-pp1-{kernel}"', chip)
            plan = words(chip)
            self.assertIn(["set", "sha256", pkg["source"]["sha256"]], plan, chip)
            self.assertIn(["set", "url", pkg["source"]["url"]], plan, chip)

    def test_shared_patches_first_then_the_chips_in_number_order(self):
        shared = [e["file"] for e in load("packages", "linux", "package.json")["patches"]]
        self.assertEqual(shared, ["0001-init-log-arm-counter-at-kernel-start.patch", "0002-module-vermagic-pp1.patch",
                                  "0003-video-logo-the-paperplane-logo-as-a-file.patch",
                                  "0004-input-joystick-shared-analog-stick-shaping.patch",
                                  "0005-regulator-core-use-system_freezable_wq-for-init-complete-work.patch",
                                  "0006-mmc-core-poll-a-starting-sd-card-at-a-steady-interval.patch",
                                  "0007-input-the-d-pad-as-the-left-stick.patch"])
        for chip in CHIPS:
            patches = [(x[1], x[3]) for x in words(chip) if x[0] == "patch"]
            own = [e["file"] for e in load("chips", chip, "kernel", "kernels.json")["patches"]]
            self.assertEqual(patches, [("shared", n) for n in shared] + [("chip", n) for n in own], chip)
            self.assertEqual(own, sorted(own), chip)
            first = {"rk3326": 1001, "h700": 2001}[chip]
            self.assertTrue(all(first <= int(n[:4]) < first + 999 for n in own), chip)

    def test_fuzz_only_for_imported_patches(self):
        """PaperPlane's patches apply exactly; an imported patch applies as its project applies it (fuzz 2) or
        exactly, and only the hunks the recipe lists may need fuzz (the old fuzz.expected files)."""
        hunks = {}
        for chip in CHIPS:
            for e in load("chips", chip, "kernel", "kernels.json")["patches"]:
                if e["origin"]["by"] == "ours":
                    self.assertEqual(e["fuzz"], 0, e["file"])
                if e.get("fuzzed_hunks"):
                    hunks[e["file"]] = e["fuzzed_hunks"]
        self.assertEqual(sorted(hunks), ["1003-input-add-input-polldev-driver.patch", "2001-rg35xx-enable-HDMI-LCD.patch",
                                         "2004-rg35xx-enable-pwm-backlight.patch",
                                         "2005-v2_20250226_kikuchan98_drm_panel_add_generic_mipi_panel_driver.patch"])
        self.assertEqual(hunks["1003-input-add-input-polldev-driver.patch"],
                         ["drivers/input/Makefile: Hunk #1 succeeded at 10 with fuzz 1."])

    def test_the_kernel_build_runs_without_the_network(self):
        """The one builder's container has no network, it names no chip (the chips' values are data), and it builds
        from the recipe's plan."""
        script = read("tools", "build_kernel.sh")
        self.assertIn("--network none", script)
        self.assertNotRegex(script, r"allwinner|rockchip|sun50i|rk3326-pp|1794441600|1795392000|merge_config|\.fragment")
        self.assertIn('python3 -I "$ROOT/tools/kernel_recipe.py" plan "$CHIP" "$KERNEL" "$PLAN"', script)

    def test_configs_keep_the_list(self):
        for chip in CHIPS:
            self.assertEqual(kr.keep_missing(os.path.join(ROOT, "chips", chip, "kernel", "linux.config"),
                                             os.path.join(ROOT, "chips", chip, "kernel", "keep.list")), [], chip)
        # The RK3326 build's logo lines are on its keep list.
        keep = read("chips", "rk3326", "kernel", "keep.list").splitlines()
        for line in ("CONFIG_LOGO=y", "# CONFIG_LOGO_LINUX_MONO is not set", "# CONFIG_LOGO_LINUX_VGA16 is not set",
                     "CONFIG_LOGO_LINUX_CLUT224=y", 'CONFIG_LOGO_LINUX_CLUT224_FILE="drivers/video/logo/logo_paperplane_clut224.ppm"',
                     "CONFIG_CONSOLE_LOGLEVEL_QUIET=2"):
            self.assertIn(line, keep)

    def test_g7s_config_is_the_pinned_one(self):
        """The RK3326's resolved config is g7's, the one the image builder checks (chips/rk3326/chip.json)."""
        kp = load("chips", "rk3326", "chip.json")["kernel"]
        self.assertEqual(kp["config"], "chips/rk3326/kernel/linux.config")
        self.assertEqual(hashlib.sha256(read("chips", "rk3326", "kernel", "linux.config").encode()).hexdigest(),
                         kp["config_sha256"])
        self.assertEqual(kp["built_by"], "tools/build_kernel.sh rk3326 g7")
        self.assertEqual(kp["build_pins"], "work/kernel-build/rk3326ml/g7/pins.json")

    def test_h1_has_every_panel_and_the_pad_and_tv_sound_modules(self):
        h1 = kr.config_values(os.path.join(ROOT, "chips", "h700", "kernel", "linux.config"))
        for sym in ("CONFIG_UHID", "CONFIG_HID_NINTENDO", "CONFIG_HID_MICROSOFT", "CONFIG_SND_SOC_SUNXI_AHUB",
                    "CONFIG_SND_SOC_SUNXI_AHUB_DAM", "CONFIG_SND_SOC_SUNXI_MACH"):
            self.assertEqual(h1.get(sym), "m", sym)
        # Each table is built in once, whichever devices carry it.
        folders = [os.path.join(ROOT, "devices", d, "firmware", "panels") for d in family_devices("h700")]
        tables = sorted({f"panels/{f}" for p in folders for f in os.listdir(p)})
        self.assertEqual(sorted(h1["CONFIG_EXTRA_FIRMWARE"].strip('"').split()), tables)
        self.assertEqual([x[1] for x in words("h700") if x[0] == "firmware"], family_devices("h700"))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "chips", "h700", "kernel", "firmware")))
        self.assertFalse([x for x in words("rk3326") if x[0] == "firmware"])

    def test_every_panel_table_is_its_description_and_rocknixs(self):
        """Each device's firmware/panels/ table is the bytes its description in the device's panels/ makes and
        ROCKNIX's table of the same name but for our waits and the commands at its end; a table several devices carry
        is the same bytes in each folder."""
        import make_panel_h700 as panel
        rocknix = {"anbernic,rg34xx-panel": "1400dd6c9b9d64bc618da7b544a029c5718af4a8d712894b343280796dc2bcea",
                   "anbernic,rg34xx-sp-panel": "929432ef1971f7332c8bd3cad6837c1bb6d0a8d5f7176e206e1eea554a8b2c09",
                   "anbernic,rg34xx-sp-v2-panel": "3ecd82f153a07ce86097a6cf3326484b235a9d6c5556e5ad56299a490096d3c2",
                   "anbernic,rg35xx-plus-panel": "9aaee6fe776a45cc83596bc8df76184c2f3fba8be1b551b2b8224b5bc347afaa",
                   "anbernic,rg35xx-plus-rev6-panel":
                       "f7d3f0cd98be93c95e2af2361f8f309871ae6aea4f9374c1843ac1ca35a7f699",
                   "anbernic,rg35xx-sp-v2-panel": "2251794f1454376faac2c50438a517c1ef76501509b6f4d505a2c5d64bcf6e4f",
                   "anbernic,rg40xx-panel": "519eae7a9dfe39435581cc53559b10362dc00e7f58a1c87ad0770a61299d39ed",
                   "anbernic,rg40xx-v2-panel": "95bc84fdbbabdaa29a4a5934155c519a5855f19f4d26e7a4b957bb8176a1b743",
                   "anbernic,rgcubexx-panel": "c8f38b80281e3d90dc68a6bd2c92ccc235e85c3cb4c2ef6db8606b7cf37658d7",
                   "anbernic,rg28xx-panel": "178895af5eb14e3cd0ddfbc18d86278d30376f3a535a5bab96e06bf5658f7248"}
        # ROCKNIX's waits where ours differ, and what our list has after ROCKNIX's last command.
        on = ["11", "wait 10", "29"]
        ours = {"anbernic,rg34xx-panel": ({"backlight": 120}, on),
                "anbernic,rg34xx-sp-panel": ({"backlight": 120}, on[1:]),
                "anbernic,rg35xx-plus-panel": ({"backlight": 120}, on),
                "anbernic,rg35xx-plus-rev6-panel": ({"backlight": 120}, on),
                "anbernic,rg40xx-panel": ({"backlight": 120}, on),
                "anbernic,rgcubexx-panel": ({"backlight": 120}, on),
                "anbernic,rg35xx-sp-v2-panel": ({"backlight": 120}, on),
                "anbernic,rg40xx-v2-panel": ({"backlight": 120}, on[1:]),
                "anbernic,rg28xx-panel": ({"backlight": 120}, on[2:]),
                "anbernic,rg34xx-sp-v2-panel": ({"reset": 10, "init": 50, "backlight": 120}, on)}
        blobs = {}
        for dev in family_devices("h700"):
            ddir = os.path.join(ROOT, "devices", dev)
            names = sorted(n[:-len(".panel")] for n in os.listdir(os.path.join(ddir, "firmware", "panels")))
            # The RG SP's one table is described in the RG34XX SP's folder; every other folder has one per table.
            described = os.path.isdir(os.path.join(ddir, "panels"))
            if described:
                self.assertEqual(sorted(os.listdir(os.path.join(ddir, "panels"))), [n + ".json" for n in names], dev)
            else:
                self.assertEqual(dev, "rg-sp")
            for n in names:
                with open(os.path.join(ddir, "firmware", "panels", n + ".panel"), "rb") as fh:
                    blob = fh.read()
                if described:
                    desc = json.loads(read("devices", dev, "panels", n + ".json"))
                    self.assertEqual(desc["file"], n + ".panel")
                    self.assertEqual(panel.panel_bytes(desc), blob, (dev, n))
                waits, tail = ours[n]
                theirs = dict(panel.show(blob), file=n)
                theirs["waits_ms"].update(waits)
                self.assertEqual(theirs["init"][len(theirs["init"]) - len(tail):], tail, (dev, n))
                del theirs["init"][len(theirs["init"]) - len(tail):]
                self.assertEqual(hashlib.sha256(panel.panel_bytes(theirs)).hexdigest(), rocknix[n], (dev, n))
                self.assertEqual(blobs.setdefault(n, blob), blob, (dev, n))
        self.assertEqual(sorted(blobs), sorted(rocknix))
        cube = panel.show(blobs["anbernic,rgcubexx-panel"])
        self.assertEqual(cube["timings"][cube["preferred_timing"]],
                         {"hactive": 720, "hfp": 34, "hslen": 4, "hbp": 42, "vactive": 720, "vfp": 10, "vslen": 4,
                          "vbp": 16, "dclk_khz": 36000, "flags": 10})

    def test_every_panel_gets_the_time_its_controller_needs(self):
        """The driver's steps (patch 2005) played with each table's waits: when each command goes out and when the light
        comes on. The limits are the controllers' datasheets': 5 ms from exit-sleep to the next command, 120 ms for the
        power-up it starts and from it to enter-sleep, 120 ms from enter-sleep to the next exit-sleep."""
        import make_panel_h700 as panel
        for dev in family_devices("h700"):
            folder = os.path.join(ROOT, "devices", dev, "firmware", "panels")
            for name in sorted(os.listdir(folder)):
                with open(os.path.join(folder, name), "rb") as fh:
                    table = panel.show(fh.read())
                waits, now, sent = table["waits_ms"], 0, []
                steps = [f"wait {waits['reset']}", f"wait {waits['init']}", *table["init"], "11", f"wait {waits['sleep']}",
                         "29", f"wait {waits['backlight']}"]
                for step in steps:
                    if step.startswith("wait "):
                        now += int(step.split()[1])
                    else:
                        sent.append((now, step))
                # The two commands have no parameter (or 00); 29 with another one is a vendor page's register.
                out = next(n for n, (_, c) in enumerate(sent) if c in ("11", "11 00"))
                on = next(at for at, c in sent[out:] if c == "29")
                self.assertNotIn("29", [c for _, c in sent[:out]], (dev, name))
                following = next(at for at, c in sent[out + 1:] if c not in ("11", "11 00"))
                self.assertGreaterEqual(following - sent[out][0], 5, (dev, name))
                self.assertGreaterEqual(now - sent[out][0], 120, (dev, name))
                self.assertGreaterEqual(waits["sleep"], 120, (dev, name))
                self.assertEqual(now - on, 120, (dev, name, "one wait between display-on and the light"))

    def test_a_table_two_devices_carry_must_be_the_same_bytes(self):
        """The plan refuses two device folders with the same table name and different bytes (the kernel build copies
        every folder into one)."""
        with tempfile.TemporaryDirectory() as tmp:
            copy_tree(tmp)
            shutil.copytree(os.path.join(tmp, "devices", "rg40xxh"), os.path.join(tmp, "devices", "rgdup"))
            target = os.path.join(tmp, "devices", "rgdup", "firmware", "panels", "anbernic,rg40xx-panel.panel")
            self.assertEqual(words("h700", root=tmp).count(["firmware", "rgdup"]), 1)
            with open(target, "ab") as fh:
                fh.write(b"\0")
            with self.assertRaisesRegex(kr.RecipeError, "devices/rgdup/firmware/panels/anbernic,rg40xx-panel.panel differs from devices/rg40xxh/firmware"):
                kr.plan("h700", "h1", root=tmp)

    def test_trees_and_their_pins(self):
        """Every tree a kernel builds is pinned under its name in a device's pins file, and every device's default
        tree is one its chip's kernel builds; the builder's pin lookup finds every pinned output."""
        for chip, kernel in CHIPS.items():
            trees = [x[2] for x in words(chip) if x[0] == "tree"]
            self.assertTrue(trees, chip)
            pins = kr.pins_for(chip, kernel)
            for t in trees:
                self.assertRegex(pins.get(f"{t}.dtb", ("",))[0], r"^[0-9a-f]{64}$", (chip, t))
            self.assertRegex(pins["Image"][0], r"^[0-9a-f]{64}$", chip)
            self.assertRegex(pins["modules.tgz"][0], r"^[0-9a-f]{64}$", chip)
            for dev in family_devices(chip):
                # A device with no boot record yet: its candidate pair.
                spec = load("devices", dev, "default.json")
                slot = spec["default"] or spec["candidate"]
                if chip == "h700":
                    self.assertEqual(slot["kernel"]["name"], kernel, dev)
                    self.assertIn(slot["device_tree"]["file"], {f"{kernel}/{t}.dtb" for t in trees}, dev)
                else:   # the RK3326 defaults name the files by hash
                    self.assertEqual(slot["kernel"]["image_sha256"], pins["Image"][0], dev)
                    self.assertIn(slot["device_tree"]["sha256"], {pins[f"{t}.dtb"][0] for t in trees}, dev)
                    self.assertEqual(slot["kernel"]["config"], f"chips/{chip}/kernel/linux.config", dev)
        self.assertEqual(sorted(x[2] for x in words("h700") if x[0] == "tree"),
                         ["rg-sp-hdmi-wifi-gpu", "rg28xx-hdmi-gpu", "rg34xx-boe-hdmi-wifi-gpu", "rg34xx-hdmi-wifi-gpu",
                          "rg34xx-sp-hdmi-wifi-gpu", "rg34xx-sp-v2-hdmi-wifi-gpu", "rg35xx-h-hdmi-wifi-gpu",
                          "rg35xx-h-rev6-hdmi-wifi-gpu", "rg35xx-plus-hdmi-wifi-gpu", "rg35xx-plus-rev6-hdmi-wifi-gpu",
                          "rg35xx-pro-hdmi-wifi-gpu", "rg35xx-pro-rev6-hdmi-wifi-gpu", "rg35xx-sp-hdmi-wifi-gpu",
                          "rg35xx-sp-v2-hdmi-wifi-gpu", "rg40xxh-hdmi-wifi-gpu", "rg40xxh-v2-hdmi-wifi-gpu",
                          "rg40xxv-hdmi-wifi-gpu", "rg40xxv-v2-hdmi-wifi-gpu", "rgcubexx-hdmi-wifi-gpu"])
        self.assertEqual([x[1:] for x in words("rk3326") if x[0] == "tree"],
                         [["chip", "r36s-g7"], ["chip", "a10mini-v4-g7"], ["chip", "r36s-universal-g7"],
                          ["chip", "r36h-promax-g7"]])
        self.assertEqual(kr.pins_for("rk3326", "g7")["Image"][0],
                         "63d00a2101c87e7ef5b205ed70d5b358069f29e1aa8cb49465239740cf365b21")

    def test_h700_kernel_pins_have_one_place(self):
        """h1, built for every device, is pinned once, in the chip-wide part every device part
        names; each device's trees in its own part."""
        parts = {d: load(load("devices", d, "device.json")["pins"]) for d in family_devices("h700")}
        self.assertEqual({p["chip"] for p in parts.values()}, {"chips/h700/chip.json"})
        chip = load("chips", "h700", "chip.json")
        files = {f"h1/Image{x}" for x in ("", ".lz4", ".gz")}
        self.assertEqual({f for f in files if f in chip["kernel"]["pins"]}, files)
        for where, mf in sorted(parts.items()):
            self.assertFalse({f for f in files if f in mf.get("kernel", {}).get("pins", {})}, where)
            self.assertTrue([r for r in mf["kernel"]["pins"] if r.startswith("h1/") and r.endswith(".dtb")], where)
        self.assertFalse([r for r in chip["kernel"]["pins"] if r.endswith(".dtb")], "trees are the devices'")

    def test_a_new_device_needs_only_its_folder(self):
        """A new H700 device (devices/<name>/ with a device.json naming the chip, its dts/ and firmware/): h1's plan builds
        its trees and copies its panel tables with no change to the recipe or the builder."""
        with tempfile.TemporaryDirectory() as tmp:
            copy_tree(tmp)
            new = os.path.join(tmp, "devices", "rgnew")
            os.makedirs(os.path.join(new, "dts"))
            os.makedirs(os.path.join(new, "firmware", "panels"))
            with open(os.path.join(new, "device.json"), "w") as fh:
                json.dump({"chip": "h700", "pins": "manifest/rgnew-image-inputs.json"}, fh)
            open(os.path.join(new, "dts", "sun50i-h700-pp-rgnew-hdmi-wifi-gpu.dts"), "w").close()
            p = words("h700", root=tmp)
            self.assertIn(["device", "rgnew"], p)
            self.assertIn(["tree", "rgnew", "rgnew-hdmi-wifi-gpu"], p)
            self.assertIn(["firmware", "rgnew"], p)

    def test_the_recipe_reader_refuses(self):
        def edit_json(rel, change):
            def run(tmp):
                path = os.path.join(tmp, rel)
                with open(path) as fh:
                    data = json.load(fh)
                change(data)
                with open(path, "w") as fh:
                    json.dump(data, fh)
            return run

        def touch(rel, text="x\n"):
            def run(tmp):
                with open(os.path.join(tmp, rel), "w") as fh:
                    fh.write(text)
            return run

        def drop_line(rel, prefix):
            def run(tmp):
                path = os.path.join(tmp, rel)
                with open(path) as fh:
                    lines = [l for l in fh if not l.startswith(prefix)]
                with open(path, "w") as fh:
                    fh.writelines(lines)
            return run

        H7, RK = "chips/h700/kernel/kernels.json", "chips/rk3326/kernel/kernels.json"
        cases = (
            ("h700", edit_json(H7, lambda d: d["patches"].append({"file": "2999-x.patch", "fuzz": 0, "origin": {"by": "ours"}})),
             "that the list does not"),
            ("h700", touch("chips/h700/kernel/patches/2998-stray.patch", "Origin: ours (PaperPlane).\n"), "that the list does not"),
            ("h700", edit_json(H7, lambda d: d["patches"].reverse()), "number order"),
            ("h700", edit_json(H7, lambda d: d["patches"][0].update(file="0002-rg35xx-enable-HDMI-LCD.patch")), "numbered 2001-2999"),
            ("h700", edit_json(H7, lambda d: d["patches"][0].update(fuzz=1)), "fuzz must be 0 or 2"),
            ("h700", edit_json(H7, lambda d: d["patches"][8].update(fuzzed_hunks=["x with fuzz 1."])), "fuzzed_hunks only for fuzz 2"),
            ("h700", edit_json(H7, lambda d: d["patches"][0].update(origin={"by": "ROCKNIX"})), "origin must say"),
            ("rk3326", edit_json(RK, lambda d: d["kernels"]["g7"].update(config="chips/rk3326/kernel/g7.config")), "config must be"),
            ("rk3326", drop_line("chips/rk3326/kernel/linux.config", "CONFIG_LOGO_LINUX_CLUT224="), "keep list"),
            ("rk3326", drop_line("chips/rk3326/kernel/linux.config", "CONFIG_LOCALVERSION="), "CONFIG_LOCALVERSION"),
            ("rk3326", edit_json(RK, lambda d: d["kernels"]["g7"].update(trees=["nosuch-g7"])), "no chips/rk3326/kernel/dts/"),
            ("rk3326", edit_json(RK, lambda d: d["kernels"]["g7"].update(devices="all")), "one"),
            ("h700", edit_json(H7, lambda d: d["kernels"]["h1"].update(devices=["a10mini-v4"])), "devices must be"),
            ("h700", edit_json(H7, lambda d: d["kernels"]["h1"].update(empty_includes=[])), "unknown keys"),
            ("h700", edit_json(H7, lambda d: d["chip"].pop("dtb_report")), "chip must have exactly"),
            ("h700", edit_json(H7, lambda d: d.update(format=1)), "not format 2"),
            ("rk3326", edit_json("packages/linux/package.json", lambda d: d["patches"].pop()), "that the list does not"),
            ("rk3326", touch("packages/linux/patches/0004-x.patch", "no origin\n"), "that the list does not"),
        )
        for chip, change, why in cases:
            with self.subTest(why=why), tempfile.TemporaryDirectory() as tmp:
                copy_tree(tmp)
                change(tmp)
                with self.assertRaisesRegex(kr.RecipeError, why):
                    kr.plan(chip, CHIPS[chip], tmp)
        with tempfile.TemporaryDirectory() as tmp:
            copy_tree(tmp)
            path = os.path.join(tmp, "packages/linux/patches/0001-init-log-arm-counter-at-kernel-start.patch")
            with open(path) as fh:
                text = fh.read()
            with open(path, "w") as fh:
                fh.write(text.split("\n", 1)[1])
            with self.assertRaisesRegex(kr.RecipeError, "first line is not Origin:"):
                kr.plan("h700", "h1", tmp)
        for chip, kernel in (("h700", "sd2"), ("rk3326", "g6"), ("x700", "h1")):
            with self.assertRaises(kr.RecipeError):
                kr.plan(chip, kernel)

    def test_the_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "plan.txt")
            subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "kernel_recipe.py"), "plan", "rk3326", "g7",
                            out], check=True)
            with open(out) as fh:
                self.assertEqual(fh.read(), "\n".join(kr.plan("rk3326", "g7")) + "\n")
            r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "kernel_recipe.py"), "plan", "h700",
                                "sd2", out], capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("no kernel 'sd2'", r.stderr)


class DeviceTreeReport(unittest.TestCase):
    """The chip's dtb_report (dtb-check-<tree>.txt), read with the recipe reader's own FDT walker."""

    def built(self, chip, tree):
        data = load("chips", chip, "kernel", "kernels.json")
        kernel = CHIPS[chip]
        path = os.path.join(ROOT, data["chip"]["out_dir"], kernel, f"{tree}.dtb")
        if not os.path.isfile(path):
            needs.missing(f"no {path}: tools/build_kernel.sh {chip} {kernel}")
        with open(path, "rb") as fh:
            blob = fh.read()
        if hashlib.sha256(blob).hexdigest() != kr.pins_for(chip, kernel)[f"{tree}.dtb"][0]:
            needs.missing(f"{path} is not the pinned build")
        return data["chip"]["dtb_report"], blob

    def test_the_rg34xx_tree(self):
        spec, blob = self.built("h700", "rg34xx-hdmi-wifi-gpu")
        text = kr.dtb_report(spec, blob)
        for line in ("model: Anbernic RG34XX", "dcdc3 (vdd-dram) min uV: 1100000", "secmon reg: 0x0 0x40000000 0x0 0x40000",
                     "lid: none (no node)", "  opp-696000000: hz=0x0 0x297c1e00 uV=960000", "audio hub: HDMI"):
            self.assertIn(line + "\n", text)

    def test_the_r36s_tree(self):
        spec, blob = self.built("rk3326", "r36s-g7")
        text = kr.dtb_report(spec, blob)
        for line in ("model: GameConsole R36S", "panel compatible: rocknix,generic-dsi", "panel init commands: 153",
                     "joypad amux-count: 4", "/dwmmc@ff370000 status: okay", "reserved-memory: ramoops@110000"):
            self.assertIn(line + "\n", text)

    def test_every_rk3326_panel_gets_the_time_its_controller_needs(self):
        """The driver's steps (patches 1001, 1009) played with each tree's list and waits: 5 ms from exit-sleep to the
        next command, and 120 ms from exit-sleep to the light, which is also the soonest an enter-sleep can follow."""
        early = {"r36s-g7", "r36s-universal-g7"}
        for tree in load("chips", "rk3326", "kernel", "kernels.json")["kernels"]["g7"]["trees"]:
            with self.subTest(tree=tree):
                props, _children = kr.fdt(self.built("rk3326", tree)[1])
                lines = props["/dsi@ff450000/panel@0"]["panel_description"].rstrip(b"\0").decode().split("\0")
                _power, reset, init, enable, _ready = map(int, re.search(r"delays=(\S+)", lines[0])[1].split(","))
                now, sent = 0, {}
                for seq, wait in re.findall(r"^I seq=(\w+)(?: wait=(\w+))?$", "\n".join(lines), re.M):
                    sent[seq] = now
                    now += int(wait or "0", 16)
                light = now + enable
                self.assertGreaterEqual(reset, 1)
                self.assertGreaterEqual(init, 5)
                self.assertEqual(list(sent)[-2:], ["11", "29"])
                self.assertGreaterEqual(sent["29"] - sent["11"], 5)
                self.assertGreaterEqual(light - sent["11"], 120)
                self.assertGreaterEqual(enable, 17, "a whole frame before the light")
                if tree in early:
                    self.assertEqual(light - sent["11"], 120, "one wait covers the power-up")

    def report_lines(self, tree):
        spec, blob = self.built("rk3326", tree)
        return kr.dtb_report(spec, blob).splitlines()

    def test_the_r36s_universal_tree_differs_in_the_panel_power_wait_and_ldo9(self):
        """The V30's tree with a longer panel power wait and no LDO9 (the LED node is not in the report)."""
        v30, universal = self.report_lines("r36s-g7"), self.report_lines("r36s-universal-g7")
        only = lambda a, b: [x for x in a if x not in b]
        self.assertEqual(only(universal, v30), [
            "panel G and M: G size=52,70 delays=20,1,20,100,0 format=rgb888 lanes=4 flags=0xa03;"
            "M clock=29000 horizontal=640,46,2,44 vertical=480,165,2,14",
            "regulators: DCDC_REG1 DCDC_REG2 DCDC_REG3 DCDC_REG4 LDO_REG2 LDO_REG3 LDO_REG4 LDO_REG5 LDO_REG6 LDO_REG7 "
            "LDO_REG8 BOOST OTG_SWITCH LDO_REG1"])
        self.assertEqual(only(v30, universal)[-1], "  LDO_REG9: name=vcc_wifi min=3300000 max=3300000 "
                                                   "regulator-always-on regulator-boot-on")
        self.assertIn("panel init commands: 153", universal)

    def test_the_r36h_promax_tree(self):
        text = self.report_lines("r36h-promax-g7")
        for line in ("model: GameConsole R36H Pro Max", "panel init commands: 169",
                     "panel G and M: G size=52,70 delays=20,150,20,120,0 format=rgb888 lanes=4 flags=0xa03;"
                     "M clock=60000 horizontal=1024,80,60,60 vertical=768,16,8,8",
                     "  LDO_REG7: name=vcc_backlight min=3300000 max=3300000 regulator-always-on",
                     "backlight pwms: 164 0 40000 0", "backlight default: 80", "joypad amux-count: 4"):
            self.assertIn(line, text)
        self.assertFalse([x for x in text if "LDO_REG9" in x])



class H700Buttons(unittest.TestCase):
    """The buttons of every H700 tree: one board layout, so one pin a key code on every model, active low."""
    PINS = {544: "PA6", 545: "PE0", 546: "PA8", 547: "PA9", 305: "PA0", 304: "PA1", 307: "PA3", 308: "PA2",
            310: "PA10", 311: "PA12", 312: "PA11", 313: "PA7", 314: "PA5", 315: "PA4", 316: "PE3"}
    STICKS = {317: "PE8", 318: "PE9"}
    VOLUME = {115: "PE1", 114: "PE2"}

    def trees(self):
        folder = os.path.join(ROOT, load("chips", "h700", "kernel", "kernels.json")["chip"]["out_dir"], "h1")
        for name, (want, _) in sorted(kr.pins_for("h700", "h1").items()):
            if not name.endswith(".dtb"):
                continue
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                needs.missing(f"no {path}: tools/build_kernel.sh h700 h1")
            with open(path, "rb") as fh:
                blob = fh.read()
            if hashlib.sha256(blob).hexdigest() != want:
                needs.missing(f"{path} is not the pinned build")
            yield name, *kr.fdt(blob)

    def buttons(self, props, children, node):
        out = {}
        for child in children[node]:
            p = props[f"{node}/{child}"]
            _, bank, pin, flags = struct.unpack(">4I", p["gpios"])
            self.assertEqual(flags, 1, child)
            out[int.from_bytes(p["linux,code"], "big")] = f"P{'ABCDEFGHI'[bank]}{pin}"
        return out

    def test_every_tree_has_the_board_s_pins_and_reads_a_held_key_again(self):
        for name, props, children in self.trees():
            with self.subTest(tree=name):
                nodes = ["/gpio-keys-volume"]
                self.assertEqual(self.buttons(props, children, "/gpio-keys-volume"), self.VOLUME)
                if "/gpio-keys-gamepad" in props:
                    self.assertEqual(self.buttons(props, children, "/gpio-keys-gamepad"), self.PINS)
                    nodes.append("/gpio-keys-gamepad")
                else:  # the stick models' joypad driver polls every button
                    pad = "/rocknix-singleadc-joypad"
                    found = self.buttons(props, children, pad)
                    self.assertLessEqual(self.PINS.items(), found.items())
                    self.assertLessEqual(found.items(), {**self.PINS, **self.STICKS}.items())
                    self.assertEqual(int.from_bytes(props[pad]["poll-interval"], "big"), 10)
                for node in nodes:
                    self.assertEqual(int.from_bytes(props[node]["paperplane,held-poll-ms"], "big"), 20)
                    self.assertFalse([c for c in children[node] if "linux,can-disable" in props[f"{node}/{c}"]])


if __name__ == "__main__":
    unittest.main()
