#!/usr/bin/env python3
"""Host checks of the boot-speed options: the device's boot section, the LZ4 kernel and its boot.ini lines, and the
U-Boot slot guard.

    python3 -I tests/integration/test_boot_speed.py

Each boot guard of image/boot/bootini.py is shown refusing a bad case. Tests skip without the Linux 7.2 kernel
(tools/build_kernel.sh rk3326 g7), lz4 or a C compiler.
"""

import copy
import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import unittest
import zlib

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEVICE = os.path.join(ROOT, "devices", "a10mini-v4")
# U-Boot B, dropped with C: a hash no variant has, for the refusals.
UBOOT_B_SHA256 = "9210c344139cab87e51e6452d8c67ec2e2c5d6e9dc72f3a151e23ce712c949a0"
UBOOT_D_SHA256 = "1434d8cac7a4c3c520eba2759b2026a1621b8e95a79f916303609245680ff6cd"
# The Linux 7.2 kernel (g7, the default) and its uImage, made with lz4 v1.10.0 by the builder's own make_lz4_uimage:
# the images' Image-lz4.uimg.
TESTED_UIMAGE_SHA256 = "da57feb114a5f271cf1257386094c20ab34b2e9b38f0b0317419e6eb25332319"
TESTED_KERNEL_SHA256 = "3b038e757568b0727e9aaacad5c43cc4f01858ab4e395c32635ad4c3529ac66d"
# U-Boot's own tree (the first .dtb boot.ini loads) and Linux 7.2's.
LOADED_DTB = "rk3326-a10mini-v4-60hz-30m.dtb"
KERNEL_DTB = "rk3326-pp-a10mini-v4-g7.dtb"


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


builder = load("image.boot.bootini", "image/boot/bootini.py")
common = sys.modules["image.common"]
PINS = builder.load_pins()
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import scratch_data  # noqa: E402  (a scratch copy of a device's data)
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
fetch = sys.modules["fetch"]


def uboot_source(test, *rels) -> list:
    """The text of files of the RK3326 U-Boot source (chips/rk3326/chip.json u_boot.source), read from its archive
    in the download cache; the test skips without it."""
    src = PINS["u_boot"]["source"]
    path = fetch.entry_path(src["sha256"])
    if not os.path.isfile(path):
        test.skipTest(f"{src['file']} is not in the download cache ({fetch.cache_dir()}): tools/pkg.py build u-boot-rockchip-bsp gets it")
    files = fetch.tar_files(path, rels)
    return [files[rel].decode() for rel in rels]
KERNEL_IMAGE = os.path.join(ROOT, PINS["kernel"]["default_dir"], *PINS["kernel"]["image"].split("/"))
KERNEL_TREE = os.path.join(ROOT, PINS["kernel"]["default_dir"], *PINS["kernel"]["tree"].split("/"))


def boot_ini(args, sdtune=True, kernel="raw", **kw):
    return builder.boot_ini_text(args, LOADED_DTB, KERNEL_DTB, sdtune=sdtune, kernel=kernel, **kw)


def bootargs(word="paperplane"):
    return f"{builder.BOOTARGS} frontend={word}"


def v4_bootargs(word="paperplane"):
    """As build() makes them for the V4: the device record's kernel_args follow frontend=."""
    return " ".join([bootargs(word), *builder.load_boot_record(DEVICE, PINS)["kernel_args"]])


class BootRecord(unittest.TestCase):
    """load_boot_record and check_lz4_support."""

    def device_dir(self, record):
        """A scratch copy of the V4's data whose boot section is record (None: no boot section), with the pins."""
        folder = scratch_data.scratch_device(self, "a10mini-v4",
                                             {"boot": scratch_data.DELETE if record is None else record})
        return folder, copy.deepcopy(PINS)

    def v4(self):
        """The V4's boot section (the chip's: the V4's device.json gives none of its own)."""
        return copy.deepcopy(scratch_data.data("a10mini-v4")["boot"])

    def test_v4_record_is_d_and_lz4_with_the_7_2_soak_pending(self):
        """D with the LZ4 7.2 kernel; its soak is pending, which prints the warning on every build."""
        boot = builder.load_boot_record(DEVICE, PINS)
        self.assertEqual(boot["record"]["kernel_format"], "lz4")
        self.assertEqual(boot["variant_name"], "D")
        self.assertEqual(boot["record"]["u_boot"]["slot_sha256"], UBOOT_D_SHA256)
        self.assertFalse(boot["record"]["u_boot"]["malloc_clear"])
        self.assertEqual(boot["record"]["soak"]["status"], "pending")
        self.assertEqual(boot["source"], "devices/a10mini-v4/device.json")
        self.assertEqual(len(boot["warnings"]), 1)
        self.assertIn("soak pending for U-Boot D", boot["warnings"][0])
        self.assertEqual(builder.check_lz4_support(boot),
                         {"kernel_addr_c": 0x03E80000, "sys_bootm_len": 64 << 20})

    def test_v4_kernel_args_are_none_on_7_2(self):
        """pp_sdpw=1 is not in the 7.2 kernel; the record names no word."""
        boot = builder.load_boot_record(DEVICE, PINS)
        self.assertEqual(boot["kernel_args"], [])
        self.assertEqual(v4_bootargs().split()[-1], "frontend=paperplane")
        self.assertNotIn("kernel_args", self.v4(), "the chip's boot section names no word")

    def test_kernel_args_are_strict(self):
        self.assertEqual(builder.check_kernel_args_record(["pp_sdpw=1"], "t"), ["pp_sdpw=1"])
        self.assertEqual(builder.check_kernel_args_record(None, "t"), [])
        for bad, message in (
                ("pp_sdpw=1", "must be a list"),
                (["pp_sdpw=1; reset"], "not one name=value"),
                (['x="1"'], "not one name=value"),
                (["x=${y}"], "not one name=value"),
                (["pp_sdpw=1 init=/bin/sh"], "not one name=value"),
                (["quiet"], "not one name=value"),
                (["init=/x"], "not one name=value"),
                ([{"arg": "a=1"}], "not one name=value"),
                (["root=x"], "set by the builder"),
                (["loglevel=1"], "set by the builder"),
                (["frontend=diag"], "set by the builder"),
                (["pp_lz=1"], "set by the builder"),
                (["pp_sdpw=1", "pp_sdpw=0"], "given twice")):
            with self.assertRaisesRegex(builder.BuildError, message, msg=str(bad)):
                builder.check_kernel_args_record(bad, "t")

    def test_a_pp_word_needs_its_patch_in_the_kernel(self):
        self.assertEqual(builder.check_kernel_args(["pp_sdpw=1", "loglevel=3"], b"..pp_sdpw=.."),
                         [{"arg": "pp_sdpw=1", "in_kernel_image": True},
                          {"arg": "loglevel=3", "in_kernel_image": None}])
        with self.assertRaisesRegex(builder.BuildError, "has no \"pp_sdpw=\""):
            builder.check_kernel_args(["pp_sdpw=1"], b"an Image without the patch")

    def test_device_data_is_named_and_hashed(self):
        """device.files names the device folder's files (git versions them: no pinned hash); the build hashes each
        for its identity."""
        self.assertIn("device.json", PINS["device"]["files"])
        self.assertEqual(builder.common.device_file_hashes(ROOT, PINS, "pins")["device.json"],
                         builder.sha256_file(os.path.join(DEVICE, "device.json")))

    def test_no_record_is_refused(self):
        """Since U-Boot B went no variant runs without a soak status: every device's data has a boot
        section (the chip's)."""
        tmp, pins = self.device_dir(None)
        with self.assertRaisesRegex(builder.BuildError, r"boot is missing"):
            builder.load_boot_record(tmp, pins)

    def test_a_raw_record_without_lz4_is_d_with_the_soak_pending(self):
        """A new RK3326 chip's boot section before its LZ4 checks: raw, D, no LZ4 support named, the soak pending."""
        record = {"kernel_format": "raw",
                  "u_boot": {"variant": "D", "slot_sha256": UBOOT_D_SHA256, "malloc_clear": False,
                             "sys_bootm_len_header": "u-boot/include/configs/px30_common.h",
                             "lz4": False, "cmd_bootm": False, "legacy_image": False},
                  "soak": {"status": "pending"}}
        tmp, pins = self.device_dir(record)
        boot = builder.load_boot_record(tmp, pins)
        self.assertEqual(boot["record"]["kernel_format"], "raw")
        self.assertEqual(boot["variant_name"], "D")
        self.assertEqual(boot["record"]["u_boot"]["slot_sha256"], UBOOT_D_SHA256)
        self.assertFalse(boot["record"]["u_boot"]["malloc_clear"])
        self.assertEqual(len(boot["warnings"]), 1)
        self.assertIn("soak pending for U-Boot D without the malloc clear.", boot["warnings"][0])
        with self.assertRaisesRegex(builder.BuildError, "u_boot.lz4 is not true"):
            builder.check_lz4_support(boot)
        # Without a soak status it is refused.
        record["soak"]["status"] = None
        tmp, pins = self.device_dir(record)
        with self.assertRaisesRegex(builder.BuildError, "soak.status"):
            builder.load_boot_record(tmp, pins)

    def test_an_unnamed_device_file_is_refused(self):
        pins = copy.deepcopy(PINS)
        pins["device"]["files"].remove("device.json")
        with self.assertRaisesRegex(builder.BuildError, "not named"):
            common.load_device_facts(DEVICE, pins)

    def test_wrong_u_boot_hash_in_the_record_is_refused(self):
        record = self.v4()
        record["u_boot"]["slot_sha256"] = UBOOT_B_SHA256
        tmp, pins = self.device_dir(record)
        with self.assertRaisesRegex(builder.BuildError, "is not variant D's"):
            builder.load_boot_record(tmp, pins)

    def test_malloc_clear_must_match_the_variant(self):
        record = self.v4()
        record["u_boot"]["malloc_clear"] = True
        tmp, pins = self.device_dir(record)
        with self.assertRaisesRegex(builder.BuildError, "malloc_clear"):
            builder.load_boot_record(tmp, pins)

    def test_unknown_variant_is_refused(self):
        record = self.v4()
        record["u_boot"]["variant"] = "S"
        tmp, pins = self.device_dir(record)
        with self.assertRaisesRegex(builder.BuildError, "not in the manifest"):
            builder.load_boot_record(tmp, pins)

    def test_options_on_need_a_soak_status(self):
        for status in (None, "done", ""):
            record = self.v4()
            record["soak"]["status"] = status
            tmp, pins = self.device_dir(record)
            with self.assertRaisesRegex(builder.BuildError, "soak.status"):
                builder.load_boot_record(tmp, pins)

    def test_passed_soak_gives_no_warning(self):
        record = self.v4()
        record["soak"]["status"] = "passed"
        tmp, pins = self.device_dir(record)
        self.assertEqual(builder.load_boot_record(tmp, pins)["warnings"], [])

    def test_a_u_boot_record_without_lz4_support_refuses_lz4(self):
        for key, value in (("lz4", False), ("cmd_bootm", None), ("legacy_image", False),
                           ("sys_bootm_len", None), ("sys_bootm_len", 0)):
            record = self.v4()
            if value is None:
                record["u_boot"].pop(key)
            else:
                record["u_boot"][key] = value
            tmp, pins = self.device_dir(record)
            boot = builder.load_boot_record(tmp, pins)
            with self.assertRaises(builder.BuildError, msg=key):
                builder.check_lz4_support(boot)

    def test_sys_bootm_len_must_match_the_u_boot_header(self):
        record = self.v4()
        record["u_boot"]["sys_bootm_len"] = 8 << 20
        tmp, pins = self.device_dir(record)
        with self.assertRaisesRegex(builder.BuildError, "CONFIG_SYS_BOOTM_LEN is 67108864"):
            builder.check_lz4_support(builder.load_boot_record(tmp, pins))

    def test_a_config_without_lz4_or_itest_refuses_lz4(self):
        boot = builder.load_boot_record(DEVICE, PINS)
        for key, value in (("CONFIG_LZ4", "n"), ("CONFIG_CMD_ITEST", "n"), ("CONFIG_CMD_BOOTM", "n"),
                           ("CONFIG_FIT_SIGNATURE", "y")):
            changed = dict(boot, config=dict(boot["config"], **{key: value}))
            with self.assertRaisesRegex(builder.BuildError, key, msg=key):
                builder.check_lz4_support(changed)

    def test_kernel_addr_c_is_required_and_hex(self):
        record = self.v4()
        record.pop("kernel_addr_c")
        tmp, pins = self.device_dir(record)
        with self.assertRaisesRegex(builder.BuildError, "kernel_addr_c is missing"):
            builder.check_lz4_support(builder.load_boot_record(tmp, pins))
        record["kernel_addr_c"] = 65536000
        tmp, pins = self.device_dir(record)
        with self.assertRaisesRegex(builder.BuildError, r"boot\.kernel_addr_c: 65536000 is not string"):
            builder.load_boot_record(tmp, pins)
        boot = builder.load_boot_record(DEVICE, PINS)
        boot = dict(boot, record=dict(boot["record"], kernel_addr_c="65536000"))
        with self.assertRaisesRegex(builder.BuildError, "not a hex address"):
            builder.check_lz4_support(boot)

    def test_header_reader(self):
        self.assertEqual(builder.eval_c_int("(64 << 20)"), 64 << 20)
        self.assertEqual(builder.eval_c_int("0x800000"), 0x800000)
        self.assertEqual(builder.eval_c_int("(8 * 1024 * 1024)"), 8 << 20)
        with self.assertRaises(builder.BuildError):
            builder.eval_c_int("SZ_64M")
        # odroidgoa.h includes px30_common.h and leaves SYS_BOOTM_LEN alone.
        odroidgoa, = uboot_source(self, "include/configs/odroidgoa.h")
        self.assertIn("#include <configs/px30_common.h>", odroidgoa)
        self.assertNotIn("SYS_BOOTM_LEN", odroidgoa)


class RebootPowerCut(unittest.TestCase):
    """The boot section's reboot_sd_powercut: its checks, the config the image gets, and its absence."""

    device_dir = BootRecord.device_dir
    v4 = BootRecord.v4

    V4_FIELD = {"host": "ff370000.dwmmc", "driver": "dwmmc_rockchip", "cut_ms": 300, "regulator": "vcc_sd"}

    def boot_dtb(self):
        """The tree the kernel boots: Linux 7.2's."""
        if not os.path.exists(KERNEL_TREE):
            needs.missing("needs the 7.2 kernel build (tools/build_kernel.sh rk3326 g7)")
        with open(KERNEL_TREE, "rb") as fh:
            return fh.read()

    def test_the_v4_record_has_the_tested_cut(self):
        field = builder.load_boot_record(DEVICE, PINS)["record"][builder.SD_POWERCUT_KEY]
        self.assertEqual(field, self.V4_FIELD)

    def test_the_config_the_image_gets(self):
        field = builder.load_boot_record(DEVICE, PINS)["record"][builder.SD_POWERCUT_KEY]
        conf = builder.sd_powercut_conf(field, "devices/a10mini-v4/device.json")
        self.assertEqual(conf.splitlines()[2:], ["host=ff370000.dwmmc", "driver=dwmmc_rockchip", "ms=300",
                                                 "regulator=vcc_sd"])
        self.assertTrue(all(l.startswith("#") for l in conf.splitlines()[:2]))
        self.assertEqual(builder.SD_POWERCUT_CONF, "etc/paperplane-sd-powercut")
        with open(os.path.join(ROOT, "system", "lib", "paperplane", "sdcut.sh")) as fh:
            self.assertIn("SDCUT_CONF=${PAPERPLANE_SDCUT_CONF:-$PAPERPLANE_ROOT/etc/paperplane-sd-powercut}", fh.read())

    def test_no_field_means_no_cut(self):
        record = self.v4()
        record.pop(builder.SD_POWERCUT_KEY)
        tmp, pins = self.device_dir(record)
        self.assertNotIn(builder.SD_POWERCUT_KEY, builder.load_boot_record(tmp, pins)["record"])

    def test_bad_fields_are_refused(self):
        cases = (
            ("an object", "x"),
            ("unknown keys", dict(self.V4_FIELD, slot2="ff380000.dwmmc")),
            ("unknown keys", dict(self.V4_FIELD, evidence="Hardware verified: a loop")),
            ("host", dict(self.V4_FIELD, host="../ff370000.dwmmc")),
            ("host", dict(self.V4_FIELD, host="dwmmc@ff370000")),
            ("host", dict(self.V4_FIELD, host="ff370000.dwmmc x")),
            ("driver", dict(self.V4_FIELD, driver="dwmmc/rockchip")),
            ("driver", dict(self.V4_FIELD, driver="")),
            ("cut_ms", dict(self.V4_FIELD, cut_ms=0)),
            ("cut_ms", dict(self.V4_FIELD, cut_ms=5001)),
            ("cut_ms", dict(self.V4_FIELD, cut_ms="300")),
            ("cut_ms", dict(self.V4_FIELD, cut_ms=True)),
            ("cut_ms", dict(self.V4_FIELD, cut_ms=300.5)),
            ("cut_ms", {k: v for k, v in self.V4_FIELD.items() if k != "cut_ms"}),
            ("regulator", {k: v for k, v in self.V4_FIELD.items() if k != "regulator"}),
            ("regulator", dict(self.V4_FIELD, regulator="vcc sd")),
            ("regulator", dict(self.V4_FIELD, regulator="$(x)")),
        )
        for why, field in cases:
            with self.subTest(field=field):
                with self.assertRaisesRegex(builder.BuildError, why):
                    builder.check_sd_powercut_record(field, "t")
        # The schema refuses them first when they are in the data.
        record = self.v4()
        record[builder.SD_POWERCUT_KEY] = dict(self.V4_FIELD, cut_ms=0)
        tmp, pins = self.device_dir(record)
        with self.assertRaisesRegex(builder.BuildError, r"reboot_sd_powercut\.cut_ms: 0 is out of range"):
            builder.load_boot_record(tmp, pins)

    def test_host_must_be_an_enabled_node_of_the_booted_dtb(self):
        dtb = self.boot_dtb()
        kernel = b"\0dwmmc_rockchip\0"
        found = builder.check_sd_powercut(self.V4_FIELD, dtb, "test.dtb", kernel)
        self.assertEqual(found["dtb_node"], "/dwmmc@ff370000")
        with self.assertRaisesRegex(builder.BuildError, "0 nodes named dwmmc@ff123400"):
            builder.check_sd_powercut(dict(self.V4_FIELD, host="ff123400.dwmmc"), dtb, "test.dtb", kernel)
        # The eMMC host is disabled in this DTB.
        disabled = [p for p, props in builder.fdt_nodes(dtb) if "status" in props and
                    dtb[props["status"][0]:props["status"][0] + props["status"][1]].startswith(b"disabled")
                    and re.fullmatch(r"/[a-z]+@[0-9a-f]+", p)]
        self.assertTrue(disabled)
        name, address = disabled[0][1:].split("@")
        with self.assertRaisesRegex(builder.BuildError, "status 'disabled'"):
            builder.check_sd_powercut(dict(self.V4_FIELD, host=f"{address}.{name}"), dtb, "test.dtb", kernel)
        with self.assertRaisesRegex(builder.BuildError, "not in the kernel Image"):
            builder.check_sd_powercut(self.V4_FIELD, dtb, "test.dtb", b"dwmmc_rockchipx\0")
        # The card's regulator: one node with that regulator-name in the DTB.
        self.assertTrue(found["regulator_node"].endswith("/LDO_REG6"), found["regulator_node"])
        with self.assertRaisesRegex(builder.BuildError, "regulator 'vcc_sdx': 0 nodes with that regulator-name"):
            builder.check_sd_powercut(dict(self.V4_FIELD, regulator="vcc_sdx"), dtb, "test.dtb", kernel)

    @needs.skip_unless(os.path.exists(KERNEL_IMAGE), "needs the 7.2 kernel (tools/build_kernel.sh rk3326 g7)")
    def test_the_v4_driver_is_built_into_the_pinned_kernel(self):
        with open(KERNEL_IMAGE, "rb") as fh:
            kernel = fh.read()
        self.assertEqual(hashlib.sha256(kernel).hexdigest(), PINS["kernel"]["pins"][PINS["kernel"]["image"]])
        builder.check_sd_powercut(self.V4_FIELD, self.boot_dtb(), "boot.dtb", kernel)


class UBootSlot(unittest.TestCase):
    """check_uboot_slot: the slot holds the recorded variant; the env area stays invalid."""

    def loader(self, variant):
        return builder.assemble_loader(ROOT, PINS["loader"], PINS["u_boot"]["variants"][variant])

    def test_the_variant_assembles_to_its_pinned_range(self):
        self.assertEqual(sorted(PINS["u_boot"]["variants"]), ["D", "DB", "T1", "T2", "T3"],
                         "B and C dropped; T1, T2 and T3 (mainline) only for a test kit that names them")
        loader = self.loader("D")
        first = (builder.UBOOT_SLOT_SECTOR - 64) * 512
        slot = loader[first:first + builder.UBOOT_SLOT_SECTORS * 512]
        self.assertEqual(hashlib.sha256(slot).hexdigest(), UBOOT_D_SHA256)
        self.assertEqual(PINS["u_boot"]["variants"]["D"]["loader_range_sha256"], PINS["loader"]["range_sha256"])
        self.assertEqual(builder.assemble_loader(ROOT, PINS["loader"]), loader, "the slot piece is D")

    def test_d_record_with_another_u_boot_in_the_slot_is_refused(self):
        boot = builder.load_boot_record(DEVICE, PINS)
        loader = bytearray(self.loader("D"))
        at = (builder.UBOOT_SLOT_SECTOR - 64) * 512 + 4096
        loader[at] ^= 1
        with self.assertRaisesRegex(builder.BuildError, "U-Boot slot holds [0-9a-f]{64}, but devices/a10mini-v4"):
            builder.check_uboot_slot(bytes(loader), boot)

    def test_slot_report_names_the_logger_value(self):
        boot = builder.load_boot_record(DEVICE, PINS)
        report = builder.check_uboot_slot(self.loader("D"), boot)
        # The value the A10 Mini V4's boot records carried on D: u_boot_slot=crc32:b6b50730.
        self.assertEqual(report["slot_header_crc32"], "b6b50730")

    def test_a_valid_saved_environment_is_refused(self):
        boot = builder.load_boot_record(DEVICE, PINS)
        # D reads no saved environment (CONFIG_ENV_IS_NOWHERE); A (the stock build) and the dropped B and C do, and a
        # card may go back to one, so the area must stay invalid whatever the variant.
        loader = bytearray(self.loader("D"))
        at = builder.UBOOT_ENV_OFFSET - 64 * 512
        data = b"bootcmd=reset\0\0" + bytes(builder.UBOOT_ENV_SIZE - 4 - 15)
        loader[at:at + builder.UBOOT_ENV_SIZE] = struct.pack("<I", zlib.crc32(data)) + data
        with self.assertRaisesRegex(builder.BuildError, "valid saved environment"):
            builder.check_uboot_slot(bytes(loader), boot)

    def test_environment_location_is_the_source(self):
        text, = uboot_source(self, "include/configs/odroidgoa.h")
        sd = text[text.index("#ifdef CONFIG_SD_BOOT"):text.index("#else")]
        self.assertIn("#define CONFIG_ENV_SIZE\t\t(32 * SZ_1K)", sd)
        self.assertIn("#define CONFIG_ENV_OFFSET\t(1024 * SZ_1K)", sd)
        d = builder.read_kconfig(os.path.join(ROOT, "chips", "rk3326", "loader", "fastboot-d.config"))
        self.assertEqual(d["CONFIG_SD_BOOT"], "y")
        self.assertEqual(d.get("CONFIG_ENV_OFFSET_REDUND", "n"), "n")
        self.assertEqual(d["CONFIG_ENV_IS_NOWHERE"], "y")
        self.assertEqual(d["CONFIG_ENV_IS_IN_MMC"], "n")


class BootIniLines(unittest.TestCase):
    """boot_ini_text in both modes, and the filesize guard."""

    SIZE = 3665527

    def lz4(self, sdtune=True, size=SIZE):
        return boot_ini(bootargs(), sdtune=sdtune, kernel="lz4", uimage_size=size, kernel_addr_c=0x03E80000)

    def test_the_lz4_boot_lines(self):
        """The uImage load with its byte limit, the size guard and the bootm line, with the builder's file name."""
        text = self.lz4().decode()
        for line in (builder.LZ4_INIT_LINE,
                     f"if load mmc 1:1 0x03e80000 Image-lz4.uimg 0x{self.SIZE + 1:x}; then setenv pp_lzsz ${{filesize}}; "
                     "setenv pp_lz size; fi",
                     f"if itest ${{pp_lzsz}} == 0x{self.SIZE:x}; then setenv pp_lz 1; fi",
                     "if itest.s ${pp_lz} == 1; then bootm 0x03e80000 - ${dtb_loadaddr}; setenv pp_lz fallback; fi"):
            self.assertEqual(text.split("\n").count(line), 1, line)

    def test_raw_mode_boots_the_image_with_the_7_2_tree(self):
        raw = boot_ini(bootargs()).decode()
        self.assertNotIn("bootm", raw)
        self.assertEqual(raw.rstrip("\n").split("\n")[-3:], [f"load mmc 1:1 ${{dtb_loadaddr}} {KERNEL_DTB}",
                                                             "load mmc 1:1 ${loadaddr} Image",
                                                             "booti ${loadaddr} - ${dtb_loadaddr}"])
        self.assertEqual(boot_ini(bootargs(), kernel="raw"), boot_ini(bootargs()))

    def test_filesize_line_is_present_and_exact(self):
        text = self.lz4().decode()
        self.assertIn("if load mmc 1:1 0x03e80000 Image-lz4.uimg 0x37ee78; then "
                      "setenv pp_lzsz ${filesize}; setenv pp_lz size; fi\n", text)
        self.assertIn("if itest ${pp_lzsz} == 0x37ee77; then setenv pp_lz 1; fi\n", text)
        self.assertEqual(0x37EE77, self.SIZE)
        self.assertIn("if itest.s ${pp_lz} == 1; then bootm 0x03e80000 - ${dtb_loadaddr}; "
                      "setenv pp_lz fallback; fi\n", text)
        lines = text.split("\n")
        order = [next(i for i, l in enumerate(lines) if l.startswith(p)) for p in (
            f"load mmc 1:1 ${{dtb_loadaddr}} {LOADED_DTB}", "setenv pp_lz fallback;", "if load mmc 1:1 0x03e80000",
            "if itest ${pp_lzsz}", f"load mmc 1:1 ${{dtb_loadaddr}} {KERNEL_DTB}", 'setenv pp_ba "${bootargs}"',
            "if itest.s ${pp_lz} == 1", 'setenv bootargs "${pp_ba} pp_lz=${pp_lz}"')]
        self.assertEqual(order, sorted(order))
        self.assertEqual(text.rstrip("\n").split("\n")[-1], "booti ${loadaddr} - ${dtb_loadaddr}")

    def test_u_boot_source_supports_the_guard(self):
        """filesize is "0x..." (env_set_hex) and itest compares hex numbers 4 bytes wide by
        default; FAT stops at the byte limit, so a longer file reads as size + 1."""
        nvedit, fs, itest, strto, fat = uboot_source(self, "cmd/nvedit.c", "fs/fs.c", "cmd/itest.c", "lib/strto.c",
                                                     "fs/fat/fat.c")
        self.assertIn('sprintf(str, "0x%lx", value);', nvedit)
        self.assertIn('env_set_hex("filesize", len_read);', fs)
        self.assertIn("switch (w = cmd_get_data_size(argv[0], 4))", itest)
        self.assertIn("l = simple_strtoul(s, NULL, 16);", itest)
        self.assertIn("if (*base == 16 && s[0] == '0' && tolower(s[1]) == 'x')", strto)
        self.assertIn("if (maxsize > 0 && filesize > pos + maxsize)", fat)

    def test_lz4_boot_ini_fits_and_keeps_u_boot_dtb_line(self):
        for sdtune in (True, False):
            data = self.lz4(sdtune)
            self.assertLessEqual(len(data), builder.BOOT_INI_FILE_MAX)
            text = data.decode()
            self.assertLessEqual(max(len(l) for l in text.split("\n")), builder.BOOT_INI_LINE_MAX)
            first = next(l for l in text.split("\n") if l.startswith("load") and ".dtb" in l)
            self.assertEqual(first, f"load mmc 1:1 ${{dtb_loadaddr}} {LOADED_DTB}")

    def test_lz4_needs_size_and_address(self):
        with self.assertRaisesRegex(builder.BuildError, "needs the uImage size"):
            boot_ini(bootargs(), kernel="lz4")
        with self.assertRaisesRegex(builder.BuildError, "only raw, lz4"):
            boot_ini(bootargs(), kernel="gzip")


class FakeKernel:
    """A raw arm64 Image header with a body, enough for inspect_kernel and the script rules."""

    @staticmethod
    def make(size=4 << 20, image_size=None, seed=1):
        body = bytearray(size)
        struct.pack_into("<QQQ", body, 8, 0x80000, image_size or size + (1 << 20), 0xA)
        body[56:60] = b"ARM\x64"
        banner = b"Linux version 7.2.0 (test)\0"
        body[1024:1024 + len(banner)] = banner
        for i in range(4096, size, 4096):
            body[i] = (i // 4096 * seed) & 0xFF
        return bytes(body)


@unittest.skipUnless(shutil.which("cc"), "needs a C compiler")
class Lz4Guards(unittest.TestCase):
    """check_lz4_uimage: the address, size and overlap, host decode, stale uImage and frame
    format checks."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.decoder = builder.build_lz4_host_decoder(cls.tmp, shutil.which("cc"))
        cls.lz4 = shutil.which("lz4") or shutil.which("lz4", path="/opt/homebrew/bin:/usr/local/bin")
        if not cls.lz4:
            raise unittest.SkipTest("needs lz4")
        cls.kernel = FakeKernel.make()
        cls.kernel_path = os.path.join(cls.tmp, "Image")
        with open(cls.kernel_path, "wb") as fh:
            fh.write(cls.kernel)
        cls.info = builder.inspect_kernel(cls.kernel, 92864)
        cls.uimg = builder.make_lz4_uimage(cls.kernel_path, cls.kernel, cls.lz4, cls.info)
        cls.support = {"kernel_addr_c": 0x03E80000, "sys_bootm_len": 64 << 20}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def check(self, uimg=None, kernel=None, support=None, regions=(), info=None):
        return builder.check_lz4_uimage(uimg or self.uimg, kernel or self.kernel, info or self.info,
                                        support or self.support, list(regions), self.decoder, self.tmp)

    def repack(self, payload=None, load=0x02080000, ep=None, name=None):
        return builder.pack_uimage(self.uimg[64:] if payload is None else payload, load,
                                   name or builder.uimage_name(hashlib.sha256(self.kernel).hexdigest()), ep)

    def test_good_uimage_passes_with_headroom(self):
        report = self.check()
        self.assertEqual(report["header"]["load"], 0x02080000)
        self.assertEqual(report["header"]["entry"], 0x02080000)
        self.assertEqual(report["headroom"]["room_below_kernel_addr_c"], 0x03E80000 - 0x02080000)
        self.assertLess(report["headroom"]["share_of_room"], 0.5)

    def test_wrong_load_address_is_refused(self):
        with self.assertRaisesRegex(builder.BuildError, "booti runs this kernel at 0x2080000"):
            self.check(self.repack(load=0x02000000))

    def test_wrong_entry_address_is_refused(self):
        with self.assertRaisesRegex(builder.BuildError, "entry 0x2000000"):
            self.check(self.repack(ep=0x02000000))

    def test_oversize_against_kernel_addr_c_is_refused(self):
        # room 6 MiB: the 4 MiB kernel is over half of it.
        with self.assertRaisesRegex(builder.BuildError, "more than 50% of the"):
            self.check(support={"kernel_addr_c": 0x02080000 + (6 << 20), "sys_bootm_len": 64 << 20})

    def test_oversize_against_sys_bootm_len_is_refused(self):
        with self.assertRaisesRegex(builder.BuildError, "SYS_BOOTM_LEN"):
            self.check(support={"kernel_addr_c": 0x03E80000, "sys_bootm_len": 8 << 20 - 1})

    def test_bss_reaching_kernel_addr_c_is_refused(self):
        info = dict(self.info, image_size=hex(0x03E80000 - 0x02080000 + 1))
        with self.assertRaisesRegex(builder.BuildError, "with its BSS"):
            self.check(info=info)

    def test_overlap_with_a_reserved_region_is_refused(self):
        with self.assertRaisesRegex(builder.BuildError, "overlaps test region"):
            self.check(regions=[(0x03E80010, 0x03E80020, "test region")])
        self.check(regions=[(0x01F00000, 0x01F20000, "below the file")])

    def test_stale_uimage_from_another_kernel_is_refused(self):
        other = FakeKernel.make(seed=3)
        with self.assertRaisesRegex(builder.BuildError, "stale"):
            self.check(kernel=other)

    def test_right_name_but_other_content_is_refused(self):
        other = FakeKernel.make(seed=5)
        path = os.path.join(self.tmp, "Image.other")
        with open(path, "wb") as fh:
            fh.write(other)
        forged = builder.pack_uimage(builder.make_lz4_uimage(path, other, self.lz4, self.info)[64:], 0x02080000,
                                     builder.uimage_name(hashlib.sha256(self.kernel).hexdigest()))
        with self.assertRaisesRegex(builder.BuildError, "not the kernel"):
            self.check(forged)

    def test_truncated_file_is_refused(self):
        with self.assertRaisesRegex(builder.BuildError, "data bytes"):
            self.check(self.uimg[:-1000])
        with self.assertRaisesRegex(builder.BuildError, "truncated"):
            self.check(self.repack(self.uimg[64:-1000]))

    def test_damaged_payload_is_refused(self):
        payload = bytearray(self.uimg[64:])
        payload[len(payload) // 2] ^= 0xFF
        with self.assertRaisesRegex(builder.BuildError, "ulz4fn|not the kernel"):
            self.check(self.repack(bytes(payload)))
        with self.assertRaisesRegex(builder.BuildError, "data CRC"):
            self.check(self.uimg[:64] + bytes(payload))

    def test_other_frame_flags_are_refused(self):
        payload = bytearray(self.uimg[64:])
        payload[4] |= 0x10  # block checksums
        with self.assertRaisesRegex(builder.BuildError, "frame flags"):
            self.check(self.repack(bytes(payload)))

    def test_wrong_compression_type_is_refused(self):
        header = bytearray(self.uimg[:64])
        header[31] = 1  # gzip
        struct.pack_into(">I", header, 4, 0)
        struct.pack_into(">I", header, 4, zlib.crc32(bytes(header)))
        with self.assertRaisesRegex(builder.BuildError, "comp 1"):
            self.check(bytes(header) + self.uimg[64:])

    def test_header_constants_are_u_boot_s(self):
        text, = uboot_source(self, "include/image.h")

        def position(prefix, name):
            block = text[re.search(rf"{prefix}\w+\s*= 0,", text).start():]
            names = re.findall(rf"^\s*({prefix}\w+)", block, re.M)
            return names.index(name)
        self.assertEqual(position("IH_OS_", "IH_OS_LINUX"), builder.IH_OS_LINUX)
        self.assertEqual(position("IH_ARCH_", "IH_ARCH_ARM64"), builder.IH_ARCH_ARM64)
        self.assertEqual(position("IH_TYPE_", "IH_TYPE_KERNEL"), builder.IH_TYPE_KERNEL)
        self.assertEqual(position("IH_COMP_", "IH_COMP_LZ4"), builder.IH_COMP_LZ4)
        self.assertRegex(text, r"#define IH_MAGIC\s+0x27051956")
        self.assertRegex(text, r"#define IH_NMLEN\s+32")

    def test_decoder_is_u_boot_s_own_code(self):
        with open(os.path.join(ROOT, sys.modules["image.common"].LZ4_HOST_SOURCE)) as fh:
            self.assertIn('#include "lz4_wrapper.c"', fh.read())
        kept = os.path.join(ROOT, sys.modules["image.common"].UBOOT_FILES, "u-boot")
        with open(os.path.join(kept, "lib", "lz4_wrapper.c")) as fh:
            self.assertIn('#include "lz4.c"', fh.read())

    def test_kept_u_boot_files_are_the_source_s(self):
        """tools/uboot-lz4-host/u-boot: the U-Boot files the image builders read (the decoder's, SYS_BOOTM_LEN's
        header), byte for byte the pinned source's, and nothing else."""
        kept = os.path.join(ROOT, sys.modules["image.common"].UBOOT_FILES, "u-boot")
        rels = sorted(os.path.relpath(os.path.join(d, n), kept).replace(os.sep, "/")
                      for d, _dirs, names in os.walk(kept) for n in names)
        self.assertEqual(rels, ["include/configs/px30_common.h", "lib/lz4.c", "lib/lz4_wrapper.c"])
        for name in ("a10mini-v4", "r36s"):
            self.assertEqual(scratch_data.data(name)["boot"]["u_boot"]["sys_bootm_len_header"], "u-boot/" + rels[0],
                             name)
        for rel, text in zip(rels, uboot_source(self, *rels)):
            with open(os.path.join(kept, rel)) as fh:
                self.assertEqual(fh.read(), text, rel)


@needs.skip_unless(os.path.exists(KERNEL_IMAGE), "needs the 7.2 kernel: tools/build_kernel.sh rk3326 g7")
class RealKernel(unittest.TestCase):
    def test_builder_uimage_is_the_tested_file(self):
        lz4 = shutil.which("lz4") or shutil.which("lz4", path="/opt/homebrew/bin:/usr/local/bin")
        if not lz4:
            self.skipTest("needs lz4")
        version = builder.tool_version([lz4, "--version"])
        if "v1.10.0" not in version:
            self.skipTest(f"the tested file was made by lz4 v1.10.0, this is {version}")
        with open(KERNEL_IMAGE, "rb") as fh:
            kernel = fh.read()
        if hashlib.sha256(kernel).hexdigest() != TESTED_KERNEL_SHA256:
            self.skipTest("another kernel than the tested one")
        info = builder.inspect_kernel(kernel, 92864)
        uimg = builder.make_lz4_uimage(KERNEL_IMAGE, kernel, lz4, info)
        self.assertEqual(hashlib.sha256(uimg).hexdigest(), TESTED_UIMAGE_SHA256)
        self.assertEqual(builder.parse_uimage(uimg)["name"], "PaperPlane 3b038e75 lz4")
        self.assertEqual(builder.parse_uimage(uimg)["load"], 0x02200000, "text_offset 0: 2 MiB above loadaddr")


class BootScripts(unittest.TestCase):
    """check_boot_scripts and check_bootm_rules."""

    def setUp(self):
        self.kernel = FakeKernel.make(1 << 16)
        self.uimg = builder.pack_uimage(b"\x04\x22\x4d\x18" + bytes(100), 0x02080000, b"PaperPlane test lz4")
        self.ini = boot_ini(bootargs(), kernel="lz4", uimage_size=len(self.uimg), kernel_addr_c=0x03E80000)

    def on_boot(self, ini=None, **changes):
        files = {"boot.ini": ini if ini is not None else self.ini, "Image": self.kernel,
                 builder.UIMAGE_NAME: self.uimg, LOADED_DTB: b"\xd0\x0d\xfe\xed", KERNEL_DTB: b"\xd0\x0d\xfe\xed"}
        files.update(changes)
        return {k: v for k, v in files.items() if v is not None}

    def edit(self, old, new, count=1):
        text = self.ini.decode()
        self.assertEqual(text.count(old), count, old)
        return text.replace(old, new).encode()

    def test_generated_lz4_boot_ini_passes(self):
        self.assertEqual(builder.check_boot_scripts(self.on_boot(), LOADED_DTB), ["boot.ini"])
        lines = self.ini.decode().split("\n")
        report = builder.check_bootm_rules("boot.ini", lines, self.on_boot(), LOADED_DTB)
        self.assertEqual(report["size_check"], f"0x{len(self.uimg):x}")
        self.assertEqual(report["fallback_kernel"], "Image")
        self.assertEqual((report["kernel_dtb"], report["u_boot_dtb"]), (KERNEL_DTB, LOADED_DTB))

    def test_u_boot_s_tree_must_be_the_first_dtb_line(self):
        ini = self.edit(f"load mmc 1:1 ${{dtb_loadaddr}} {LOADED_DTB}\n", "")
        with self.assertRaisesRegex(builder.BuildError, f"must load U-Boot's tree {LOADED_DTB}"):
            builder.check_boot_scripts(self.on_boot(ini), LOADED_DTB)

    def test_bootm_must_start_linux_s_tree(self):
        ini = self.edit(f"if itest ${{pp_lzsz}} == 0x{len(self.uimg):x}; then setenv pp_lz 1; fi\n"
                        f"load mmc 1:1 ${{dtb_loadaddr}} {KERNEL_DTB}\n",
                        f"if itest ${{pp_lzsz}} == 0x{len(self.uimg):x}; then setenv pp_lz 1; fi\n")
        with self.assertRaisesRegex(builder.BuildError, "bootm must start the kernel with the fallback's tree"):
            builder.check_boot_scripts(self.on_boot(ini), LOADED_DTB)

    def test_bootm_without_a_fallback_is_refused(self):
        ini = self.edit("\nload mmc 1:1 ${loadaddr} Image\n", "\n")
        with self.assertRaisesRegex(builder.BuildError, "fallback|after bootm"):
            builder.check_boot_scripts(self.on_boot(ini), LOADED_DTB)
        ini = self.edit("\nbooti ${loadaddr} - ${dtb_loadaddr}\n", "\n")
        with self.assertRaisesRegex(builder.BuildError, "end in booti"):
            builder.check_boot_scripts(self.on_boot(ini), LOADED_DTB)

    def test_fallback_needs_the_raw_image_on_boot(self):
        with self.assertRaisesRegex(builder.BuildError, "not on BOOT|not a raw arm64 Image"):
            builder.check_boot_scripts(self.on_boot(Image=None), LOADED_DTB)
        with self.assertRaisesRegex(builder.BuildError, "not a raw arm64 Image"):
            builder.check_boot_scripts(self.on_boot(Image=b"\x1f\x8b" + bytes(100)), LOADED_DTB)

    def test_unconditional_bootm_is_refused(self):
        ini = self.edit("if itest.s ${pp_lz} == 1; then bootm 0x03e80000 - ${dtb_loadaddr}; setenv pp_lz fallback; fi",
                        "bootm 0x03e80000 - ${dtb_loadaddr}")
        with self.assertRaisesRegex(builder.BuildError, "bootm must appear once"):
            builder.check_boot_scripts(self.on_boot(ini), LOADED_DTB)

    def test_bootm_without_the_size_check_is_refused(self):
        size = f"0x{len(self.uimg):x}"
        ini = self.edit(f"if itest ${{pp_lzsz}} == {size}; then setenv pp_lz 1; fi", "setenv pp_lz 1")
        with self.assertRaisesRegex(builder.BuildError, "size check"):
            builder.check_boot_scripts(self.on_boot(ini), LOADED_DTB)

    def test_size_check_must_be_the_size_on_boot(self):
        with self.assertRaisesRegex(builder.BuildError, "wrong-sized file"):
            builder.check_boot_scripts(self.on_boot(**{builder.UIMAGE_NAME: self.uimg + b"x"}))
        with self.assertRaisesRegex(builder.BuildError, "wrong-sized file"):
            builder.check_boot_scripts(self.on_boot(**{builder.UIMAGE_NAME: self.uimg[:-1]}))

    def test_uimage_must_be_on_boot(self):
        with self.assertRaisesRegex(builder.BuildError, "not on BOOT"):
            builder.check_boot_scripts(self.on_boot(**{builder.UIMAGE_NAME: None}))

    def test_bootm_of_another_address_is_refused(self):
        ini = self.edit("then bootm 0x03e80000", "then bootm 0x04000000")
        with self.assertRaisesRegex(builder.BuildError, "bootm starts 0x04000000"):
            builder.check_boot_scripts(self.on_boot(ini), LOADED_DTB)

    def test_saving_the_environment_is_refused(self):
        for command in ("saveenv", "env save"):
            ini = self.edit("setenv verify n", f"setenv verify n; {command}")
            with self.assertRaisesRegex(builder.BuildError, "environment", msg=command):
                builder.check_boot_scripts(self.on_boot(ini), LOADED_DTB)

    def test_raw_boot_ini_has_no_bootm_and_passes(self):
        raw = boot_ini(bootargs())
        self.assertNotIn(b"bootm", raw)
        self.assertEqual(builder.check_boot_scripts(self.on_boot(raw, **{builder.UIMAGE_NAME: None}), LOADED_DTB),
                         ["boot.ini"])

    def test_every_boot_ini_variant_is_checked(self):
        bad = self.edit("\nload mmc 1:1 ${loadaddr} Image\n", "\n")
        with self.assertRaisesRegex(builder.BuildError, "boot.ini.test"):
            builder.check_boot_scripts(self.on_boot(**{"boot.ini.test": bad}), LOADED_DTB)


if __name__ == "__main__":
    unittest.main()
