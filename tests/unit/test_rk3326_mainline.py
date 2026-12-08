#!/usr/bin/env python3
"""Host tests for the RK3326 mainline U-Boot (chips/rk3326/loader-mainline/, tools/build_loader_rk3326.sh) and the
image builder's side of it (image/boot/rockchip.py: the boot command, memory layout and extlinux checks; the kits'
u_boot_variant).

Run with: python3 -I tests/unit/test_rk3326_mainline.py

The recipe, tree, fragment and environment are read as text. The built loader (work/loader-build/rk3326/<loader>/) is
checked against its pins when it is there, and skipped otherwise (nothing is built here).

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
from image.boot import rockchip  # noqa: E402
from image import common, testkit  # noqa: E402
import locks  # noqa: E402

HERE = "chips/rk3326/loader-mainline"


def read(rel, mode="r"):
    with open(os.path.join(ROOT, rel), mode) as fh:
        return fh.read()


def load_module(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rk = load_module("rk_loaderimage", "tools/rk_loaderimage.py")


def env_vars(text: str) -> dict:
    """paperplane.env as U-Boot's scripts/env2string.awk makes it (after the preprocessor drops the comments): a
    line starting name= begins a variable; other lines are joined to it with one space, leading blanks dropped."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    out, name = {}, None
    for line in text.split("\n"):
        if not line.strip():
            continue
        m = re.match(r"^([^ \t=][^ =]*)=(.*)$", line)
        if m:
            name = m.group(1)
            out[name] = m.group(2)
        else:
            stripped = line.lstrip(" \t")
            out[name] = stripped if not out[name] else out[name] + " " + stripped
    return out


def fake_slot(env: dict) -> bytes:
    """A slot image's bytes holding a default environment block (name=value NUL-separated) inside other data."""
    block = b"".join(f"{k}={v}".encode() + b"\0" for k, v in env.items())
    return b"\x11" * 64 + b"\0" + block + b"\0" + b"\x22" * 64


PX30_DEFAULTS = {  # include/configs/px30_common.h ENV_MEM_LAYOUT_SETTINGS (U-Boot v2026.01)
    "scriptaddr": "0x00500000", "pxefile_addr_r": "0x00600000", "fdt_addr_r": "0x01e00000",
    "fdtoverlay_addr_r": "0x01f00000", "kernel_addr_r": "0x02080000", "ramdisk_addr_r": "0x06000000",
    "kernel_comp_addr_r": "0x08000000", "kernel_comp_size": "0x2000000",
}
OPTEE_DTB_NODE = "optee@8400000"


def tiny_dtb(reserved: list) -> bytes:
    """A minimal flattened tree with /reserved-memory children (2 address and 2 size cells), for the layout check."""
    strings = b"reg\0no-map\0"
    struct_ = bytearray()

    def u32(v):
        return v.to_bytes(4, "big")

    def begin(name):
        struct_.extend(u32(1) + name.encode() + b"\0")
        while len(struct_) % 4:
            struct_.append(0)

    def prop(nameoff, data):
        struct_.extend(u32(3) + u32(len(data)) + u32(nameoff) + data)
        while len(struct_) % 4:
            struct_.append(0)
    begin("")
    begin("reserved-memory")
    for start, size in reserved:
        begin(f"r@{start:x}")
        prop(0, start.to_bytes(8, "big") + size.to_bytes(8, "big"))
        prop(4, b"")
        struct_.extend(u32(2))
    struct_.extend(u32(2) + u32(2) + u32(9))
    rsv = b"\0" * 16
    off_rsv = 40
    off_struct = off_rsv + len(rsv)
    off_strings = off_struct + len(struct_)
    total = off_strings + len(strings)
    header = b"".join(u32(v) for v in (0xD00DFEED, total, off_struct, off_strings, off_rsv, 17, 16, 0,
                                        len(strings), len(struct_)))
    return header + rsv + bytes(struct_) + strings


class Recipe(unittest.TestCase):
    def setUp(self):
        self.recipe = json.loads(read(f"{HERE}/loader.json"))

    def test_files_and_series(self):
        for f in self.recipe["files"]:
            self.assertTrue(os.path.isfile(os.path.join(ROOT, f["file"])), f["file"])
            self.assertTrue(f["file"].startswith(HERE + "/"))
        self.assertEqual([p["file"] for p in self.recipe["patches"]], sorted(os.listdir(os.path.join(ROOT, HERE,
                                                                                                    "patches"))))
        self.assertEqual(self.recipe["fragment"], f"{HERE}/u-boot.fragment")
        self.assertEqual(self.recipe["slot"], {"load": "0x00200000", "copy_kib": 1024, "copies": 4})
        self.assertEqual(self.recipe["defconfig"], "evb-px30_defconfig")
        loaders = self.recipe["loaders"]
        self.assertEqual({n: l["trust"] for n, l in loaders.items()}, {"t4": "bl31", "t5": "bl31"})
        self.assertEqual(loaders["t4"]["config"], ["CONFIG_PAPERPLANE_NO_PRERELOC_SCAN=y"])
        self.assertEqual(loaders["t5"]["config"], ["CONFIG_PAPERPLANE_NO_PRERELOC_SCAN=y",
                                                   "CONFIG_PAPERPLANE_BOARD_F_DCACHE=y"])

    def test_t3_stays_buildable_with_its_option_off_unless_set(self):
        """t5's option (patch 1110) is in the series, defaults to off, and only loader t5 sets it: the build every
        device boots (t4) never has it."""
        series = "".join(read(f"{HERE}/patches/{p['file']}") for p in self.recipe["patches"])
        patch = read(f"{HERE}/patches/1110-arm64-data-cache-on-before-relocation.patch")
        self.assertIn("\n+config PAPERPLANE_BOARD_F_DCACHE\n", patch)
        block = patch.split("+config PAPERPLANE_BOARD_F_DCACHE\n", 1)[1].split("\n+config ", 1)[0]
        self.assertNotRegex(block, r"\n\+\s+default y")
        self.assertIn("CONFIG_PAPERPLANE_BOARD_F_DCACHE", series)
        self.assertNotIn("PAPERPLANE_BOARD_F_DCACHE", read(f"{HERE}/u-boot.fragment"))
        setters = [n for n, l in self.recipe["loaders"].items() if "CONFIG_PAPERPLANE_BOARD_F_DCACHE=y" in l["config"]]
        self.assertEqual(setters, ["t5"])
        chip = locks.read(ROOT, "chips/rk3326/chip.json")
        self.assertEqual(chip["u_boot"]["variants"]["T5"]["loader"], "t5")
        self.assertEqual(chip["device_defaults"]["boot"]["u_boot"]["variant"], "T4")

    def test_each_option_a_loader_sets_is_defined_by_a_patch_of_the_series(self):
        series = "".join(read(f"{HERE}/patches/{p['file']}") for p in self.recipe["patches"])
        for loader in self.recipe["loaders"].values():
            for line in loader["config"]:
                name = line.split("=", 1)[0][len("CONFIG_"):]
                self.assertIn(f"\n+config {name}\n", series, line)
        self.assertNotIn("1105-", " ".join(p["file"] for p in self.recipe["patches"]), "test-only stamps removed")

    def test_fragment_says_each_option_once_and_the_load_address(self):
        names = re.findall(r"^(?:# )?(CONFIG_[A-Z0-9_]+)", read(f"{HERE}/u-boot.fragment"), re.M)
        self.assertEqual(len(names), len(set(names)))
        frag = read(f"{HERE}/u-boot.fragment")
        for line in ("CONFIG_TEXT_BASE=0x00200000", "CONFIG_NR_DRAM_BANKS=2", "CONFIG_ENV_IS_NOWHERE=y",
                     "CONFIG_BOOTDELAY=0", 'CONFIG_BOOTCOMMAND="run pp_boot"', "CONFIG_SILENT_CONSOLE=y",
                     "CONFIG_SILENT_U_BOOT_ONLY=y", "# CONFIG_SYS_MALLOC_CLEAR_ON_INIT is not set",
                     "CONFIG_ROCKCHIP_RK8XX_DISABLE_BOOT_ON_POWERON=y", "# CONFIG_DEBUG_UART is not set",
                     "# CONFIG_DM_RNG is not set", "# CONFIG_BOOTSTD is not set", 'CONFIG_ENV_SOURCE_FILE="paperplane"'):
            self.assertIn(line + "\n", frag)

    def test_builder_runs_offline_and_twice(self):
        script = read("tools/build_loader_rk3326.sh")
        for part in ("--network none", "--pull=never", "--platform linux/arm64", "SOURCE_DATE_EPOCH=1794441600",
                     'REPRO="${REPRO:-1}"', "tools/rk_loaderimage.py\" pack",
                     "second_build_identical", "make -j\"$JOBS\" HOSTSTRIP=true \"$MAKE_TARGET\""):
            self.assertIn(part, script)
        self.assertEqual(self.recipe["sources"]["u-boot"], "packages/u-boot-sunxi/package.json")


class Tree(unittest.TestCase):
    def setUp(self):
        self.dts = re.sub(r"/\*.*?\*/", "", read(f"{HERE}/rk3326-paperplane.dts"), flags=re.S)

    def test_sd_slot_has_no_supplies_and_only_vccio2_is_an_io_domain(self):
        sd = re.search(r"&sdmmc \{(.*?)\n\};", self.dts, re.S).group(1)
        self.assertNotIn("vmmc-supply", sd)
        self.assertNotIn("vqmmc-supply", sd)
        self.assertNotIn("sd-uhs", sd)
        io = re.search(r"&io_domains \{(.*?)\n\};", self.dts, re.S).group(1)
        self.assertEqual(re.findall(r"(\w+)-supply", io), ["vccio2"])
        self.assertNotIn("&pmu_io_domains", self.dts)

    def test_the_one_regulator_has_no_voltage_or_boot_on(self):
        regs = re.search(r"regulators \{(.*?)\n\t\t\};", self.dts, re.S).group(1)
        self.assertEqual(re.findall(r"(\w+): (\w+) \{", regs), [("vccio_sd", "LDO_REG5")])
        for word in ("microvolt", "always-on", "boot-on", "off-in-suspend"):
            self.assertNotIn(word, regs)
        self.assertNotRegex(self.dts, r"usb_midu|BOOST|vibrat|pwm")

    def test_no_reserved_memory_and_no_clocks_before_relocation(self):
        self.assertNotIn("optee", self.dts)
        self.assertNotIn("reserved-memory", self.dts)
        dtsi = re.sub(r"/\*.*?\*/", "", read(f"{HERE}/rk3326-paperplane-u-boot.dtsi"), flags=re.S)
        for node in ("cru", "pmucru"):
            self.assertRegex(dtsi, rf"&{node} \{{\s*/delete-property/ bootph-all;\s*\}};", node)

    def test_u_boot_dtsi_keeps_the_card_mmc_0(self):
        self.assertIn('#include "rk3326-u-boot.dtsi"', read(f"{HERE}/rk3326-paperplane-u-boot.dtsi"))
        self.assertIn("mmc0 = &sdmmc;", self.dts)


class Environment(unittest.TestCase):
    """paperplane.env against the image builder's checks (rockchip.check_boot_command, check_memory)."""

    def setUp(self):
        self.env = env_vars(read(f"{HERE}/paperplane.env"))
        self.support = {"kernel_addr_c": 0x03E80000, "sys_bootm_len": 0x4000000}

    def slot(self, **change):
        env = dict(PX30_DEFAULTS, bootcmd="run pp_boot", **self.env)
        env.update(change)
        return fake_slot(env)

    def test_only_silent_verify_and_pp_boot(self):
        self.assertEqual(sorted(self.env), ["pp_boot", "silent", "verify"])
        self.assertEqual(self.env["silent"], "1")
        self.assertEqual(self.env["verify"], "n", "no CRC of the uImage's data")
        self.assertNotIn("#", read(f"{HERE}/paperplane.env").replace("#include", ""))

    def test_boot_command_matches_the_builders_addresses(self):
        report = rockchip.check_boot_command(self.slot(), self.support, True)
        self.assertEqual(report["command"], self.env["pp_boot"])
        with self.assertRaises(common.BuildError):
            rockchip.check_boot_command(self.slot(), dict(self.support, kernel_addr_c=0x04000000), True)
        broken = self.env["pp_boot"].replace("setexpr.q", "setexpr.l")
        with self.assertRaises(common.BuildError):
            rockchip.check_boot_command(self.slot(pp_boot=broken), self.support, True)
        # The slot's files, the good slot's after a trial start, then BOOT's: each sysboot with its kernel address.
        self.assertEqual([(s["partition"], s["file"], s["kernel"]) for s in report["sysboots"]],
                         [("${pp_slot}", "/boot/extlinux/extlinux.conf", "uimage"),
                          ("${pp_slot}", "/boot/extlinux/fallback.conf", "image"),
                          ("${pp_slot}", "/boot/extlinux/extlinux.conf", "uimage"),
                          ("${pp_slot}", "/boot/extlinux/fallback.conf", "image"),
                          ("1", "/extlinux/extlinux.conf", "uimage"), ("1", "/extlinux/fallback.conf", "image")])
        command = self.env["pp_boot"]
        other = command[command.index("if ppslot other"):command.index("fi;", command.index("if ppslot other")) + 3]
        for change in (command.replace("ppslot select mmc 0; ", ""),          # no boot control record read
                       command.replace(other, ""),                             # no good slot after a trial
                       command.replace("mmc 0:${pp_slot}", "mmc 0:2", 1),      # a fixed partition
                       command.replace("setenv kernel_addr_r 0x02080000; ", "", 1),  # the raw Image at the uImage's
                       command + "; sysboot mmc 0:1 any ${scriptaddr} /extlinux/other.conf"):
            with self.assertRaises(common.BuildError):
                rockchip.check_boot_command(self.slot(pp_boot=change), self.support, True)

    def test_memory_layout_stays_out_of_bl31_and_needs_a_tree_that_reserves_nothing(self):
        dtb = tiny_dtb([])
        # Six sysboots: the chosen slot's two files, the good slot's two after a trial start, BOOT's two; each
        # extlinux.conf reads the uImage at kernel_addr_c, each fallback.conf the raw Image at 0x02080000.
        sizes = {"scriptaddr": 200, "fdt_addr_r": 60000, "kernel_addr_r": [4_700_000, 12_000_000] * 3}
        report = rockchip.check_memory(self.slot(), self.env["pp_boot"], sizes, dtb)
        self.assertEqual(len(report["layouts"]), 6)
        for n, layout in enumerate(report["layouts"]):
            ranges = {w: (int(a, 16), int(b, 16)) for a, b, w in layout["ranges"]}
            self.assertEqual(ranges["kernel_comp_addr_r"], (0x0A000000, 0x0C000000))
            self.assertEqual(ranges["kernel_addr_r"],
                             (0x03E80000, 0x03E80000 + 4_700_000) if n % 2 == 0 else (0x02080000, 0x02080000 + 12_000_000))
        self.assertEqual([w for _a, _b, w in report["forbidden"]], ["BL31"])
        with self.assertRaisesRegex(common.BuildError, "overlaps BL31"):
            rockchip.check_memory(self.slot(scriptaddr="0x00100000"), self.env["pp_boot"], sizes, dtb)
        with self.assertRaisesRegex(common.BuildError, "runs past DRAM"):
            rockchip.check_memory(self.slot(ramdisk_addr_r="0x3ff00000"), self.env["pp_boot"], sizes, dtb)
        # The trust image is BL31 only: a U-Boot tree that reserves memory (an OP-TEE window) is refused.
        with self.assertRaisesRegex(common.BuildError, "BL31 only"):
            rockchip.check_memory(self.slot(), self.env["pp_boot"], sizes, tiny_dtb([(0x08400000, 0x00800000)]))


class Extlinux(unittest.TestCase):
    # The root and the start's words come from the loader (ppslot): the system partition and pp_bc.
    ARGS = "root=/dev/mmcblk0p${pp_slot} ${pp_bc} rootfstype=ext4 ro init=/init frontend=paperplane pp_testlog=1"

    def test_main_and_fallback_files(self):
        main = rockchip.extlinux_conf(self.ARGS, rockchip.UIMAGE_NAME, "rk3326-pp-r36s-g7.dtb", "1", True).decode()
        self.assertEqual(main, "LABEL paperplane\n  LINUX /boot/Image-lz4.uimg\n  FDT /boot/rk3326-pp-r36s-g7.dtb\n"
                               f"  APPEND {self.ARGS} ${{pp_sdtune}} pp_lz=1\n")
        fallback = rockchip.extlinux_conf(self.ARGS, rockchip.KERNEL_NAME, "x.dtb", "fallback", False).decode()
        self.assertIn("LINUX /boot/Image\n", fallback)
        self.assertTrue(fallback.endswith(f"APPEND {self.ARGS} pp_lz=fallback\n"))
        self.assertEqual(fallback.count("$"), 2, "the loader's two words only")

    def boot(self):
        image = bytearray(64)
        image[56:60] = b"ARM\x64"
        tree = "rk3326-pp-r36s-g7.dtb"
        return {rockchip.KERNEL_NAME: bytes(image), rockchip.UIMAGE_NAME: b"u", tree: b"d",
                rockchip.EXTLINUX_NAME: rockchip.extlinux_conf(self.ARGS, rockchip.UIMAGE_NAME, tree, "1", True),
                rockchip.EXTLINUX_FALLBACK_NAME: rockchip.extlinux_conf(self.ARGS, rockchip.KERNEL_NAME, tree,
                                                                        "fallback", True)}

    def test_the_files_on_boot_name_what_is_there(self):
        on_boot = self.boot()
        self.assertEqual(rockchip.check_extlinux_files(on_boot),
                         {rockchip.EXTLINUX_NAME: {"linux": rockchip.UIMAGE_NAME, "fdt": "rk3326-pp-r36s-g7.dtb"},
                          rockchip.EXTLINUX_FALLBACK_NAME: {"linux": "Image", "fdt": "rk3326-pp-r36s-g7.dtb"}})
        swapped = dict(on_boot, **{rockchip.EXTLINUX_NAME: on_boot[rockchip.EXTLINUX_FALLBACK_NAME]})
        # extlinux_conf never writes it: a file with the root partition fixed (the RK3326's before ppslot).
        literal = on_boot[rockchip.EXTLINUX_NAME].replace(b"root=/dev/mmcblk0p${pp_slot} ${pp_bc}",
                                                          b"root=/dev/mmcblk0p2")
        cases = (("not /boot/Image-lz4.uimg", swapped),
                 ("not in the system", {k: v for k, v in on_boot.items() if not k.endswith(".dtb")}),
                 ("must take the root from the loader", dict(on_boot, **{rockchip.EXTLINUX_NAME: literal})),
                 ("must be files in /boot/", dict(on_boot, **{rockchip.EXTLINUX_NAME: on_boot[
                     rockchip.EXTLINUX_NAME].replace(b"/boot/", b"/")})),
                 ("holds", dict(on_boot, **{"extlinux/other.conf": b""})),
                 ("not a raw arm64 Image", dict(on_boot, Image=bytes(64))),
                 ("lines", dict(on_boot, **{rockchip.EXTLINUX_NAME: b"LABEL x\n  LINUX /Image-lz4.uimg\n"})))
        for what, files in cases:
            with self.subTest(what), self.assertRaisesRegex(common.BuildError, what):
                rockchip.check_extlinux_files(files)

    def test_refusals(self):
        for args in (self.ARGS + " a=$x", self.ARGS + ' "q"', self.ARGS + "\tx", "x" * 1000,
                     self.ARGS.replace(" ${pp_bc}", ""), self.ARGS + " ${pp_bc}"):
            with self.subTest(args=args[:20]), self.assertRaises(common.BuildError):
                rockchip.extlinux_conf(args, "Image", "x.dtb", "1", True)
        with self.assertRaises(common.BuildError):
            rockchip.extlinux_conf(self.ARGS, "Image", "a b.dtb", "1", True)


class Kits(unittest.TestCase):
    def kit(self, spec):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp))
        with open(os.path.join(tmp, "kit.json"), "w") as fh:
            json.dump(spec, fh)
        return testkit.load_kit(tmp, spec["devices"][0])

    def test_kit_variant_names(self):
        base = {"format": 1, "name": "k", "devices": ["r36s"], "entries": [{"name": "t", "args": ["pp_testlog=1"]}]}
        self.assertIsNone(testkit.kit_u_boot_variant(self.kit(base)))
        self.assertEqual(testkit.kit_u_boot_variant(self.kit(dict(base, u_boot_variant="T4"))), "T4")
        for bad in ("m", "M M", 1, ""):
            with self.subTest(bad=bad), self.assertRaises(common.BuildError):
                testkit.kit_u_boot_variant(self.kit(dict(base, u_boot_variant=bad)))

    def test_a_kit_may_ask_for_the_slot_test(self):
        base = {"format": 1, "name": "k", "devices": ["r36s"], "entries": [{"name": "t", "args": ["pp_testlog=1"]}]}
        kit = self.kit(dict(base, slot_test=True))
        self.assertEqual(testkit.kit_test_words(kit, "pp_testlog=1"), (True, [], None))
        self.assertEqual(common.root_extras(None, kit, {}, "d")["slot_test"], True)
        self.assertEqual(common.root_extras(None, self.kit(base), {}, "d")["slot_test"], False)
        with self.assertRaisesRegex(common.BuildError, "slot_test must be true or false"):
            self.kit(dict(base, slot_test="yes"))
        with self.assertRaisesRegex(common.BuildError, "an H700 kit's keys"):
            testkit.kit_test_words(self.kit(dict(base, sequence=False)), "pp_testlog=1")

    def test_a_kit_may_add_frontend_words_with_the_test_word(self):
        base = {"format": 1, "name": "k", "devices": ["r36s"]}
        words = ("pp_ignore_power=1",)
        entry = lambda *args: dict(base, entries=[{"name": "t", "args": list(args)}])
        self.assertEqual(testkit.kit_test_words(self.kit(entry("pp_ignore_power=1", "pp_testlog=1")), "pp_testlog=1",
                                                words), (True, ["pp_ignore_power=1"], None))
        self.assertEqual(testkit.kit_test_words(self.kit(entry()), "pp_testlog=1", words), (False, [], None))
        for args, why in ((("pp_ignore_power=1",), "only with pp_testlog=1"),
                          (("pp_testlog=1", "pp_hwtest=1"), "only pp_testlog=1, pp_ignore_power=1"),
                          (("pp_testlog=1", "pp_testlog=1"), "each once")):
            with self.subTest(args=args), self.assertRaisesRegex(common.BuildError, why):
                testkit.kit_test_words(self.kit(entry(*args)), "pp_testlog=1", words)
        # Without the chip's list, only the test word.
        with self.assertRaisesRegex(common.BuildError, "only pp_testlog=1, each once"):
            testkit.kit_test_words(self.kit(entry("pp_testlog=1", "pp_ignore_power=1")), "pp_testlog=1")

    def test_the_soak_kits_differ_in_the_variant_only(self):
        kits = {v: json.loads(read(f"tests/kits/soak-{v.lower()}/kit.json")) for v in ("T4", "T5")}
        for v, soak in kits.items():
            self.assertEqual((soak["u_boot_variant"], soak["soak_test"], soak["text_menu"]), (v, True, True))
            self.assertNotIn("reboot_test", soak, "the soak test keeps the frontend; the reboot test leaves it")
            self.assertEqual(soak["entries"], [{"name": "test", "args": ["pp_testlog=1"]}])
            self.assertEqual(soak["devices"], ["a10mini-v4", "r36s"])
            for dev in soak["devices"]:
                kit = testkit.load_kit(os.path.join(ROOT, f"tests/kits/soak-{v.lower()}"), dev)
                self.assertEqual(testkit.kit_u_boot_variant(kit), v)
        self.assertEqual({k: x for k, x in kits["T4"].items() if k not in ("name", "comment", "u_boot_variant")},
                         {k: x for k, x in kits["T5"].items() if k not in ("name", "comment", "u_boot_variant")})
        self.assertEqual(sorted(n for n in os.listdir(os.path.join(ROOT, "tests", "kits")) if "uboot" in n), [])


class BuiltLoader(unittest.TestCase):
    """The chip's variants T4 and T5, their pins file and lock, and the builds in work/ when present."""

    def test_variants_t4_t5_are_their_pins_files_builds(self):
        chip = locks.read(ROOT, "chips/rk3326/chip.json")
        variants = chip["u_boot"]["variants"]
        self.assertEqual(sorted(variants), ["T4", "T5"])
        for name, loader in (("T4", "t4"), ("T5", "t5")):
            m = variants[name]
            self.assertEqual((m["pins_file"], m["default_dir"], m["loader"]),
                             (f"{HERE}/pins.json", "work/loader-build/rk3326", loader))
            files = rockchip.variant_files(name, m)
            self.assertEqual(files["slot_pin"]["path"], f"work/loader-build/rk3326/{loader}/uboot.img")
            self.assertIs(m["malloc_clear"], False, "the malloc area is not cleared at start")
        self.assertEqual(chip["device_defaults"]["boot"]["u_boot"]["variant"], "T4", "T4 is every device's U-Boot")
        self.assertEqual(chip["device_defaults"]["boot"]["u_boot"]["slot_sha256"], variants["T4"]["sha256"])
        self.assertEqual(chip["loader"]["range_sha256"], variants["T4"]["loader_range_sha256"])
        for dev in ("a10mini-v4", "r36s"):
            loader = json.loads(read(f"devices/{dev}/default.json"))["default"]["loader"]
            self.assertEqual((loader["variant"], loader["slot_sha256"], loader["loader_range_sha256"]),
                             ("T4", variants["T4"]["sha256"], variants["T4"]["loader_range_sha256"]))
            self.assertTrue(loader["evidence"].startswith("Hardware verified for t2"), dev)
            self.assertIn("t4 itself: boots to the menu" if dev == "a10mini-v4" else
                          "Proposed until its first boot", loader["evidence"])

    def test_the_builds_in_work_are_the_pinned_ones(self):
        for name in ("T4", "T5"):
            with self.subTest(name):
                self.check_build(name)

    def check_build(self, name):
        chip = locks.read(ROOT, "chips/rk3326/chip.json")
        m = chip["u_boot"]["variants"][name]
        folder = os.path.join(ROOT, m["default_dir"], m["loader"])
        if not os.path.isfile(os.path.join(folder, "uboot.img")):
            self.skipTest(f"no build in {folder} (tools/build_loader_rk3326.sh {m['loader']})")
        pins = locks.read(ROOT, m["pins_file"])["outputs"][m["loader"]]
        for file_name in ("uboot.img", "u-boot-dtb.bin", ".config", "u-boot.dtb"):
            with open(os.path.join(folder, file_name), "rb") as fh:
                data = fh.read()
            self.assertEqual((hashlib.sha256(data).hexdigest(), len(data)),
                             (pins[file_name]["sha256"], pins[file_name]["size"]), file_name)
        with open(os.path.join(folder, "uboot.img"), "rb") as fh:
            img = fh.read()
        with open(os.path.join(folder, "u-boot-dtb.bin"), "rb") as fh:
            payload = fh.read()
        self.assertEqual(rk.pack(payload, 0x00200000, 1024, 4), img)
        command = rockchip.boot_command(img)
        self.assertEqual(command, env_vars(read(f"{HERE}/paperplane.env"))["pp_boot"])
        env = rockchip.environment(img)
        self.assertEqual(env["scriptaddr"], 0x00500000)
        with open(os.path.join(folder, "u-boot.dtb"), "rb") as fh:
            dtb = fh.read()
        reserved = [(a, b) for a, b, _w in rockchip.dtb_reserved_regions(dtb)]
        self.assertEqual(reserved, [])
        self.assertIn(b"\0verify=n\0", img[:rockchip.UBOOT_SLOT_COPY_BYTES])
        with open(os.path.join(folder, ".config")) as fh:
            config = fh.read()
        for line in ("CONFIG_SILENT_U_BOOT_ONLY=y", "# CONFIG_SYS_MALLOC_CLEAR_ON_INIT is not set", "CONFIG_CMD_PPSLOT=y",
                     "CONFIG_FS_EXT4=y", "# CONFIG_EXT4_WRITE is not set"):
            self.assertIn(line + "\n", config)
        self.assertEqual("CONFIG_PAPERPLANE_NO_PRERELOC_SCAN=y\n" in config, name in ("T4", "T5"))
        self.assertEqual("CONFIG_PAPERPLANE_BOARD_F_DCACHE=y\n" in config, name == "T5")


if __name__ == "__main__":
    unittest.main()
