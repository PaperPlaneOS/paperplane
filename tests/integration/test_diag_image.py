#!/usr/bin/env python3
"""Host checks of the built image (the A10 Mini V4's, Linux 7.2).

Run after tools/build_image.py --device a10mini-v4 (the text menu's image, in dist/), with:

    python3 -I tests/integration/test_diag_image.py

These read the image and its binaries as data: they show the layout, not that the device boots it. Tests that need an
image skip until one is built.
"""

import contextlib
import copy
import glob
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
SYSTEM = os.path.join(ROOT, "system")
DEVICE = os.path.join(ROOT, "devices", "a10mini-v4")
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import scratch_data  # noqa: E402  (the device data)
# Linux 7.2's EXT4_FEATURE_{COMPAT,INCOMPAT,RO_COMPAT}_SUPP (fs/ext4/ext4.h of the pinned source): the root's
# features must be within them.
EXT4_SUPP = {"COMPAT": 0x1008, "INCOMPAT": 0x3e7d6, "RO_COMPAT": 0x1a77f}
# Variant D (packages/u-boot-rockchip-bsp): the chip's patches and fragment, five boot steps less. The V4 record names
# it. The only variant.
UBOOT_D_SHA256 = "1434d8cac7a4c3c520eba2759b2026a1621b8e95a79f916303609245680ff6cd"
UBOOT_SLOT = (16384 * 512, 24576 * 512)  # 8 MiB to 12 MiB
# Sectors 64-32767 with the U-Boot slot zeroed. The same for ArkOS4Clone 20261008's range
# (5b7cfe71... with A in the slot) and for this one, so nothing else in it changed.
LOADER_WITHOUT_UBOOT_SHA256 = "e52ced87aeec1735ab3fbb15d64b1374c3afa78afe544ac78ccc462e4607bec7"
# U-Boot's own tree, the first .dtb boot.ini loads: 59.98 Hz plus the Lexar SD fix
# (rk3326-a10mini-v4-60hz-lexrf.dtb).
LOADED_DTB_SHA256 = "c1350824f700ca7dbcee33b377cb94e0fb4042bd3938a67e0b39fe6f99818ff6"
# The Linux 7.2 pair, the default (devices/a10mini-v4/default.json).
KERNEL_SHA256 = "3b038e757568b0727e9aaacad5c43cc4f01858ab4e395c32635ad4c3529ac66d"
KERNEL_TREE_SHA256 = "cc3819d707beaa581447be51b90e569de65a3efbdb7448797d2850afa079fa18"


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


builder = load("image.boot.bootini", "image/boot/bootini.py")
games_lib = sys.modules["image.games"]
root_lib = sys.modules["image.root"]
wireless_lib = sys.modules["image.wireless"]
RK_FIRMWARE = "manifest/rk3326-firmware.json"   # the RK3326's firmware manifest (wireless.firmware_manifest)
testkit = sys.modules["image.testkit"]  # the test kits, imported by the family module
common = sys.modules["image.common"]
games = sys.modules["image.games"]
inspector = load("inspect_image", "tools/inspect_image.py")
PINS = builder.load_pins()
LAYOUT = builder.LAYOUT
KERNEL_DIR = os.path.join(ROOT, PINS["kernel"]["default_dir"])


def h700_builder():
    """The RG SP's builder (its device facts' pins), loaded on first use."""
    return sys.modules.get("image.boot.extlinux") or load("image.boot.extlinux", "image/boot/extlinux.py")


elf_deps = sys.modules["elf_deps"]
SECTOR = 512


def find_manifest(name=None):
    """Returns the newest manifest in dist/ for this name, by default the base image."""
    manifests = sorted(glob.glob(os.path.join(ROOT, "dist", f"a10-v4-{name or common.BASE_NAME}-*.manifest.json")),
                       key=os.path.getmtime)
    if manifests:
        with open(manifests[-1]) as fh:
            return json.load(fh)
    raise unittest.SkipTest(f"no {name or common.BASE_NAME} image in dist/: run tools/build_image.py --device a10mini-v4")


class ImageCase(unittest.TestCase):
    @classmethod
    def load_image(cls, manifest):
        cls.manifest = manifest
        cls.path = os.path.join(ROOT, "dist", cls.manifest["image"])
        # The whole image: BOOT and the root. GAMES is made on the first boot.
        with open(cls.path, "rb") as fh:
            cls.image = fh.read(LAYOUT.p3_start * SECTOR)
        p1 = cls.image[LAYOUT.p1_start * SECTOR:(LAYOUT.p1_start + LAYOUT.p1_sectors) * SECTOR]
        cls.p1 = p1
        cls.p2 = cls.image[LAYOUT.p2_start * SECTOR:(LAYOUT.p2_start + LAYOUT.p2_sectors) * SECTOR]
        img = inspector.Image(cls.path)
        notes = []
        bpb = inspector.parse_bpb(p1[:SECTOR])
        cls.bpb = bpb
        reader = inspector.FatReader(img, LAYOUT.p1_start * SECTOR, bpb, notes)
        cls.fat_entries = reader.walk()
        cls.fat_notes = notes
        cls.fat_files = {}
        for entry in cls.fat_entries:
            if not entry["dir"]:
                cls.fat_files[entry["path"]] = b"".join(
                    reader.read_file(entry["first_cluster"], entry["size"]))
        cls.fs = common.Ext4(cls.p2)
        cls.tree = cls.fs.walk()

    @classmethod
    def setUpClass(cls):
        cls.load_image(find_manifest())

    def is_test_image(self):
        """A test image (pp_testlog=1 in boot.ini)."""
        return bool((self.manifest.get("testlog") or {}).get("test_image"))

    def boot_ini_size(self):
        """1024 bytes, or 2048 with the SD tuning cache or the LZ4 lines."""
        return builder.boot_ini_padded_size(len(self.fat_files["/boot.ini"].rstrip(b"\n")) + 1)

    def games_entries(self):
        """GAMES as the first boot makes it: the skeleton on the root, {path: {"dir": bool}}."""
        prefix = "/" + common.GAMES_SKEL_DIR
        return {path[len(prefix):]: {"dir": stat.S_ISDIR(self.fs.inode(ino)["mode"])}
                for path, ino in self.tree.items() if path.startswith(prefix + "/")}

    def follow(self, path):
        """Resolves symlinks inside the root tree. Returns the final path or None."""
        for _ in range(16):
            parts = path.strip("/").split("/")
            current = ""
            for index, part in enumerate(parts):
                current += "/" + part
                if current not in self.tree:
                    return None
                info = self.fs.inode(self.tree[current])
                if stat.S_ISLNK(info["mode"]):
                    target = self.fs.read(self.tree[current]).decode()
                    base = target if target.startswith("/") else os.path.normpath(
                        os.path.join(os.path.dirname(current), target))
                    path = "/".join([base] + parts[index + 1:])
                    break
            else:
                return path
        return None


class Layout(ImageCase):
    def partitions(self):
        out = []
        for i in range(4):
            entry = self.image[446 + 16 * i:446 + 16 * (i + 1)]
            out.append((entry[0], entry[4], *struct.unpack("<II", entry[8:16])))
        return out

    def test_hash_file_and_manifest_match(self):
        digest = common.sha256_file(self.path)
        self.assertEqual(digest, self.manifest["image_sha256"])
        with open(self.path + ".sha256") as fh:
            self.assertEqual(fh.read(), f"{digest}  {self.manifest['image']}\n")
        self.assertEqual(os.stat(self.path).st_size, self.manifest["image_bytes"])
        self.assertTrue(stat.S_ISREG(os.lstat(self.path).st_mode))

    def test_partition_table(self):
        parts = self.partitions()
        self.assertEqual(self.image[510:512], b"\x55\xaa")
        self.assertEqual(parts[0], (0, 0x0B, 32768, 524288))
        self.assertEqual(parts[1], (0, 0x83, 557056, 1048576))
        self.assertEqual(parts[2], (0, 0, 0, 0), "GAMES is made on the first boot")
        self.assertEqual(parts[3], (0, 0, 0, 0))

    def test_partitions_do_not_overlap_and_fit(self):
        p1_end = 32768 + 524288
        p2_end = 557056 + 1048576
        self.assertLessEqual(p1_end, 557056)
        self.assertEqual(p2_end, 1605632)
        self.assertEqual(p2_end, LAYOUT.p3_start, "GAMES starts where the image ends")
        self.assertEqual(p2_end * SECTOR, os.path.getsize(self.path))
        self.assertEqual(p2_end * SECTOR, self.manifest["image_bytes"])
        self.assertEqual(self.manifest["image_bytes"], 822083584)

    def test_mbr_is_fresh_and_sectors_before_the_loader_are_empty(self):
        self.assertEqual(self.image[:440], common.MBR_MARKER.ljust(440, b"\0"), "the marker, no boot code")
        self.assertEqual(self.image[SECTOR:64 * SECTOR], bytes(63 * SECTOR))

    def test_loader_bytes_are_the_pinned_range(self):
        # ArkOS4Clone 20261008's sectors 64-32767, with the device's U-Boot variant in its slot.
        variant = PINS["u_boot"]["variants"][self.manifest["u_boot"]["variant"]]
        self.assertEqual(hashlib.sha256(self.image[64 * SECTOR:32768 * SECTOR]).hexdigest(),
                         variant["loader_range_sha256"])
        self.assertEqual(PINS["loader"]["range_sha256"],
                         "dd2bece44ad940b6ea7b4a87caf961680c1e2eee447c779ba4e4553b83a1bbc5")
        self.assertEqual(PINS["u_boot"]["variants"]["D"]["loader_range_sha256"], PINS["loader"]["range_sha256"])

    def test_u_boot_slot_holds_the_recorded_variant(self):
        slot = self.image[UBOOT_SLOT[0]:UBOOT_SLOT[1]]
        record = scratch_data.data("a10mini-v4")["boot"]["u_boot"]
        self.assertEqual(hashlib.sha256(slot).hexdigest(), record["slot_sha256"])
        self.assertEqual(self.manifest["u_boot_sha256"], record["slot_sha256"])
        self.assertEqual(self.manifest["u_boot"]["variant"], record["variant"])
        self.assertEqual(self.manifest["u_boot"]["malloc_clear"], record["malloc_clear"])
        self.assertEqual(PINS["u_boot"]["variants"][record["variant"]]["sha256"], record["slot_sha256"])
        # D is the default piece; DB, T1, T2 and T3 go only into a test kit's image that names them.
        self.assertEqual(sorted(PINS["u_boot"]["variants"]), ["D", "DB", "T1", "T2", "T3"])
        self.assertEqual(PINS["u_boot"]["variants"]["D"]["sha256"], UBOOT_D_SHA256)
        self.assertIn({"package": "u-boot-rockchip-bsp", "output": "uboot.img", "sector": builder.UBOOT_SLOT_SECTOR},
                      PINS["loader"]["pieces"])
        self.assertEqual(record["slot_sha256"], UBOOT_D_SHA256)

    def test_u_boot_environment_area_is_not_a_valid_environment(self):
        env = self.image[builder.UBOOT_ENV_OFFSET:builder.UBOOT_ENV_OFFSET + builder.UBOOT_ENV_SIZE]
        self.assertNotEqual(struct.unpack("<I", env[:4])[0], __import__("zlib").crc32(env[4:]))

    def test_slot_header_crc_is_what_the_logger_prints(self):
        slot = self.image[UBOOT_SLOT[0]:UBOOT_SLOT[1]]
        self.assertEqual(slot[:8], b"LOADER  ")
        self.assertEqual(f"{struct.unpack('<I', slot[0x18:0x1c])[0]:08x}",
                         self.manifest["u_boot"]["slot_header_crc32"])

    def test_only_the_u_boot_slot_differs_from_the_release_loader(self):
        loader = bytearray(self.image[64 * SECTOR:32768 * SECTOR])
        start, end = UBOOT_SLOT[0] - 64 * SECTOR, UBOOT_SLOT[1] - 64 * SECTOR
        loader[start:end] = bytes(end - start)
        self.assertEqual(hashlib.sha256(loader).hexdigest(), LOADER_WITHOUT_UBOOT_SHA256)

    def test_each_piece_is_at_its_sector(self):
        """prebuilt/'s blobs and U-Boot from the build cache (common.pinned_file), each at its sector."""
        variant = PINS["u_boot"]["variants"][self.manifest["u_boot"]["variant"]]
        for piece in PINS["loader"]["pieces"]:
            pin = variant if piece["sector"] == builder.UBOOT_SLOT_SECTOR else piece
            with open(common.pinned_file(ROOT, pin), "rb") as fh:
                data = fh.read()
            at = piece["sector"] * SECTOR
            self.assertEqual(self.image[at:at + len(data)], data, common.pin_label(pin))

    def test_loader_markers_present(self):
        loader = self.image[64 * SECTOR:32768 * SECTOR]
        self.assertIn(b"U-Boot 2017.09-gdd9a5b9-pp1", loader)
        self.assertIn(b"no logo file: panel left to the kernel", loader)
        self.assertIn(b"bl31-v1.34", loader)


class GamesSetup(ImageCase):
    """GAMES is not in the image: what the first boot needs to make it."""

    def test_ppgrow_is_the_pinned_static_program(self):
        pin = PINS["games_setup"]["binaries"]["ppgrow"]
        path = "/" + common.GAMES_TOOL
        data = self.fs.read(self.tree[path])
        self.assertEqual(hashlib.sha256(data).hexdigest(), pin["sha256"])
        self.assertEqual(self.fs.inode(self.tree[path])["mode"] & 0o777, 0o755)
        self.assertEqual(self.manifest["games_setup"]["tool_sha256"], pin["sha256"])
        # From the build cache: packages/ppgrow's current build (its key covers packages/ppgrow/ppgrow.c).
        self.assertEqual((pin["package"], pin["output"]), ("ppgrow", "ppgrow"))
        self.assertIn("packages/ppgrow/ppgrow.c", sys.modules["pkg"].key_doc("ppgrow")["inputs"])

    def test_layout_file_is_the_image_layout(self):
        text = self.fs.read(self.tree["/" + common.GAMES_LAYOUT_FILE]).decode()
        self.assertEqual(text, common.games_layout_text(LAYOUT))
        values = dict(line.split("=") for line in text.splitlines() if not line.startswith("#"))
        self.assertEqual(values, {"P1_START": "32768", "P1_SECTORS": "524288", "P2_START": "557056",
                                  "P2_SECTORS": "1048576", "P3_START": "1605632"})

    def test_setup_script_is_on_the_root(self):
        self.assertEqual(self.fs.inode(self.tree["/lib/paperplane/gamessetup.sh"])["mode"] & 0o777, 0o755)

    def test_kernel_config_mounts_it_without_a_module(self):
        with open(os.path.join(ROOT, PINS["kernel"]["config"])) as fh:
            config = fh.read()
        self.assertRegex(config, r"(?m)^CONFIG_VFAT_FS=y$")
        # GAMES is mounted utf8,iocharset=ascii (common.sh, gamessetup.sh): the default iocharset does not matter.
        self.assertRegex(config, r"(?m)^CONFIG_NLS_UTF8=y$")
        self.assertRegex(config, r"(?m)^CONFIG_NLS_ASCII=y$")
        self.assertRegex(config, r"(?m)^CONFIG_MSDOS_PARTITION=y$")
        self.assertRegex(config, r"(?m)^CONFIG_DEVTMPFS=y$")

    def test_only_the_readme_is_in_the_skeleton(self):
        self.assertEqual(list(self.games_entries()), ["/README.txt"], "no ROMs, BIOS or saves in the image")
        readme = self.fs.read(self.tree["/" + common.GAMES_SKEL_DIR + "/README.txt"]).decode()
        self.assertEqual(readme, root_lib.GAMES_README)

    def test_manifest_says_where_games_comes_from(self):
        p3 = self.manifest["layout"]["p3"]
        self.assertFalse(p3["in_image"])
        self.assertEqual(p3["start"], 1605632)
        self.assertEqual(self.manifest["games_setup"]["dirs"], [])


class BootPartition(ImageCase):
    def logo_file(self):
        return self.manifest["boot_logo"]["file"]

    def test_exact_contents_and_no_macos_junk(self):
        paths = sorted(e["path"] for e in self.fat_entries)
        # No logo file (ArkOS4Clone's artwork is not carried): the V4 pins none.
        self.assertIsNone(self.logo_file())
        expected = ["/Image", f"/{self.manifest['dtb']['kernel']}", f"/{self.manifest['dtb']['u_boot']}",
                    "/boot.ini", "/.console", "/README.txt"]
        if self.manifest.get("sd_tuning_cache"):
            expected.append(f"/{builder.NOSDTUNE_BOOT_INI_NAME}")
        if self.manifest.get("kernel_format") == "lz4":
            expected.append(f"/{builder.UIMAGE_NAME}")
        self.assertEqual(paths, sorted(expected))
        # One kernel: no older kernel, rollback kernel, selector or second boot.ini.
        for gone in ("/Image.orig", "/boot.ini.normal", "/boot-44", "/boot-ml-uhs", "/Image-ml", "/Image-ml.lz4u",
                     f"/{builder.dtb_name(PINS)}"):
            self.assertNotIn(gone, paths)
        # The device writes the cache file; an image never carries one.
        self.assertNotIn(f"/{builder.SDTUNE_NAME}", paths)
        self.assertFalse(any("/._" in p for p in paths))
        self.assertEqual(self.fat_notes, [])

    def test_readme_says_to_start_the_device_before_adding_games(self):
        text = self.fat_files["/README.txt"].decode()
        self.assertEqual(text, builder.BOOT_README)
        self.assertIn("turn it on before adding games", text)

    def test_fat32_parameters(self):
        self.assertEqual(self.bpb["type"], "fat32")
        self.assertEqual(self.bpb["bytes_per_sector"], 512)
        self.assertEqual(self.bpb["volume_label"], "BOOT")
        self.assertEqual(self.bpb["total_sectors"], LAYOUT.p1_sectors)
        self.assertGreater(self.bpb["clusters"], 65525)
        # U-Boot's FAT driver looks for this string to choose FAT32.
        self.assertEqual(self.p1[0x52:0x5A], b"FAT32   ")
        self.assertEqual(self.p1[510:512], b"\x55\xaa")

    def test_volume_label_is_a_plain_first_entry(self):
        first = self.p1[self.bpb["first_data_sector"] * SECTOR:][:32]
        self.assertEqual(first[:11], b"BOOT       ")
        self.assertEqual(first[11], 0x08)

    def test_copied_files_match_their_inputs(self):
        self.assertEqual(self.fat_files["/.console"], scratch_data.data("a10mini-v4")["boot_files"][".console"].encode(),
                         ".console")
        with open(os.path.join(KERNEL_DIR, *PINS["kernel"]["image"].split("/")), "rb") as fh:
            self.assertEqual(self.fat_files["/Image"], fh.read(), "Image")
        with open(os.path.join(KERNEL_DIR, *PINS["kernel"]["tree"].split("/")), "rb") as fh:
            self.assertEqual(self.fat_files[f"/{self.manifest['dtb']['kernel']}"], fh.read(), "the 7.2 tree")

    def test_the_kernel_and_its_tree_are_the_g7_pair(self):
        self.assertEqual(hashlib.sha256(self.fat_files["/Image"]).hexdigest(), KERNEL_SHA256)
        self.assertEqual(self.manifest["dtb"]["kernel"], "rk3326-pp-a10mini-v4-g7.dtb")
        self.assertEqual(hashlib.sha256(self.fat_files["/rk3326-pp-a10mini-v4-g7.dtb"]).hexdigest(), KERNEL_TREE_SHA256)

    def test_u_boot_tree_input_differs_from_its_own_input_only_by_bootdelay(self):
        def dts(blob):
            return subprocess.run(["dtc", "-q", "-s", "-I", "dtb", "-O", "dts", "-"], input=blob,
                                  capture_output=True, check=True).stdout.decode().splitlines()
        if not shutil.which("dtc"):
            self.skipTest("dtc not installed")
        with open(os.path.join(DEVICE, "rk3326-a10mini-v4-linux.input.dtb"), "rb") as fh:
            original = dts(fh.read())
        with open(os.path.join(DEVICE, builder.dtb_name(PINS)), "rb") as fh:
            patched = dts(fh.read())
        added = [line for line in patched if line not in original]
        self.assertEqual([line.strip() for line in added if line.strip()],
                         ["config {", "bootdelay = <0x00>;"])
        self.assertEqual([line for line in original if line not in patched], [])

    def test_u_boot_tree_is_the_tested_one(self):
        name = self.manifest["dtb"]["u_boot"]
        self.assertEqual(name, "rk3326-a10mini-v4-60hz-30m.dtb")
        self.assertEqual(hashlib.sha256(self.fat_files[f"/{name}"]).hexdigest(), LOADED_DTB_SHA256)
        with open(os.path.join(DEVICE, builder.dtb_name(PINS)), "rb") as fh:
            self.assertEqual(builder.make_boot_dtb(DEVICE, PINS, fh.read())[0], self.fat_files[f"/{name}"])

    def test_refresh_rates_on_the_v4_totals(self):
        with open(os.path.join(DEVICE, builder.dtb_name(PINS)), "rb") as fh:
            default = fh.read()
        for name, blob, h_v, mhz in ((builder.dtb_name(PINS), default, (824, 590), 61708),
                                     (self.manifest["dtb"]["u_boot"], self.fat_files[f"/{self.manifest['dtb']['u_boot']}"],
                                      (824, 607), 59979)):
            path, props = builder.native_timing(blob)
            get = lambda k: struct.unpack(">I", blob[props[k][0]:props[k][0] + 4])[0]
            h = get("hactive") + get("hfront-porch") + get("hsync-len") + get("hback-porch")
            v = get("vactive") + get("vfront-porch") + get("vsync-len") + get("vback-porch")
            self.assertEqual((get("hactive"), get("vactive"), h, v), (720, 540) + h_v, name)
            self.assertEqual(get("clock-frequency"), 30000000, name)
            self.assertEqual(builder.timing_refresh_mhz(blob, props, path), mhz, name)

    def root_short_names(self):
        """The 8.3 names in BOOT's root directory, as U-Boot's get_name() builds them."""
        root_cluster = struct.unpack("<I", self.p1[44:48])[0]
        self.assertEqual(root_cluster, 2)
        fat = self.bpb["reserved_sectors"] * SECTOR
        self.assertGreaterEqual(struct.unpack("<I", self.p1[fat + 8:fat + 12])[0] & 0x0FFFFFFF, 0x0FFFFFF8,
                                "the root directory is one cluster")
        at = self.bpb["first_data_sector"] * SECTOR
        names = []
        for offset in range(at, at + common.FAT_SECTORS_PER_CLUSTER * SECTOR, 32):
            entry = self.p1[offset:offset + 32]
            if entry[0] == 0:
                break
            if entry[0] == 0xE5 or entry[11] == 0x0F or entry[11] & 0x08:
                continue
            base, ext = entry[:8].decode("ascii").rstrip(), entry[8:11].decode("ascii").rstrip()
            names.append(base + ("." + ext if ext else ""))
        return names

    def test_u_boot_finds_no_logo_bmp(self):
        # U-Boot (patch 1001, in variant D): file_exists(..., "logo.bmp"). fat_itr_resolve() compares the whole
        # name, case-insensitively, with the long name and with the 8.3 name. No device has a logo file, so no name
        # on BOOT may match; a device's logo would go there as LOGO_OFF_NAME when off.
        src = PINS["u_boot"]["source"]
        archive = sys.modules["fetch"].entry_path(src["sha256"])
        if not os.path.isfile(archive):
            self.skipTest(f"{src['file']} is not in the download cache: tools/pkg.py build u-boot-rockchip-bsp gets it")
        files = sys.modules["fetch"].tar_files(archive, ("fs/fat/fat.c", "include/rockchip_display_cmds.h"))
        source = files["fs/fat/fat.c"].decode()
        self.assertIn("unsigned n = max(strlen(itr->name), (size_t)(next - path));", source)
        self.assertIn("!strncasecmp(path, itr->s_name, n)", source)
        with open(os.path.join(ROOT, "chips", "rk3326", "loader", "patches",
                               "1001-odroidgoa-no-logo-file-no-panel-power-up.patch")) as fh:
            self.assertIn('return file_exists(devtype ? devtype : "mmc", part, name, FS_TYPE_FAT);', fh.read())
        self.assertRegex(files["include/rockchip_display_cmds.h"].decode(),
                         rf'#define\s+LCD_LOGO_FILENAME\s+"{re.escape(builder.LOGO_NAME)}"')
        names = [p.lstrip("/") for p in self.fat_files] + self.root_short_names()
        self.assertEqual([n for n in names if n.lower() == builder.LOGO_NAME], [], names)
        self.assertFalse(self.manifest["boot_logo"]["shown_by_u_boot"])
        self.assertIsNone(self.logo_file())
        self.assertFalse(os.path.exists(os.path.join(DEVICE, builder.LOGO_NAME)))
        # The names a pinned logo would get: shown, not shown, or none without one.
        self.assertEqual(builder.boot_logo_name(True, True), builder.LOGO_NAME)
        self.assertEqual(builder.boot_logo_name(True, False), builder.LOGO_OFF_NAME)
        self.assertIsNone(builder.boot_logo_name(False, False))
        self.assertNotEqual(builder.LOGO_OFF_NAME.lower(), builder.LOGO_NAME)


class Kernel(ImageCase):
    """Linux 7.2 on BOOT as data. None of this shows that it boots."""

    def setUp(self):
        self.kernel = self.fat_files["/Image"]
        self.tree_blob = self.fat_files[f"/{self.manifest['dtb']['kernel']}"]

    def test_image_is_the_pinned_build(self):
        kp = PINS["kernel"]
        self.assertEqual(hashlib.sha256(self.kernel).hexdigest(), kp["pins"][kp["image"]])
        self.assertEqual(self.manifest["kernel"]["image_sha256"], kp["pins"][kp["image"]])
        self.assertEqual(self.manifest["kernel"]["release"], "7.2.0-pp1-g7")
        with open(os.path.join(ROOT, kp["config"]), "rb") as fh:
            self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), kp["config_sha256"])

    def test_a_mainline_arm64_image(self):
        self.assertEqual(self.kernel[56:60], b"ARM\x64")
        self.assertNotEqual(self.kernel[:2], b"\x1f\x8b")
        self.assertEqual(struct.unpack("<Q", self.kernel[8:16])[0], 0, "text_offset 0")
        banner = builder.inspect_kernel(self.kernel, 1000)["banner"]
        self.assertIn("Linux version 7.2.0-pp1-g7 ", banner)

    def test_inspector_refuses_a_compressed_or_foreign_kernel(self):
        with self.assertRaisesRegex(builder.BuildError, "gzip"):
            builder.inspect_kernel(b"\x1f\x8b" + self.kernel[2:], 1000)
        with self.assertRaisesRegex(builder.BuildError, "magic"):
            builder.inspect_kernel(bytes(64) + self.kernel[64:], 1000)

    def test_load_regions_do_not_overlap(self):
        dtb = max(len(self.tree_blob), len(self.fat_files[f"/{self.manifest['dtb']['u_boot']}"]))
        self.assertEqual(builder.DTB_LOADADDR, 0x01F00000)
        self.assertEqual(builder.LOADADDR, 0x02080000)
        self.assertLessEqual(builder.DTB_LOADADDR + dtb, builder.LOADADDR)
        info = builder.inspect_kernel(self.kernel, dtb)
        # Pinned U-Boot's booti_setup(): 2 MB aligned base plus text_offset (0).
        self.assertEqual(int(info["booti_run_address"], 16), 0x02200000)
        self.assertLess(int(info["booti_run_end"], 16), 0x40000000)

    def test_the_patches_boot_ini_and_the_record_rely_on_are_in(self):
        for needle in (b"pp_boot: cntfrq=", b"pp_boot: mmc tuning", b"pp_sdtune=", b"pp_sdtune: scan",
                       b"pp_boot: panel prepare", b"pp_boot: panel enable", b"dwmmc_rockchip"):
            self.assertIn(needle, self.kernel, needle)
        self.assertIn(PINS["games"]["modules"]["g7"]["vermagic"].encode(), self.kernel)

    def test_config_keeps_what_the_root_needs(self):
        with open(os.path.join(ROOT, PINS["kernel"]["config"])) as fh:
            config = fh.read()
        for option in ("EXT4_FS", "VFAT_FS", "TMPFS", "DEVTMPFS", "MMC_DW_ROCKCHIP", "MODULES", "FW_LOADER",
                       "ARM64_4K_PAGES"):
            self.assertRegex(config, rf"(?m)^CONFIG_{option}=y$", option)
        for option in ("DRM_PANFROST", "RTL8XXXU", "CFG80211", "MAC80211", "USB_DWC2", "SQUASHFS", "BLK_DEV_LOOP"):
            self.assertRegex(config, rf"(?m)^CONFIG_{option}=m$", option)


class BootIni(ImageCase):
    def setUp(self):
        self.raw = self.fat_files["/boot.ini"]
        self.text = self.raw.decode("ascii")

    def test_size_and_magic(self):
        self.assertIn(len(self.raw), (builder.BOOT_INI_SIZE, builder.BOOT_INI_SIZE_MAX, 3072))
        self.assertTrue(self.text.startswith("odroidgoa-uboot-config\n"))
        self.assertTrue(self.text.endswith("\n\n"))

    def test_bootargs_exact(self):
        found = re.search(r'^setenv bootargs "(.*)"$', self.text, re.M).group(1).split()
        self.assertEqual(found, [
            "root=/dev/mmcblk0p2", "rootfstype=ext4", "rootwait", "ro", "init=/init", "net.ifnames=0",
            "fbcon=rotate:2", "console=tty0", "quiet", "loglevel=3", "print-fatal-signals=1", "consoleblank=0",
            "vt.global_cursor_default=0", "fbcon=logo-pos:center,logo-count:1", "log_buf_len=256K",
            "frontend=diag", "pp_screen=720x540"] + (["pp_testlog=1"] if self.is_test_image() else []))
        # Not carried: pp_ml=, firmware_class.path= and the words only Linux 4.4 read.
        for gone in ("pp_ml=", "firmware_class.path", "fiq_debugger", "swiotlb", "max_cpufreq", "boot_cpufreq",
                     "max_gpufreq", "max_ddrfreq", "pp_sdpw"):
            self.assertNotIn(gone, self.text)
        self.assertEqual(self.manifest["boot_record"]["kernel_args"], [])

    def test_one_boot_ini_that_starts_7_2(self):
        loads = re.findall(r"load mmc 1:1 (\S+) (\S+)", self.text)
        dtbs = [name for _addr, name in loads if name.endswith(".dtb")]
        uboot, kernel = self.manifest["dtb"]["u_boot"], self.manifest["dtb"]["kernel"]
        # U-Boot's own tree first (board.c load_dtb_from_boot_ini takes the first .dtb line), then Linux's.
        first = next(l for l in self.text.split("\n") if l.startswith("load") and ".dtb" in l)
        self.assertEqual(first, f"load mmc 1:1 ${{dtb_loadaddr}} {uboot}")
        self.assertEqual(dtbs[0], uboot)
        self.assertEqual(set(dtbs[1:]), {kernel})
        self.assertIn("booti ${loadaddr} - ${dtb_loadaddr}\n", self.text)
        self.assertIn('setenv loadaddr "0x02080000"\n', self.text)
        self.assertIn('setenv dtb_loadaddr "0x01f00000"\n', self.text)
        for gone in ("uInitrd", "source", "gpio input", "boot-44", "boot.ini.normal", "test -e"):
            self.assertNotIn(gone, self.text)

    def test_files_named_by_boot_ini_exist(self):
        for name in re.findall(r"load mmc 1:1 \S+ (\S+?)(?: 0x[0-9a-f]+)?(?:;|$)", self.text, re.M):
            if name != builder.SDTUNE_NAME:
                self.assertIn(f"/{name}", self.fat_files)

    def test_u_boot_limits_hold(self):
        # cmd/source.c uses filesize. board.c load_dtb_from_boot_ini reads 4095 bytes looking for the first .dtb
        # load line.
        at = self.text.index(f"load mmc 1:1 ${{dtb_loadaddr}} {self.manifest['dtb']['u_boot']}")
        self.assertLess(at + 100, 4095)
        bootargs = re.search(r'^setenv bootargs "(.*)"$', self.text, re.M).group(1)
        self.assertLess(len(bootargs), 2048, "arm64 COMMAND_LINE_SIZE")
        self.assertLessEqual(max(len(l) for l in self.text.split("\n")), builder.BOOT_INI_LINE_MAX)

    def test_sd_tuning_cache_lines_and_rollback(self):
        if not self.manifest.get("sd_tuning_cache"):
            self.assertNotIn(builder.SDTUNE_NAME, self.text)
            return
        lines = self.text.split("\n")
        at = next(i for i, line in enumerate(lines) if line.startswith("setenv bootargs "))
        self.assertEqual(tuple(lines[at + 1:at + 4]), builder.SDTUNE_BOOT_INI_LINES)
        self.assertEqual(self.text.count(builder.SDTUNE_NAME), 2, "the comment and the load")
        # pp_sdtune= only when sdtune.bin loads: it is added inside the load's if, never in the bootargs line.
        self.assertNotIn("pp_sdtune", re.search(r'^setenv bootargs "(.*)"$', self.text, re.M).group(1))
        rollback = self.fat_files[f"/{builder.NOSDTUNE_BOOT_INI_NAME}"]
        self.assertNotIn(builder.SDTUNE_NAME.encode(), rollback)
        self.assertEqual("\n".join(lines[:at + 1] + lines[at + 4:]).rstrip("\n"),
                         rollback.decode().rstrip("\n"))
        self.assertEqual(self.manifest["sd_tuning_cache"]["nosdtune_boot_ini_sha256"],
                         hashlib.sha256(rollback).hexdigest())

    def test_frontend_word_is_not_quoted_or_split(self):
        self.assertEqual(re.findall(r"frontend=\S+", self.text), ["frontend=diag"])
        last = " pp_testlog=1" if self.is_test_image() else ""
        self.assertIn(f'frontend=diag pp_screen=720x540{last}"\n', self.text)

    def test_is_the_builders_text(self):
        text = builder.boot_ini_text(self.manifest["bootargs"], self.manifest["dtb"]["u_boot"],
                                     self.manifest["dtb"]["kernel"], sdtune=bool(self.manifest.get("sd_tuning_cache")),
                                     kernel=self.manifest["kernel_format"],
                                     uimage_size=len(self.fat_files.get(f"/{builder.UIMAGE_NAME}", b"")) or None,
                                     kernel_addr_c=0x03E80000, device_name="A10 Mini V4")
        self.assertEqual(text, self.raw)


class BootLz4(ImageCase):
    """The LZ4 kernel on BOOT, when the device's boot section asks for it (kernel_format). The guards
    themselves are in tests/integration/test_boot_speed.py; this reads the built image."""

    def setUp(self):
        if self.manifest.get("kernel_format") != "lz4":
            self.skipTest("image built with --kernel raw")
        self.uimg = self.fat_files[f"/{builder.UIMAGE_NAME}"]
        self.kernel = self.fat_files["/Image"]

    def test_uimage_is_the_kernel_on_boot(self):
        head = builder.parse_uimage(self.uimg)
        digest = hashlib.sha256(self.kernel).hexdigest()
        self.assertEqual(head["name"], f"PaperPlane {digest[:8]} lz4")
        self.assertEqual(head["load"], int(self.manifest["kernel"]["image"]["booti_run_address"], 16))
        self.assertEqual(head["entry"], head["load"])
        self.assertEqual(self.manifest["lz4_kernel"]["sha256"], hashlib.sha256(self.uimg).hexdigest())
        self.assertEqual(self.manifest["lz4_kernel"]["kernel_sha256"], digest)
        builder.check_lz4_frame(self.uimg[64:])

    def test_every_boot_script_passes_the_bootm_rules(self):
        on_boot = {p.lstrip("/"): data for p, data in self.fat_files.items()}
        for name in ("boot.ini", builder.NOSDTUNE_BOOT_INI_NAME):
            if name in on_boot:
                report = builder.check_bootm_rules(name, on_boot[name].decode().split("\n"), on_boot,
                                                   self.manifest["dtb"]["u_boot"])
                self.assertEqual((report["kernel_dtb"], report["u_boot_dtb"]),
                                 (self.manifest["dtb"]["kernel"], self.manifest["dtb"]["u_boot"]))
                self.assertEqual(report["size_check"], f"0x{len(self.uimg):x}")
                self.assertEqual(report["fallback_kernel"], "Image")

    def test_headroom_is_in_the_manifest_and_within_the_margin(self):
        room = self.manifest["lz4_kernel"]["headroom"]
        self.assertLessEqual(room["share_of_room"], builder.LZ4_MARGIN)
        self.assertLessEqual(room["share_of_sys_bootm_len"], builder.LZ4_MARGIN)
        self.assertEqual(room["kernel_addr_c"], "0x3e80000")
        self.assertEqual(room["decompressed_bytes"], len(self.kernel))

    def test_soak_status_is_recorded_and_warned(self):
        self.assertIn(self.manifest["boot_record"]["soak"]["status"], builder.SOAK_STATES)
        if self.manifest["boot_record"]["soak"]["status"] == "pending":
            self.assertTrue(any("soak pending" in w for w in self.manifest["warnings"]))


class Ext4Root(ImageCase):
    def test_features_within_the_kernel_masks(self):
        masks = EXT4_SUPP
        self.assertEqual(self.fs.feature_compat & ~masks["COMPAT"], 0)
        self.assertEqual(self.fs.feature_incompat & ~masks["INCOMPAT"], 0)
        self.assertEqual(self.fs.feature_ro_compat & ~masks["RO_COMPAT"], 0)

    def test_no_journal(self):
        self.assertFalse(self.fs.feature_compat & 0x4)
        self.assertFalse(self.fs.feature_incompat & 0x4, "needs_recovery")
        self.assertEqual(self.fs.journal_inum, 0)

    def test_superblock_is_sane(self):
        self.assertEqual(self.fs.state, 1, "cleanly unmounted")
        self.assertEqual(self.fs.rev_level, 1)
        self.assertEqual(self.fs.block_size, 4096)
        self.assertEqual(self.fs.label, "rootfs")
        self.assertLessEqual(self.fs.blocks_count * self.fs.block_size, len(self.p2))

    def test_room_to_spare(self):
        free = struct.unpack("<I", self.fs.sb[0x0C:0x10])[0]
        self.assertGreater(free * self.fs.block_size, 32 * 1024 * 1024)

    def test_required_directories(self):
        for path in ("/bin", "/sbin", "/etc", "/lib/paperplane", "/proc", "/sys", "/dev", "/run", "/tmp",
                     "/mnt/games", "/usr/bin", "/usr/lib/aarch64-linux-gnu"):
            self.assertIn(path, self.tree, path)
            self.assertTrue(stat.S_ISDIR(self.fs.inode(self.tree[path])["mode"]), path)
        # The kernel needs /dev to exist so it can mount devtmpfs there.
        self.assertEqual(self.fs.listdir(self.tree["/dev"]).keys() - {".", ".."}, set())

    def test_init_is_executable_and_uses_the_start_up_shell(self):
        """init and boot.sh start "#!/bin/busybox-boot sh", on the V4 too the small start-up BusyBox (the H700's);
        the builder's start-up check is in the manifest."""
        info = self.fs.inode(self.tree["/init"])
        self.assertTrue(stat.S_ISREG(info["mode"]))
        self.assertEqual(info["mode"] & 0o777, 0o755)
        for path in ("/init", "/lib/paperplane/boot.sh"):
            self.assertTrue(self.fs.read(self.tree[path]).startswith(b"#!/bin/busybox-boot sh\n"), path)
            entry = self.manifest["startup_path"][path]
            self.assertEqual((entry["interpreter"], entry["argument"], entry["resolves_to"], entry["applet"]),
                             ("/bin/busybox-boot", "sh", "/bin/busybox-boot", "sh"), path)

    def test_busybox_boot_is_the_small_start_up_busybox(self):
        """/bin/busybox-boot is the pinned small BusyBox (chips/rk3326/chip.json busybox_boot,
        the H700's binary), a file of mode 0755 with no links."""
        info = self.fs.inode(self.tree["/bin/busybox-boot"])
        self.assertTrue(stat.S_ISREG(info["mode"]))
        self.assertEqual(info["mode"] & 0o777, 0o755)
        pin = PINS["busybox_boot"]
        self.assertEqual(hashlib.sha256(self.fs.read(self.tree["/bin/busybox-boot"])).hexdigest(), pin["sha256"])
        report = self.manifest["busybox_boot"]
        self.assertEqual((report["path"], report["sha256"], report["bytes"], report["links"]),
                         ("/bin/busybox-boot", pin["sha256"], pin["bytes"], []))

    def test_bin_sh_chain_resolves_to_busybox(self):
        link = self.fs.inode(self.tree["/bin/sh"])
        self.assertTrue(stat.S_ISLNK(link["mode"]))
        self.assertEqual(self.fs.read(self.tree["/bin/sh"]), b"busybox")
        info = self.fs.inode(self.tree["/bin/busybox"])
        self.assertEqual(info["mode"] & 0o777, 0o755)

    def test_everything_is_owned_by_root(self):
        for path, ino in self.tree.items():
            info = self.fs.inode(ino)
            self.assertEqual((info["uid"], info["gid"]), (0, 0), path)

    def test_no_extended_attributes(self):
        for path, ino in self.tree.items():
            self.assertEqual(self.fs.inode(ino)["acl"], 0, path)

    def test_scripts_match_system_byte_for_byte_and_modes(self):
        # The diagnostic image: system/ with the text menu, without the reboot and soak tests (a test kit's).
        for rel in common.REBOOT_TEST_FILES + common.SOAK_TEST_FILES:
            self.assertNotIn("/" + rel, self.tree)
        for rel in common.TEXT_MENU_FILES:
            self.assertIn("/" + rel, self.tree)
        for rel, _mode in common.overlay_files(SYSTEM):
            if rel in common.REBOOT_TEST_FILES + common.SOAK_TEST_FILES:
                continue
            path = "/" + rel
            with open(os.path.join(SYSTEM, rel), "rb") as fh:
                self.assertEqual(self.fs.read(self.tree[path]), fh.read(), path)
            self.assertEqual(self.fs.inode(self.tree[path])["mode"] & 0o777,
                             common.overlay_mode(rel), path)

    def test_no_bluetooth_but_system_s_ppbt(self):
        """The V4 has no Bluetooth: system/'s ppbt and its settings are on its root as on every root,
        but nothing that makes Bluetooth available: no /etc/ppbt/device.conf (ppbt says unavailable), no agent, no
        BlueZ, no firmware (the R36S's root is staged by the same code)."""
        for rel in ("lib/paperplane/ppbt", "etc/bluetooth/main.conf", "etc/bluetooth/input.conf", "etc/ppbt/dbus.conf"):
            self.assertIn("/" + rel, self.tree)
        for path in ("/etc/ppbt/device.conf", "/usr/sbin/ppbt-agent", "/usr/libexec/bluetooth/bluetoothd",
                     "/usr/bin/dbus-daemon", "/var/lib/bluetooth"):
            self.assertNotIn(path, self.tree)
        self.assertEqual([p for p in self.tree if p.startswith("/lib/firmware/rtl_bt")], [])

    def test_reboot_sd_powercut_config_is_the_device_record(self):
        path = "/" + builder.SD_POWERCUT_CONF
        report = self.manifest.get("reboot_sd_powercut")
        field = scratch_data.data("a10mini-v4")["boot"].get(builder.SD_POWERCUT_KEY)
        if field is None:
            self.assertNotIn(path, self.tree, "no field: no file, a reboot as before")
            self.assertIsNone(report)
            return
        data = self.fs.read(self.tree[path])
        # Its comment names where the values come from (the chip's defaults).
        self.assertEqual(data.decode(), builder.sd_powercut_conf(
            field, "chips/rk3326/chip.json device_defaults.boot.reboot_sd_powercut"))
        self.assertEqual(self.fs.inode(self.tree[path])["mode"] & 0o777, 0o644)
        self.assertEqual(report["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual((report["host"], report["driver"], report["ms"]),
                         (field["host"], field["driver"], field["cut_ms"]))
        self.assertEqual(report["dtb_node"], "/dwmmc@" + field["host"].split(".")[0])
        for name in ("sdcut.sh", "powercut.sh", "shutdown.sh"):
            self.assertIn(f"/lib/paperplane/{name}", self.tree)

    def test_build_id(self):
        data = self.fs.read(self.tree["/etc/paperplane-build-id"]).decode()
        self.assertEqual(data, self.manifest["build_id"] + "\n")
        self.assertIn(self.manifest["build_id"], self.manifest["image"])

    def test_fits_with_room_for_a_second_frontend(self):
        free = struct.unpack("<I", self.fs.sb[0x0C:0x10])[0] * self.fs.block_size
        self.assertGreater(free, 64 * 1024 * 1024)


class DeviceFactsOnRoot(ImageCase):
    """The image's /etc/paperplane-device and /lib/paperplane/device-hooks.sh are the V4's device.json and hooks.sh
    as the builder writes them, 0644, and the manifest reports them."""

    def test_facts_and_hooks(self):
        facts = common.load_device_facts(DEVICE, PINS)
        report = self.manifest["root"].get("device_facts")
        if report is None:
            self.skipTest("an image without the device facts report")
        for path, text in (("/" + common.DEVICE_FACTS_CONF, facts["text"]),
                           ("/" + common.DEVICE_HOOKS_PATH, facts["hooks"]["text"])):
            self.assertEqual(self.fs.read(self.tree[path]).decode(), text, path)
            self.assertEqual(self.fs.inode(self.tree[path])["mode"] & 0o777, 0o644, path)
        self.assertEqual((report["keys"], report["hooks"]["functions"]),
                         (46, ["pp_dev_test_registers", "pp_dev_reset_reason", "pp_dev_pmic_source"]))  # +HDMI, +BT
        self.assertEqual(report["sha256"], hashlib.sha256(facts["text"].encode()).hexdigest())


class StartupScripts(unittest.TestCase):
    """The RK3326 root's /bin/busybox-boot (the small start-up BusyBox, from the build cache) and the shared start-up
    check of init and boot.sh (root.stage_busybox_boot, games.check_startup_scripts), on a small staged root."""

    APPLETS = ["sh", "mount", "sleep", "mkdir"]

    def stage(self, edit=None, link=True):
        tmp = tempfile.mkdtemp(prefix="pp-startup-")
        self.addCleanup(shutil.rmtree, tmp, True)
        os.makedirs(os.path.join(tmp, "bin"))
        os.makedirs(os.path.join(tmp, "lib", "paperplane"))
        with open(os.path.join(tmp, "bin", "busybox"), "wb") as fh:
            fh.write(b"\x7fELF stand-in")
        os.chmod(os.path.join(tmp, "bin", "busybox"), 0o755)
        if link:
            root_lib.stage_busybox_boot(tmp, root_lib.load_busybox_boot(PINS, builder.MANIFEST, builder.REPO_ROOT))
        for rel in games.STARTUP_SCRIPTS:
            with open(os.path.join(SYSTEM, rel)) as fh:
                text = fh.read()
            if edit and rel in edit:
                text = edit[rel](text)
            with open(os.path.join(tmp, rel), "w") as fh:
                fh.write(text)
            os.chmod(os.path.join(tmp, rel), 0o755)
        return tmp

    def check(self, stage):
        return games.check_startup_scripts(stage, None, {games_lib.BUSYBOX_FULL_PATH: self.APPLETS,
                                                         games_lib.BUSYBOX_BOOT_PATH: self.APPLETS})

    def test_system_s_scripts_pass(self):
        report = self.check(self.stage())
        self.assertEqual(report["/init"]["resolves_to"], "/bin/busybox-boot")
        self.assertEqual(report["/lib/paperplane/boot.sh"]["applet"], "sh")
        self.assertFalse(os.path.islink(os.path.join(self.stage(), "bin", "busybox-boot")))

    def test_refused(self):
        cases = [
            ({}, False, r"/init names the interpreter /bin/busybox-boot, which is not on the root"),
            ({"init": lambda t: t.replace("#!/bin/busybox-boot sh\n", "#!/bin/busybox-boot hush\n", 1)}, True,
             r"/init: #!/bin/busybox-boot hush runs the applet hush, which /bin/busybox-boot lacks"),
            ({"init": lambda t: t.replace("#!/bin/busybox-boot sh\n", "#!/bin/busybox-boot\n", 1)}, True,
             r"/init: #!/bin/busybox-boot names no applet"),
            ({"init": lambda t: t.replace("/bin/busybox-boot mount -t", "/bin/busybox-boot mountpoint -t")}, True,
             r"/init:\d+ runs /bin/busybox-boot mountpoint, an applet it lacks"),
            ({"lib/paperplane/boot.sh": lambda t: "# no shebang\n" + t}, True, r"/lib/paperplane/boot\.sh has no #! line"),
        ]
        for edit, link, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(builder.BuildError, "start-up path: .*" + message):
                    self.check(self.stage(edit, link))

    def test_busybox_boot_only_once(self):
        stage = self.stage()
        with self.assertRaisesRegex(builder.BuildError, r"/bin/busybox-boot is already on the root"):
            root_lib.stage_busybox_boot(stage, root_lib.load_busybox_boot(PINS, builder.MANIFEST, builder.REPO_ROOT))


class DeviceFactsRecord(unittest.TestCase):
    """devices/<name>/device.json and hooks.sh: what the builder accepts, what it writes and what it refuses."""

    def device(self, device="a10mini-v4", facts_edit=None, hooks=None, pin_hooks=True, chip_edit=None):
        """A scratch copy of a device's data (its device.json, changed by facts_edit, and its chip's chip.json, changed
        by chip_edit, with schema/: tests/lib/scratch_data.py) and the V4's hooks, or HOOKS text, in its scratch folder,
        with pins for the copy. Returns (device_dir, pins)."""
        d = scratch_data.scratch_device(self, device)
        if facts_edit or chip_edit:
            with open(os.path.join(d, common.DEVICE_FACTS_NAME)) as fh:
                record = json.load(fh)
            chip_path = os.path.join(os.path.dirname(os.path.dirname(d)), "chips", record["chip"], "chip.json")
            if facts_edit:
                facts_edit(record)
                with open(os.path.join(d, common.DEVICE_FACTS_NAME), "w") as fh:
                    json.dump(record, fh)
            if chip_edit:
                with open(chip_path) as fh:
                    chip = json.load(fh)
                chip_edit(chip["device_defaults"])
                with open(chip_path, "w") as fh:
                    json.dump(chip, fh)
        files = [common.DEVICE_FACTS_NAME]
        if hooks is None and device == "a10mini-v4":
            with open(os.path.join(DEVICE, common.DEVICE_HOOKS_NAME)) as fh:
                hooks = fh.read()
        if hooks is not None:
            with open(os.path.join(d, common.DEVICE_HOOKS_NAME), "w") as fh:
                fh.write(hooks)
            if pin_hooks:
                files.append(common.DEVICE_HOOKS_NAME)
        return d, {"device": {"path": f"devices/{device}", "files": files}}

    def test_both_devices(self):
        v4_hooks = ["pp_dev_test_registers", "pp_dev_reset_reason", "pp_dev_pmic_source"]
        for device, hooks in (("a10mini-v4", v4_hooks), ("rg-sp", None)):
            with self.subTest(device=device):
                pins = PINS if device == "a10mini-v4" else h700_builder().load_pins()
                facts = common.load_device_facts(os.path.join(ROOT, "devices", device), pins)
                self.assertEqual(list(facts["facts"]), list(common.DEVICE_FACT_KEYS))
                self.assertEqual(facts["hooks"] and facts["hooks"]["functions"], hooks)
                lines = facts["text"].splitlines()
                self.assertTrue(all(l.startswith("# ") for l in lines[:2]))
                self.assertEqual(len(lines), 2 + len(common.DEVICE_FACT_KEYS))
                for line in lines[2:]:
                    self.assertRegex(line, r"^PP_[A-Z_]+='[^'$`\\\x00-\x1f]*'$")
                self.assertEqual(facts["facts"]["PP_DEVICE"], device)

    def test_values_today(self):
        """Each device's values as its own scripts had them, but the V4's Wi-Fi switches PP_WIFI_KEEP_LEASE and
        PP_WIFI_ASK_ADDRESS (on) and the Linux 7.2 facts (the Power key's name, the record's supplies, the GPU
        modules, no amixer or 4.4 device nodes)."""
        v4 = common.load_device_facts(DEVICE, PINS)["facts"]
        rg = common.load_device_facts(os.path.join(ROOT, "devices", "rg-sp"), h700_builder().load_pins())["facts"]
        self.assertEqual((v4["PP_INPUT_JOYPAD"], v4["PP_INPUT_POWER"], v4["PP_RESTART_WORD"]),
                         ("GO-Super Gamepad", "rk805 pwrkey", "Rebooting"))
        self.assertEqual((rg["PP_INPUT_JOYPAD"], rg["PP_INPUT_POWER"], rg["PP_RESTART_WORD"]),
                         ("gpio-keys-gamepad", "axp20x-pek", "Restarting"))
        self.assertEqual(v4["PP_BACKLIGHT_FALLBACK"], rg["PP_BACKLIGHT_FALLBACK"])
        # Select and Start are each gamepad's own codes (the H700's BTN_SELECT and BTN_START, 314 and 315; the V4's
        # 704 and 705).
        self.assertEqual((v4["PP_KEY_SELECT"], v4["PP_KEY_START"], rg["PP_KEY_SELECT"], rg["PP_KEY_START"]),
                         ("704", "705", "314", "315"))
        # X and Y too (the H700's buttons printed X and Y send 308 and 307).
        self.assertEqual((v4["PP_KEY_X"], v4["PP_KEY_Y"], rg["PP_KEY_X"], rg["PP_KEY_Y"]), ("307", "308", "308", "307"))
        # The text menu's title is the device's own (title: the name without a brand), not the V4's.
        self.assertEqual((v4["PP_TITLE"], rg["PP_TITLE"]), ("A10 MINI V4", "RG SP"))
        # The three Wi-Fi switches: 1 on the RG SP; on the V4 the first two, with the saved channel first off.
        for key, both in (("PP_WIFI_KEEP_LEASE", ("1", "1")), ("PP_WIFI_ASK_ADDRESS", ("1", "1")),
                          ("PP_WIFI_CHANNEL_FIRST", ("0", "1"))):
            self.assertEqual((v4[key], rg[key]), both, key)
        self.assertEqual((v4["PP_LOADER_SLOT_SECTOR"], v4["PP_SLEEP_STUB_REGS"]), (str(builder.UBOOT_SLOT_SECTOR), ""))
        self.assertEqual((v4["PP_GPU_MODULES"], rg["PP_GPU_MODULES"]), ("panfrost gpu_sched drm_shmem_helper",) * 2)
        self.assertEqual(v4["PP_RECORD_SUPPLIES"],
                         "battery/capacity battery/status battery/voltage_avg rk817-charger/online")
        self.assertEqual((v4["PP_RECORD_MIXER"], v4["PP_RECORD_LIBPATH"], v4["PP_RECORD_NODES"]), ("", "", ""))
        # What the menu does on each device.
        for key, both in (("PP_CAP_LID", ("0", "1")), ("PP_CAP_JACK_SPEAKER", ("0", "1")),
                          ("PP_CAP_SLEEP_ON_CHARGER", ("0", "1")), ("PP_CAP_READAHEAD", ("0", "1")),
                          ("PP_CAP_SPEAKER_WARMUP", ("0", "1")), ("PP_CAP_TEXT_MENU", ("0", "0"))):  # off everywhere
            self.assertEqual((v4[key], rg[key]), both, key)
        # The menu's base text size step, 1 on both, and the name its About shows.
        self.assertEqual((v4["PP_TEXT_SIZE"], rg["PP_TEXT_SIZE"]), ("1", "1"))
        self.assertEqual(common.DEVICE_FACT_KEYS["PP_TEXT_SIZE"], r"[123]")
        self.assertEqual((v4["PP_DEVICE_NAME"], rg["PP_DEVICE_NAME"]), ("A10 Mini V4", "Anbernic RG SP"))

    def refused(self, why, **kwargs):
        d, pins = self.device(**kwargs)
        with self.assertRaisesRegex(builder.BuildError, why):
            common.load_device_facts(d, pins)

    def test_refusals(self):
        def setv(dotted, value):
            def edit(r):
                node = r
                parts = dotted.split(".")
                for part in parts[:-1]:
                    node = node.setdefault(part, {})
                node[parts[-1]] = value
            return edit
        # The data's keys (device.schema.json), each checked before a fact is written.
        for bad in ("a'b", "a$b", "a`b", "a\\b", "a\nb", "a\x7fb"):
            self.refused("name: .* does not match", facts_edit=setv("name", bad))
        self.refused("start_code: .* is not integer", facts_edit=setv("input.start_code", "0705"))
        self.refused("mmc_glob: '\\*' does not match", facts_edit=setv("record.mmc_glob", "*"))
        self.refused("sd_tuning_cache: .* is not boolean", facts_edit=setv("capabilities.sd_tuning_cache", "yes"))
        for bad in ("", "0", "1", 0, 4, 12, "normal"):
            self.refused("text_size: .* is not one of", facts_edit=setv("display.text_size", bad))
        for bad in ("", " RG", "-RG", "RG_SP", "RG/SP", "A" * 41):
            self.refused("name: .* does not match", facts_edit=setv("name", bad))
        self.refused("joypad is missing", facts_edit=setv("input.joypad", None))
        self.refused("extra is not a key of this object", facts_edit=setv("extra", 1))
        self.refused("input.select_code and input.start_code are the same code",
                     facts_edit=setv("input.select_code", 705))
        # X and Y are named from the facts too, so each is a code of its own.
        self.refused("input.select_code and input.y_code are the same code", facts_edit=setv("input.y_code", 704))
        self.refused("input.x_code and input.y_code are the same code", facts_edit=setv("input.x_code", 308))
        self.refused("y_code is missing", chip_edit=lambda r: r["input"].pop("y_code"))
        self.refused("PP_LOADER_KIND rk_slot_crc needs PP_LOADER_SLOT_SECTOR", facts_edit=setv("loader.slot_sector", None))
        self.refused("sequence: dir is missing", facts_edit=setv("sequence", {"label": "LABEL"}))
        # The sequence's entry-file word (the RG SP's LABEL).
        self.refused("label: 'LA BEL' does not match", device="rg-sp", facts_edit=setv("sequence.label", "LA BEL"))
        self.refused("format: must be 2", facts_edit=setv("format", 1))
        # device.json names the device's own pins file, a file of manifest/.
        self.refused("pins is missing", facts_edit=lambda r: r.pop("pins"))
        self.refused("pins: '../x.json' does not match", facts_edit=setv("pins", "../x.json"))
        # A chip default is checked as the device's own value is.
        self.refused("restart_word: 'rebooting' does not match", chip_edit=setv("restart_word", "rebooting"))
        self.refused("only pp_dev_\\* function definitions", hooks="pp_dev_a() {\n    :\n}\nrm -rf /tmp/x\n")
        self.refused("only pp_dev_\\* function definitions", hooks="reboot_hook() {\n    :\n}\n")
        self.refused("defined twice", hooks="pp_dev_a() {\n    :\n}\npp_dev_a() {\n    :\n}\n")
        self.refused("no closing", hooks="pp_dev_a() {\n    :\n")
        self.refused("no pp_dev_\\* function", hooks="# nothing\n")
        self.refused("hooks.sh is not named", hooks="pp_dev_a() {\n    :\n}\n", pin_hooks=False)
        d, pins = self.device()
        pins["device"]["files"].remove(common.DEVICE_FACTS_NAME)
        with self.assertRaisesRegex(builder.BuildError, "device.json is not named"):
            common.load_device_facts(d, pins)
        d, pins = self.device()
        os.remove(os.path.join(d, common.DEVICE_HOOKS_NAME))
        with self.assertRaisesRegex(builder.BuildError, "named in the manifest but missing"):
            common.load_device_facts(d, pins)

    def test_only_the_builder_writes_them(self):
        """Either file already on the stage (from system/ or any overlay) is refused."""
        facts = common.load_device_facts(DEVICE, PINS)
        for rel in (common.DEVICE_FACTS_CONF, common.DEVICE_HOOKS_PATH):
            with self.subTest(rel=rel):
                stage = tempfile.mkdtemp(prefix="pp-stage-")
                self.addCleanup(shutil.rmtree, stage, True)
                os.makedirs(os.path.dirname(os.path.join(stage, rel)))
                with open(os.path.join(stage, rel), "w") as fh:
                    fh.write("PP_TITLE='x'\n")
                with self.assertRaisesRegex(builder.BuildError, f"/{rel} is already on the root"):
                    common.stage_device_facts(stage, facts)
        stage = tempfile.mkdtemp(prefix="pp-stage-")
        self.addCleanup(shutil.rmtree, stage, True)
        report = common.stage_device_facts(stage, facts)
        self.assertEqual(report["keys"], 46)  # with PP_CAP_HDMI, PP_CAP_BLUETOOTH
        for rel in (common.DEVICE_FACTS_CONF, common.DEVICE_HOOKS_PATH):
            self.assertEqual(os.stat(os.path.join(stage, rel)).st_mode & 0o777, 0o644)
        for name in ("paperplane-device", "device-hooks.sh"):
            for base, _dirs, files in os.walk(SYSTEM):
                self.assertNotIn(name, files, base)

    def test_the_facts_file_only_assigns(self):
        """Sourced under dash with PATH=/nonexistent and set -u: every key set, nothing printed, no error."""
        facts = common.load_device_facts(DEVICE, PINS)
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as fh:
            fh.write(facts["text"])
        self.addCleanup(os.unlink, fh.name)
        code = ". \"$1\"; for k in " + " ".join(common.DEVICE_FACT_KEYS) + "; do eval \"v=\\${$k}\"; done; echo ok"
        r = subprocess.run(["/bin/dash", "-u", "-c", code, "x", fh.name], env={"PATH": "/nonexistent"},
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "ok\n", ""))


class NoFrontend(ImageCase):
    """What makes the base image public: nothing of any frontend, and no libraries."""

    def test_no_frontend_and_no_libraries_on_the_root(self):
        self.assertNotIn("/frontend", self.tree)
        self.assertNotIn("/roms", self.tree)
        self.assertNotIn("/etc/asound.conf", self.tree)
        self.assertNotIn("/usr/share/alsa", self.tree)
        self.assertEqual(self.fs.listdir(self.tree["/usr/bin"]).keys() - {".", ".."}, set())
        self.assertEqual(self.fs.listdir(self.tree["/usr/lib/aarch64-linux-gnu"]).keys() - {".", ".."}, set())
        self.assertIsNone(self.manifest["frontend"])
        self.assertIsNone(self.manifest["games"])
        self.assertEqual(self.fs.read(self.tree["/etc/paperplane-modules"]), b"", "nothing loads before the menu")

    def test_every_elf_on_the_root_is_static_or_a_kernel_module(self):
        found = []
        for path, ino in self.tree.items():
            if stat.S_ISREG(self.fs.inode(ino)["mode"]) and self.fs.read(ino)[:4] == b"\x7fELF":
                found.append(path)
        wifi = self.manifest["root"]["wireless"]
        wifi = wifi if isinstance(wifi, dict) else {"modules": {}, "tools": {}}
        modules = [f"/lib/modules/{release}/{rel}" for release, order in wifi["modules"].items() for rel in order]
        self.assertEqual(sorted(found), sorted(["/bin/busybox", "/bin/busybox-boot", "/" + common.GAMES_TOOL,
                                                "/" + common.FAT_REPAIR_TOOL] + modules + list(wifi["tools"])))
        for path in ["/bin/busybox", "/bin/busybox-boot", "/" + common.FAT_REPAIR_TOOL] + list(wifi["tools"]):
            info = elf_deps.parse_elf(self.fs.read(self.tree[path]))
            self.assertIsNone(info.get("interp"), path)
            self.assertEqual(info.get("needed"), [], path)

    def test_wifi_files_are_the_7_2_ones(self):
        conf = self.fs.read(self.tree["/" + common.PPWIFI_DEVICE_CONF]).decode()
        wireless = wireless_lib.load_record(DEVICE, PINS, RK_FIRMWARE)
        self.assertEqual(conf, wireless_lib.wifi_device_conf(wireless, PINS, True))
        self.assertIn("PPWIFI_MODULE_FILES=\"/lib/modules/7.2.0-pp1-g7/kernel/net/rfkill/rfkill.ko ", conf)
        self.assertIn("/lib/firmware/rtlwifi/rtl8188fufw.bin", self.tree)
        self.assertIn("/lib/firmware/rtlwifi/LICENCE.rtlwifi_firmware.txt", self.tree)
        dep = self.fs.read(self.tree["/lib/modules/7.2.0-pp1-g7/modules.dep"]).decode()
        self.assertIn("kernel/drivers/net/wireless/realtek/rtl8xxxu/rtl8xxxu.ko:", dep)

    def test_text_menu_is_the_boot_route(self):
        self.assertIn("frontend=diag", self.manifest["bootargs"])
        self.assertIn("/lib/paperplane/menu.sh", self.tree)


# One frontend image of the A10 Mini V4 built here from the pinned 7.2 inputs (the g7 kernel and modules.tgz, the
# games library set, glvnd and Mesa, Ports, Wi-Fi) and a made-up frontend whose release is one static stand-in, in a
# temporary folder that is deleted. The image could never start a menu; it shows what the builder puts on the root for
# a frontend: the module sets the menu loads, modules.dep, ppwifi's device.conf and the firmware. The menu's own check
# of a real frontend image is its frontend.sh check (tools/make_image.sh runs it).
REHEARSAL_FRONTEND = "rk3326test"
# The names the menu gives BusyBox's modprobe for each set (the menu's kernel_rk3326_mainline.h PP_SOUND_MODULES_LOAD,
# PP_GPU_MODULES_LOAD, PP_DMC_MODULES_LOAD).
MENU_SETS = {"sound": ["snd_soc_rockchip_i2s", "snd_soc_rk817", "snd_soc_simple_card"], "gpu": "panfrost",
             "dmc": ["rockchip_dfi", "px30_dmc"]}


def static_stand_in() -> bytes:
    """A static AArch64 ELF executable with one load segment and nothing else."""
    eh = bytearray(64)
    eh[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<HHIQQQIHHHHHH", eh, 16, 2, 183, 1, 0x400000, 64, 0, 0, 64, 56, 1, 64, 0, 0)
    return bytes(eh) + struct.pack("<IIQQQQQQ", 1, 5, 0, 0x400000, 0x400000, 120, 120, 0x1000)


def rehearsal_frontend(path: str) -> None:
    """A frontend folder in the RK3326 menu's shape (frontend.json "ports" and "wifi_sleep_hook" true, logo off,
    a start.sh run by bin/busybox-boot), its release one stand-in binary."""
    home = os.path.join(path, "overlay", "frontend", REHEARSAL_FRONTEND)
    os.makedirs(home)
    os.makedirs(os.path.join(path, "release"))
    with open(os.path.join(home, "start.sh"), "w") as fh:
        fh.write("#!/bin/busybox-boot sh\nexec \"$PAPERPLANE_FRONTEND_FOLDER/menu\"\n")
    zip_path = os.path.join(path, "release", "stand-in.zip")
    with zipfile.ZipFile(zip_path, "w") as archive:
        info = zipfile.ZipInfo("menu", date_time=(2026, 11, 28, 0, 0, 0))
        info.external_attr = (stat.S_IFREG | 0o755) << 16
        archive.writestr(info, static_stand_in())
    spec = {"format": 1, "name": REHEARSAL_FRONTEND, "build_prefix": "rt",
            "release": {"asset": "stand-in.zip", "cache_path": "release/stand-in.zip",
                        "sha256": common.sha256_file(zip_path)},
            "zip_prefix": "", "root_path": f"/frontend/{REHEARSAL_FRONTEND}", "files": ["menu"],
            "game_partition_dirs": ["Roms", "Roms/PORTS"], "wifi_sleep_hook": True, "ports": True, "logo": "off"}
    with open(os.path.join(path, "frontend.json"), "w") as fh:
        json.dump(spec, fh, indent=1)


def dep_lines(text: str) -> dict:
    """modules.dep as {module: [its dependencies]}."""
    return {mod.strip(): rest.split() for mod, _sep, rest in (line.partition(":") for line in text.splitlines()
                                                              if ":" in line)}


class FrontendRehearsal(unittest.TestCase):
    """The A10 Mini V4's frontend path on Linux 7.2, from the pinned inputs and a made-up frontend. Skips without
    the pinned kernel folder, library set or Mesa (work/, not in git)."""

    @classmethod
    def setUpClass(cls):
        for tool in ("mke2fs", "mformat", "mcopy", "lz4"):
            try:
                builder.find_tool(tool)
            except builder.BuildError:
                raise unittest.SkipTest(f"{tool} not found (brew install e2fsprogs mtools lz4)")
        g = games.load_games_pins(PINS, builder.MANIFEST)
        for rel in (PINS["kernel"]["default_dir"], g["libs"]["default_dir"], g["mesa"]["default_dir"]):
            if not os.path.isdir(os.path.join(ROOT, rel)):
                needs.missing(f"{rel} is missing: the 7.2 inputs are built in work/")
        cls.tmp = tempfile.TemporaryDirectory()
        frontend = os.path.join(cls.tmp.name, "frontend")
        rehearsal_frontend(frontend)
        out = os.path.join(cls.tmp.name, "out")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            cls.manifest = builder.build(out, os.path.join(cls.tmp.name, "work"), frontend, testlog="off")
        with open(os.path.join(out, cls.manifest["image"]), "rb") as fh:
            image = fh.read(LAYOUT.p3_start * SECTOR)
        cls.fs = common.Ext4(image[LAYOUT.p2_start * SECTOR:(LAYOUT.p2_start + LAYOUT.p2_sectors) * SECTOR])
        cls.tree = cls.fs.walk()
        p1 = image[LAYOUT.p1_start * SECTOR:(LAYOUT.p1_start + LAYOUT.p1_sectors) * SECTOR]
        img = inspector.Image(os.path.join(out, cls.manifest["image"]))
        reader = inspector.FatReader(img, LAYOUT.p1_start * SECTOR, inspector.parse_bpb(p1[:SECTOR]), [])
        cls.boot_ini = next(b"".join(reader.read_file(e["first_cluster"], e["size"])) for e in reader.walk()
                            if e["path"] == "/boot.ini")
        cls.games_pins = g
        cls.release = PINS["kernel"]["uname_r"][PINS["kernel"]["image"]]
        cls.modules = f"/lib/modules/{cls.release}"
        cls.item = g["modules"][cls.manifest["root"]["module_trees"][cls.release]["build"]]
        with tarfile.open(os.path.join(ROOT, PINS["kernel"]["default_dir"], cls.item["archive"])) as archive:
            cls.archive_dep = archive.extractfile(f"lib/modules/{cls.release}/modules.dep").read().decode()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def pinned_sets(self) -> dict:
        """{set: {path.ko: sha256}} as the pins give them: the GPU set, the named sets, Ports' and Wi-Fi's."""
        build = self.manifest["root"]["module_trees"][self.release]["build"]
        out = {"gpu": dict(self.item["files"]), "ports": PINS["ports"]["modules"][build],
               "wifi": PINS["wireless"]["modules"][build]}
        out.update({name: one["files"] for name, one in self.item["sets"].items()})
        return out

    def staged(self) -> dict:
        prefix = self.modules + "/"
        return {p[len(prefix):]: self.fs.read(i) for p, i in self.tree.items()
                if p.startswith(prefix) and p.endswith(".ko")}

    def test_no_text_menu_and_no_reboot_test(self):
        """A frontend image has neither the text menu nor the reboot test; boot.sh shows its failure screen instead."""
        for rel in common.TEXT_MENU_FILES + common.REBOOT_TEST_FILES:
            self.assertNotIn("/" + rel, self.tree)
        self.assertIn("/lib/paperplane/boot.sh", self.tree)

    def test_module_sets_are_the_menus_and_the_pins(self):
        tree = self.manifest["root"]["module_trees"][self.release]
        self.assertEqual(sorted(tree["sets"]), ["dmc", "gpu", "ports", "sound", "wifi"])
        for name, load in MENU_SETS.items():
            self.assertEqual(tree["sets"][name]["load"], load, name)
        for name, files in self.pinned_sets().items():
            self.assertEqual(tree["sets"][name]["files"], sorted(files), name)
        self.assertLessEqual({"loop", "squashfs"}, set(tree["sets"]["ports"]["load"]),
                             "the Ports pair, with squashfs's decompressors")
        self.assertEqual(self.fs.read(self.tree["/etc/paperplane-modules"]), b"", "nothing loads before the menu")

    def test_root_holds_exactly_the_sets_files_as_pinned(self):
        staged = self.staged()
        pinned = {}
        for files in self.pinned_sets().values():
            pinned.update(files)
        self.assertEqual(sorted(staged), sorted(pinned))
        for rel, data in staged.items():
            self.assertEqual(hashlib.sha256(data).hexdigest(), pinned[rel], rel)
            self.assertEqual(self.fs.inode(self.tree[f"{self.modules}/{rel}"])["mode"] & 0o777, 0o644, rel)

    def test_modules_dep_is_the_archives_lines_and_closed(self):
        text = self.fs.read(self.tree[f"{self.modules}/modules.dep"]).decode()
        deps = dep_lines(text)
        staged = set(self.staged())
        self.assertEqual(set(deps), staged, "one line for each staged module, none for another")
        for mod, needs in deps.items():
            self.assertEqual([d for d in needs if d not in staged], [], f"{mod}: a dependency not on the root")
        archive_lines = {line.partition(":")[0].strip(): line for line in self.archive_dep.splitlines() if ":" in line}
        self.assertEqual(text.splitlines(), [archive_lines[m] for m in deps], "the archive's own lines, in its order")
        by_name = {os.path.basename(m)[:-3].replace("-", "_"): m for m in deps}
        for name, load in MENU_SETS.items():
            closure, todo = set(), [by_name[n] for n in ([load] if isinstance(load, str) else load)]
            while todo:
                mod = todo.pop()
                if mod not in closure:
                    closure.add(mod)
                    todo.extend(deps[mod])
            self.assertEqual(sorted(closure), sorted(self.pinned_sets()[name]), f"{name}: modprobe's closure")

    def test_wifi_device_conf_names_the_root_s_modules(self):
        conf = self.fs.read(self.tree["/" + common.PPWIFI_DEVICE_CONF]).decode()
        wireless = wireless_lib.load_record(DEVICE, PINS, RK_FIRMWARE)
        self.assertEqual(conf, wireless_lib.wifi_device_conf(wireless, PINS, True))
        record = wireless["record"]
        values = {}
        for key, value in re.findall(r'(?m)^\s*(PPWIFI_[A-Z_]+)="?([^"\n]*)"?$', conf):
            values.setdefault(key, value)   # the running kernel's branch, before the case's empty one
        self.assertEqual(values["PPWIFI_USB_ID"], record["usb_id"])
        self.assertEqual(values["PPWIFI_SLEEP_HOOK"], "1", "the frontend calls the sleep hook")
        self.assertEqual(values["PPWIFI_MODULES"].split(), [m["name"] for m in record["modules"]])
        paths = values["PPWIFI_MODULE_FILES"].split()
        self.assertEqual(paths, [f"{self.modules}/{m['path']}" for m in record["modules"]])
        for path in paths:
            self.assertIn(path, self.tree)
        self.assertIn(f"    {self.release})", conf)
        self.assertNotIn("/frontend/", conf, "no module or firmware in the frontend's folder")

    def test_firmware_is_in_lib_firmware_and_found_without_a_kernel_word(self):
        with open(os.path.join(ROOT, RK_FIRMWARE)) as fh:
            pins = {f["name"]: f for f in json.load(fh)["files"]}
        record = wireless_lib.load_record(DEVICE, PINS, RK_FIRMWARE)["record"]
        for name in record["firmware_files"]:
            pin = pins[name]
            data = self.fs.read(self.tree[pin["image_path"]])
            self.assertEqual((hashlib.sha256(data).hexdigest(), len(data)), (pin["sha256"], pin["bytes"]), name)
            licence = os.path.join(os.path.dirname(pin["image_path"]), pin["licence"])
            self.assertIn(licence, self.tree, f"{name}: its licence beside it")
        self.assertNotIn(b"firmware_class.path", self.boot_ini)
        self.assertEqual([p for p in self.tree if p.startswith("/frontend/") and "firmware" in p], [])

    def test_the_frontend_s_logo_off_ships_the_logo_off(self):
        self.assertEqual(self.manifest["boot_logo"]["chosen_by"], "frontend.json")
        self.assertFalse(self.manifest["boot_logo"]["shown_by_u_boot"])
        self.assertIsNone(self.manifest["boot_logo"]["file"], "no device has a logo file")


class LogoChoice(unittest.TestCase):
    """Who turns U-Boot's logo on (choose_logo), and the frontend's "logo" field (common.load_frontend)."""

    def test_the_logo_is_off_unless_the_frontend_or_the_option_asks(self):
        self.assertEqual(builder.DEFAULT_LOGO, "off")
        self.assertEqual(builder.choose_logo(None, None), (False, "default"))
        self.assertEqual(builder.choose_logo(None, {"name": REHEARSAL_FRONTEND}), (False, "default"))
        self.assertEqual(builder.choose_logo(None, {"logo": "on"}), (True, "frontend.json"))
        self.assertEqual(builder.choose_logo(None, {"logo": "off"}), (False, "frontend.json"))
        # --logo decides for one build, whatever the frontend says.
        self.assertEqual(builder.choose_logo("off", {"logo": "on"}), (False, "--logo"))
        self.assertEqual(builder.choose_logo("on", {"logo": "off"}), (True, "--logo"))
        self.assertEqual(builder.choose_logo("on", None), (True, "--logo"))
        for asked in ("yes", "ON", ""):
            with self.assertRaisesRegex(builder.BuildError, r"--logo must be on or off"):
                builder.choose_logo(asked, None)

    def test_a_frontend_logo_field_is_on_or_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            frontend = os.path.join(tmp, "frontend")
            rehearsal_frontend(frontend)
            path = os.path.join(frontend, "frontend.json")
            with open(path) as fh:
                spec = json.load(fh)
            for value in ("on", "off"):
                with open(path, "w") as fh:
                    json.dump(dict(spec, logo=value), fh)
                self.assertEqual(common.load_frontend(frontend)[0]["logo"], value)
            for value in (True, "ON", "", None, 1):
                with open(path, "w") as fh:
                    json.dump(dict(spec, logo=value), fh)
                with self.assertRaisesRegex(builder.BuildError, r'frontend\.json: logo must be "on" or "off"'):
                    common.load_frontend(frontend)


def module_stand_in(name: str, magic: str) -> bytes:
    """A kernel module stand-in: an AArch64 ELF header, then its name= and vermagic= strings."""
    eh = bytearray(64)
    eh[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<HHI", eh, 16, 1, 183, 1)
    return bytes(eh) + b"\0name=" + name.encode() + b"\0vermagic=" + magic.encode() + b"\0"


class ModuleSetChecks(unittest.TestCase):
    """The named module sets (games.modules.<build>.sets, the RK3326's sound and DDR rate drivers): what
    load_games_pins refuses in their pins, and the modules.dep closure load_module_tree checks, on a stand-in
    modules.tgz. Nothing is built."""

    UNAME = "7.2.0-pp-sets"
    MAGIC = UNAME + " SMP preempt mod_unload modversions aarch64"
    # A small modules.dep: the GPU set, and a sound set whose top modules share a core.
    DEPS = {"kernel/gpu/panfrost.ko": ["kernel/gpu/gpu-sched.ko"], "kernel/gpu/gpu-sched.ko": [],
            "kernel/sound/snd-soc-a.ko": ["kernel/sound/snd-soc-core.ko", "kernel/sound/snd.ko"],
            "kernel/sound/snd-soc-b.ko": ["kernel/sound/snd-soc-core.ko"],
            "kernel/sound/snd-soc-core.ko": ["kernel/sound/snd.ko"], "kernel/sound/snd.ko": [],
            "kernel/other/other.ko": []}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.blobs = {rel: module_stand_in(os.path.basename(rel)[:-3], self.MAGIC) for rel in self.DEPS}
        archive = os.path.join(self.tmp.name, "sets", "modules.tgz")
        os.makedirs(os.path.dirname(archive))
        dep = "".join(f"{rel}: {' '.join(d)}".rstrip() + "\n" for rel, d in self.DEPS.items())
        with tarfile.open(archive, "w:gz") as tar:
            for rel, data in list(self.blobs.items()) + [("modules.dep", dep.encode())]:
                info = tarfile.TarInfo(f"lib/modules/{self.UNAME}/{rel}")
                info.size, info.mtime = len(data), 0
                tar.addfile(info, io.BytesIO(data))
        self.kernels = {"Image": {"report": {"banner": f"Linux version {self.UNAME} (stand-in)"},
                                  "raw": b"\0" + self.MAGIC.encode() + b"\0"}}

    def sha(self, *rels) -> dict:
        return {rel: hashlib.sha256(self.blobs[rel]).hexdigest() for rel in rels}

    def item(self, sets=None) -> dict:
        archive = os.path.join(self.tmp.name, "sets", "modules.tgz")
        sound = {"load": ["snd_soc_a", "snd_soc_b"], "why": "stand-in",
                 "files": self.sha("kernel/sound/snd-soc-a.ko", "kernel/sound/snd-soc-b.ko",
                                   "kernel/sound/snd-soc-core.ko", "kernel/sound/snd.ko")}
        return {"archive": "sets/modules.tgz", "archive_sha256": common.sha256_file(archive), "kernel_raw": "sets/Image",
                "uname_r": self.UNAME, "vermagic": self.MAGIC, "load": "panfrost",
                "files": self.sha("kernel/gpu/panfrost.ko", "kernel/gpu/gpu-sched.ko"), "evidence": "stand-in",
                "sets": {"sound": sound} if sets is None else sets}

    def pins(self, item) -> dict:
        games_pins = copy.deepcopy(PINS["games"])
        games_pins["modules"] = {"sets": item}
        return dict(PINS, games=games_pins)

    def tree(self, item):
        return games.load_module_tree(self.tmp.name, "sets", item, self.kernels, True, None)

    def test_a_good_set_is_its_closure_and_staged_with_its_lines(self):
        games.load_games_pins(self.pins(self.item()), "stand-in")
        tree = self.tree(self.item())
        self.assertEqual(tree["sets"]["sound"], {"load": ["snd_soc_a", "snd_soc_b"],
                                                 "files": sorted(self.item()["sets"]["sound"]["files"])})
        self.assertEqual(sorted(tree["files"]), sorted(list(self.item()["files"]) + list(self.item()["sets"]["sound"]["files"])))
        self.assertNotIn("kernel/other/other.ko", tree["dep_text"])
        self.assertEqual(set(dep_lines(tree["dep_text"])), set(tree["files"]))

    def test_load_games_pins_refuses_a_bad_sets_entry(self):
        good = self.item()["sets"]["sound"]
        bad = {
            "no sets": {},
            "a reserved name": {"gpu": good},
            "a bad name": {"Sound": good},
            "a key missing": {"sound": {k: v for k, v in good.items() if k != "why"}},
            "a key too many": {"sound": dict(good, order=[])},
            "no load names": {"sound": dict(good, load=[])},
            "a bad load name": {"sound": dict(good, load=["snd soc"])},
            "no files": {"sound": dict(good, files={})},
            "a file that is no module": {"sound": dict(good, files={"kernel/sound/snd.o": "0" * 64})},
            "a file outside": {"sound": dict(good, files={"../snd.ko": "0" * 64})},
            "a bad hash": {"sound": dict(good, files={"kernel/sound/snd.ko": "x" * 64})},
            "not a dict": {"sound": ["snd"]},
        }
        for why, sets in bad.items():
            with self.subTest(why):
                with self.assertRaisesRegex(builder.BuildError, r"games\.modules\.sets\.sets: \{name: \{load"):
                    games.load_games_pins(self.pins(self.item(sets)), "stand-in")

    def test_load_module_tree_refuses_a_set_that_is_not_its_closure(self):
        sound = self.item()["sets"]["sound"]
        short = dict(sound, files={k: v for k, v in sound["files"].items() if k != "kernel/sound/snd.ko"})
        with self.assertRaisesRegex(builder.BuildError, r"the sound set \(snd_soc_a snd_soc_b\) needs \[.*'kernel/sound/"
                                                        r"snd\.ko'.*\] by modules\.dep, the pins games\.modules\.sets"
                                                        r"\.sets\.sound pins"):
            self.tree(self.item({"sound": short}))
        extra = dict(sound, files=dict(sound["files"], **self.sha("kernel/other/other.ko")))
        with self.assertRaisesRegex(builder.BuildError, r"the sound set .* needs .* pins \[.*other\.ko"):
            self.tree(self.item({"sound": extra}))

    def test_load_module_tree_refuses_a_load_name_not_in_modules_dep(self):
        sound = dict(self.item()["sets"]["sound"], load=["snd_soc_a", "snd_soc_c"])
        with self.assertRaisesRegex(builder.BuildError, r"games\.modules\.sets\.sets\.sound: snd_soc_c is not in "
                                                        r"sets/modules\.tgz's modules\.dep"):
            self.tree(self.item({"sound": sound}))

    def test_load_module_tree_refuses_a_file_pinned_twice_with_two_hashes(self):
        sound = self.item()["sets"]["sound"]
        clash = {"sound": sound, "more": {"load": ["gpu_sched"], "why": "stand-in",
                                          "files": {"kernel/gpu/gpu-sched.ko": "0" * 64}}}
        with self.assertRaisesRegex(builder.BuildError, r"modules: kernel/gpu/gpu-sched\.ko is pinned twice for sets"):
            self.tree(self.item(clash))

    def test_a_set_file_with_another_hash_is_refused(self):
        sound = self.item()["sets"]["sound"]
        changed = dict(sound, files=dict(sound["files"], **{"kernel/sound/snd.ko": "0" * 64}))
        with self.assertRaisesRegex(builder.BuildError, r"modules: kernel/sound/snd\.ko is [0-9a-f]{12}, pinned 000000"):
            self.tree(self.item({"sound": changed}))


def fake_libc(versions):
    """A minimal AArch64 ELF with section headers and a version definition section (SHT_GNU_verdef)
    defining the given names, as libc.so.6 of glibc 2.34 and later is read (common.glibc_of_libc)."""
    strtab, offs = b"\0", []
    for name in versions:
        offs.append(len(strtab))
        strtab += name.encode() + b"\0"
    strtab += b"\0" * (-len(strtab) % 8)
    verdef = b""
    for i, off in enumerate(offs):
        last = i == len(offs) - 1
        verdef += struct.pack("<HHHHIII", 1, 0, i + 1, 1, 0, 20, 0 if last else 28) + struct.pack("<II", off, 0)
    verdef += b"\0" * (-len(verdef) % 8)
    str_at, def_at = 64, 64 + len(strtab)
    sh_at = def_at + len(verdef)
    shdrs = (bytes(64) + struct.pack("<IIQQQQIIQQ", 0, 3, 0, 0, str_at, len(strtab), 0, 0, 1, 0)
             + struct.pack("<IIQQQQIIQQ", 0, 0x6FFFFFFD, 2, 0, def_at, len(verdef), 1, len(offs), 8, 0))
    header = (b"\x7fELF" + bytes((2, 1, 1)) + bytes(9)
              + struct.pack("<HHIQQQIHHHHHH", 3, 183, 1, 0, 0, sh_at, 0, 64, 56, 0, 64, 3, 0))
    return header + strtab + verdef + shdrs


def fake_elf(needed=(), soname=None, machine=183, verneed=None, imports=(), extra=b"", hash_table=True):
    """A minimal AArch64 ELF with a dynamic section, for testing the resolver only.
    imports: undefined symbols, in a dynamic symbol table sized by DT_HASH (left out with
    hash_table=False). extra: bytes added at the end (a string the file holds)."""
    strings = b"\0"
    def add(text):
        nonlocal strings
        at = len(strings)
        strings += text.encode() + b"\0"
        return at
    dyn = [(1, add(n)) for n in needed]
    if soname:
        dyn.append((14, add(soname)))
    vn = b""
    base = 64 + 56 * 2
    str_at = base
    if verneed:
        file_off, ver_off = add(verneed[0]), add(verneed[1])
        vn = struct.pack("<HHIII", 1, 1, file_off, 16, 0) + struct.pack("<IHHII", 0, 0, 2, ver_off, 0)
    import_offs = [add(n) for n in imports]
    vn_at = str_at + len(strings)
    syms = b""
    if imports:
        syms = bytes(24) + b"".join(struct.pack("<IBBHQQ", off, 0x12, 0, 0, 0, 0) for off in import_offs)
        syms += struct.pack("<II", 1, len(imports) + 1) + bytes(4 * (len(imports) + 2))
    sym_at = vn_at + len(vn)
    dyn_at = sym_at + len(syms)
    dyn.append((5, str_at))
    if verneed:
        dyn += [(0x6ffffffe, vn_at), (0x6fffffff, 1)]
    if imports:
        dyn += [(6, sym_at), (11, 24)] + ([(4, sym_at + 24 * (len(imports) + 1))] if hash_table else [])
    dyn.append((0, 0))
    dynamic = b"".join(struct.pack("<qQ", t, v) for t, v in dyn)
    head = b"\x7fELF" + bytes([2, 1, 1]) + bytes(9)
    head += struct.pack("<HHIQQQIHHHHHH", 3, machine, 1, 0, 64, 0, 0, 64, 56, 2, 0, 0, 0)
    total = dyn_at + len(dynamic)
    load = struct.pack("<IIQQQQQQ", 1, 5, 0, 0, 0, total, total, 0x1000)
    dynph = struct.pack("<IIQQQQQQ", 2, 6, dyn_at, dyn_at, dyn_at, len(dynamic), len(dynamic), 8)
    return head + load + dynph + strings + vn + syms + dynamic + extra


class NameLookupAndTls(unittest.TestCase):
    """check_network_root on made-up roots, and the real pinned files it relies on. Why: image/common.py,
    NSS_HOST_FUNCTIONS."""

    USR = "usr/lib/aarch64-linux-gnu/"
    BUNDLE = common.pinned_file(ROOT, PINS["tls"]["ca_bundle"])  # the download cache's entry

    def root(self, files=None, links=None, glibc=("libc",), version="2.30", program=None):
        """A staging folder: libc and the modules named in glibc, a program, more files."""
        stage = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, stage)
        entries = {"frontend/app": program if program is not None else
                   fake_elf(["libc.so.6"], imports=("getaddrinfo",))}
        link_map = {}
        for stem in glibc:
            soname = "libc.so.6" if stem == "libc" else f"{stem}.so.2"
            entries[f"{self.USR}{stem}-{version}.so"] = fake_elf(soname=soname)
            link_map[self.USR + soname] = f"{stem}-{version}.so"
        link_map.update(links or {})
        entries.update(files or {})
        for rel, data in entries.items():
            os.makedirs(os.path.dirname(os.path.join(stage, rel)), exist_ok=True)
            with open(os.path.join(stage, rel), "wb") as fh:
                fh.write(data if isinstance(data, bytes) else data.encode())
        for rel, target in link_map.items():
            os.makedirs(os.path.dirname(os.path.join(stage, rel)), exist_ok=True)
            os.symlink(target, os.path.join(stage, rel))
        return common.StageRoot(stage)

    def full(self):
        return {"glibc": ("libc", "libnss_files", "libnss_dns", "libresolv"),
                "files": {"etc/nsswitch.conf": common.NSSWITCH_TEXT, "etc/hosts": common.HOSTS_TEXT,
                          "etc/passwd": "root:x:0:0:root:/run/user/0:/bin/sh\n", "etc/group": "root:x:0:\n"}}

    def problems(self, root):
        return common.check_network_root(root)[1]

    def test_the_shipped_bug_fails(self):
        # The shipped bug: a program that calls getaddrinfo, glibc's libc, nothing else.
        found = self.problems(self.root())
        for want in ("libnss_dns.so.2 is not on the root", "libnss_files.so.2 is not on the root",
                     "libresolv.so.2 is not on the root", "/etc/nsswitch.conf is missing", "/etc/hosts is missing"):
            self.assertTrue(any(want in p for p in found), (want, found))

    def test_every_lookup_function_counts(self):
        for name in common.NSS_HOST_FUNCTIONS + common.NSS_USER_FUNCTIONS:
            found = self.problems(self.root(program=fake_elf(["libc.so.6"], imports=(name,))))
            self.assertTrue(any("libnss_files.so.2 is not on the root" in p for p in found), name)

    def test_complete_root_passes(self):
        self.assertEqual(self.problems(self.root(**self.full())), [])

    def test_no_lookups_needs_nothing(self):
        self.assertEqual(self.problems(self.root(program=fake_elf(["libc.so.6"], imports=("printf",)))), [])
        self.assertEqual(self.problems(self.root(program=fake_elf())), [])

    def test_modules_from_another_glibc_fail(self):
        args = self.full()
        args["glibc"] = ("libc", "libnss_files", "libresolv")
        args["files"][self.USR + "libnss_dns-2.31.so"] = fake_elf(soname="libnss_dns.so.2")
        args["links"] = {self.USR + "libnss_dns.so.2": "libnss_dns-2.31.so"}
        self.assertTrue(any("not from libc's glibc 2.30" in p for p in self.problems(self.root(**args))))

    def test_nsswitch_without_dns_or_hosts_without_localhost_fail(self):
        args = self.full()
        args["files"]["etc/nsswitch.conf"] = "hosts: files\n"
        args["files"]["etc/hosts"] = "::1 localhost\n"
        found = self.problems(self.root(**args))
        self.assertTrue(any("needs files and dns" in p for p in found), found)
        self.assertTrue(any("no 127.0.0.1 localhost line" in p for p in found), found)

    def test_user_lookups_need_files_and_the_files(self):
        args = self.full()
        args["files"]["etc/nsswitch.conf"] = "passwd: compat\nhosts: files dns\n"
        del args["files"]["etc/group"]
        found = self.problems(self.root(program=fake_elf(["libc.so.6"], imports=("getpwuid", "getgrnam_r")), **args))
        self.assertTrue(any("passwd: ['compat'], needs files" in p for p in found), found)
        self.assertTrue(any("/etc/group is missing" in p for p in found), found)

    def test_unreadable_imports_fail_closed(self):
        program = fake_elf(["libc.so.6"], imports=("getaddrinfo",), hash_table=False)
        found = self.problems(self.root(program=program, **self.full()))
        self.assertTrue(any("imports can't be read" in p for p in found), found)

    def test_a_tls_client_on_a_networked_root_needs_the_bundle(self):
        program = fake_elf(["libc.so.6"], extra=b"/etc/ssl/certs/ca-certificates.crt\0")
        network = {"etc/resolv.conf": "/run/ppwifi/resolv.conf"}
        found = self.problems(self.root(program=program, links=network))
        self.assertTrue(any("ca-certificates.crt is missing" in p for p in found), found)
        # No network on the root: nothing could reach a server.
        self.assertEqual(self.problems(self.root(program=program)), [])
        with open(self.BUNDLE, "rb") as fh:
            good = fh.read()
        self.assertEqual(self.problems(self.root(program=program, files={common.CA_BUNDLE: good}, links=network)), [])

    def test_bad_bundles_fail(self):
        with open(self.BUNDLE, "rb") as fh:
            good = fh.read()
        one = good[good.index(common.PEM_BEGIN):good.index(common.PEM_END) + len(common.PEM_END)] + b"\n"
        cases = {"truncated": good[:good.rindex(common.PEM_END) - 10], "too few": one * 3, "too many": one * 450,
                 "marker inside a line": good + b"x " + common.PEM_BEGIN + b"\n",
                 "bad base64": good.replace(b"MII", b"M!I", 1), "empty": b""}
        for name, data in cases.items():
            found = self.problems(self.root(program=fake_elf(), files={common.CA_BUNDLE: data}))
            self.assertTrue(found, name)

    def test_the_pinned_bundle(self):
        spec = PINS["tls"]["ca_bundle"]
        self.assertNotIn("path", spec, "the pinned download, from the download cache")
        with open(common.pinned_file(ROOT, spec), "rb") as fh:
            data = fh.read()
        self.assertEqual(hashlib.sha256(data).hexdigest(), spec["sha256"])
        count = common.parse_ca_bundle(data)
        self.assertEqual(count, spec["certificates"])
        low, high = common.CA_BUNDLE_COUNT
        self.assertTrue(low <= count <= high < 500, "RetroArch's BearSSL holds at most 500 roots")

    def libc_root(self, version, with_files=True):
        """A root whose libc.so.6 is a real file (glibc 2.34 and later name it so) defining GLIBC_2.17
        up to version, and a program that looks a host name up."""
        files = {self.USR + "libc.so.6": fake_libc(("GLIBC_2.17", f"GLIBC_{version}"))}
        if with_files:
            files.update(self.full()["files"])
        return self.root(files=files, glibc=())

    def test_glibc_234_and_later_needs_no_modules(self):
        report, problems = common.check_network_root(self.libc_root("2.41"))
        self.assertEqual(problems, [])
        self.assertIn("built_in", report["nss_modules"])
        # The rest of the check stands: nsswitch.conf and hosts are still needed.
        found = self.problems(self.libc_root("2.41", with_files=False))
        self.assertTrue(any("/etc/nsswitch.conf is missing" in p for p in found), found)
        self.assertFalse(any(p.startswith(common.NSS_HOST_MODULES) for p in found), found)

    def test_glibc_before_234_still_needs_its_modules(self):
        found = self.problems(self.libc_root("2.33"))
        self.assertTrue(any(p.startswith("libnss_dns.so.2") for p in found), found)

    def test_the_roots_glibc_comes_from_its_libc(self):
        self.assertEqual(common.glibc_of_libc("usr/lib/x/libc-2.30.so", b""), (2, 30))
        self.assertEqual(common.glibc_of_libc("libc.so.6", fake_libc(("GLIBC_2.17", "GLIBC_2.41", "GLIBC_PRIVATE"))),
                         (2, 41))
        self.assertIsNone(common.glibc_of_libc("libc.so.6", fake_elf(soname="libc.so.6")))

    def test_builder_writes_both_files_only_when_needed(self):
        stage = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, stage)
        os.makedirs(os.path.join(stage, "etc"))
        self.assertIsNone(common.stage_name_lookup(stage, {"hosts": {}, "users": {}}))
        self.assertEqual(os.listdir(os.path.join(stage, "etc")), [])
        common.stage_name_lookup(stage, {"hosts": {"/a": ["getaddrinfo"]}, "users": {}})
        with open(os.path.join(stage, common.NSSWITCH_CONF)) as fh:
            services = common.nsswitch_services(fh.read())
        self.assertEqual(services["hosts"], ["files", "dns"])
        self.assertTrue(all(v == ["files"] for k, v in services.items() if k != "hosts"), services)
        with self.assertRaisesRegex(builder.BuildError, "already on the root"):
            common.stage_name_lookup(stage, {"hosts": {"/a": ["getaddrinfo"]}, "users": {}})


class BusyBox(ImageCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.blob = cls.fs.read(cls.tree["/bin/busybox"])

    def test_hash_is_pinned(self):
        self.assertEqual(hashlib.sha256(self.blob).hexdigest(), PINS["busybox"]["binary_sha256"])

    def test_static_aarch64(self):
        elf = common.inspect_elf(self.blob)
        self.assertEqual(elf["machine"], "AArch64")
        self.assertTrue(elf["static"])
        self.assertEqual(elf["minimum_kernel"], "3.7.0")

    def test_elf_checks_reject_other_binaries(self):
        with self.assertRaises(builder.BuildError):
            common.inspect_elf(b"#!/bin/sh\n")
        wrong = bytearray(self.blob[:4096])
        wrong[18:20] = struct.pack("<H", 62)
        with self.assertRaises(builder.BuildError):
            common.inspect_elf(bytes(wrong))

    def test_required_applets_exist(self):
        applets = common.read_applets(self.blob)
        self.assertGreater(len(applets), 200)
        for applet in common.REQUIRED_APPLETS:
            self.assertIn(applet, applets)

    def test_symlinks_exist_for_required_applets(self):
        for applet in common.REQUIRED_APPLETS:
            if applet in common.APPLETS_WITHOUT_SYMLINK:
                continue
            self.assertIn(f"/bin/{applet}", self.tree, applet)

    def test_scripts_use_only_listed_commands(self):
        builtins = set("""
            . : [ break case cd continue do done echo elif else esac eval exec exit export fi
            for if in local printf read return set shift test then trap unset wait while
            true false kill umask command
        """.split())
        unknown = {}
        scripts = [os.path.join(SYSTEM, "init"), os.path.join(SYSTEM, "sbin", "poweroff")]
        base = os.path.join(SYSTEM, "lib", "paperplane")
        scripts += [os.path.join(base, n) for n in os.listdir(base) if n != ".DS_Store"]
        # The V4's hooks: /lib/paperplane/device-hooks.sh on its root.
        scripts.append(os.path.join(DEVICE, common.DEVICE_HOOKS_NAME))

        functions = set()
        for path in scripts:
            with open(path) as fh:
                functions.update(re.findall(r"^\s*([A-Za-z_]\w*)\(\)\s*\{", fh.read(), re.M))

        # Not an applet: boot-record.sh runs it only where a device names a mixer (PP_RECORD_MIXER) and has amixer.
        allowed = builtins | functions | set(common.REQUIRED_APPLETS) | {"amixer"}
        # The RG SP's own test-only files are system/'s, and the V4 never sources or runs them. Their extra applets are
        # the RG SP builder's EXTRA_APPLETS (sequence.sh: cmp, wc; sleep-record.sh: devmem, only with a device's stub
        # addresses).
        rgsp_only = {"sequence.sh": {"cmp", "wc"}, "sleep-record.sh": {"devmem"}}
        for path in scripts:
            for word in command_words(path):
                if word not in allowed and word not in rgsp_only.get(os.path.basename(path), ()):
                    unknown.setdefault(word, os.path.basename(path))
        self.assertEqual(unknown, {})


def command_words(path):
    """Very small scan for words in command position. Errs towards reporting."""
    with open(path) as fh:
        text = fh.read()
    # Continuation lines, comments, and quoted text.
    text = text.replace("\\\n", " ")
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        lines.append(line)
    text = "\n".join(lines)
    text = re.sub(r"'[^']*'", "''", text)
    text = re.sub(r'"(?:[^"\\]|\\.)*"', '""', text)
    text = re.sub(r"\$\(\(.*?\)\)", "0", text)      # arithmetic
    text = re.sub(r"\$\{[^}]*\}", "", text)          # expansions
    text = re.sub(r"^\s*[^\s()]+\)", "", text, flags=re.M)  # case patterns
    text = re.sub(r"\bin\s+[^\s()]+\)", "in ", text)            # case WORD in PATTERN) on one line
    text = re.sub(r";;\s*[^\s()]+\)", ";;", text)                # ... ;; PATTERN) on the same line
    words = set()
    for raw in re.split(r"\n|;;|;|\|\||&&|\||&|\(|\)|\{|\}|\bthen\b|\bdo\b|\belse\b|\bif\b|\bwhile\b|\belif\b|!", text):
        piece = raw.strip()
        if not piece:
            continue
        tokens = piece.split()
        # Skip VAR=value prefixes, and case patterns ending in ')' were split above.
        while tokens and re.match(r"^[A-Za-z_]\w*=", tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue
        word = tokens[0]
        if re.match(r"^[A-Za-z_][\w.-]*$", word):
            words.add(word)
    return words


class UBootTreeEdits(unittest.TestCase):
    """The device folder's DTB edits (u_boot_dtb). No image needed."""

    def default_dtb(self):
        with open(os.path.join(DEVICE, builder.dtb_name(PINS)), "rb") as fh:
            return fh.read()

    def spec(self):
        """The V4's u_boot_dtb (devices/a10mini-v4/device.json)."""
        return copy.deepcopy(scratch_data.data("a10mini-v4")[builder.DTB_SPEC_KEY])

    # The DTBs this one replaced.
    PREVIOUS_SHA256 = "7cea18b9c2b24cfa0dcb593a8bf1fc0a4608e7791d0101f5114a3d53f7713fa1"
    BEFORE_THAT_SHA256 = "707c3a0aa047ab51168c8e4ee2679fc9a6edb5dca52dbb7d3ae7902452a70a69"

    def test_spec_reproduces_the_tested_dtb(self):
        spec = self.spec()
        self.assertIn("device.json", PINS["device"]["files"])
        out, got = builder.make_boot_dtb(DEVICE, PINS, self.default_dtb())
        self.assertEqual(hashlib.sha256(out).hexdigest(), LOADED_DTB_SHA256)
        self.assertEqual(got["output"]["file"], "rk3326-a10mini-v4-60hz-30m.dtb")
        # The panel waits are the pw2 variant: edits 1-3.
        panel = [e["property"] for e in spec["edits"][1:4]]
        self.assertEqual(panel, ["init-delay-ms", "panel-init-sequence", "enable-delay-ms"])
        props = dict(builder.fdt_nodes(out))[self.PANEL]
        waits = {k: builder.fdt_u32(out, props, k, self.PANEL)
                 for k in ("prepare-delay-ms", "reset-delay-ms", "init-delay-ms", "enable-delay-ms")}
        self.assertEqual(waits, {"prepare-delay-ms": 10, "reset-delay-ms": 10, "init-delay-ms": 20,
                                 "enable-delay-ms": 17})
        self.assertEqual(self.panel_sequence(out)[-8:], bytes.fromhex("05780111050a0129"))
        self.assertEqual(self.panel_sequence(out)[:-8], self.panel_sequence(self.default_dtb())[:-8])
        # Without the panel edits it is the Lexar-fix DTB images carried before them,
        # and without the SD edits too, the 59.98 Hz DTB before that.
        edits = spec["edits"]
        spec["edits"] = edits[:1] + edits[4:]
        self.assertEqual(hashlib.sha256(builder.apply_dtb_edits(self.default_dtb(), spec)).hexdigest(),
                         self.PREVIOUS_SHA256)
        spec["edits"] = edits[:1]
        self.assertEqual(hashlib.sha256(builder.apply_dtb_edits(self.default_dtb(), spec)).hexdigest(),
                         self.BEFORE_THAT_SHA256)

    def delete_edit(self, prop, old, node="/dwmmc@ff380000"):
        return {"node": node, "property": prop, "type": "delete", "old": old}

    def test_delete_edits_equal_fdtput_d(self):
        fdtput = shutil.which("fdtput")
        if not fdtput:
            self.skipTest("fdtput not installed")
        # One property of each shape: empty, one cell, four cells (reg), from two nodes.
        edits = [self.delete_edit("sd-uhs-sdr50", []), self.delete_edit("vqmmc-supply", [74]),
                 self.delete_edit("reg", [0, 0xFF370000, 0, 0x4000], "/dwmmc@ff370000")]
        out = builder.apply_dtb_edits(self.default_dtb(), {"edits": edits})
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.dtb")
            with open(path, "wb") as fh:
                fh.write(self.default_dtb())
            for e in edits:
                subprocess.run([fdtput, "-d", path, e["node"], e["property"]], check=True)
            with open(path, "rb") as fh:
                self.assertEqual(out, fh.read())
        self.assertEqual(len(self.default_dtb()) - len(out), 12 + 16 + 28)
        nodes = dict(builder.fdt_nodes(out))
        self.assertNotIn("vqmmc-supply", nodes["/dwmmc@ff380000"])
        self.assertIn("vqmmc-supply", nodes["/dwmmc@ff370000"])
        self.assertNotIn("reg", nodes["/dwmmc@ff370000"])
        builder.fdt_packed_layout(out)

    def test_delete_edits_refuse_what_they_do_not_expect(self):
        dtb = self.default_dtb()
        cases = [
            ([self.delete_edit("vqmmc-supply", [75])], r"vqmmc-supply is \[74\], expected \[75\]"),
            ([self.delete_edit("sd-uhs-sdr12", [0])], r"sd-uhs-sdr12 is \[\], expected \[0\]"),
            ([self.delete_edit("nope", [])], "no nope"),
            ([self.delete_edit("status", [])], "status is 5 bytes, not whole cells"),
            ([self.delete_edit("vqmmc-supply", 74)], "list of u32 cells"),
            ([self.delete_edit("sd-uhs-sdr12", [True])], "list of u32 cells"),
            ([dict(self.delete_edit("vqmmc-supply", [74]), new=0)], "a delete has no new value"),
            ([self.delete_edit("sd-uhs-sdr12", [])] * 2, "edited twice"),
            ([dict(self.delete_edit("vqmmc-supply", [74]),
                   old_phandle_of="/i2c@ff180000/pmic@20/regulators/LDO_REG6")], "not the phandle of"),
            ([dict(self.delete_edit("vqmmc-supply", [74]), old_phandle_of="/nope")], "no node /nope"),
        ]
        for edits, message in cases:
            with self.subTest(message):
                with self.assertRaisesRegex(builder.BuildError, message):
                    builder.apply_dtb_edits(dtb, {"edits": edits})
        # A u32 write and a delete of the same property.
        spec = self.spec()
        spec["edits"].append(self.delete_edit("regulator-max-microvolt", [1800000],
                                              "/i2c@ff180000/pmic@20/regulators/LDO_REG5"))
        with self.assertRaisesRegex(builder.BuildError, "edited twice"):
            builder.apply_dtb_edits(dtb, spec)

    def test_delete_needs_a_packed_blob(self):
        dtb = bytearray(self.default_dtb() + bytes(64))  # free space at the end, as dtc -p leaves
        struct.pack_into(">I", dtb, 4, len(dtb))
        edits = [self.delete_edit("sd-uhs-sdr12", [])]
        with self.assertRaisesRegex(builder.BuildError, "not packed"):
            builder.apply_dtb_edits(bytes(dtb), {"edits": edits})
        # u32 writes don't move anything, so they don't care.
        spec = self.spec()
        spec["edits"] = spec["edits"][:2]
        self.assertEqual(len(builder.apply_dtb_edits(bytes(dtb), spec)), len(dtb))
        with self.assertRaisesRegex(builder.BuildError, "not a packed v17 blob"):
            builder.apply_dtb_edits(self.default_dtb() + bytes(4), {"edits": edits})

    PANEL = "/dsi@ff450000/panel@0"

    def panel_sequence(self, blob):
        props = dict(builder.fdt_nodes(blob))[self.PANEL]
        offset, length = props["panel-init-sequence"]
        return blob[offset:offset + length]

    def bytes_edit(self, old, new, prop="panel-init-sequence"):
        return {"node": self.PANEL, "property": prop, "type": "bytes", "old": old, "new": new}

    def test_bytes_edit_equals_fdtput_bx(self):
        fdtput = shutil.which("fdtput")
        if not fdtput:
            self.skipTest("fdtput not installed")
        dtb = self.default_dtb()
        old = self.panel_sequence(dtb)
        self.assertEqual(len(old), 130)
        self.assertEqual(old[-8:], bytes.fromhex("0578011105780129"))
        new = old[:-3] + b"\x14\x01\x29"  # display on: 120 -> 20 ms
        out = builder.apply_dtb_edits(dtb, {"edits": [self.bytes_edit(old.hex(" "), new.hex())]})
        self.assertEqual(len(out), len(dtb))
        self.assertEqual(self.panel_sequence(out), new)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.dtb")
            with open(path, "wb") as fh:
                fh.write(dtb)
            subprocess.run([fdtput, "-t", "bx", path, self.PANEL, "panel-init-sequence"]
                           + [f"{b:02x}" for b in new], check=True)
            with open(path, "rb") as fh:
                self.assertEqual(out, fh.read())
        # A bytes edit and a u32 edit of other properties in one list.
        spec = {"edits": [self.bytes_edit(old.hex(), new.hex()),
                          {"node": self.PANEL, "property": "init-delay-ms", "type": "u32",
                           "old": 80, "new": 20}]}
        out = builder.apply_dtb_edits(dtb, spec)
        self.assertEqual(builder.fdt_u32(out, dict(builder.fdt_nodes(out))[self.PANEL], "init-delay-ms"), 20)

    def test_bytes_edit_refuses_what_it_does_not_expect(self):
        dtb = self.default_dtb()
        old = self.panel_sequence(dtb)
        wrong = bytearray(old)
        wrong[-3] = 0x77
        cases = [
            ([self.bytes_edit(bytes(wrong).hex(), old.hex())], "not the expected 130 bytes"),
            ([self.bytes_edit(old[:-1].hex(), old[:-1].hex())], r"not the expected 129 bytes \(found 130\)"),
            ([self.bytes_edit(old.hex(), old[:-1].hex())], "new is 129 bytes, old 130"),
            ([self.bytes_edit(old.hex(), old.hex() + "00")], "new is 131 bytes, old 130"),
            ([self.bytes_edit(old.hex(), "zz")], "new is not a string of hex byte pairs"),
            ([self.bytes_edit(old.hex()[:-1], old.hex())], "old is not a string of hex byte pairs"),
            ([self.bytes_edit(list(old), old.hex())], "old is not a string of hex byte pairs"),
            ([self.bytes_edit(old.hex(), "")], "new is not a string of hex byte pairs"),
            ([self.bytes_edit("00", "01", "nope")], "no nope"),
            ([self.bytes_edit(old.hex(), old.hex())] * 2, "edited twice"),
        ]
        for edits, message in cases:
            with self.subTest(message):
                with self.assertRaisesRegex(builder.BuildError, message):
                    builder.apply_dtb_edits(dtb, {"edits": edits})

    def test_edits_refuse_an_unexpected_old_value_or_missing_node(self):
        spec = self.spec()
        spec["edits"][0]["old"] = 21
        with self.assertRaisesRegex(builder.BuildError, "vback-porch is 20, expected 21"):
            builder.apply_dtb_edits(self.default_dtb(), spec)
        spec = self.spec()
        spec["unchanged"][0]["value"] = 29169600
        with self.assertRaisesRegex(builder.BuildError, "clock-frequency is 30000000"):
            builder.apply_dtb_edits(self.default_dtb(), spec)
        spec = self.spec()
        spec["edits"][0]["node"] = "/nope"
        with self.assertRaisesRegex(builder.BuildError, "no node /nope"):
            builder.apply_dtb_edits(self.default_dtb(), spec)
        spec = self.spec()
        spec["edits"][0]["type"] = "string"
        with self.assertRaisesRegex(builder.BuildError, "only u32"):
            builder.apply_dtb_edits(self.default_dtb(), spec)

    def test_make_boot_dtb_checks_both_hashes(self):
        tmp = scratch_data.scratch_device(self, "a10mini-v4", device_changes={"u_boot_dtb.output.sha256": "0" * 64})
        with self.assertRaisesRegex(builder.BuildError, "edited DTB hash"):
            builder.make_boot_dtb(tmp, PINS, self.default_dtb())
        with self.assertRaisesRegex(builder.BuildError, "input hash"):
            builder.make_boot_dtb(tmp, PINS, self.default_dtb()[:-1] + b"\x01")


class Safety(unittest.TestCase):
    def test_refuses_devices_and_special_paths(self):
        for bad in ("/dev/null", "/dev/disk4", "/dev/rdisk4", "/Volumes/BOOT/x.img", "/dev"):
            with self.assertRaises(builder.BuildError, msg=bad):
                common.check_output_file(bad)

    def test_refuses_fifo_and_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "fifo")
            os.mkfifo(fifo)
            with self.assertRaises(builder.BuildError):
                common.check_output_file(fifo)
            with self.assertRaises(builder.BuildError):
                common.check_output_file(tmp)

    def test_refuses_symlink_to_a_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = os.path.join(tmp, "link.img")
            os.symlink("/dev/null", link)
            with self.assertRaises(builder.BuildError):
                common.check_output_file(link)

    def test_accepts_regular_and_new_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "new.img")
            common.check_output_file(path)
            with open(path, "w"):
                pass
            common.check_output_file(path)

    def test_frontend_directory_must_hold_the_slots_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(builder.BuildError, "no frontend.json"):
                common.load_frontend(tmp)
            with open(os.path.join(tmp, "frontend.json"), "w") as fh:
                json.dump({"name": "Bad/Name"}, fh)
            with self.assertRaisesRegex(builder.BuildError, "bad name"):
                common.load_frontend(tmp)
            with open(os.path.join(tmp, "frontend.json"), "w") as fh:
                json.dump({"name": "demo"}, fh)
            with self.assertRaisesRegex(builder.BuildError, "start.sh"):
                common.load_frontend(tmp)

    def test_mbr_helper(self):
        mbr = common.build_mbr(0x12345678, LAYOUT)
        self.assertEqual(len(mbr), 512)
        self.assertEqual(mbr[:440], common.MBR_MARKER.ljust(440, b"\0"))
        self.assertEqual(mbr[:10] + mbr[148:158], b"PaperPlane" * 2)
        self.assertEqual(mbr[510:512], b"\x55\xaa")

    def refuses(self, change, message, device_change=None):
        """Runs a build with one pin changed (copies of the two pins parts under a scratch root whose other paths lead
        to this repository's; each read with its lock, written whole, its lock emptied), in a folder that must stay
        without output. device_change: also a change to the V4's device.json (its copy)."""
        original, manifest = builder.REPO_ROOT, builder.MANIFEST
        with tempfile.TemporaryDirectory() as tmp:
            parts = {}
            device_rel = f"{PINS['device']['path']}/{common.DEVICE_FACTS_NAME}"
            for rel in (builder.MANIFEST, PINS[common.CHIP_KEY]) + ((device_rel,) if device_change else ()):
                parts[rel] = locks.read(ROOT, rel)
            change(parts[builder.MANIFEST], parts[PINS[common.CHIP_KEY]])
            if device_change:
                device_change(parts[device_rel])
            # Each part is written whole (read with its lock): its lock in the scratch root locks nothing.
            for rel in (builder.MANIFEST, PINS[common.CHIP_KEY]):
                parts[locks.lock_path(rel)] = {"format": 1, "of": rel, "locked": {}}

            def mirror(src, dst, own):
                # dst: a real folder; each entry of src a link, but the folders that lead to an own file (real
                # folders, recursively) and the own files (written below): never a link a write could go through.
                os.makedirs(dst, exist_ok=True)
                for name in os.listdir(src):
                    if src == ROOT and name in (".git", "dist"):
                        continue
                    below = [r.split("/", 1)[1] for r in own if r.split("/", 1)[0] == name and "/" in r]
                    if below:
                        mirror(os.path.join(src, name), os.path.join(dst, name), below)
                    elif name not in own:
                        os.symlink(os.path.join(src, name), os.path.join(dst, name))

            mirror(ROOT, tmp, list(parts))
            if device_change:
                # The device folder's other files as copies: the builder refuses a linked hooks.sh.
                folder = os.path.join(tmp, PINS["device"]["path"])
                for name in os.listdir(folder):
                    if os.path.islink(os.path.join(folder, name)):
                        os.unlink(os.path.join(folder, name))
                        copy_from = os.path.join(ROOT, PINS["device"]["path"], name)
                        (shutil.copytree if os.path.isdir(copy_from) else shutil.copyfile)(
                            copy_from, os.path.join(folder, name))
            for rel, part in parts.items():
                with open(os.path.join(tmp, rel), "w") as fh:
                    json.dump(part, fh)
            builder.REPO_ROOT = tmp
            try:
                with self.assertRaisesRegex(builder.BuildError, message):
                    builder.build(os.path.join(tmp, "dist"), os.path.join(tmp, "build"))
            finally:
                builder.REPO_ROOT, builder.MANIFEST = original, manifest
            self.assertFalse(os.path.exists(os.path.join(tmp, "dist")))

    def test_build_refuses_a_boot_file_named_as_a_builder_file(self):
        # A data boot_files entry never replaces a file the builder writes on BOOT (U-Boot's tree here, in other
        # capitals: FAT has no case).
        for name in ("RK3326-A10MINI-V4-60HZ-30M.DTB", "rk3326-pp-a10mini-v4-g7.dtb", "sdtune.bin"):
            with self.subTest(name=name):
                self.refuses(lambda dev, chip: None, f"boot_files: {re.escape(name)} is a file the builder writes",
                             device_change=lambda record: record["boot_files"].update({name: "x\n"}))

    def test_build_refuses_an_unnamed_device_file(self):
        self.refuses(lambda dev, chip: dev["device"]["files"].remove("hooks.sh"), r"hooks\.sh is not named")

    def test_build_refuses_a_changed_kernel(self):
        self.refuses(lambda dev, chip: chip["kernel"]["pins"].update({"g7/Image": "0" * 64}), "g7/Image: hash")

    def test_build_refuses_a_changed_tree(self):
        self.refuses(lambda dev, chip: dev["kernel"]["pins"].update({dev["kernel"]["tree"]: "0" * 64}),
                     "a10mini-v4-g7.dtb: hash")

    def test_build_refuses_a_missing_dtb(self):
        # U-Boot's input tree is in git, read by its path (no pinned hash; the build id has its hash).
        self.refuses(lambda dev, chip: dev["dtb"].update({"path": "devices/a10mini-v4/missing-linux.dtb"}),
                     r"missing-linux\.dtb: no such file")

    def test_build_refuses_a_changed_bootloader(self):
        self.refuses(lambda dev, chip: chip["loader"].update({"range_sha256": "0" * 64}), "bootloader sectors")
        # The variant the V4 record names: its own range hash is the one checked.
        self.refuses(lambda dev, chip: chip["u_boot"]["variants"]["D"].update({"loader_range_sha256": "0" * 64}),
                     "bootloader sectors")

    def test_build_refuses_a_slot_that_is_not_the_recorded_u_boot(self):
        # The record says D; the manifest's D entry now points at another pinned file (with that range's hash).
        other = "prebuilt/bootloader/idbloader.img"
        loader = bytearray(builder.assemble_loader(ROOT, PINS["loader"]))
        with open(os.path.join(ROOT, other), "rb") as fh:
            data = fh.read()
        at, size = (builder.UBOOT_SLOT_SECTOR - 64) * SECTOR, builder.UBOOT_SLOT_SECTORS * SECTOR
        loader[at:at + size] = data + bytes(size - len(data))
        found = hashlib.sha256(bytes(loader[at:at + size])).hexdigest()

        def swap(dev, chip):
            # The default piece's range hash is D's, checked first: both name the other file's range.
            d = chip["u_boot"]["variants"]["D"]
            d.pop("package")
            d.pop("output")
            d.update(path=other, loader_range_sha256=hashlib.sha256(loader).hexdigest())
            chip["loader"]["range_sha256"] = hashlib.sha256(loader).hexdigest()
        self.refuses(swap, f"U-Boot slot holds {found}")

    def test_build_refuses_a_key_of_the_chip_in_the_device_part(self):
        self.refuses(lambda dev, chip: dev.update({"busybox": chip["busybox"]}), "busybox: not a key of a device part")

    def test_boot_ini_text_refuses_unexpected_input(self):
        with self.assertRaises(builder.BuildError):
            builder.boot_ini_text("x", "u.dtb", "k.dtb", kernel="gzip")
        with self.assertRaises(builder.BuildError):
            builder.boot_ini_text("x", "u.dtb", "k.dtb", kernel="lz4")


class BootExtra(unittest.TestCase):
    """--boot-extra: test files for BOOT, each with its hash, never replacing the image's own."""

    MAGIC = builder.BOOT_INI_MAGIC + "\n"
    RESERVED = {"Image", "boot.ini", "rk3326-a10mini-v4-60hz-30m.dtb", "rk3326-pp-a10mini-v4-g7.dtb", ".console"}

    def make(self, tmp, files, **spec):
        listing = []
        for name, data in files.items():
            source = name.replace("/", "__")
            with open(os.path.join(tmp, source), "wb") as fh:
                fh.write(data)
            listing.append({"name": name, "source": source, "sha256": hashlib.sha256(data).hexdigest()})
        spec = dict({"format": 1, "label": "sdtest", "files": listing}, **spec)
        with open(os.path.join(tmp, testkit.BOOT_EXTRA_SPEC), "w") as fh:
            json.dump(spec, fh)
        return spec

    def test_accepts_listed_files_with_one_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make(tmp, {"logs/SLOT.BIN": b"\0" * 512, "boot.ini.test": self.MAGIC.encode()})
            extra = testkit.load_boot_extra(tmp, self.RESERVED)
            self.assertEqual([name for _full, name, _sha in extra["files"]], ["logs/SLOT.BIN", "boot.ini.test"])
            self.assertEqual(extra["dirs"], ["logs"])

    def test_refuses_a_wrong_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.make(tmp, {"a.bin": b"x"})
            spec["files"][0]["sha256"] = "0" * 64
            with open(os.path.join(tmp, testkit.BOOT_EXTRA_SPEC), "w") as fh:
                json.dump(spec, fh)
            with self.assertRaisesRegex(builder.BuildError, "hash"):
                testkit.load_boot_extra(tmp, self.RESERVED)

    def test_never_replaces_an_image_file_whatever_the_case(self):
        for name in ("image", "BOOT.INI", "rk3326-A10MINI-v4-60hz-30m.dtb", "RK3326-pp-a10mini-v4-g7.dtb"):
            with tempfile.TemporaryDirectory() as tmp:
                self.make(tmp, {name: b"x"})
                with self.assertRaisesRegex(builder.BuildError, "already on BOOT", msg=name):
                    testkit.load_boot_extra(tmp, self.RESERVED)

    def test_refuses_bad_names_and_sources_outside(self):
        for name in ("../x", "a/b/c", "/x", "a b", ""):
            with tempfile.TemporaryDirectory() as tmp:
                self.make(tmp, {"ok.bin": b"x"})
                with open(os.path.join(tmp, testkit.BOOT_EXTRA_SPEC)) as fh:
                    spec = json.load(fh)
                spec["files"][0]["name"] = name
                with open(os.path.join(tmp, testkit.BOOT_EXTRA_SPEC), "w") as fh:
                    json.dump(spec, fh)
                with self.assertRaisesRegex(builder.BuildError, "bad name", msg=name):
                    testkit.load_boot_extra(tmp, self.RESERVED)
        with tempfile.TemporaryDirectory() as tmp:
            outside = os.path.join(tmp, "outside.bin")
            with open(outside, "wb") as fh:
                fh.write(b"x")
            inner = os.path.join(tmp, "extra")
            os.mkdir(inner)
            with open(os.path.join(inner, testkit.BOOT_EXTRA_SPEC), "w") as fh:
                json.dump({"format": 1, "label": "t", "files": [
                    {"name": "x.bin", "source": "../outside.bin", "sha256": hashlib.sha256(b"x").hexdigest()}]}, fh)
            with self.assertRaisesRegex(builder.BuildError, "not a file in"):
                testkit.load_boot_extra(inner, self.RESERVED)

    def test_no_kit_replaces_the_builders_boot_ini(self):
        """Round "7.2 root": one boot.ini, the builder's; the kits' boot_ini (and boot.ini.normal) are gone."""
        for key, value in (("boot_ini", "boot.ini.test"), ("system_default", True)):
            with tempfile.TemporaryDirectory() as tmp:
                self.make(tmp, {"boot.ini.test": b"x"}, **{key: value})
                with self.assertRaisesRegex(builder.BuildError, "the image has one boot.ini"):
                    testkit.load_boot_extra(tmp, self.RESERVED)

    def test_every_boot_script_loads_only_files_on_boot(self):
        good = (self.MAGIC + "load mmc 1:1 ${loadaddr} Image\nload mmc 1:1 ${x} LOGS/Slot.bin\n").encode()
        files = {"boot.ini": good, "Image": b"", "logs/SLOT.BIN": b"", "notes.txt": b"load mmc 1:1 a missing\n"}
        self.assertEqual(builder.check_boot_scripts(files), ["boot.ini"])
        for name, text in (("boot.ini.test", self.MAGIC + "load mmc 1:1 ${a} missing.dtb\n"),
                           ("boot.ini.test", "no magic\n"),
                           ("boot.ini.test", self.MAGIC + "setenv x " + "y" * 1100 + "\n")):
            with self.assertRaises(builder.BuildError, msg=text[:40]):
                builder.check_boot_scripts(dict(files, **{name: text.encode()}))

    def test_build_puts_the_files_on_boot_beside_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            extra = os.path.join(tmp, "extra")
            os.mkdir(extra)
            test_ini = (self.MAGIC + "load mmc 1:1 ${dtb_loadaddr} rk3326-a10mini-v4-60hz-30m.dtb\n"
                        "load mmc 1:1 ${loadaddr} Image\nbooti ${loadaddr} - ${dtb_loadaddr}\n").encode()
            self.make(extra, {"boot.ini.test": test_ini, "logs/SLOT.BIN": b"\0" * 4096}, status="test status")
            manifest = builder.build(os.path.join(tmp, "dist"), os.path.join(tmp, "build"), boot_extra_dir=extra)
            self.assertIn("-base-test-sdtest-p1-", manifest["image"])
            self.assertTrue(manifest["testlog"]["test_image"])
            self.assertIn(" pp_testlog=1", manifest["bootargs"])
            path = os.path.join(tmp, "dist", manifest["image"])
            img = inspector.Image(path)
            with open(path, "rb") as fh:
                fh.seek(LAYOUT.p1_start * SECTOR)
                bpb = inspector.parse_bpb(fh.read(SECTOR))
            reader = inspector.FatReader(img, LAYOUT.p1_start * SECTOR, bpb, [])
            got = {e["path"].lstrip("/").lower(): b"".join(reader.read_file(e["first_cluster"], e["size"]))
                   for e in reader.walk() if not e["dir"]}
            self.assertEqual(got["boot.ini.test"], test_ini)
            self.assertEqual(hashlib.sha256(got["boot.ini"]).hexdigest(), manifest["generated_boot_ini_sha256"])
            self.assertEqual(got["logs/slot.bin"], b"\0" * 4096)
            self.assertNotIn("boot.ini.normal", got)


class TestBoots(unittest.TestCase):
    """A test image has pp_testlog=1 last in boot.ini; a plain image has no test word on BOOT, and the builder
    refuses one. The root is the same either way."""

    MAGIC = builder.BOOT_INI_MAGIC + "\n"

    def test_defaults_per_kind_and_the_option(self):
        self.assertEqual(testkit.choose_testlog(None, None, False)[0], True, "the text menu image")
        self.assertEqual(testkit.choose_testlog(None, {"name": "demo"}, False)[0], False, "a frontend image")
        self.assertEqual(testkit.choose_testlog(None, {"name": "demo"}, True)[0], True, "a --boot-extra kit")
        self.assertEqual(testkit.choose_testlog("off", None, True), (False, "--testlog"))
        self.assertEqual(testkit.choose_testlog("on", {"name": "demo"}, False), (True, "--testlog"))
        with self.assertRaisesRegex(builder.BuildError, "--testlog"):
            testkit.choose_testlog("yes", None, False)

    def test_the_word_comes_last_and_only_in_a_test_image(self):
        plain = builder.compose_bootargs("demo", ["log_buf_len=1M"], False)
        self.assertEqual(plain, f"{builder.BOOTARGS} frontend=demo log_buf_len=1M")
        self.assertEqual(builder.compose_bootargs("demo", ["log_buf_len=1M"], True), plain + " pp_testlog=1")
        self.assertEqual(builder.TESTLOG_WORD, "pp_testlog=1")

    def test_test_words_are_found_wherever_they_are(self):
        text = (self.MAGIC + 'setenv bootargs "root=/dev/mmcblk0p2 pp_sdpw=1 pp_testlog=1"\n'
                'setenv bootargs "${bootargs} pp_hwtest=1 pp_lz=${pp_lz} pp_sleeploop_gap=900"\n'
                "# pp_sleeploop=5 in a comment counts too\nsetenv x xpp_testlog=1\n")
        self.assertEqual(testkit.find_test_words(text, builder.TEST_WORD_NAMES),
                         ["pp_testlog=1", "pp_hwtest=1", "pp_sleeploop_gap=900", "pp_sleeploop=5"])
        # pp_sdpw is a kernel word, not a test word (manifest/test-words.json).
        self.assertNotIn("pp_sdpw", builder.TEST_WORD_NAMES)
        for name in ("pp_testlog", "pp_hwtest", "pp_sleeploop", "pp_sleeploop_gap"):
            self.assertIn(name, builder.TEST_WORD_NAMES)

    def test_a_plain_image_refuses_a_test_word_in_any_boot_script(self):
        good = (self.MAGIC + 'setenv bootargs "root=/dev/mmcblk0p2 frontend=demo pp_sdpw=1"\n').encode()
        self.assertEqual(testkit.check_test_words({"boot.ini": good, "Image": b"pp_testlog=1"}, False, builder.TEST_WORD_NAMES),
                         {"boot.ini": []})
        for name in ("boot.ini", "boot.ini.normal", "boot.ini.test", "boot.ini.nosdtune"):
            for word in ("pp_testlog=1", "pp_testlog=0", "pp_hwtest=1", "pp_sleeploop=5"):
                bad = good.replace(b'pp_sdpw=1"', f'pp_sdpw=1 {word}"'.encode())
                with self.assertRaisesRegex(builder.BuildError, "a plain image carries no test word", msg=word):
                    testkit.check_test_words({"boot.ini": good, name: bad}, False, builder.TEST_WORD_NAMES)
                self.assertEqual(testkit.check_test_words({"boot.ini": good, name: bad}, True, builder.TEST_WORD_NAMES)[name], [word])

    def test_a_device_record_never_carries_a_test_word(self):
        for arg in ("pp_testlog=1", "pp_hwtest=1", "pp_sleeploop=3"):
            with self.assertRaisesRegex(builder.BuildError, "is a test word", msg=arg):
                builder.check_kernel_args_record([arg], "t")
        self.assertEqual(builder.check_kernel_args_record(["pp_sdpw=1"], "t"), ["pp_sdpw=1"])

    def test_a_plain_build_with_a_test_word_on_boot_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            extra = os.path.join(tmp, "extra")
            os.mkdir(extra)
            test_ini = (self.MAGIC + 'setenv bootargs "root=/dev/mmcblk0p2 pp_testlog=1"\n'
                        "load mmc 1:1 ${dtb_loadaddr} rk3326-a10mini-v4-60hz-30m.dtb\n"
                        "load mmc 1:1 ${loadaddr} Image\nbooti ${loadaddr} - ${dtb_loadaddr}\n").encode()
            BootExtra().make(extra, {"boot.ini.test": test_ini})
            with self.assertRaisesRegex(builder.BuildError, "a plain image carries no test word"):
                builder.build(os.path.join(tmp, "dist"), os.path.join(tmp, "build"), boot_extra_dir=extra,
                              testlog="off")
            self.assertFalse(os.path.exists(os.path.join(tmp, "dist")) and os.listdir(os.path.join(tmp, "dist")))


class PlainTwin(ImageCase):
    """The plain build of the image in dist/: the same root byte for byte, and BOOT differs only in
    boot.ini (and boot.ini.nosdtune, which has the same bootargs)."""

    def test_plain_and_test_images_differ_only_in_the_boot_entry(self):
        if self.manifest.get("frontend"):
            self.skipTest("the base image only")
        test = self.is_test_image()
        logo = "on" if self.manifest["boot_logo"]["shown_by_u_boot"] else "off"
        with tempfile.TemporaryDirectory() as tmp:
            twin = builder.build(os.path.join(tmp, "dist"), os.path.join(tmp, "build"), logo=logo,
                                 testlog="off" if test else "on")
            self.assertEqual(twin["build_id"], self.manifest["build_id"], "the word is not in the build id")
            self.assertEqual(twin["testlog"]["test_image"], not test)
            self.assertEqual(twin["image"].replace("-test-", "-"), self.manifest["image"].replace("-test-", "-"))
            with open(os.path.join(tmp, "dist", twin["image"]), "rb") as fh:
                image = fh.read(LAYOUT.p3_start * SECTOR)
            p1_at, p2_at = LAYOUT.p1_start * SECTOR, LAYOUT.p2_start * SECTOR
            self.assertEqual(image[:p1_at], self.image[:p1_at], "MBR and loader")
            self.assertEqual(image[p2_at:], self.image[p2_at:], "the root, byte for byte")
            bpb = inspector.parse_bpb(image[p1_at:p1_at + SECTOR])
            reader = inspector.FatReader(inspector.Image(os.path.join(tmp, "dist", twin["image"])), p1_at, bpb, [])
            files = {e["path"]: b"".join(reader.read_file(e["first_cluster"], e["size"]))
                     for e in reader.walk() if not e["dir"]}
        self.assertEqual(set(files), set(self.fat_files))
        differ = sorted(name for name in files if files[name] != self.fat_files[name])
        self.assertEqual(differ, sorted(["/boot.ini"] + (["/" + builder.NOSDTUNE_BOOT_INI_NAME]
                                                         if self.manifest.get("sd_tuning_cache") else [])))
        for name in differ:
            plain, with_word = (files[name], self.fat_files[name]) if test else (self.fat_files[name], files[name])
            self.assertEqual(len(with_word), len(plain), "both padded to the same size")
            self.assertEqual(with_word.replace(b" pp_testlog=1\"", b'"').rstrip(b"\n"), plain.rstrip(b"\n"), name)


class RootExtras(unittest.TestCase):
    """The text menu (menu.sh, inputd.sh) only on the diagnostic image and in a test kit
    that asks for it; the reboot test only in a kit that asks for it, with the text menu, on a device with the
    capability; the soak test only in a kit that asks for it, with a frontend and test boots, without the reboot
    test."""
    FACTS = {"PP_CAP_REBOOT_TEST": "1", "PP_CAP_TEXT_MENU": "0"}
    TESTLOG = [{"name": "test", "args": ["pp_testlog=1"]}]

    def kit(self, **spec):
        return {"spec": spec, "where": "kit.json"}

    def test_which_image_carries_what(self):
        frontend = {"name": "paperplane"}
        none = {"text_menu": False, "reboot_test": False, "soak_test": False}
        self.assertEqual(common.root_extras(None, None, self.FACTS, "d"), dict(none, text_menu=True))
        self.assertEqual(common.root_extras(frontend, None, self.FACTS, "d"), none)
        self.assertEqual(common.root_extras(frontend, self.kit(text_menu=True, reboot_test=True), self.FACTS, "d"),
                         dict(none, text_menu=True, reboot_test=True))
        self.assertEqual(common.root_extras(frontend, self.kit(soak_test=True, entries=self.TESTLOG), self.FACTS, "d"),
                         dict(none, soak_test=True))
        self.assertEqual(common.root_skip(none), ("lib/paperplane/menu.sh", "lib/paperplane/inputd.sh",
                                                  "lib/paperplane/reboottest", "lib/paperplane/soaktest"))
        self.assertEqual(common.root_skip({"text_menu": True, "reboot_test": True, "soak_test": True}), ())
        for rel in common.TEXT_MENU_FILES + common.REBOOT_TEST_FILES + common.SOAK_TEST_FILES:
            self.assertTrue(os.path.isfile(os.path.join(ROOT, "system", rel)), rel)

    def test_refusals(self):
        frontend = {"name": "paperplane"}
        with self.assertRaisesRegex(common.BuildError, "reboot_test needs text_menu"):
            common.root_extras(frontend, self.kit(reboot_test=True), self.FACTS, "d")
        with self.assertRaisesRegex(common.BuildError, "has no capability reboot_test"):
            common.root_extras(frontend, self.kit(text_menu=True, reboot_test=True),
                               dict(self.FACTS, PP_CAP_REBOOT_TEST="0"), "d")
        with self.assertRaisesRegex(common.BuildError, "capabilities.text_menu"):
            common.root_extras(frontend, None, dict(self.FACTS, PP_CAP_TEXT_MENU="1"), "d")
        for frontend_, spec, facts in ((None, {"entries": self.TESTLOG}, self.FACTS),
                                       (frontend, {"entries": [{"name": "t", "args": []}]}, self.FACTS),
                                       (frontend, {"entries": self.TESTLOG, "text_menu": True, "reboot_test": True},
                                        self.FACTS),
                                       (frontend, {"entries": self.TESTLOG}, dict(self.FACTS, PP_CAP_REBOOT_TEST="0"))):
            with self.subTest(spec=spec), self.assertRaisesRegex(common.BuildError, "soak_test needs"):
                common.root_extras(frontend_, self.kit(soak_test=True, **spec), facts, "d")

    def test_the_kits(self):
        with open(os.path.join(ROOT, "tests", "kits", "testlog", "kit.json")) as fh:
            spec = json.load(fh)
        self.assertIs(spec["text_menu"], True)
        self.assertIs(spec["reboot_test"], True)


class Reproducible(unittest.TestCase):
    def test_second_build_is_identical(self):
        # The text menu's image in dist/ (tools/build_image.py --device a10mini-v4: no frontend, no kit; the CLI names
        # no logo or test word: the text menu's image is a test image, its logo off).
        manifest = find_manifest()
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-I", os.path.join(ROOT, "tools", "build_image.py"), "--device", "a10mini-v4",
                 "--out", os.path.join(tmp, "dist"), "--work-dir", os.path.join(tmp, "build")],
                capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertEqual(result.returncode, 0, result.stderr)
            with open(os.path.join(tmp, "dist", manifest["image"] + ".sha256")) as fh:
                self.assertEqual(fh.read().split()[0], manifest["image_sha256"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
