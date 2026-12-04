#!/usr/bin/env python3
"""The Anbernic RG40XXH's port: its panel tables, its two devices (LPDDR4 and LPDDR3 units), their trees, the joypad,
their candidates and first-card kits. Host only; reads files, builds nothing.

Run with: python3 -I tests/integration/test_rg40xxh.py
"""

import hashlib
import json
import os
import re
import sys
import tempfile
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
from image import testkit  # noqa: E402

KDIR = os.path.join(ROOT, "work", "kernel-build", "h700")
# The two devices: the model's LPDDR4 and LPDDR3 units (one memory type per device), the same board otherwise.
DEVICES = {"rg40xxh": ("lpddr4", 1100, "m3d-l4", "chips/h700/loader/rg34xx-pins.json"),
           "rg40xxh-lpddr3": ("lpddr3", 1200, "m3d", "chips/h700/loader/pins.json")}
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
        for name in DEVICES:
            names = sorted(n[:-5] for n in os.listdir(dev(name, "panels")) if n.endswith(".json"))
            self.assertEqual(names, sorted(ROCKNIX_PANELS), name)
            self.assertEqual(sorted(os.listdir(dev(name, "firmware", "panels"))), [n + ".panel" for n in names])
            for n in names:
                desc = json.loads(read(dev(name, "panels", n + ".json"), "r"))
                self.assertEqual(desc["file"], n + ".panel")
                blob = read(dev(name, "firmware", "panels", n + ".panel"))
                self.assertEqual(panel.panel_bytes(desc), blob, (name, n))
                self.assertEqual(sha(blob), ROCKNIX_PANELS[n], (name, n))

    def test_the_lpddr3_units_carry_the_same_tables(self):
        for sub in ("panels", os.path.join("firmware", "panels")):
            for n in os.listdir(dev("rg40xxh", sub)):
                self.assertEqual(read(dev("rg40xxh-lpddr3", sub, n)), read(dev("rg40xxh", sub, n)), n)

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
        for name, (memory, mv, _loader, _pins) in DEVICES.items():
            data = h700.common.device_data(ROOT, name)
            facts, d = data["facts"], data["data"]
            self.assertEqual((facts["PP_DEVICE"], facts["PP_TITLE"], facts["PP_CAP_LID"]), (name, "RG40XXH", "0"))
            self.assertEqual(d["memory"], {"type": memory, "vdd_dram_mv": mv})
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
            # v2 first; the original panel's tree also goes on the plain image (switched to by hand).
            self.assertEqual([(p["name"], p.get("plain_image", False)) for p in d["display"]["panels"]],
                             [("v2", False), ("original", True)])

    def test_the_two_devices_differ_in_memory_and_tree_names_only(self):
        a = json.loads(read(dev("rg40xxh", "device.json"), "r"))
        b = json.loads(read(dev("rg40xxh-lpddr3", "device.json"), "r"))
        for key in ("pins", "memory", "display"):
            a.pop(key)
            b.pop(key)
        self.assertEqual(a, b)


class Trees(unittest.TestCase):
    def test_the_lpddr4_tree(self):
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

    def test_the_other_trees_change_one_thing_each(self):
        v2 = body(read(dev("rg40xxh", "dts", "sun50i-h700-pp-rg40xxh-v2-hdmi-wifi-gpu.dts"), "r"))
        self.assertEqual(v2, ["#include", '"sun50i-h700-pp-rg40xxh-hdmi-wifi-gpu.dts"', "&panel", "{", "compatible",
                              "=", '"anbernic,rg40xx-v2-panel",', '"panel-mipi-dpi-spi";', "};"])
        l3 = body(read(dev("rg40xxh-lpddr3", "dts", "sun50i-h700-pp-rg40xxh-lpddr3-hdmi-wifi-gpu.dts"), "r"))
        self.assertEqual(l3, ["#include", '"sun50i-h700-pp-rg40xxh-hdmi-wifi-gpu.dts"',
                              "&reg_dcdc3", "{", "regulator-min-microvolt", "=", "<1200000>;",
                              "regulator-max-microvolt", "=", "<1200000>;", "};",
                              "&panel", "{", "compatible", "=", '"anbernic,rg40xx-panel",', '"panel-mipi-dpi-spi";',
                              "};"])
        l3v2 = body(read(dev("rg40xxh-lpddr3", "dts", "sun50i-h700-pp-rg40xxh-lpddr3-v2-hdmi-wifi-gpu.dts"), "r"))
        self.assertEqual(l3v2, ["#include", '"sun50i-h700-pp-rg40xxh-lpddr3-hdmi-wifi-gpu.dts"', "&panel", "{",
                                "compatible", "=", '"anbernic,rg40xx-v2-panel",', '"panel-mipi-dpi-spi";', "};"])

    def test_the_trees_when_built(self):
        if not os.path.isdir(os.path.join(KDIR, "h1")):
            needs.missing("no work/kernel-build/h700/h1 here (work/, not committed)")
        for name, (_memory, mv, _loader, _pins) in DEVICES.items():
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
                report = h700.check_dtb(blob, device)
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
    def test_the_default_and_the_candidate(self):
        """The LPDDR3 device's default is m3d, h1 and the v2 tree; the LPDDR4 device has that pair with its own
        loader and tree as the candidate."""
        lp3 = json.loads(read(dev("rg40xxh-lpddr3", "default.json"), "r"))
        self.assertIsNone(lp3["candidate"])
        slot = lp3["default"]
        self.assertEqual((slot["loader"]["variant"], slot["kernel"]["name"], slot["kernel"]["file"],
                          slot["device_tree"]["file"]),
                         ("m3d", "h1", "h1/Image.lz4", "h1/rg40xxh-lpddr3-v2-hdmi-wifi-gpu.dtb"))
        for part in ("loader", "kernel", "device_tree"):
            self.assertIn("boots to the menu", slot[part]["evidence"])
        lp4 = json.loads(read(dev("rg40xxh", "default.json"), "r"))
        self.assertIsNone(lp4["default"])
        cand = lp4["candidate"]
        self.assertEqual((cand["loader"]["variant"], cand["kernel"]["name"], cand["kernel"]["file"],
                          cand["device_tree"]["file"]),
                         ("m3d-l4", "h1", "h1/Image.lz4", "h1/rg40xxh-v2-hdmi-wifi-gpu.dtb"))
        for part in ("loader", "kernel", "device_tree"):
            self.assertTrue(cand[part]["evidence"].startswith("Proposed"), part)

    def test_pins(self):
        for name, (memory, _mv, loader, pins_file) in DEVICES.items():
            module = build_image.select(name)
            try:
                pins = module.load_pins()
                record = module.load_device_record(pins)
                self.assertEqual(pins["image_prefix"], name)
                self.assertEqual(pins["loader"]["built"]["pins_file"], pins_file)
                built = module.load_built_loader_pins(pins)
                self.assertEqual({v: b["memory_type"] for v, b in built.items()}, {loader: memory}, name)
                self.assertEqual(module.check_memory_type(pins, record), memory)
                self.assertEqual(module.check_panels(pins, record),
                                 {"original": f"{name}-hdmi-wifi-gpu.dtb", "v2": f"{name}-v2-hdmi-wifi-gpu.dtb"})
                self.assertIn(loader, record["memory_maps"])
                trees = locks.read(ROOT, f"manifest/{name}-image-inputs.json")["kernel"]["pins"]
                self.assertEqual(sorted(k for k in trees if k != "comment"),
                                 [f"h1/{name}-hdmi-wifi-gpu.dtb", f"h1/{name}-v2-hdmi-wifi-gpu.dtb"])
                h700.check_pairings_record(pins)
                # The other memory type's loader is not a build of this device's pins file (read_bare_loader: no
                # variant), so it is refused on this device's card.
                other = "m3d" if loader == "m3d-l4" else "m3d-l4"
                self.assertNotIn(other, built)
                with self.assertRaisesRegex(h700.BuildError, f"only a loader build pinned with memory_type {memory}"):
                    module.check_loader_memory({"kind": "bare", "variant": None, "file_sha256": "0" * 64,
                                                "range_sha256": "1" * 64}, record, pins)
                if name == "rg40xxh":
                    with tempfile.TemporaryDirectory() as tmp:
                        with self.assertRaisesRegex(h700.BuildError, "names no default yet"):
                            h700.build(tmp, tmp, KDIR, from_default=True)
            finally:
                module.MANIFEST = os.path.join("manifest", "rg-sp-image-inputs.json")

    def test_the_menu_is_told_the_640x480_panel(self):
        """Both panel tables are 640x480 (their preferred timing), and the device data says so (display.width_px and
        height_px, required of every device): every entry's APPEND carries pp_screen=640x480. Another size, or none,
        is refused. The RG SP and the RG34XX give 720x480, their tables' size."""
        for name, size in ((n, (640, 480)) for n in DEVICES):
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
        """The plain image boots the default (v2) tree from extlinux.conf and carries the original panel's tree, with
        one entry file per panel (extlinux/extlinux.conf.v2, .original) to copy over extlinux.conf."""
        name = "rg40xxh-lpddr3"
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

    def test_the_first_test_image_kits(self):
        for name in DEVICES:
            kit_dir = os.path.join(ROOT, "tests", "kits", f"{name}-first")
            kit = testkit.load_kit(kit_dir, name)
            spec = kit["spec"]
            self.assertEqual(spec["devices"], [name])
            self.assertNotIn("text_menu", spec)
            self.assertEqual(sorted(spec["device_trees"]),
                             [f"{name}-hdmi-wifi-gpu.dtb", f"{name}-v2-hdmi-wifi-gpu.dtb"])
            self.assertEqual([(e["name"], e["dtb"], e["args"], e["boots"]) for e in spec["entries"]],
                             [("v2", f"{name}-v2-hdmi-wifi-gpu.dtb", ["pp_testlog=1"], 1),
                              ("original", f"{name}-hdmi-wifi-gpu.dtb", ["pp_testlog=1"], 1),
                              ("v2-test", f"{name}-v2-hdmi-wifi-gpu.dtb", ["pp_testlog=1"], 3)])
            text = "\n".join(spec["readme"])
            text.encode("ascii")
            self.assertIn("LPDDR4" if name == "rg40xxh" else "LPDDR3", spec["readme"][0])
            self.assertNotIn("GAMES/PaperPlane/wifi.", text.replace("Not GAMES/PaperPlane/wifi.", ""))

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
