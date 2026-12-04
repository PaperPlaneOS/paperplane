#!/usr/bin/env python3
"""The R36S V30's device folder, pins and image.

Run with: python3 -I tests/integration/test_r36s_image.py

The R36S is built by the RK3326 boot module (image/boot/bootini.py) with its own folder and pins
(manifest/r36s-image-inputs.json), merged with the chip part (chips/rk3326/chip.json). These tests check its pins,
device trees, default.json, the builder's per-device values (never applied to the A10 Mini V4), its Wi-Fi, and one
built text-menu image (needs the 7.2 kernel from tools/build_kernel.sh rk3326 g7), modelled on
tests/integration/test_diag_image.py. Host only; the image is built under work/ and removed afterwards.
"""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEVICE = os.path.join(ROOT, "devices", "r36s")
V4_PINS_FILE = os.path.join(ROOT, "manifest", "a10mini-v4-image-inputs.json")
PINS_FILE = os.path.join(ROOT, "manifest", "r36s-image-inputs.json")
CHIP_FILE = os.path.join(ROOT, "chips", "rk3326", "chip.json")
# The BSP tree source U-Boot's device tree is built from (devices/<name>/u-boot-tree: the files of lcdyk0517/arkos.bsp.4.4
# at 99784a9f it needs, at their paths there, byte for byte).
DTS_PATH = os.path.join("arch", "arm64", "boot", "dts", "rockchip")
DTS = os.path.join(DEVICE, "u-boot-tree", DTS_PATH, "rk3326-r36s-panel4-type1-linux.dts")
V4_DTS = os.path.join(ROOT, "devices", "a10mini-v4", "u-boot-tree", DTS_PATH, "rk3326-a10mini-v4-linux.dts")
PANEL = "/dsi@ff450000/panel@0"
TIMINGS = PANEL + "/display-timings"
# The two DCS short writes (sleep out, display on) the tree has and the V30's stock card has not,
# and the commands they sit before.
EXTRA_COMMANDS = bytes.fromhex("15 00 02 11 00 15 00 02 29 00")
LAST_COMMANDS = bytes.fromhex("05 c8 01 11 05 14 01 29")
# The loaded DTB's last commands: 10 ms after display on instead of 20 (devices/r36s/device.json u_boot_dtb).
LOADED_LAST_COMMANDS = bytes.fromhex("05 c8 01 11 05 0a 01 29")
WIFI_DRIVER = "kernel/drivers/net/wireless/realtek/rtl8xxxu/rtl8xxxu.ko"
# 4.4's patch 0020, carried into the 7.2 joypad driver (the 4.4 driver on 7.2).
STICK_PATCH = os.path.join(ROOT, "chips", "rk3326", "kernel", "patches",
                           "1004-input-odroidgo3-joypad-paperplane-4.4-driver-on-7.2.patch")
SECTOR = 512
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)  # image/
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
import build_image  # noqa: E402
from image.boot import bootini as builder  # noqa: E402
root_lib = sys.modules["image.root"]
wireless_lib = sys.modules["image.wireless"]
from image import common  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import scratch_data  # noqa: E402  (the device data)


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


inspector = load("inspect_image", "tools/inspect_image.py")


def merged(device_part: str) -> dict:
    """A device's pins as the builder reads them (its part merged with the chip part)."""
    return common.load_pins_parts(ROOT, os.path.relpath(device_part, ROOT), builder.check_device_part)


def kernel_file(pins: dict, rel: str) -> str:
    return os.path.join(ROOT, pins["kernel"]["default_dir"], *rel.split("/"))


def read_json(path):
    with open(path) as fh:
        return json.load(fh)


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dts_lines(blob: bytes) -> list:
    if not shutil.which("dtc"):
        raise unittest.SkipTest("no dtc on this host")
    return subprocess.run(["dtc", "-q", "-s", "-I", "dtb", "-O", "dts", "-"], input=blob, capture_output=True,
                          check=True).stdout.decode().splitlines()


def changed_lines(before: bytes, after: bytes) -> tuple:
    """(lines only in after, lines only in before) of the two DTBs' sorted dtc output, stripped, blank lines left
    out."""
    a, b = dts_lines(before), dts_lines(after)
    return ([l.strip() for l in b if l not in a and l.strip()], [l.strip() for l in a if l not in b and l.strip()])


def panel_sequence(blob: bytes) -> bytes:
    nodes = dict(builder.fdt_nodes(blob))
    offset, length = nodes[PANEL]["panel-init-sequence"]
    return blob[offset:offset + length]


class Pins(unittest.TestCase):
    def setUp(self):
        self.pins, self.v4 = read_json(PINS_FILE), read_json(V4_PINS_FILE)

    def test_the_device_parts_hold_only_their_own_keys_and_name_the_chip_part(self):
        for part in (self.pins, self.v4):
            self.assertEqual(sorted(part), sorted(builder.DEVICE_PART_KEYS))
            self.assertEqual(part["chip"], "chips/rk3326/chip.json")
        chip = read_json(CHIP_FILE)
        self.assertFalse(set(chip) & (builder.DEVICE_PART_KEYS - {"comment", "format"}) - {"kernel"})
        # The merged pins: the chip's sections for both devices, the device parts' own on top.
        r36s, v4 = merged(PINS_FILE), merged(V4_PINS_FILE)
        for key in chip:
            if key not in ("comment", "kernel"):
                self.assertEqual(r36s[key], v4[key], key)
        self.assertEqual(r36s["kernel"]["image"], v4["kernel"]["image"])
        self.assertEqual(r36s["kernel"]["tree"], "g7/r36s-g7.dtb")

    def test_the_device_names_these_pins_and_they_name_its_folder(self):
        record = read_json(os.path.join(DEVICE, "device.json"))
        self.assertEqual(record["chip"], "rk3326")
        self.assertEqual(read_json(CHIP_FILE)["family"], builder.FAMILY)
        self.assertEqual(record["pins"], "manifest/r36s-image-inputs.json")
        self.assertEqual(self.pins["device"]["path"], "devices/r36s")
        self.assertEqual(self.pins["image_prefix"], "r36s")
        self.assertEqual(build_image.select("r36s").MANIFEST, "manifest/r36s-image-inputs.json")

    def test_every_device_file_is_named_and_nothing_else_is_there(self):
        # device.files names the files (git versions them: no pinned hash).
        pinned = self.pins["device"]["files"]
        for name in pinned:
            with self.subTest(file=name):
                self.assertTrue(os.path.isfile(os.path.join(DEVICE, name)))
        # Files the builder never reads: the DTB is named under dtb, default.json is the device's default record, and
        # u-boot-tree is the source the .input.dtb is built from (DeviceTree checks that build).
        self.assertEqual(sorted(set(os.listdir(DEVICE)) - set(pinned)),
                         ["default.json", "rk3326-r36s-linux.dtb", "u-boot-tree"])
        self.assertEqual(sorted(pinned), ["device.json", "rk3326-r36s-linux.input.dtb"])


class DeviceTree(unittest.TestCase):
    def setUp(self):
        self.pins = read_json(PINS_FILE)
        self.input = read_bytes(os.path.join(DEVICE, "rk3326-r36s-linux.input.dtb"))
        self.dtb = read_bytes(os.path.join(ROOT, self.pins["dtb"]["path"]))
        self.spec = scratch_data.data("r36s")[builder.DTB_SPEC_KEY]

    def test_the_input_is_the_tree_built_from_the_unchanged_source(self):
        # The recipe in the pins: it gives the V4's .input.dtb too.
        if not (shutil.which("clang") and shutil.which("dtc")):
            self.skipTest("no clang or dtc on this host")
        with tempfile.TemporaryDirectory() as tmp:
            for dts, want in ((DTS, sha256(self.input)),
                              (V4_DTS, sha256(read_bytes(os.path.join(ROOT, "devices", "a10mini-v4",
                                                                 "rk3326-a10mini-v4-linux.input.dtb"))))):
                k = dts[:-len(os.path.join(DTS_PATH, os.path.basename(dts))) - 1]
                pre, out = os.path.join(tmp, "pp.dts"), os.path.join(tmp, "out.dtb")
                subprocess.run(["clang", "-E", "-nostdinc", "-I", f"{k}/include", "-I", f"{k}/arch/arm64/boot/dts",
                                "-I", f"{k}/arch/arm64/boot/dts/rockchip",
                                "-undef", "-D__DTS__", "-x", "assembler-with-cpp", "-P", dts, "-o", pre], check=True)
                subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-@", "-o", out, pre], check=True)
                with self.subTest(dts=os.path.basename(dts)):
                    self.assertEqual(sha256(read_bytes(out)), want)

    def test_the_dtb_adds_bootdelay_and_the_v30s_panel_commands_only(self):
        added, removed = changed_lines(self.input, self.dtb)
        old, new = panel_sequence(self.input), panel_sequence(self.dtb)
        self.assertEqual([l for l in added if not l.startswith("panel-init-sequence")],
                         ["config {", "bootdelay = <0x00>;"])
        self.assertEqual([l for l in removed if not l.startswith("panel-init-sequence")], [])
        self.assertEqual(len([l for l in added if l.startswith("panel-init-sequence")]), 1)
        # Exactly the two extra commands are gone, from their place before the last two.
        self.assertTrue(old.endswith(EXTRA_COMMANDS + LAST_COMMANDS))
        self.assertEqual(old.count(EXTRA_COMMANDS), 1)
        self.assertEqual(new, old[:-len(EXTRA_COMMANDS + LAST_COMMANDS)] + LAST_COMMANDS)
        self.assertEqual((len(old), len(new)), (773, 763))
        self.assertEqual(new.hex(" "), self.pins["dtb"]["panel_init_sequence"])
        self.assertEqual(self.pins["dtb"]["derived_from"], "devices/r36s/rk3326-r36s-linux.input.dtb")

    def test_the_loaded_dtb_makes_the_5994_hz_timing_native_shortens_two_panel_waits_and_caps_the_cpu(self):
        out, spec = builder.make_boot_dtb(DEVICE, self.pins, self.dtb)
        self.assertEqual(spec["output"]["file"], "rk3326-r36s-v30.dtb")
        self.assertEqual(sha256(out), spec["output"]["sha256"])
        path, props = builder.native_timing(out)
        self.assertEqual(path, TIMINGS + "/adjust")
        self.assertEqual(builder.timing_refresh_mhz(out, props, path), 59935)
        self.assertEqual(builder.native_timing(self.dtb)[0], TIMINGS + "/original")
        added, removed = changed_lines(self.dtb, out)
        self.assertEqual(sorted(l for l in added if not l.startswith("panel-init-sequence")),
                         ["enable-delay-ms = <0x11>;", "native-mode = <0x10d>;",
                          "rockchip,max-volt = <0x149970>;"])
        self.assertEqual(sorted(l for l in removed if not l.startswith("panel-init-sequence")),
                         ["enable-delay-ms = <0x78>;", "native-mode = <0x9f>;",
                          "rockchip,max-volt = <0x155cc0>;"])
        # The init sequence: only the wait byte after display on, 20 -> 10 ms; the 200 ms after sleep out stays.
        old, new = panel_sequence(self.dtb), panel_sequence(out)
        self.assertEqual(len(new), len(old))
        self.assertTrue(old.endswith(LAST_COMMANDS))
        self.assertEqual(new, old[:-len(LAST_COMMANDS)] + LOADED_LAST_COMMANDS)
        nodes = dict(builder.fdt_nodes(out))
        waits = {k: builder.fdt_u32(out, nodes[PANEL], k) for k in (
            "prepare-delay-ms", "reset-delay-ms", "init-delay-ms", "enable-delay-ms", "disable-delay-ms",
            "unprepare-delay-ms")}
        self.assertEqual(waits, {"prepare-delay-ms": 2, "reset-delay-ms": 1, "init-delay-ms": 20,
                                 "enable-delay-ms": 17, "disable-delay-ms": 50, "unprepare-delay-ms": 20})
        # The adjust timing is the only timing of the V30's stock card, value for value.
        nodes = dict(builder.fdt_nodes(out))
        cells = {k: builder.fdt_u32(out, nodes[path], k) for k in (
            "clock-frequency", "hactive", "vactive", "hfront-porch", "hsync-len", "hback-porch", "vfront-porch",
            "vsync-len", "vback-porch", "pixelclk-active")}
        self.assertEqual(cells, {"clock-frequency": 29000000, "hactive": 640, "vactive": 480, "hfront-porch": 46,
                                 "hsync-len": 2, "hback-porch": 44, "vfront-porch": 165, "vsync-len": 2,
                                 "vback-porch": 14, "pixelclk-active": 1})

    def test_the_vendor_wait_dtb_is_the_previous_output(self):
        # A test image's switch back (a --boot-extra kit): this file's output before the panel-wait edits.
        native = [e for e in self.spec["edits"] if e["property"] == "native-mode"]
        self.assertEqual(len(native), 1)
        before = builder.apply_dtb_edits(self.dtb, {"edits": native})
        self.assertEqual(sha256(before), "963a5a2ad9ffe2ded791ccf94369e83440a8a00852dece003b6597e2af401ef3")
        self.assertEqual(panel_sequence(before), panel_sequence(self.dtb))

    def test_the_pinned_dtb_keeps_the_vendors_panel_waits(self):
        nodes = dict(builder.fdt_nodes(self.dtb))
        waits = {k: builder.fdt_u32(self.dtb, nodes[PANEL], k) for k in (
            "prepare-delay-ms", "reset-delay-ms", "init-delay-ms", "enable-delay-ms", "disable-delay-ms",
            "unprepare-delay-ms")}
        self.assertEqual(waits, {"prepare-delay-ms": 2, "reset-delay-ms": 1, "init-delay-ms": 20,
                                 "enable-delay-ms": 120, "disable-delay-ms": 50, "unprepare-delay-ms": 20})

    def test_the_sd_power_cut_resolves_in_the_7_2_tree(self):
        pins = merged(PINS_FILE)
        record = scratch_data.data("r36s")["boot"]["reboot_sd_powercut"]
        kernel, tree = kernel_file(pins, pins["kernel"]["image"]), kernel_file(pins, pins["kernel"]["tree"])
        if not os.path.exists(kernel):
            needs.missing("no kernel: tools/build_kernel.sh rk3326 g7")
        found = builder.check_sd_powercut(record, read_bytes(tree), "rk3326-pp-r36s-g7.dtb", read_bytes(kernel))
        self.assertEqual(found["dtb_node"], "/dwmmc@ff370000")


class DefaultRecord(unittest.TestCase):
    """default.json of both RK3326 devices: the Linux 7.2 g7 pair, no 4.4 fallback, nothing else."""

    def check(self, device, pins_file, tree):
        record = read_json(os.path.join(ROOT, "devices", device, "default.json"))
        pins = merged(pins_file)
        boot = scratch_data.data(device)["boot"]
        spec = scratch_data.data(device)[builder.DTB_SPEC_KEY]
        default = record["default"]
        self.assertIsNone(record["candidate"])
        self.assertNotIn("fallback", default)
        variant = pins["u_boot"]["variants"][boot["u_boot"]["variant"]]
        self.assertEqual(default["loader"]["variant"], boot["u_boot"]["variant"])
        self.assertEqual(default["loader"]["slot_sha256"], variant["sha256"])
        self.assertEqual(default["loader"]["loader_range_sha256"], variant["loader_range_sha256"])
        kp = pins["kernel"]
        self.assertEqual(default["kernel"]["image_sha256"], kp["pins"][kp["image"]])
        self.assertEqual(default["kernel"]["image_sha256"],
                         "3b038e757568b0727e9aaacad5c43cc4f01858ab4e395c32635ad4c3529ac66d")
        self.assertEqual(default["kernel"]["release"], kp["uname_r"][kp["image"]])
        self.assertEqual(default["kernel"]["format"], boot["kernel_format"])
        self.assertEqual(default["device_tree"]["file"], builder.kernel_tree_name(pins))
        self.assertEqual(default["device_tree"]["sha256"], kp["pins"][kp["tree"]])
        self.assertEqual(kp["tree"], "g7/" + tree)
        self.assertEqual(default["u_boot_tree"], {"file": spec["output"]["file"], "sha256": spec["output"]["sha256"],
                                                  "evidence": default["u_boot_tree"]["evidence"]})
        self.assertEqual(record["format"], 2)
        self.assertEqual({p: record["default"][p]["evidence"] for p in ("loader", "kernel", "device_tree")},
                         dict.fromkeys(("loader", "kernel", "device_tree"), "Hardware verified"))
        return record

    def test_r36s(self):
        record = self.check("r36s", PINS_FILE, "r36s-g7.dtb")
        self.assertEqual(record["default"]["u_boot_tree"]["sha256"],
                         "b5c080edd9d540e251cffc3378617a6b9ad45363ade275dd00f35ddf4f65959a")
        self.assertEqual(record["default"]["device_tree"]["sha256"],
                         "840e1a9d8da78ca72e77aaee3b45b7697ced7b107c5436738f6783000e680b35")

    def test_a10mini_v4(self):
        record = self.check("a10mini-v4", V4_PINS_FILE, "a10mini-v4-g7.dtb")
        self.assertEqual(record["default"]["u_boot_tree"]["sha256"],
                         "c1350824f700ca7dbcee33b377cb94e0fb4042bd3938a67e0b39fe6f99818ff6")
        self.assertEqual(record["default"]["device_tree"]["sha256"],
                         "cc3819d707beaa581447be51b90e569de65a3efbdb7448797d2850afa079fa18")


class PerDevice(unittest.TestCase):
    """The builder's per-device parts, and the A10 Mini V4's values giving what they gave before."""

    def test_dtb_name_and_image_prefix(self):
        v4, r36s = read_json(V4_PINS_FILE), read_json(PINS_FILE)
        self.assertEqual(builder.dtb_name(v4), "rk3326-a10mini-v4-linux.dtb")
        self.assertEqual(builder.kernel_tree_name(merged(V4_PINS_FILE)), "rk3326-pp-a10mini-v4-g7.dtb")
        self.assertEqual(builder.kernel_tree_name(merged(PINS_FILE)), "rk3326-pp-r36s-g7.dtb")
        self.assertEqual(builder.dtb_name(r36s), "rk3326-r36s-linux.dtb")
        self.assertEqual(root_lib.image_prefix(v4), "a10-v4")
        self.assertEqual(root_lib.image_prefix(r36s), "r36s")
        for bad in ({"path": "devices/other/x.dtb"}, {"path": "devices/r36s/x.txt"}):
            with self.subTest(dtb=bad), self.assertRaises(builder.BuildError):
                builder.dtb_name(dict(r36s, dtb=bad))
        for bad in ("R36S", "", "a/b", 7):
            with self.subTest(prefix=bad), self.assertRaises(builder.BuildError):
                root_lib.image_prefix(dict(r36s, image_prefix=bad))

    def test_rotation_180_is_the_v4s_bootargs_and_0_turns_nothing(self):
        self.assertEqual(builder.compose_bootargs("demo", [], False), f"{builder.BOOTARGS} frontend=demo")
        self.assertEqual(builder.compose_bootargs("demo", [], True, 180),
                         f"{builder.BOOTARGS} frontend=demo {builder.TESTLOG_WORD}")
        upright = builder.compose_bootargs("demo", ["pp_stick_samples=10"], True, 0).split()
        self.assertEqual(upright, builder.BOOTARGS.replace("fbcon=rotate:2", "fbcon=rotate:0").split()
                         + ["frontend=demo", "pp_rotate=0", "pp_stick_samples=10", builder.TESTLOG_WORD])
        self.assertNotIn("fbcon=rotate:2", upright)

    def test_the_rotation_record(self):
        check = builder.check_display_rotation_record
        with self.assertRaisesRegex(builder.BuildError, "x: no rotation_degrees"):
            check(None, "x")  # no silent 180
        self.assertEqual(check(0, "x"), 0)
        self.assertEqual(check(180, "x"), 180)
        for bad in (90, "0", False, 0.0, {"degrees": 0}, [0]):
            with self.subTest(record=bad), self.assertRaises(builder.BuildError):
                check(bad, "x")
        self.assertEqual(builder.load_boot_record(DEVICE, merged(PINS_FILE))["rotation"], 0)
        self.assertEqual(builder.load_boot_record(os.path.join(ROOT, "devices", "a10mini-v4"),
                                                  merged(V4_PINS_FILE))["rotation"], 180)

    def test_a_record_cannot_set_the_rotation_or_screen_word(self):
        for word in ("pp_rotate=0", "pp_screen=640x480"):
            with self.subTest(word=word), self.assertRaises(builder.BuildError):
                builder.check_kernel_args_record([word], "x")

    def test_the_screen_word_follows_the_rotation_word_on_every_device(self):
        upright = builder.compose_bootargs("demo", ["pp_stick_samples=10"], True, 0, (640, 480)).split()
        self.assertEqual(upright[upright.index("frontend=demo"):],
                         ["frontend=demo", "pp_rotate=0", "pp_screen=640x480", "pp_stick_samples=10",
                          builder.TESTLOG_WORD])
        self.assertEqual(builder.compose_bootargs("demo", [], False, 180, None), f"{builder.BOOTARGS} frontend=demo")
        v4 = builder.load_boot_record(os.path.join(ROOT, "devices", "a10mini-v4"), merged(V4_PINS_FILE))
        self.assertEqual(v4["screen"], (720, 540))  # required of every device: no size is assumed
        self.assertEqual(builder.load_boot_record(DEVICE, merged(PINS_FILE))["screen"], (640, 480))

    def test_the_screen_size_record(self):
        check = builder.check_display_size_record
        for none in ({}, {"backlight_fallback": 51}):
            with self.assertRaisesRegex(builder.BuildError, "are required"):
                check(none, "x")
        good = {"width_px": 640, "height_px": 480}
        self.assertEqual(check(good, "x"), (640, 480))
        for bad in (dict(good, width_px=0), dict(good, height_px=5000), dict(good, width_px="640"),
                    dict(good, width_px=True), dict(good, height_px=480.0), {"width_px": 640}, {"height_px": 480}):
            with self.subTest(record=bad), self.assertRaises(builder.BuildError):
                check(bad, "x")

    def test_the_screen_size_must_be_the_7_2_trees_native_timing(self):
        pins = merged(PINS_FILE)
        tree = kernel_file(pins, pins["kernel"]["tree"])
        if not os.path.exists(tree):
            needs.missing("no kernel build: tools/build_kernel.sh rk3326 g7")
        out = read_bytes(tree)
        report = builder.check_display_size_dtb((640, 480), out, "rk3326-pp-r36s-g7.dtb")
        self.assertEqual(report["word"], "pp_screen=640x480")
        for bad in ((720, 540), (480, 640)):
            with self.subTest(size=bad), self.assertRaisesRegex(builder.BuildError, "native timing"):
                builder.check_display_size_dtb(bad, out, "rk3326-pp-r36s-g7.dtb")


class SticksAndWifi(unittest.TestCase):
    """The R36S's stick setting, GAMES README, the Wi-Fi record and the Wi-Fi fact."""

    def test_the_stick_word_is_in_the_r36s_record_only(self):
        r36s = scratch_data.data("r36s")["boot"]["kernel_args"]
        self.assertIn("pp_stick_samples=10", r36s)
        self.assertEqual(read_json(os.path.join(DEVICE, "device.json"))["boot"]["kernel_args"], r36s,
                         "the R36S's own word, not the chip's")
        for device in ("a10mini-v4",):
            record = scratch_data.data(device)["boot"]
            self.assertFalse([a for a in record.get("kernel_args", []) if a.startswith("pp_stick_samples=")])
        # The A10 Mini V4 has no sticks: its joypad has amux-count 0, so the kernel never centres one.
        v4 = read_bytes(os.path.join(ROOT, "devices", "a10mini-v4", "rk3326-a10mini-v4-linux.dtb"))
        joypad = dict(builder.fdt_nodes(v4))["/odroidgo3-joypad"]
        self.assertEqual(builder.fdt_u32(v4, joypad, "amux-count"), 0)
        r36s_dtb = read_bytes(os.path.join(DEVICE, "rk3326-r36s-linux.dtb"))
        self.assertEqual(builder.fdt_u32(r36s_dtb, dict(builder.fdt_nodes(r36s_dtb))["/odroidgo3-joypad"],
                                         "amux-count"), 4)

    def test_the_stick_patch_keeps_50_without_the_word(self):
        text = read_bytes(STICK_PATCH).decode()
        added = "\n".join(l[1:] for l in text.splitlines() if l.startswith("+") and not l.startswith("+++"))
        self.assertIn("#define PP_STICK_SAMPLES_MAX\t50\n", added)
        self.assertIn("static unsigned int g_pp_stick_samples = PP_STICK_SAMPLES_MAX;", added)
        # Any value but 1 to 50 (and none) keeps 50.
        self.assertIn("if (!str || kstrtouint(str, 10, &n) || n < 1 || n > PP_STICK_SAMPLES_MAX) {", added)
        self.assertIn("\t\tg_pp_stick_samples = PP_STICK_SAMPLES_MAX;\n", added)
        self.assertIn('__setup("pp_stick_samples=", pp_stick_samples);', added)
        self.assertIn("\t#define CALIBRATION_SAMPLES  g_pp_stick_samples", added)
        build_pins = os.path.join(ROOT, merged(PINS_FILE)["kernel"]["build_pins"])
        if os.path.exists(build_pins):
            # By name and hash (a build's record, tools/build_kernel.sh: chip, kernel, the patches it applied).
            with open(STICK_PATCH, "rb") as fh:
                want = (os.path.basename(STICK_PATCH), hashlib.sha256(fh.read()).hexdigest())
            self.assertIn(want, [(os.path.basename(p["path"]), p["sha256"]) for p in read_json(build_pins)["patches"]])

    def test_the_pinned_kernel_reads_the_word(self):
        pins = merged(PINS_FILE)
        path = kernel_file(pins, pins["kernel"]["image"])
        if not os.path.exists(path):
            needs.missing("no kernel: tools/build_kernel.sh rk3326 g7")
        kernel = read_bytes(path)
        self.assertTrue(b"pp_stick_samples=" in kernel, "the kernel Image has no pp_stick_samples=")
        report = builder.check_kernel_args(["pp_stick_samples=10"], kernel)
        self.assertEqual(report, [{"arg": "pp_stick_samples=10", "in_kernel_image": True}])

    def test_the_wifi_record(self):
        pins = merged(PINS_FILE)
        wireless = wireless_lib.load_record(DEVICE, pins, wireless_lib.firmware_manifest(pins))
        record = wireless["record"]
        self.assertEqual([m["name"] for m in record["modules"]],
                         ["rfkill", "cfg80211", "libarc4", "mac80211", "usbcore", "udc_core", "dwc2", "rtl8xxxu"])
        self.assertEqual(record["modules"][-1]["path"], WIFI_DRIVER)
        self.assertEqual((record["chip"], record["usb_id"], record["usb_path"], record["driver"]),
                         ("RTL8188EUS", "0bda:8179", "1-1", "rtl8xxxu"))
        self.assertEqual(record["module_parameters"], {})
        self.assertEqual(record["firmware_files"], ["rtlwifi/rtl8188eufw.bin"])
        # The same modules as the A10 Mini V4's (one driver for both chips), its own firmware file.
        v4 = scratch_data.data("a10mini-v4")["wireless"]
        self.assertEqual(record["modules"], v4["modules"])
        self.assertEqual(v4["firmware_files"], ["rtlwifi/rtl8188fufw.bin"])
        self.assertEqual(sorted(m["path"] for m in record["modules"]), sorted(pins["wireless"]["modules"]["g7"]))

    def test_the_wifi_fact(self):
        self.assertEqual(common.DEVICE_FACT_KEYS["PP_CAP_WIFI"], common._FACT_FLAG)
        for device, value in (("a10mini-v4", "1"), ("rg-sp", "1"), ("r36s", "1")):
            loaded = common.device_data(ROOT, device)
            with self.subTest(device=device):
                self.assertEqual(loaded["facts"]["PP_CAP_WIFI"], value)
                self.assertEqual("wireless" in loaded["data"], value == "1")

    def test_boot_ini_gives_u_boot_its_tree_first(self):
        ini = builder.boot_ini_text("a=b", "rk3326-r36s-v30.dtb", "rk3326-pp-r36s-g7.dtb", kernel="raw").decode()
        loads = [l for l in ini.splitlines() if l.startswith("load mmc 1:1 ${dtb_loadaddr} ")]
        self.assertEqual(loads, ["load mmc 1:1 ${dtb_loadaddr} rk3326-r36s-v30.dtb",
                                 "load mmc 1:1 ${dtb_loadaddr} rk3326-pp-r36s-g7.dtb"])

    def test_games_readme_names_the_device(self):
        self.assertEqual(root_lib.games_readme_text(False, "A10 Mini V4"), root_lib.GAMES_README)
        self.assertEqual(root_lib.games_readme_text(True, "A10 Mini V4"), root_lib.GAMES_README_FRONTEND)
        self.assertEqual(root_lib.games_readme_text(False, "R36S").split("\n")[0],
                         "R36S game partition. Safe to read and write from a Mac.")

    def test_the_logo_cannot_be_on_without_a_logo_file(self):
        fam = build_image.select("r36s")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(builder.BuildError) as caught:
                fam.build(os.path.join(tmp, "out"), os.path.join(tmp, "work"), logo="on")
        self.assertIn("devices/r36s has no logo.bmp", str(caught.exception))


class BuiltImage(unittest.TestCase):
    """One R36S text-menu image, built here."""

    @classmethod
    def setUpClass(cls):
        pins = merged(PINS_FILE)
        if not os.path.exists(kernel_file(pins, pins["kernel"]["image"])):
            needs.missing("no kernel: tools/build_kernel.sh rk3326 g7")
        cls.tmp = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.tmp)
        fam = build_image.select("r36s")
        out = os.path.join(cls.tmp, "out")
        cls.manifest = fam.build(out, os.path.join(cls.tmp, "work"))
        cls.path = os.path.join(out, cls.manifest["image"])
        lay = builder.LAYOUT
        with open(cls.path, "rb") as fh:
            image = fh.read(lay.p3_start * SECTOR)
        p1 = image[lay.p1_start * SECTOR:(lay.p1_start + lay.p1_sectors) * SECTOR]
        reader = inspector.FatReader(inspector.Image(cls.path), lay.p1_start * SECTOR,
                                     inspector.parse_bpb(p1[:SECTOR]), [])
        cls.boot = {e["path"]: b"".join(reader.read_file(e["first_cluster"], e["size"]))
                    for e in reader.walk() if not e["dir"]}
        cls.fs = common.Ext4(image[lay.p2_start * SECTOR:(lay.p2_start + lay.p2_sectors) * SECTOR])
        cls.tree = cls.fs.walk()

    def root_file(self, path):
        return self.fs.read(self.tree[path])

    def test_name(self):
        self.assertRegex(self.manifest["image"], r"^r36s-base-test-p1-[0-9a-f]{8}\.img$")

    def test_boot_files(self):
        self.assertEqual(sorted(self.boot), sorted([
            "/Image", "/rk3326-pp-r36s-g7.dtb", "/README.txt", "/boot.ini", "/boot.ini.nosdtune",
            "/rk3326-r36s-v30.dtb", "/Image-lz4.uimg"]))
        spec = scratch_data.data("r36s")[builder.DTB_SPEC_KEY]
        self.assertEqual(sha256(self.boot["/rk3326-r36s-v30.dtb"]), spec["output"]["sha256"])
        self.assertEqual(sha256(self.boot["/rk3326-pp-r36s-g7.dtb"]),
                         "840e1a9d8da78ca72e77aaee3b45b7697ced7b107c5436738f6783000e680b35")
        self.assertIsNone(self.manifest["boot_logo"]["file"])

    def test_boot_ini(self):
        ini = self.boot["/boot.ini"].decode()
        args = [l for l in ini.splitlines() if l.startswith('setenv bootargs "root=')]
        self.assertEqual(len(args), 1)
        words = args[0].split('"')[1].split()
        self.assertIn("fbcon=rotate:0", words)
        self.assertNotIn("fbcon=rotate:2", words)
        self.assertEqual(words[words.index("frontend=diag"):], ["frontend=diag", "pp_rotate=0", "pp_screen=640x480",
                                                                "pp_stick_samples=10", builder.TESTLOG_WORD])
        self.assertLessEqual(len(self.boot["/boot.ini"]), builder.BOOT_INI_FILE_MAX)
        loads = [l for l in ini.splitlines() if l.startswith("load mmc 1:1 ${dtb_loadaddr} ")]
        self.assertEqual(loads, ["load mmc 1:1 ${dtb_loadaddr} rk3326-r36s-v30.dtb"]
                         + ["load mmc 1:1 ${dtb_loadaddr} rk3326-pp-r36s-g7.dtb"] * 2)
        self.assertIn("pp_rotate=0", self.boot["/boot.ini.nosdtune"].decode())
        self.assertNotIn("sdtune.bin", self.boot["/boot.ini.nosdtune"].decode())

    def test_device_facts_and_files(self):
        facts = self.root_file("/etc/paperplane-device").decode()
        self.assertIn("PP_DEVICE='r36s'\n", facts)
        self.assertIn("PP_DEVICE_NAME='R36S'\n", facts)
        self.assertIn("PP_CAP_WIFI_HOST='0'\n", facts)
        self.assertIn("PP_CAP_WIFI='1'\n", facts)
        self.assertNotIn("/lib/paperplane/device-hooks.sh", self.tree)
        for path in ("/etc/ppwifi/device.conf", "/etc/ssl/certs/ca-certificates.crt"):
            self.assertIn(path, self.tree)
        self.assertIn("host=ff370000.dwmmc\n", self.root_file("/etc/paperplane-sd-powercut").decode())
        readme = self.root_file("/" + common.GAMES_SKEL_DIR + "/README.txt").decode()
        self.assertEqual(readme, root_lib.games_readme_text(False, "R36S"))

    def test_wifi_files(self):
        pins = merged(PINS_FILE)
        release = pins["kernel"]["uname_r"][pins["kernel"]["image"]]
        record = scratch_data.data("r36s")["wireless"]
        paths = [f"/lib/modules/{release}/{m['path']}" for m in record["modules"]]
        conf = self.root_file("/etc/ppwifi/device.conf").decode()
        self.assertIn("PPWIFI_CHIP=RTL8188EUS\n", conf)
        self.assertIn("PPWIFI_USB_ID=0bda:8179\n", conf)
        self.assertIn("PPWIFI_DRIVER=nl80211\n", conf)
        self.assertIn('PPWIFI_MODULES="rfkill cfg80211 libarc4 mac80211 usbcore udc_core dwc2 rtl8xxxu"\n', conf)
        self.assertIn('PPWIFI_MODULE_FILES="' + " ".join(paths) + '"\n', conf)
        self.assertIn('PPWIFI_PARAMS_rtl8xxxu=""\n', conf)
        for m, path in zip(record["modules"], paths):
            self.assertEqual(sha256(self.root_file(path)), pins["wireless"]["modules"]["g7"][m["path"]])
        self.assertIn("/lib/firmware/rtlwifi/rtl8188eufw.bin", self.tree)
        self.assertNotIn("/lib/firmware/rtlwifi/rtl8188fufw.bin", self.tree)
        # Nothing loads at boot: ppwifi loads these with Wi-Fi on.
        self.assertEqual(self.root_file("/etc/paperplane-modules"), b"")
        self.assertEqual(self.manifest["boot_record"]["display_size"]["word"], "pp_screen=640x480")

if __name__ == "__main__":
    unittest.main()
