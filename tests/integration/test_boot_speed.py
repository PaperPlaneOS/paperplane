#!/usr/bin/env python3
"""Host checks of the boot options: the device's boot section, the LZ4 kernel and the extlinux files that boot it, and
the U-Boot slot guard.

    python3 -I tests/integration/test_boot_speed.py

Each boot guard of image/boot/rockchip.py is shown refusing a bad case. Tests skip without the Linux 7.2 kernel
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
# A hash no variant has, for the refusals (the vendor U-Boot's slot).
UBOOT_OTHER_SHA256 = "1434d8cac7a4c3c520eba2759b2026a1621b8e95a79f916303609245680ff6cd"
# Variant T4, every RK3326 device's U-Boot.
UBOOT_T4_SHA256 = "d28fff098fd6e8361060d1e3b3c952eec08bb1b8a141e29c93383025b2f38bf2"
# The Linux 7.2 kernel (g7, the default) and its uImage, made with lz4 v1.10.0 by the builder's own make_lz4_uimage:
# the images' Image-lz4.uimg.
TESTED_UIMAGE_SHA256 = "5ae8d7dcb55b920bd55497616c542409533e7a46e96c9fe5b6d77359b37edef7"
TESTED_KERNEL_SHA256 = "63d00a2101c87e7ef5b205ed70d5b358069f29e1aa8cb49465239740cf365b21"
# Linux 7.2's tree.
KERNEL_DTB = "rk3326-pp-a10mini-v4-g7.dtb"


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


builder = load("image.boot.rockchip", "image/boot/rockchip.py")
common = sys.modules["image.common"]
PINS = builder.load_pins()
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import scratch_data  # noqa: E402  (a scratch copy of a device's data)
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
fetch = sys.modules["fetch"]




def uboot_source(test, *rels) -> list:
    """The text of files of U-Boot v2026.01, the source of the RK3326 loader (packages/u-boot-sunxi/package.json
    source), read from its archive in the download cache; the test skips without it."""
    with open(os.path.join(ROOT, "packages", "u-boot-sunxi", "package.json")) as fh:
        src = json.load(fh)["source"]
    path = fetch.entry_path(src["sha256"])
    if not os.path.isfile(path):
        test.skipTest(f"{src['saved_as']} is not in the download cache ({fetch.cache_dir()}): "
                      "tools/build_loader_h700.sh gets it")
    files = fetch.tar_files(path, rels)
    return [files[rel].decode() for rel in rels]


KERNEL_IMAGE = os.path.join(ROOT, PINS["kernel"]["default_dir"], *PINS["kernel"]["image"].split("/"))
KERNEL_TREE = os.path.join(ROOT, PINS["kernel"]["default_dir"], *PINS["kernel"]["tree"].split("/"))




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

    def test_v4_record_is_t4_and_lz4_with_the_soak_pending(self):
        """T4 with the LZ4 7.2 kernel (t2, the same build without ppslot, has booted); its soak is pending. Pending prints the warning
        on every build."""
        boot = builder.load_boot_record(DEVICE, PINS)
        self.assertEqual(boot["record"]["kernel_format"], "lz4")
        self.assertEqual(boot["variant_name"], "T4")
        self.assertEqual(boot["record"]["u_boot"]["slot_sha256"], UBOOT_T4_SHA256)
        self.assertFalse(boot["record"]["u_boot"]["malloc_clear"])
        self.assertEqual(boot["record"]["soak"]["status"], "pending")
        self.assertEqual(boot["source"], "devices/a10mini-v4/device.json")
        self.assertEqual(len(boot["warnings"]), 1)
        self.assertIn("soak pending for U-Boot T4", boot["warnings"][0])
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

    def test_an_unnamed_device_file_is_refused(self):
        pins = copy.deepcopy(PINS)
        pins["device"]["files"].remove("device.json")
        with self.assertRaisesRegex(builder.BuildError, "not named"):
            common.load_device_facts(DEVICE, pins)

    def test_wrong_u_boot_hash_in_the_record_is_refused(self):
        record = self.v4()
        record["u_boot"]["slot_sha256"] = UBOOT_OTHER_SHA256
        tmp, pins = self.device_dir(record)
        with self.assertRaisesRegex(builder.BuildError, "is not variant T4's"):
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

    def test_a_config_without_lz4_or_itest_refuses_lz4(self):
        boot = builder.load_boot_record(DEVICE, PINS)
        for key, value in (("CONFIG_LZ4", "n"), ("CONFIG_CMD_SYSBOOT", "n"), ("CONFIG_CMD_BOOTM", "n"),
                           ("CONFIG_CMD_SETEXPR", "n"), ("CONFIG_FIT_SIGNATURE", "y")):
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

class RebootPowerCut(unittest.TestCase):
    """The boot section's reboot_sd_powercut: its checks, the config the image gets, and its absence."""

    device_dir = BootRecord.device_dir
    v4 = BootRecord.v4

    V4_FIELD = {"host": "ff370000.dwmmc", "second_host": "ff380000.mmc", "driver": "dwmmc_rockchip", "cut_ms": 300, "regulator": "vcc_sd"}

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
                                                 "regulator=vcc_sd", "second=ff380000.mmc"])
        field.pop("second_host")
        self.assertNotIn("second", builder.sd_powercut_conf(field, "x"))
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
            ("host", dict(self.V4_FIELD, host="../ff370000.dwmmc")),
            ("host", dict(self.V4_FIELD, host="dwmmc@ff370000")),
            ("host", dict(self.V4_FIELD, host="ff370000.dwmmc x")),
            ("second_host", dict(self.V4_FIELD, second_host="../ff380000.mmc")),
            ("second_host", dict(self.V4_FIELD, second_host="ff370000.dwmmc")),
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
        self.assertEqual(found["second_dtb_node"], "/mmc@ff380000")
        with self.assertRaisesRegex(builder.BuildError, "second_host ff123400.mmc: 0 nodes named mmc@ff123400"):
            builder.check_sd_powercut(dict(self.V4_FIELD, second_host="ff123400.mmc"), dtb, "test.dtb", kernel)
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
    """check_uboot_slot: the slot holds the recorded variant."""

    def loader(self, variant):
        v = PINS["u_boot"]["variants"][variant]
        files = builder.variant_files(variant, v)
        if not os.path.isfile(os.path.join(ROOT, files["slot_pin"]["path"])):
            needs.missing(f"no {files['slot_pin']['path']}: tools/build_loader_rk3326.sh {files['loader']}")
        return builder.assemble_loader(ROOT, PINS["loader"], dict(v, slot_pin=files["slot_pin"]))

    def test_the_variant_assembles_to_its_pinned_range(self):
        self.assertEqual(sorted(PINS["u_boot"]["variants"]), ["T4", "T5"], "T5 only for a test kit that names it")
        loader = self.loader("T4")
        first = (builder.UBOOT_SLOT_SECTOR - 64) * 512
        slot = loader[first:first + builder.UBOOT_SLOT_SECTORS * 512]
        self.assertEqual(hashlib.sha256(slot).hexdigest(), UBOOT_T4_SHA256)
        self.assertEqual(PINS["u_boot"]["variants"]["T4"]["loader_range_sha256"], PINS["loader"]["range_sha256"])

    def test_t2_record_with_another_u_boot_in_the_slot_is_refused(self):
        boot = builder.load_boot_record(DEVICE, PINS)
        loader = bytearray(self.loader("T4"))
        at = (builder.UBOOT_SLOT_SECTOR - 64) * 512 + 4096
        loader[at] ^= 1
        with self.assertRaisesRegex(builder.BuildError, "U-Boot slot holds [0-9a-f]{64}, but devices/a10mini-v4"):
            builder.check_uboot_slot(bytes(loader), boot)
        with self.assertRaisesRegex(builder.BuildError, "but devices/a10mini-v4"):
            builder.check_uboot_slot(self.loader("T5"), boot)

    def test_slot_report_names_the_logger_value(self):
        boot = builder.load_boot_record(DEVICE, PINS)
        report = builder.check_uboot_slot(self.loader("T4"), boot)
        # The value the boot records carry with T4: u_boot_slot=crc32:1f323b66.
        self.assertEqual(report["slot_header_crc32"], "1f323b66")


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
        """tools/uboot-lz4-host/u-boot: the U-Boot files the image builders read (the decoder's), byte for byte the
        pinned source's, and nothing else."""
        kept = os.path.join(ROOT, sys.modules["image.common"].UBOOT_FILES, "u-boot")
        rels = sorted(os.path.relpath(os.path.join(d, n), kept).replace(os.sep, "/")
                      for d, _dirs, names in os.walk(kept) for n in names)
        self.assertEqual(rels, ["include/u-boot/lz4.h", "lib/lz4.c", "lib/lz4_wrapper.c"])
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
        self.assertEqual(builder.parse_uimage(uimg)["name"], "PaperPlane 63d00a21 lz4")
        self.assertEqual(builder.parse_uimage(uimg)["load"], 0x02200000, "text_offset 0: 2 MiB above loadaddr")




if __name__ == "__main__":
    unittest.main()
