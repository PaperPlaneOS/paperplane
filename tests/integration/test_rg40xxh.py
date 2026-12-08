#!/usr/bin/env python3
"""The Anbernic RG40XXH's port: its panel tables, its device (LPDDR3 and LPDDR4 units, one loader that detects the
type), its trees, the joypad and its default. Host only; reads files, builds nothing.

Run with: python3 -I tests/integration/test_rg40xxh.py
"""

import hashlib
import json
import os
import re
import sys
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, ROOT)  # image/
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
import build_image  # noqa: E402
import make_panel_h700 as panel  # noqa: E402
from image.boot import extlinux as h700  # noqa: E402

KDIR = os.path.join(ROOT, "work", "kernel-build", "h700")
NAME = "rg40xxh"
# ROCKNIX's tables in its nightly 20261111 (SYSTEM's usr/lib/kernel-overlays/base/lib/firmware/panels/).
ROCKNIX_PANELS = {"anbernic,rg40xx-panel": "519eae7a9dfe39435581cc53559b10362dc00e7f58a1c87ad0770a61299d39ed",
                  "anbernic,rg40xx-v2-panel": "95bc84fdbbabdaa29a4a5934155c519a5855f19f4d26e7a4b957bb8176a1b743"}


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def read(path, mode="rb"):
    with open(path, mode) as fh:
        return fh.read()


def dev(name, *parts):
    return os.path.join(ROOT, "devices", name, *parts)


def body(text):
    """A device tree source without its comments, one token per item."""
    return re.sub(r"(?s)/\*.*?\*/|//[^\n]*", "", text).split()


class Panels(unittest.TestCase):
    def test_each_table_is_its_description_and_rocknixs(self):
        for name in (NAME,):
            names = sorted(n[:-5] for n in os.listdir(dev(name, "panels")) if n.endswith(".json"))
            self.assertEqual(names, sorted(ROCKNIX_PANELS), name)
            self.assertEqual(sorted(os.listdir(dev(name, "firmware", "panels"))), [n + ".panel" for n in names])
            for n in names:
                desc = json.loads(read(dev(name, "panels", n + ".json"), "r"))
                self.assertEqual(desc["file"], n + ".panel")
                blob = read(dev(name, "firmware", "panels", n + ".panel"))
                self.assertEqual(panel.panel_bytes(desc), blob, (name, n))
                self.assertEqual(sha(blob), ROCKNIX_PANELS[n], (name, n))

    def test_the_two_revisions(self):
        old = panel.show(read(dev("rg40xxh", "firmware", "panels", "anbernic,rg40xx-panel.panel")))
        v2 = panel.show(read(dev("rg40xxh", "firmware", "panels", "anbernic,rg40xx-v2-panel.panel")))
        self.assertEqual((old["timings"][0]["hactive"], old["timings"][0]["vactive"], old["timings"][0]["dclk_khz"]),
                         (640, 480, 27000))
        self.assertEqual((v2["timings"][0]["hactive"], v2["timings"][0]["vactive"], v2["timings"][0]["dclk_khz"]),
                         (640, 480, 27000))
        self.assertEqual((old["waits_ms"]["reset"], v2["waits_ms"]["reset"]), (1, 5))
        self.assertEqual((len(old["init"]), len(v2["init"])), (179, 98))


class Records(unittest.TestCase):
    def test_device_data(self):
        sp = h700.common.device_data(ROOT, "rg-sp")
        for name in (NAME,):
            data = h700.common.device_data(ROOT, name)
            facts, d = data["facts"], data["data"]
            self.assertEqual((facts["PP_DEVICE"], facts["PP_TITLE"], facts["PP_CAP_LID"]), (name, "RG40XXH", "0"))
            # Sold with LPDDR3 or LPDDR4: each type's rail, as the loader sets it.
            self.assertEqual(d["memory"], {"vdd_dram_mv": {"lpddr3": 1200, "lpddr4": 1100}})
            self.assertEqual((d["capabilities"]["sticks"], d["capabilities"]["rumble"]), (2, False))
            # The joypad driver's device: ROCKNIX's name and identity, the chip's codes plus L3, R3 and four axes.
            self.assertEqual(d["input"]["joypad"], "H700 Gamepad")
            pad = d["input"]["gamepad"]
            self.assertEqual((pad["bus"], pad["vendor"], pad["product"], pad["version"]),
                             ("0x0019", "0x484b", "0x14df", "0x0100"))
            self.assertEqual({k: v for k, v in pad["buttons"].items() if k not in ("leftstick", "rightstick")},
                             sp["data"]["input"]["gamepad"]["buttons"])
            self.assertEqual((pad["buttons"]["leftstick"], pad["buttons"]["rightstick"]), (317, 318))
            self.assertEqual(pad["axes"], {"leftx": 0, "lefty": 1, "rightx": 3, "righty": 4})
            # Boot words, memory maps and Wi-Fi are chip-wide.
            self.assertEqual(d["boot"], sp["data"]["boot"])
            self.assertEqual(d["wireless"], sp["data"]["wireless"])
            # v2 first; each panel's PE6 level (the panel read at boot): v2 low, original high.
            self.assertEqual([(p["name"], p["pe6"]) for p in d["display"]["panels"]],
                             [("v2", "low"), ("original", "high")])


class Trees(unittest.TestCase):
    def test_the_tree(self):
        text = read(dev("rg40xxh", "dts", "sun50i-h700-pp-rg40xxh-hdmi-wifi-gpu.dts"), "r")
        for line in ('#include "sun50i-h700-anbernic-rg35xx-plus.dts"', '#include "sun50i-h700-pp-sd-timing.dtsi"',
                     '#include "sun50i-h700-pp-hdmi-audio.dtsi"', '#include "sun50i-h700-pp-gpu-opp.dtsi"',
                     "/delete-node/ &gpio_keys_gamepad;", 'compatible = "rocknix-singleadc-joypad";',
                     'compatible = "anbernic,rg40xx-panel", "panel-mipi-dpi-spi";', "amux-count = <4>;",
                     "invert-absrx;", "invert-absry;", 'model = "Anbernic RG40XX H";'):
            self.assertIn(line, text)
        tokens = body(text)
        self.assertIn("<1100000>;", tokens)
        # The stick lights and the rumble motor stay off: no UART5, no PI7 LED, no PWM on the joypad.
        for word in ("&uart5", "uart5_ph_pins", "led-rgb", "pwms", "pwm-names"):
            self.assertNotIn(word, " ".join(tokens))

    def test_the_v2_tree_changes_the_panel_only(self):
        v2 = body(read(dev("rg40xxh", "dts", "sun50i-h700-pp-rg40xxh-v2-hdmi-wifi-gpu.dts"), "r"))
        self.assertEqual(v2, ["#include", '"sun50i-h700-pp-rg40xxh-hdmi-wifi-gpu.dts"', "&panel", "{", "compatible",
                              "=", '"anbernic,rg40xx-v2-panel",', '"panel-mipi-dpi-spi";', "};"])

    def test_the_trees_when_built(self):
        if not os.path.isdir(os.path.join(KDIR, "h1")):
            needs.missing("no work/kernel-build/h700/h1 here (work/, not committed)")
        for name, mv in ((NAME, 1100),):
            module = build_image.select(name)
            try:
                pins = module.load_pins()
                device = module.load_device_record(pins)
            finally:
                module.MANIFEST = os.path.join("manifest", "rg-sp-image-inputs.json")
            for rel, want in pins["kernel"]["pins"].items():
                if not rel.endswith(".dtb") or not rel.startswith(f"h1/{name}-"):
                    continue
                path = os.path.join(KDIR, rel)
                if not os.path.isfile(path) or sha(read(path)) != want:
                    needs.missing(f"{path} is not the pinned build")
                blob = read(path)
                # As built, LPDDR4's rail; the card's LPDDR3 file is the same blob at LPDDR3's (memory_trees).
                self.assertEqual(h700.tree_memory_type(blob, device), "lpddr4", rel)
                report = h700.check_dtb(blob, dict(device, vdd_dram=mv * 1000))
                self.assertEqual((report["model"], report["vdd_dram"]["microvolt"]), ("Anbernic RG40XX H", mv * 1000))
                nodes = dict(h700.common.fdt_nodes(blob))
                compat = h700.fdt_string(blob, nodes["/spi/panel@0"], "compatible").split("\0")[0]
                self.assertEqual(compat, "anbernic,rg40xx-v2-panel" if "-v2-" in rel else "anbernic,rg40xx-panel", rel)
                self.assertIn("/rocknix-singleadc-joypad", nodes, rel)
                self.assertNotIn("/gpio-keys-gamepad", nodes, rel)
                self.assertNotIn("/gpio-keys-lid", nodes, rel)
                self.assertEqual(h700.fdt_string(blob, nodes["/soc/adc@5070000"], "status"), "okay", rel)
                self.assertEqual(h700.fdt_string(blob, nodes["/rocknix-singleadc-joypad"], "joypad-name"),
                                 "H700 Gamepad", rel)


class Builder(unittest.TestCase):
    def test_the_default(self):
        """The default: loader m3h (one SPL for LPDDR3 and LPDDR4, the panel read at boot), kernel h1 and the v2 panel
        revision's tree,
        whose evidence says it has booted on LPDDR3 and not yet on LPDDR4."""
        spec = json.loads(read(dev(NAME, "default.json"), "r"))
        self.assertIsNone(spec["candidate"])
        slot = spec["default"]
        self.assertEqual((slot["loader"]["variant"], slot["kernel"]["name"], slot["kernel"]["file"],
                          slot["device_tree"]["file"]),
                         ("m3h", "h1", "h1/Image.lz4", "h1/rg40xxh-v2-hdmi-wifi-gpu.dtb"))
        for part in ("loader", "kernel", "device_tree"):
            self.assertTrue(slot[part]["evidence"].startswith("Hardware verified on LPDDR3"), part)
            self.assertIn("Not yet booted on LPDDR4" if part == "kernel" else "not yet booted on LPDDR4",
                          slot[part]["evidence"], part)

    def test_pins(self):
        module = build_image.select(NAME)
        try:
            pins = module.load_pins()
            record = module.load_device_record(pins)
            self.assertEqual(pins["image_prefix"], NAME)
            self.assertEqual(pins["loader"]["built"]["pins_file"], "chips/h700/loader/pins.json")
            built = module.load_built_loader_pins(pins)
            self.assertEqual({v: (b["memory_type"], b.get("panel_read")) for v, b in built.items()},
                             {"m3h": ("detect", "pe6")})
            self.assertEqual(module.check_panels(pins, record),
                             {"original": f"{NAME}-hdmi-wifi-gpu.dtb", "v2": f"{NAME}-v2-hdmi-wifi-gpu.dtb"})
            self.assertIn("m3h", record["memory_maps"])
            trees = locks.read(ROOT, f"manifest/{NAME}-image-inputs.json")["kernel"]["pins"]
            self.assertEqual(sorted(k for k in trees if k != "comment"),
                             [f"h1/{NAME}-hdmi-wifi-gpu.dtb", f"h1/{NAME}-v2-hdmi-wifi-gpu.dtb"])
            h700.check_pairings_record(pins)
            # The pinned loader's rails are the device's; a loader that is not a pinned build is refused.
            self.assertEqual(module.check_loader_memory({"kind": "bare", "variant": "m3h"}, record, pins),
                             {"lpddr3": 1200000, "lpddr4": 1100000})
            with self.assertRaisesRegex(h700.BuildError, "only a loader build pinned in"):
                module.check_loader_memory({"kind": "bare", "variant": None, "file_sha256": "0" * 64,
                                            "range_sha256": "1" * 64}, record, pins)
        finally:
            module.MANIFEST = os.path.join("manifest", "rg-sp-image-inputs.json")

    def test_the_menu_is_told_the_640x480_panel(self):
        """Both panel tables are 640x480 (their preferred timing), and the device data says so (display.width_px and
        height_px, required of every device): every entry's APPEND carries pp_screen=640x480. Another size, or none,
        is refused. The RG SP and the RG34XX give 720x480, their tables' size."""
        for name, size in ((NAME, (640, 480)),):
            module = build_image.select(name)
            try:
                pins = module.load_pins()
                record = module.load_device_record(pins)
                self.assertEqual(record["screen"], size)
                self.assertEqual(h700.screen_words(record), ["pp_screen=640x480"])
                with self.assertRaisesRegex(h700.BuildError, "its table's timing is 640x480, but the device's "
                                                             "display.width_px and height_px are 720x480"):
                    module.check_panels(pins, dict(record, screen=(720, 480)))
            finally:
                module.MANIFEST = os.path.join("manifest", "rg-sp-image-inputs.json")
        for name in ("rg-sp", "rg34xx"):
            module = build_image.select(name)
            try:
                pins = module.load_pins()
                record = module.load_device_record(pins)
                self.assertEqual(h700.screen_words(record), ["pp_screen=720x480"])
                module.check_panels(pins, record)
            finally:
                module.MANIFEST = os.path.join("manifest", "rg-sp-image-inputs.json")
        with self.assertRaisesRegex(h700.BuildError, "width_px and height_px are required"):
            h700.common.check_display_size_record({"backlight_fallback": 80}, "x display")

    def test_the_plain_image_carries_both_panels(self):
        """The plain image boots from extlinux.conf (the panel read at boot, the default v2 tree when it is unclear)
        and carries the original panel's tree, with one entry file per panel (extlinux/extlinux.conf.v2, .original)
        to copy over extlinux.conf."""
        name = NAME
        module = build_image.select(name)
        try:
            record = module.load_device_record(module.load_pins())
            d = h700.load_default(dev(name, "default.json"), record)
            entries = h700.default_entries(d, record)
            self.assertEqual(entries["device_trees"],
                             {f"{name}-v2-hdmi-wifi-gpu.dtb": {"source": f"h1/{name}-v2-hdmi-wifi-gpu.dtb"},
                              f"{name}-hdmi-wifi-gpu.dtb": {"source": f"h1/{name}-hdmi-wifi-gpu.dtb"}})
            self.assertEqual([(e["name"], e["dtb"], e["args"]) for e in entries["entries"]],
                             [("h1-lz4", f"{name}-v2-hdmi-wifi-gpu.dtb", []),
                              ("v2", f"{name}-v2-hdmi-wifi-gpu.dtb", []),
                              ("original", f"{name}-hdmi-wifi-gpu.dtb", [])])
            self.assertEqual([h700.entry_file(entries, i, e["name"]) for i, e in enumerate(entries["entries"])],
                             ["extlinux/extlinux.conf", "extlinux/extlinux.conf.v2", "extlinux/extlinux.conf.original"])
            # Without the device record (a kit's view of the default pair) only the default entry.
            self.assertEqual(len(h700.default_entries(d)["entries"]), 1)
            # A default tree that is no panel's, while another panel is marked: refused.
            other = dict(d, default=dict(d["default"], device_tree=dict(d["default"]["device_tree"],
                                                                        file="h1/x.dtb")))
            with self.assertRaisesRegex(h700.BuildError, "is no panel's"):
                h700.default_entries(other, record)
        finally:
            module.MANIFEST = os.path.join("manifest", "rg-sp-image-inputs.json")

    def test_the_kernel_carries_the_joypad_and_the_tables(self):
        config = read(os.path.join(ROOT, "chips", "h700", "kernel", "linux.config"), "r").splitlines()
        for line in ("CONFIG_JOYSTICK_ROCKNIX_SINGLEADC=y", "CONFIG_SUN20I_GPADC=y"):
            self.assertIn(line, config)
        firmware = [l for l in config if l.startswith("CONFIG_EXTRA_FIRMWARE=")][0]
        for table in ROCKNIX_PANELS:
            self.assertIn(f"panels/{table}.panel", firmware)
        recipe = json.loads(read(os.path.join(ROOT, "chips", "h700", "kernel", "kernels.json"), "r"))
        entry = [p for p in recipe["patches"] if p["file"].startswith("2018-")][0]
        self.assertEqual((entry["origin"]["project"], entry["origin"]["commit"]),
                         ("ROCKNIX/rocknix-joypad", "ac1be0fa0c4e1f7feb9a900fc428d7ac6014029c"))
        patch = read(os.path.join(ROOT, "chips", "h700", "kernel", "patches", entry["file"]), "r")
        self.assertIn("+static struct input_dev * joypad_input_g;", patch)
        self.assertNotIn("+extern struct input_dev", patch)
        self.assertIn('+	{ .compatible = "rocknix-singleadc-joypad", },', patch)


if __name__ == "__main__":
    unittest.main()
