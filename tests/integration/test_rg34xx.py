#!/usr/bin/env python3
"""The Anbernic RG34XX's port: its panel tables, device records, memory type, its default and the builder's handling
of a default of null (a candidate only). Host only; reads files, builds nothing.

Run with: python3 -I tests/integration/test_rg34xx.py
"""

import hashlib
import json
import os
import re
import sys
import tempfile
import unittest
import unittest.mock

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
common = sys.modules["image.common"]

DEV = os.path.join(ROOT, "devices", "rg34xx")
KDIR = os.path.join(ROOT, "work", "kernel-build", "h700")
ROCKNIX_RG34XX_PANEL = "1400dd6c9b9d64bc618da7b544a029c5718af4a8d712894b343280796dc2bcea"
ROCKNIX_RG34XX_SP_PANEL = "929432ef1971f7332c8bd3cad6837c1bb6d0a8d5f7176e206e1eea554a8b2c09"


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def read(path, mode="rb"):
    with open(path, mode) as fh:
        return fh.read()


class Panels(unittest.TestCase):
    def test_each_table_is_its_description(self):
        names = sorted(n[:-5] for n in os.listdir(os.path.join(DEV, "panels")) if n.endswith(".json"))
        self.assertEqual(names, ["anbernic,rg34xx-panel", "anbernic,rg34xx-sp-panel"])
        self.assertEqual(sorted(os.listdir(os.path.join(DEV, "firmware", "panels"))), [n + ".panel" for n in names])
        for n in names:
            desc = json.loads(read(os.path.join(DEV, "panels", n + ".json"), "r"))
            self.assertEqual(desc["file"], n + ".panel")
            self.assertEqual(panel.panel_bytes(desc), read(os.path.join(DEV, "firmware", "panels", n + ".panel")), n)

    def test_both_revisions_are_rocknixs_tables_and_differ_in_their_sequence_only(self):
        """The old revision: ROCKNIX's RG34XX table. The boe revision: ROCKNIX's RG34XX SP launch-panel table (the
        stock RG34XX boe sequence but for register 0x23 and a trailing exit-sleep), with the RG34XX's header."""
        old = read(os.path.join(DEV, "firmware", "panels", "anbernic,rg34xx-panel.panel"))
        boe = read(os.path.join(DEV, "firmware", "panels", "anbernic,rg34xx-sp-panel.panel"))
        self.assertEqual(sha(old), ROCKNIX_RG34XX_PANEL)
        self.assertEqual(sha(boe), ROCKNIX_RG34XX_SP_PANEL)
        a, b = panel.show(old), panel.show(boe)
        self.assertEqual({k: v for k, v in a.items() if k != "init"}, {k: v for k, v in b.items() if k != "init"})
        self.assertEqual((len(a["init"]), len(b["init"])), (143, 145))
        self.assertEqual(b["init"][-3:], ["36 09", "3a 55", "11"])
        self.assertIn("23 00", b["init"][:8])
        self.assertEqual(b["init"][:4], ["ff 30", "ff 52", "ff 01", "e3 01"])
        self.assertEqual(a["timings"][0], {"hactive": 720, "hfp": 47, "hslen": 4, "hbp": 42, "vactive": 480, "vfp": 33,
                                           "vslen": 4, "vbp": 16, "dclk_khz": 26000, "flags": 10})

    def test_the_generator_reproduces_the_rg_sps_table(self):
        blob = read(os.path.join(ROOT, "devices", "rg-sp", "firmware", "panels", "anbernic,rg34xx-sp-v2-panel.panel"))
        self.assertEqual(panel.panel_bytes(dict(panel.show(blob), file="x.panel")), blob)

    def test_refusals(self):
        desc = json.loads(read(os.path.join(DEV, "panels", "anbernic,rg34xx-panel.json"), "r"))
        for change in ({"init": ["ff 3"]}, {"init": ["zz"]}, {"init": []}, {"preferred_timing": 2},
                       {"waits_ms": {"reset": 1}}, {"rotation": -1}, {"extra": 1}):
            with self.assertRaises(panel.PanelError, msg=change):
                panel.panel_bytes(dict(desc, **change))
        self.assertEqual(panel.init_bytes(["wait 10", "wait 100", "29 01"]), b"\x00\x80\x02\x29\x01")


class Records(unittest.TestCase):
    def test_device_facts_and_boot_record(self):
        data = h700.common.device_data(ROOT, "rg34xx")
        facts = data["facts"]
        self.assertEqual((facts["PP_DEVICE"], facts["PP_CAP_LID"], facts["PP_CAP_SLEEP_ON_CHARGER"]), ("rg34xx", "0", "1"))
        self.assertEqual(data["data"]["memory"], {"vdd_dram_mv": {"lpddr3": 1200, "lpddr4": 1100}})
        self.assertEqual(list(data["data"]["boot"]["u_boot_memory"]["by_loader"]), ["m3g"])
        # The boot words and the memory maps are chip-wide (chips/h700/chip.json device_defaults); the devices give
        # their memory rails.
        sp = h700.common.device_data(ROOT, "rg-sp")
        self.assertEqual(data["data"]["boot"], sp["data"]["boot"])
        self.assertEqual(sp["data"]["memory"], data["data"]["memory"])
        for rec in (data["record"], sp["record"]):
            self.assertNotIn("boot", rec)

    def test_every_h700_root_tree_has_the_stock_sd_timing(self):
        """The boot SD slot keeps mainline's 30 mA pins (not 40 mA) and gets the stock 180 degree phases at 50 MHz, for
        every H700 device, from one include in each device's root tree (the trees after it include the root)."""
        dts = os.path.join(ROOT, "chips", "h700", "kernel", "dts")
        self.assertEqual(sorted(os.listdir(dts)), ["sun50i-h700-pp-gpu-opp.dtsi", "sun50i-h700-pp-hdmi-audio.dtsi",
                                                   "sun50i-h700-pp-sd-timing.dtsi"])
        inc = read(os.path.join(dts, "sun50i-h700-pp-sd-timing.dtsi"), "r")
        body = re.sub(r"(?s)/\*.*?\*/|//[^\n]*", "", inc).split()
        self.assertEqual(body, ["&mmc0", "{", "paperplane,hs-phase-180;", "};"])
        patch = read(os.path.join(ROOT, "chips", "h700", "kernel", "patches",
                                  "2013-mmc-sunxi-mmc-stock-phases-at-50-mhz-high-speed.patch"), "r")
        self.assertIn('+	if (of_property_read_bool(pdev->dev.of_node, "paperplane,hs-phase-180")) {', patch)
        self.assertFalse([l for l in patch.splitlines() if l.startswith("+") and "module_param" in l])
        # Each H700 device's root tree (the one of its trees that includes no other of them; one file per device) has
        # the include; its other trees include the root.
        roots = {}
        for name in sorted(os.listdir(os.path.join(ROOT, "devices"))):
            folder = os.path.join(ROOT, "devices", name, "dts")
            if not os.path.isdir(folder):
                continue
            for n in sorted(os.listdir(folder)):
                if n.startswith("sun50i-h700-pp-"):
                    text = read(os.path.join(folder, n), "r")
                    # A tree that includes another PaperPlane device tree (its own device's, or for a model's
                    # second memory type the first's) takes the include from it.
                    if re.search(r'#include "sun50i-h700-pp-(?!sd-timing|hdmi-audio|gpu-opp)', text):
                        continue
                    roots.setdefault(name, []).append(n)
                    self.assertIn('#include "sun50i-h700-pp-sd-timing.dtsi"', text, n)
                    self.assertNotIn("sd-pins", text, n)
                    self.assertNotIn("drive-strength", text, n)
        self.assertEqual(roots, {"rg-sp": ["sun50i-h700-pp-rg-sp-hdmi-wifi-gpu.dts"],
                                 "rg34xx": ["sun50i-h700-pp-rg34xx-hdmi-wifi-gpu.dts"],
                                 "rg40xxh": ["sun50i-h700-pp-rg40xxh-hdmi-wifi-gpu.dts"],
                                 "rg35xx-plus": ["sun50i-h700-pp-rg35xx-plus-hdmi-wifi-gpu.dts"],
                                 "rg35xx-sp": ["sun50i-h700-pp-rg35xx-sp-hdmi-wifi-gpu.dts"],
                                 "rg40xxv": ["sun50i-h700-pp-rg40xxv-hdmi-wifi-gpu.dts"],
                                 "rgcubexx": ["sun50i-h700-pp-rgcubexx-hdmi-wifi-gpu.dts"],
                                 "rg35xx-h": ["sun50i-h700-pp-rg35xx-h-hdmi-wifi-gpu.dts"],
                                 "rg35xx-pro": ["sun50i-h700-pp-rg35xx-pro-hdmi-wifi-gpu.dts"],
                                 "rg34xx-sp": ["sun50i-h700-pp-rg34xx-sp-hdmi-wifi-gpu.dts"]})

    def test_every_h700_hdmi_tree_has_the_hdmi_sound_include(self):
        """The audio hub nodes are a chip-level include in each device's -hdmi tree (the trees after it include that
        one). h1, the only kernel, has the audio hub driver and builds the include as it is (no empty build)."""
        dts = os.path.join(ROOT, "chips", "h700", "kernel", "dts")
        inc = read(os.path.join(dts, "sun50i-h700-pp-hdmi-audio.dtsi"), "r")
        body = re.sub(r"(?s)/\*.*?\*/|//[^\n]*", "", inc)
        self.assertEqual(re.findall(r"(?m)^\t(\w+): (\S+) \{", body),
                         [("ahub_dam_plat", "ahub_dam_plat@5097000"), ("ahub1_plat", "ahub1_plat"),
                          ("ahub1_mach_hdmi", "ahub1_mach_hdmi")])
        self.assertEqual(body.count('status = "okay";'), 3)
        self.assertIn("sound-dai = <&hdmi>;", body)
        # Nothing that sets a voltage, a pin or a rate: no regulator, pinctrl or assigned clock.
        self.assertNotRegex(body, r"regulator|pinctrl|assigned-clock|microvolt|drive-strength")
        for name in ("rg-sp", "rg34xx", "rg40xxh", "rg35xx-plus", "rg35xx-sp", "rg40xxv", "rgcubexx", "rg35xx-h",
                     "rg35xx-pro", "rg34xx-sp"):
            text = read(os.path.join(ROOT, "devices", name, "dts", f"sun50i-h700-pp-{name}-hdmi-wifi-gpu.dts"), "r")
            self.assertIn('#include "sun50i-h700-pp-hdmi-audio.dtsi"', text, name)
            others = [n for n in os.listdir(os.path.join(ROOT, "devices", name, "dts"))
                      if n != f"sun50i-h700-pp-{name}-hdmi-wifi-gpu.dts"]
            for n in others:
                self.assertNotIn("hdmi-audio.dtsi", read(os.path.join(ROOT, "devices", name, "dts", n), "r"), n)
        # Built as it is (chips/h700/kernel/kernels.json has no empty_includes).
        recipes = json.loads(read(os.path.join(ROOT, "chips", "h700", "kernel", "kernels.json"), "r"))["kernels"]
        self.assertEqual(sorted(recipes), ["h1"])
        self.assertNotIn("empty_includes", recipes["h1"])

    def test_the_default(self):
        """The default: loader m3g with the shared H700 kernel h1 and the old panel's tree (on BOOT once per memory type
        and named by its PE6 level, rg34xx-pe6-high-lpddr3.dtb and -lpddr4.dtb); no candidate. The boe tree goes on
        every image too, loaded when PE6 reads low (on the old panel revision it shows pink)."""
        spec = json.loads(read(os.path.join(DEV, "default.json"), "r"))
        slot = spec["default"]
        self.assertEqual((slot["loader"]["variant"], slot["kernel"]["name"], slot["kernel"]["file"],
                          slot["device_tree"]["file"]),
                         ("m3g", "h1", "h1/Image.lz4", "h1/rg34xx-hdmi-wifi-gpu.dtb"))
        for part in ("loader", "kernel", "device_tree"):
            self.assertTrue(slot[part]["evidence"].startswith("Hardware verified: "), part)
        self.assertIsNone(spec["candidate"])

    def test_pins_name_the_device_and_its_own_builds(self):
        module = build_image.select("rg34xx")
        try:
            pins = module.load_pins()
            self.assertEqual(pins["device"]["path"], "devices/rg34xx")
            self.assertEqual(pins["device"]["files"], ["default.json", "device.json"])
            self.assertEqual(pins["loader"]["built"]["pins_file"], "chips/h700/loader/pins.json")
            built = module.load_built_loader_pins(pins)
            # m3g: the memory type and the panel read at boot.
            self.assertEqual({v: (b["memory_type"], b.get("panel_read")) for v, b in built.items()},
                             {"m3g": ("detect", "pe6")})
            # h1: the shared H700 kernel, the same build as the RG SP's, pinned in the chip part.
            self.assertEqual(list(pins["games"]["modules"]), ["h1"])
            self.assertEqual(list(pins["wireless"]["modules"]), ["h1"])
            self.assertEqual(list(pins["bluetooth"]["modules"]), ["h1"])
            self.assertTrue(all(k.startswith("h1/") for k in pins["kernel"]["pins"] if k != "comment"))
            data = h700.common.device_data(ROOT, "rg34xx")["data"]
            self.assertEqual([(p["name"], p["tree"], p["pe6"]) for p in data["display"]["panels"]],
                             [("old", "rg34xx-hdmi-wifi-gpu.dtb", "high"), ("boe", "rg34xx-boe-hdmi-wifi-gpu.dtb", "low")])
            self.assertFalse([k for k in pins["kernel"]["pins"] if k.startswith("h1/rg-sp")])
            self.assertFalse([k for k in pins["kernel"]["uname_r"] if k.startswith("r34b/")])
            self.assertFalse([t for t, rules in pins["kernel"]["pairings"]["device_trees"].items()
                              if t.startswith("r34b/") or "r34b/Image" in rules["kernels"]])
        finally:
            module.MANIFEST = os.path.join("manifest", "rg-sp-image-inputs.json")

    def test_the_kernel_recipe_builds_its_trees(self):
        """tools/build_kernel.sh h700 h1 (chips/h700/kernel/kernels.json): h1 builds every H700 device's trees; the
        RG34XX's trees are its dts/ files, each pinned under h1/ in its pins file, where the build checks them."""
        recipes = json.loads(read(os.path.join(ROOT, "chips", "h700", "kernel", "kernels.json"), "r"))["kernels"]
        self.assertEqual(recipes["h1"]["devices"], "all")
        trees = sorted(n[len("sun50i-h700-pp-"):-4] for n in os.listdir(os.path.join(DEV, "dts")))
        self.assertEqual(trees, ["rg34xx-boe-hdmi-wifi-gpu", "rg34xx-hdmi-wifi-gpu"])
        pins = locks.read(ROOT, "manifest/rg34xx-image-inputs.json")["kernel"]["pins"]
        for k in ("h1",):
            for t in trees:
                self.assertRegex(pins[f"{k}/{t}.dtb"], r"^[0-9a-f]{64}$")
        import kernel_recipe
        plan = [l.split() for l in kernel_recipe.plan("h700", "h1")]
        self.assertEqual([x[2] for x in plan if x[:2] == ["tree", "rg34xx"]], trees)
        self.assertIn(["firmware", "rg34xx"], plan)
        script = read(os.path.join(ROOT, "tools", "build_kernel.sh"), "r")
        self.assertNotRegex(script, r"rg34xx|RG34XX|h700-devices\.json")

class Builder(unittest.TestCase):
    def setUp(self):
        self.module = build_image.select("rg34xx")
        self.pins = self.module.load_pins()
        self.device = self.module.load_device_record(self.pins)

    def tearDown(self):
        self.module.MANIFEST = os.path.join("manifest", "rg-sp-image-inputs.json")

    def null_default(self, tmp, candidate=True):
        """The RG34XX's file as it was before its first default: default null, the chosen build as the candidate."""
        spec = json.loads(read(os.path.join(DEV, "default.json"), "r"))
        built = {"evidence": "Proposed: built, never booted."}
        spec["candidate"] = {"loader": dict(built, variant="m3g"),
                             "kernel": dict(built, name="r34a", file="r34a/Image.lz4", format="lz4", unpacks_to="r34a/Image"),
                             "device_tree": dict(built, file="rg34xx-boe-hdmi-wifi-gpu.dtb"),
                             "picked": "the test"} if candidate else None
        spec["default"] = None
        path = os.path.join(tmp, "default.json")
        with open(path, "w") as fh:
            json.dump(spec, fh)
        return path

    def test_a_default_of_null_is_a_candidate_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = h700.load_default(self.null_default(tmp), self.device)
            self.assertIsNone(d["default"])
            self.assertTrue(h700.default_summary(d).startswith("none yet (no boot record); candidate: loader m3g"))
            self.assertEqual(h700.default_notices(d, {}, {}, self.pins),
                             [f"the device has no default yet ({d['where']}: a candidate only)"])
            self.assertEqual(h700.fallback_extlinux(d, {}, {}, self.pins, "", self.device, "x"),
                             (None, "the device has no default yet"))
            with self.assertRaisesRegex(h700.BuildError, "default is null: then the pick is the candidate"):
                h700.load_default(self.null_default(tmp, candidate=False), self.device)

    def test_the_plain_image_is_refused_while_there_is_no_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(h700.BuildError, "names no default yet"):
                h700.build(tmp, tmp, KDIR, from_default=True, default_path=self.null_default(tmp))

    def test_the_default_tree_from_its_kernels_folder(self):
        """A default tree may be one a kernel's build makes in its own folder (h1/...): the plain image takes it from
        there, with the other panel's tree from the same folder (both panels give pe6: read at boot) and a hand-switch
        entry per panel, the default tree's first."""
        d = h700.load_default(os.path.join(DEV, "default.json"), self.device)
        entries = h700.default_entries(d, self.device)
        self.assertEqual(entries["device_trees"], {"rg34xx-hdmi-wifi-gpu.dtb": {"source": "h1/rg34xx-hdmi-wifi-gpu.dtb"},
                                                   "rg34xx-boe-hdmi-wifi-gpu.dtb":
                                                       {"source": "h1/rg34xx-boe-hdmi-wifi-gpu.dtb"}})
        self.assertEqual(entries["entries"], [{"name": "h1-lz4", "kernel": "Image-h1.lz4",
                                               "dtb": "rg34xx-hdmi-wifi-gpu.dtb", "args": []},
                                              {"name": "old", "kernel": "Image-h1.lz4",
                                               "dtb": "rg34xx-hdmi-wifi-gpu.dtb", "args": [], "panel_fixed": True},
                                              {"name": "boe", "kernel": "Image-h1.lz4",
                                               "dtb": "rg34xx-boe-hdmi-wifi-gpu.dtb", "args": [], "panel_fixed": True}])
        self.assertEqual(h700.panel_levels(self.device),
                         {"rg34xx-hdmi-wifi-gpu.dtb": "high", "rg34xx-boe-hdmi-wifi-gpu.dtb": "low"})
        self.assertEqual(h700.panel_boot_stem(self.device, "rg34xx-boe-hdmi-wifi-gpu.dtb"), "rg34xx-pe6-low")
        self.assertIn("h1/rg34xx-hdmi-wifi-gpu.dtb", self.pins["kernel"]["pins"])
        with tempfile.TemporaryDirectory() as tmp:
            spec = json.loads(read(os.path.join(DEV, "default.json"), "r"))
            for bad in ("r34d/x/rg34xx.dtb", "R34D/rg34xx.dtb", "/rg34xx.dtb", "r34d/rg34xx.dts"):
                spec["default"]["device_tree"]["file"] = bad
                path = os.path.join(tmp, "default.json")
                with open(path, "w") as fh:
                    json.dump(spec, fh)
                with self.assertRaisesRegex(h700.BuildError, "must be a .dtb file name in the kernel folder", msg=bad):
                    h700.load_default(path, self.device)

    def test_only_the_detecting_build_reaches_the_card(self):
        """The card takes only a pinned build that detects the memory type, with the device's rail for each type."""
        m3g = {"kind": "bare", "variant": "m3g", "file_sha256": "0" * 64, "range_sha256": "1" * 64}
        self.assertEqual(h700.check_loader_memory(m3g, self.device, self.pins), {"lpddr3": 1200000, "lpddr4": 1100000})
        pin = {"sha256": "d" * 64, "size": 1, "set": "outputs", "memory_type": "detect", "vdd_dram_mv_lpddr3": 1200,
               "vdd_dram_mv_lpddr4": 1100}
        for loader, built, why in (
                ({"kind": "bare", "variant": None, "file_sha256": "a" * 64, "range_sha256": "b" * 64}, {"m3g": pin},
                 "only a loader build pinned in"),
                ({"kind": "range", "range_sha256": "c" * 64}, {"m3g": pin}, "only a loader build pinned in"),
                (m3g, {"m3g": dict(pin, memory_type="lpddr4")}, "m3g is pinned with memory_type lpddr4, not detect"),
                (m3g, {"m3g": {k: v for k, v in pin.items() if k != "memory_type"}}, "pinned with memory_type None"),
                (m3g, {"m3g": {k: v for k, v in pin.items() if k != "vdd_dram_mv_lpddr4"}},
                 "its pin has no vdd_dram_mv_lpddr4"),
                (m3g, {"m3g": dict(pin, vdd_dram_mv_lpddr3=1100)},
                 r"m3g sets 1100 mV for lpddr3, and devices/rg34xx/device.json memory\.vdd_dram_mv\.lpddr3 says 1200")):
            with unittest.mock.patch.object(h700, "load_built_loader_pins", return_value=built), \
                    self.assertRaisesRegex(h700.BuildError, why):
                h700.check_loader_memory(loader, self.device, self.pins)

    def test_the_trees_when_built(self):
        if not os.path.isdir(os.path.join(KDIR, "h1")):
            needs.missing("no work/kernel-build/h700/h1 here (work/, not committed)")
        kp = self.pins["kernel"]["pins"]
        for rel, want in kp.items():
            if rel == "comment":
                continue
            self.assertEqual(sha(read(os.path.join(KDIR, rel))), want, rel)
            if rel.endswith(".dtb"):
                blob = read(os.path.join(KDIR, rel))
                self.assertEqual(h700.tree_memory_type(blob, self.device), "lpddr4", rel)
                report = h700.check_dtb(blob, dict(self.device, vdd_dram=1100000))
                self.assertEqual((report["model"], report["vdd_dram"]["microvolt"]), ("Anbernic RG34XX", 1100000), rel)
                nodes = dict(h700.common.fdt_nodes(blob))
                compat = h700.fdt_string(blob, nodes["/spi/panel@0"], "compatible")
                self.assertEqual(compat.split("\0")[0] if "\0" in compat else compat.split(",panel-mipi")[0],
                                 "anbernic,rg34xx-sp-panel" if "-boe" in rel else "anbernic,rg34xx-panel", rel)
                self.assertNotIn("/gpio-keys-lid", nodes, rel)


    def test_the_panel_read_at_boot(self):
        """Both panels give pe6 (high: old, low: boe): every image carries both trees, named on BOOT by level; an entry
        on one of them reads the panel in its FDT path (its own level when the read is unclear) and carries the
        outcome for Linux; the loader's pin must say it reads the panel (panel_read pe6)."""
        self.assertEqual(h700.PANEL_VAR, {"high": "${panel_pe6_or_high}", "low": "${panel_pe6_or_low}"})
        self.assertEqual(h700.PANEL_WORD, "pp_panel=${panel_boot}")
        self.assertIn("pp_panel", h700.ARG_RESERVED)
        built = h700.load_built_loader_pins(self.pins)
        self.assertEqual([v for v, b in sorted(built.items()) if b.get("panel_read") == "pe6"], ["m3g"])
        self.assertTrue(h700.check_panel_read(self.device, built["m3g"], "m3g"))
        self.assertFalse(h700.check_panel_read(dict(self.device, panels=self.device["panels"][:1]), {}, "x"))
        with self.assertRaisesRegex(h700.BuildError, r"loader x does not read the panel \(no panel_read pe6 in its "
                                                     r"pin\), which devices/rg34xx/device.json display.panels pe6"):
            h700.check_panel_read(self.device, {k: v for k, v in built["m3g"].items() if k != "panel_read"}, "x")
        # APPEND: the panel word is the one "$" allowed.
        h700.extlinux_text("@LABEL@ @KERNEL@ @DTB@ @APPEND@", "x", "k", f"root=/dev/mmcblk0p2 {h700.PANEL_WORD}", "d")
        for bad in ("pp_panel=${other}", "a=$b", f"{h700.PANEL_WORD}x"):
            with self.assertRaisesRegex(h700.BuildError, "a character U-Boot would expand"):
                h700.extlinux_text("@LABEL@ @KERNEL@ @DTB@ @APPEND@", "x", "k", f"root=/dev/mmcblk0p2 {bad}", "d")
        # pe6 on both panels, one each, or on none.
        for change in (lambda ps: ps[1].pop("pe6"), lambda ps: ps[1].update(pe6="high"),
                       lambda ps: ps.append(dict(ps[0], name="third", pe6="low"))):
            panels = json.loads(json.dumps(self.device["panels"]))
            change(panels)
            self.assertEqual(h700.panel_levels(dict(self.device, panels=panels)), {})
            with self.assertRaisesRegex(h700.BuildError, r"pe6 is on both panels of a model with two|given twice|"
                                                         r"one panel per tree|is missing"):
                h700.check_panels(self.pins, dict(self.device, panels=panels))
        h700.check_panels(self.pins, dict(self.device, panels=[{k: v for k, v in p.items() if k != "pe6"}
                                                               for p in self.device["panels"]]))
        # On BOOT: <device>-pe6-<level>-<type>.dtb; the reading path names the tree's own level as the unclear case.
        tree = os.path.join(KDIR, "h1", "rg34xx-boe-hdmi-wifi-gpu.dtb")
        if not os.path.isfile(tree):
            needs.missing("no work/kernel-build/h700/h1 here (work/, not committed)")
            return
        loaded = h700.load_tree("rg34xx-boe-hdmi-wifi-gpu.dtb", {"source": "h1/rg34xx-boe-hdmi-wifi-gpu.dtb"}, KDIR,
                                self.device)
        files = h700.memory_trees("rg34xx-boe-hdmi-wifi-gpu.dtb", loaded, self.device, self.pins)
        self.assertEqual(sorted(files), ["rg34xx-pe6-low-lpddr3.dtb", "rg34xx-pe6-low-lpddr4.dtb"])
        self.assertEqual((loaded["fdt"], loaded["fdt_read"], loaded["panel_level"]),
                         ("rg34xx-pe6-low-${memory_type}.dtb", "rg34xx-pe6-${panel_pe6_or_low}-${memory_type}.dtb",
                          "low"))


class Loader(unittest.TestCase):
    def test_the_loader_script_builds_one_loader_for_both_memory_types(self):
        """The loader recipe (chips/h700/loader/loader.json): m3g, the chip's series and fragment on ROCKNIX's LPDDR4
        defconfig, the only H700 loader; the build checks both memory types' settings. The per-type loaders, the
        stock-TPR fallback and test-only patches are gone."""
        recipe = json.loads(read(os.path.join(ROOT, "chips", "h700", "loader", "loader.json"), "r"))
        self.assertEqual(recipe["loaders"], {"m3g": {"defconfig": "anbernic_rg35xx_h700_lpddr4_defconfig",
                                                     "pins": "chips/h700/loader/pins.json"}})
        self.assertNotIn("test_patches", recipe)
        self.assertFalse(os.path.exists(os.path.join(ROOT, "chips", "h700", "loader", "test-patches")))
        script = read(os.path.join(ROOT, "tools", "build_loader_h700.sh"), "r")
        self.assertIn('-e DEFCONFIG="$(recipe loader "$variant" defconfig)"', script)
        self.assertIn('check_loader "$out/u-boot-sunxi-with-spl.bin" "$out/.config" | tee', script)
        code = "\n".join(l for l in script.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotRegex(code, r"l4st|lpddr4-stock|TPR6=0x3e808080|m3d")
        self.assertFalse(os.path.exists(os.path.join(ROOT, "chips", "h700", "loader", "variants")))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "chips", "h700", "loader", "rg34xx-pins.json")))
        defconfig = read(os.path.join(ROOT, "packages", "u-boot-sunxi", "configs",
                                      "anbernic_rg35xx_h700_lpddr4_defconfig"), "r")
        for line in ("CONFIG_SUNXI_DRAM_H616_LPDDR4=y", "CONFIG_DRAM_CLK=672", "CONFIG_AXP_DCDC2_VOLT=940",
                     "CONFIG_AXP_DCDC3_VOLT=1100", "CONFIG_DRAM_SUNXI_TPR6=0x40808080",
                     "CONFIG_DRAM_SUNXI_TPR11=0x1b1f1e1c", "CONFIG_DRAM_SUNXI_TPR12=0x06060606"):
            self.assertIn(line + "\n", defconfig)
        # The fragment's LPDDR3 set is ROCKNIX's LPDDR3 defconfig, key for key, with its DCDC3 value.
        lpddr3 = dict(l.split("=", 1) for l in read(os.path.join(ROOT, "packages", "u-boot-sunxi", "configs",
                                                                 "anbernic_rg35xx_h700_lpddr3_defconfig"), "r").splitlines()
                      if l.startswith("CONFIG_") and "=" in l)
        fragment = dict(l.split("=", 1) for l in read(os.path.join(ROOT, "chips", "h700", "loader", "u-boot.fragment"),
                                                      "r").splitlines() if l.startswith("CONFIG_") and "=" in l)
        for key in ("DX_ODT", "DX_DRI", "CA_DRI", "ODT_EN", "TPR6", "TPR10", "TPR11", "TPR12"):
            self.assertEqual(fragment[f"CONFIG_SUNXI_DRAM_STRAP_LPDDR3_{key}"], lpddr3[f"CONFIG_DRAM_SUNXI_{key}"], key)
        self.assertEqual(fragment["CONFIG_SUNXI_DRAM_STRAP_LPDDR3_DCDC3_VOLT"], lpddr3["CONFIG_AXP_DCDC3_VOLT"])
        self.assertEqual((lpddr3["CONFIG_DRAM_CLK"], lpddr3["CONFIG_DRAM_SUNXI_TPR2"]), ("672", "0x1"))
        # The sizes the boards are built with (512 MiB, 1 GiB, 2 GiB): SPL powers off on any other.
        self.assertEqual((fragment["CONFIG_SUNXI_DRAM_STRAP_MIN_SIZE_MB"], fragment["CONFIG_SUNXI_DRAM_STRAP_MAX_SIZE_MB"]),
                         ("512", "2048"))
        self.assertNotIn("CONFIG_SUNXI_DRAM_STRAP_SIZE_MB", fragment)


if __name__ == "__main__":
    unittest.main()
