#!/usr/bin/env python3
"""The R36S V30's device folder, pins and image.

Run with: python3 -I tests/integration/test_r36s_image.py

The R36S is built by the RK3326 boot module (image/boot/rockchip.py) with its own folder and pins
(manifest/r36s-image-inputs.json), merged with the chip part (chips/rk3326/chip.json). These tests check its pins,
device trees, default.json, the builder's per-device values (never applied to the A10 Mini V4), its Wi-Fi, and one
built text-menu image (needs the 7.2 kernel from tools/build_kernel.sh rk3326 g7), modelled on
tests/integration/test_diag_image.py. Host only; the image is built under work/ and removed afterwards.
"""

import contextlib
import hashlib
import importlib.util
import io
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
# The RK3326 devices in testing (no default yet) and their trees.
CANDIDATE_ONLY = {"r36s-universal": "r36s-universal-g7", "r36h-promax": "r36h-promax-g7"}
CHIP_FILE = os.path.join(ROOT, "chips", "rk3326", "chip.json")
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
from image.boot import rockchip as builder  # noqa: E402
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


# The extlinux files' command line: the root partition and the start's words from the loader (ppslot).
SYSTEM_BOOTARGS = builder.BOOTARGS.replace("root=/dev/mmcblk0p2", "root=/dev/mmcblk0p${pp_slot} ${pp_bc}")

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
        # The one file not pinned: default.json, the device's pairs.
        self.assertEqual(sorted(set(os.listdir(DEVICE)) - set(pinned)), ["default.json"])
        self.assertEqual(sorted(pinned), ["device.json"])


class DeviceTree(unittest.TestCase):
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
                         "63d00a2101c87e7ef5b205ed70d5b358069f29e1aa8cb49465239740cf365b21")
        self.assertEqual(default["kernel"]["release"], kp["uname_r"][kp["image"]])
        self.assertEqual(default["kernel"]["format"], boot["kernel_format"])
        self.assertEqual(default["device_tree"]["file"], builder.kernel_tree_name(pins))
        self.assertEqual(default["device_tree"]["sha256"], kp["pins"][kp["tree"]])
        self.assertEqual(kp["tree"], "g7/" + tree)
        self.assertNotIn("u_boot_tree", default, "U-Boot reads no tree from BOOT")
        self.assertEqual(default["loader"]["trust_sha256"],
                         "6121995388043d191590bc324a18c034e6771ae3938c147939c391c17303b7a4")
        self.assertEqual(record["format"], 2)
        return record

    def test_r36s(self):
        record = self.check("r36s", PINS_FILE, "r36s-g7.dtb")
        self.assertEqual(record["default"]["device_tree"]["sha256"],
                         "0ac95240379f7d0f083bb40fd2705310c5105398d4a0b39adabc5283f79ebd3d")

    def test_a10mini_v4(self):
        record = self.check("a10mini-v4", V4_PINS_FILE, "a10mini-v4-g7.dtb")
        self.assertEqual(record["default"]["device_tree"]["sha256"],
                         "7ca35389f6a682b984f09759460aaa06862858ba726af7dd108246c4cbb41cf2")

    def test_the_devices_in_testing_have_only_a_candidate(self):
        for device, tree in CANDIDATE_ONLY.items():
            with self.subTest(device=device):
                record = read_json(os.path.join(ROOT, "devices", device, "default.json"))
                pins = merged(os.path.join(ROOT, "manifest", f"{device}-image-inputs.json"))
                kp = pins["kernel"]
                self.assertIsNone(record["default"])
                cand = record["candidate"]
                self.assertEqual(cand["loader"]["variant"], scratch_data.data(device)["boot"]["u_boot"]["variant"])
                self.assertEqual(cand["kernel"]["image_sha256"], kp["pins"][kp["image"]])
                self.assertEqual(kp["tree"], f"g7/{tree}.dtb")
                self.assertEqual(cand["device_tree"]["sha256"], kp["pins"][kp["tree"]])
                self.assertEqual(cand["device_tree"]["file"], builder.kernel_tree_name(pins))


class PerDevice(unittest.TestCase):
    """The builder's per-device parts, and the A10 Mini V4's values giving what they gave before."""

    def test_tree_name_and_image_prefix(self):
        v4, r36s = read_json(V4_PINS_FILE), read_json(PINS_FILE)
        self.assertEqual(builder.kernel_tree_name(merged(V4_PINS_FILE)), "rk3326-pp-a10mini-v4-g7.dtb")
        self.assertEqual(builder.kernel_tree_name(merged(PINS_FILE)), "rk3326-pp-r36s-g7.dtb")
        self.assertEqual(root_lib.image_prefix(v4), "a10-v4")
        self.assertEqual(root_lib.image_prefix(r36s), "r36s")
        for bad in ("R36S", "", "a/b", 7):
            with self.subTest(prefix=bad), self.assertRaises(builder.BuildError):
                root_lib.image_prefix(dict(r36s, image_prefix=bad))

    def test_rotation_180_is_the_v4s_bootargs_and_0_turns_nothing(self):
        self.assertEqual(builder.compose_bootargs("demo", [], False), f"{SYSTEM_BOOTARGS} frontend=demo")
        self.assertEqual(builder.compose_bootargs("demo", [], True, 180),
                         f"{SYSTEM_BOOTARGS} frontend=demo {builder.TESTLOG_WORD}")
        upright = builder.compose_bootargs("demo", ["pp_stick_samples=10"], True, 0).split()
        self.assertEqual(upright, SYSTEM_BOOTARGS.replace("fbcon=rotate:2", "fbcon=rotate:0").split()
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
        self.assertEqual(builder.compose_bootargs("demo", [], False, 180, None), f"{SYSTEM_BOOTARGS} frontend=demo")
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
        v4_pins, r36s_pins = merged(V4_PINS_FILE), merged(PINS_FILE)
        if not os.path.exists(kernel_file(v4_pins, v4_pins["kernel"]["tree"])):
            needs.missing("no kernel trees: tools/build_kernel.sh rk3326 g7")
        v4 = read_bytes(kernel_file(v4_pins, v4_pins["kernel"]["tree"]))
        joypad = dict(builder.fdt_nodes(v4))["/odroidgo3-joypad"]
        self.assertEqual(builder.fdt_u32(v4, joypad, "amux-count"), 0)
        r36s_dtb = read_bytes(kernel_file(r36s_pins, r36s_pins["kernel"]["tree"]))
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

    def test_games_readme_names_the_device(self):
        self.assertEqual(root_lib.games_readme_text(False, "A10 Mini V4"), root_lib.GAMES_README)
        self.assertEqual(root_lib.games_readme_text(True, "A10 Mini V4"), root_lib.GAMES_README_FRONTEND)
        self.assertEqual(root_lib.games_readme_text(False, "R36S").split("\n")[0],
                         "R36S game partition. Safe to read and write from a Mac.")



def need_kernel():
    pins = merged(PINS_FILE)
    if not os.path.exists(kernel_file(pins, pins["kernel"]["image"])):
        needs.missing("no kernel: tools/build_kernel.sh rk3326 g7")


def read_image(path: str) -> dict:
    """A built image's loader range, BOOT's files ({"/<path>": bytes}), its system filesystem with its walk, and the
    system's /boot ({"/<path below /boot>": bytes}, as BOOT's files were named)."""
    lay = builder.LAYOUT
    with open(path, "rb") as fh:
        image = fh.read(lay.p3_start * SECTOR)
    p1 = image[lay.p1_start * SECTOR:(lay.p1_start + lay.p1_sectors) * SECTOR]
    reader = inspector.FatReader(inspector.Image(path), lay.p1_start * SECTOR, inspector.parse_bpb(p1[:SECTOR]), [])
    boot = {e["path"]: b"".join(reader.read_file(e["first_cluster"], e["size"]))
            for e in reader.walk() if not e["dir"]}
    fs = common.Ext4(image[lay.p2_start * SECTOR:(lay.p2_start + lay.p2_fs_sectors) * SECTOR])
    tree = fs.walk()
    system = {p[len("/boot"):]: fs.read(i) for p, i in tree.items()
              if p.startswith("/boot/") and not p.endswith("/extlinux")}
    return {"loader": image[builder.LOADER_FIRST_SECTOR * SECTOR:builder.LOADER_END_SECTOR * SECTOR], "boot": boot,
            "fs": fs, "tree": tree, "system": system}


class BuiltImage(unittest.TestCase):
    """One R36S text-menu image, built here."""

    @classmethod
    def setUpClass(cls):
        need_kernel()
        cls.tmp = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.tmp)
        fam = build_image.select("r36s")
        out = os.path.join(cls.tmp, "out")
        cls.manifest = fam.build(out, os.path.join(cls.tmp, "work"))
        cls.path = os.path.join(out, cls.manifest["image"])
        read = read_image(cls.path)
        cls.boot, cls.fs, cls.tree, cls.system = read["boot"], read["fs"], read["tree"], read["system"]

    def root_file(self, path):
        return self.fs.read(self.tree[path])

    def test_name(self):
        self.assertRegex(self.manifest["image"], r"^r36s-base-test-p1-[0-9a-f]{8}\.img$")

    def test_the_default_pair(self):
        dflt = self.manifest["device_default"]
        self.assertEqual(dflt["file"], "devices/r36s/default.json")
        self.assertNotIn("pair", dflt)
        self.assertTrue(dflt["built_from_default"])
        self.assertEqual(dflt["notices"], [])
        self.assertEqual(dflt["summary"], "loader T4, kernel 7.2.0-pp1-g7, device tree rk3326-pp-r36s-g7.dtb; "
                                          "candidate: none")

    def test_boot_files(self):
        # BOOT: the README only; the kernel, its tree and extlinux in the system's /boot.
        self.assertEqual(sorted(self.boot), ["/README.txt", "/card.txt"])
        self.assertEqual(sorted(self.system), sorted([
            "/Image", "/rk3326-pp-r36s-g7.dtb", "/extlinux/extlinux.conf", "/extlinux/fallback.conf",
            "/Image-lz4.uimg"]))
        self.assertEqual(sha256(self.system["/rk3326-pp-r36s-g7.dtb"]),
                         "0ac95240379f7d0f083bb40fd2705310c5105398d4a0b39adabc5283f79ebd3d")

    def test_extlinux_files(self):
        for name, lz in (("/extlinux/extlinux.conf", "1"), ("/extlinux/fallback.conf", "fallback")):
            text = self.system[name].decode()
            self.assertIn("  FDT /boot/rk3326-pp-r36s-g7.dtb\n", text)
            words = [l for l in text.splitlines() if l.startswith("  APPEND ")][0].split()[1:]
            self.assertIn("fbcon=rotate:0", words)
            self.assertNotIn("fbcon=rotate:2", words)
            self.assertEqual(words[words.index("frontend=diag"):],
                             ["frontend=diag", "pp_rotate=0", "pp_screen=640x480", "pp_stick_samples=10",
                              builder.TESTLOG_WORD, "${pp_sdtune}", f"pp_lz={lz}"])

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

class CandidateOnly(unittest.TestCase):
    """A device whose default.json has no default yet, only a candidate: a test kit builds on the candidate pair, and
    the plain image is refused unless asked for on the candidate. The candidate here is the R36S's default pair,
    relabelled as not booted."""

    @classmethod
    def setUpClass(cls):
        need_kernel()
        cls.tmp = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.tmp)
        spec = read_json(os.path.join(DEVICE, "default.json"))
        spec["default"], spec["candidate"] = None, dict(spec["default"], picked="the test")
        cls.path = os.path.join(cls.tmp, "default-candidate.json")
        with open(cls.path, "w") as fh:
            json.dump(spec, fh)
        cls.fam = build_image.select("r36s")

    def build(self, name, **kw):
        return self.fam.build(os.path.join(self.tmp, "out-" + name), os.path.join(self.tmp, "work"), **kw)

    def test_a_test_image_builds_on_the_candidate_pair(self):
        manifest = self.build("kit", kit_dir=os.path.join(ROOT, "tests", "kits", "testlog"), default_path=self.path)
        dflt = manifest["device_default"]
        self.assertIsNone(dflt["default"])
        self.assertEqual(dflt["pair"], "candidate")
        self.assertFalse(dflt["built_from_default"])
        self.assertTrue(dflt["summary"].startswith("none yet (no boot record); candidate: loader T4, "))
        self.assertRegex(dflt["notices"][0], r"^the device has no default yet \(.*default-candidate\.json\): this "
                                             "image boots the candidate pair$")
        self.assertEqual(len(dflt["notices"]), 1)
        self.assertNotIn("          this image is the candidate (no default yet)", builder.summary_lines(manifest))

    def test_the_plain_image_is_refused_unless_asked_for_on_the_candidate(self):
        with self.assertRaisesRegex(builder.BuildError, "names no default yet \\(a candidate only\\): its plain "
                                    "image is built on the candidate only when asked \\(--candidate\\)"):
            self.build("never", default_path=self.path)

    def test_the_plain_image_on_the_candidate_is_the_plain_image_of_that_pair(self):
        """Built on the candidate, the plain image boots what the same pair gives as a default: the same loader range,
        BOOT and system /boot. Only the manifest tells them apart."""
        manifest = self.build("plain-c", candidate=True, default_path=self.path)
        as_default = self.build("plain-d")
        dflt = manifest["device_default"]
        self.assertIsNone(dflt["default"])
        self.assertEqual(dflt["pair"], "candidate")
        self.assertTrue(dflt["built_from_default"])
        self.assertEqual(len(dflt["notices"]), 1)
        self.assertIn("          this image is the candidate (no default yet)", builder.summary_lines(manifest))
        self.assertNotIn("pair", as_default["device_default"])
        image, plain = (read_image(os.path.join(self.tmp, "out-" + n, m["image"]))
                        for n, m in (("plain-c", manifest), ("plain-d", as_default)))
        for part in ("loader", "boot", "system"):
            self.assertEqual(image[part], plain[part], part)

    def test_candidate_is_only_for_the_plain_image_of_a_device_with_no_default(self):
        with self.assertRaisesRegex(builder.BuildError, r"^--candidate: .*default\.json has a default\)$"):
            self.build("never", candidate=True)
        with self.assertRaisesRegex(builder.BuildError, r"^--candidate: .* with a test kit\)$"):
            self.build("never", candidate=True, default_path=self.path,
                       kit_dir=os.path.join(ROOT, "tests", "kits", "testlog"))

    def test_the_pair_must_be_what_the_pins_build(self):
        record = read_json(self.path)
        for part, key, why in (("loader", "variant", "loader variant is T5"),
                               ("kernel", "image_sha256", "kernel \\(g7/Image\\)"),
                               ("device_tree", "sha256", "device tree \\(g7/r36s-g7.dtb\\)"),
                               ("device_tree", "file", "device tree's name")):
            bad = json.loads(json.dumps(record))
            bad["candidate"][part][key] = "T5" if key == "variant" else "x.dtb" if key == "file" else "0" * 64
            path = os.path.join(self.tmp, "bad.json")
            with open(path, "w") as fh:
                json.dump(bad, fh)
            with self.subTest(part=part, key=key), self.assertRaisesRegex(builder.BuildError, why):
                self.build("never", candidate=True, default_path=path)


class CandidateDevices(unittest.TestCase):
    """The plain image of each RK3326 device in testing, built on its candidate with --candidate."""

    def test_the_plain_image_on_the_candidate(self):
        need_kernel()
        for device, tree in CANDIDATE_ONLY.items():
            with self.subTest(device=device), tempfile.TemporaryDirectory() as tmp:
                out, text = os.path.join(tmp, "out"), io.StringIO()
                with contextlib.redirect_stdout(text), contextlib.redirect_stderr(io.StringIO()):
                    code = build_image.main(["--device", device, "--candidate", "--out", out,
                                             "--work-dir", os.path.join(tmp, "work")])
                self.assertEqual(code, 0)
                self.assertIn("          this image is the candidate (no default yet)\n", text.getvalue())
                (name,) = [n for n in os.listdir(out) if n.endswith(".manifest.json")]
                manifest = read_json(os.path.join(out, name))
                self.assertEqual(manifest["device_default"]["pair"], "candidate")
                self.assertTrue(manifest["device_default"]["built_from_default"])
                pins = merged(os.path.join(ROOT, "manifest", f"{device}-image-inputs.json"))
                system = read_image(os.path.join(out, manifest["image"]))["system"]
                self.assertEqual(sha256(system[f"/rk3326-pp-{tree}.dtb"]), pins["kernel"]["pins"][f"g7/{tree}.dtb"])


if __name__ == "__main__":
    unittest.main()
