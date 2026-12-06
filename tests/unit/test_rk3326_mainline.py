#!/usr/bin/env python3
"""Host tests for the RK3326 mainline U-Boot (chips/rk3326/loader-mainline/, tools/build_loader_rk3326.sh) and the
image builder's side of it (image/boot/bootini.py: the boot command, memory layout and extlinux checks; the kits'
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
from image.boot import bootini  # noqa: E402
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
        self.assertEqual({n: l["trust"] for n, l in loaders.items()}, {"t1": "bl31", "t2": "bl31", "t3": "bl31"})
        self.assertEqual(loaders["t1"]["config"], [])
        self.assertEqual(loaders["t2"]["config"], ["CONFIG_PAPERPLANE_NO_PRERELOC_SCAN=y"])
        self.assertEqual(loaders["t3"]["config"], ["CONFIG_PAPERPLANE_NO_PRERELOC_SCAN=y",
                                                   "CONFIG_PAPERPLANE_BOARD_F_DCACHE=y"])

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
    """paperplane.env against the image builder's checks (bootini.check_mainline_boot_command, check_mainline_memory)."""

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
        self.assertEqual(self.env["verify"], "n", "as U-Boot D's boot.ini: no CRC of the uImage's data")
        self.assertNotIn("#", read(f"{HERE}/paperplane.env").replace("#include", ""))

    def test_boot_command_matches_the_builders_addresses(self):
        report = bootini.check_mainline_boot_command(self.slot(), self.support, True)
        self.assertEqual(report["command"], self.env["pp_boot"])
        with self.assertRaises(common.BuildError):
            bootini.check_mainline_boot_command(self.slot(), dict(self.support, kernel_addr_c=0x04000000), True)
        broken = self.env["pp_boot"].replace("setexpr.q", "setexpr.l")
        with self.assertRaises(common.BuildError):
            bootini.check_mainline_boot_command(self.slot(pp_boot=broken), self.support, True)

    def test_memory_layout_stays_out_of_bl31_and_optee(self):
        dtb = tiny_dtb([(0x08400000, 0x00800000)])
        sizes = {"scriptaddr": 200, "fdt_addr_r": 60000, "kernel_addr_r": [4_700_000, 12_000_000]}
        report = bootini.check_mainline_memory(self.slot(), self.env["pp_boot"], sizes, dtb)
        self.assertEqual(len(report["layouts"]), 2)
        first = {w: (int(a, 16), int(b, 16)) for a, b, w in report["layouts"][0]["ranges"]}
        self.assertEqual(first["kernel_comp_addr_r"], (0x0A000000, 0x0C000000))
        self.assertEqual(first["kernel_addr_r"][0], 0x03E80000)
        second = {w: (int(a, 16), int(b, 16)) for a, b, w in report["layouts"][1]["ranges"]}
        self.assertEqual(second["kernel_addr_r"][0], 0x02080000)
        # px30_common.h's own unpack room covers OP-TEE: without pp_boot's setenv it is refused.
        plain = self.env["pp_boot"].replace("setenv kernel_comp_addr_r 0x0a000000;", "")
        with self.assertRaisesRegex(common.BuildError, "kernel_comp_addr_r .* overlaps OP-TEE"):
            bootini.check_mainline_memory(self.slot(), plain, sizes, dtb)
        with self.assertRaisesRegex(common.BuildError, "does not reserve OP-TEE"):
            bootini.check_mainline_memory(self.slot(), self.env["pp_boot"], sizes, tiny_dtb([]))
        with self.assertRaisesRegex(common.BuildError, "overlaps BL31"):
            bootini.check_mainline_memory(self.slot(scriptaddr="0x00100000"), self.env["pp_boot"], sizes, dtb)
        # A BL31-only trust image: OP-TEE's window is free, and a tree that still reserves it is refused.
        report = bootini.check_mainline_memory(self.slot(), plain, sizes, tiny_dtb([]), optee=False)
        self.assertEqual([w for _a, _b, w in report["forbidden"]], ["BL31"])
        with self.assertRaisesRegex(common.BuildError, "BL31-only"):
            bootini.check_mainline_memory(self.slot(), self.env["pp_boot"], sizes, dtb, optee=False)


class Extlinux(unittest.TestCase):
    ARGS = "root=/dev/mmcblk0p2 rootfstype=ext4 ro init=/init frontend=paperplane pp_testlog=1"

    def test_main_and_fallback_files(self):
        main = bootini.extlinux_conf(self.ARGS, bootini.UIMAGE_NAME, "rk3326-pp-r36s-g7.dtb", "1", True).decode()
        self.assertEqual(main, "LABEL paperplane\n  LINUX /Image-lz4.uimg\n  FDT /rk3326-pp-r36s-g7.dtb\n"
                               f"  APPEND {self.ARGS} ${{pp_sdtune}} pp_lz=1\n")
        fallback = bootini.extlinux_conf(self.ARGS, bootini.KERNEL_NAME, "x.dtb", "fallback", False).decode()
        self.assertIn("LINUX /Image\n", fallback)
        self.assertTrue(fallback.endswith(f"APPEND {self.ARGS} pp_lz=fallback\n"))
        self.assertNotIn("$", fallback)

    def test_refusals(self):
        for args in (self.ARGS + " a=$x", self.ARGS + ' "q"', self.ARGS + "\tx", "x" * 1000):
            with self.subTest(args=args[:20]), self.assertRaises(common.BuildError):
                bootini.extlinux_conf(args, "Image", "x.dtb", "1", True)
        with self.assertRaises(common.BuildError):
            bootini.extlinux_conf(self.ARGS, "Image", "a b.dtb", "1", True)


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
        self.assertEqual(testkit.kit_u_boot_variant(self.kit(dict(base, u_boot_variant="T2"))), "T2")
        for bad in ("m", "M M", 1, ""):
            with self.subTest(bad=bad), self.assertRaises(common.BuildError):
                testkit.kit_u_boot_variant(self.kit(dict(base, u_boot_variant=bad)))

    def test_the_kits_differ_in_the_variant_only(self):
        kits = {v: json.loads(read(f"tests/kits/uboot-{v.lower()}/kit.json")) for v in ("D", "DB", "T1", "T2", "T3")}
        for v, kit in kits.items():
            self.assertEqual(kit["u_boot_variant"], v)
            for key in set(kit) | set(kits["D"]):
                if key not in ("name", "comment", "u_boot_variant"):
                    self.assertEqual(kit.get(key), kits["D"].get(key), (v, key))
        chip = locks.read(ROOT, "chips/rk3326/chip.json")
        self.assertEqual(sorted(chip["u_boot"]["variants"]), ["D", "DB", "T1", "T2", "T3"])

    def test_the_soak_kits_are_t2s_and_t3s_with_the_soak_test(self):
        kits = {v: json.loads(read(f"tests/kits/soak-{v.lower()}/kit.json")) for v in ("T2", "T3")}
        for v, soak in kits.items():
            base = json.loads(read(f"tests/kits/uboot-{v.lower()}/kit.json"))
            self.assertEqual((soak["u_boot_variant"], soak["soak_test"]), (v, True))
            self.assertNotIn("reboot_test", soak, "the soak test keeps the frontend; the reboot test leaves it")
            for key in ("devices", "text_menu", "entries"):
                self.assertEqual(soak[key], base[key], (v, key))
            for dev in soak["devices"]:
                kit = testkit.load_kit(os.path.join(ROOT, f"tests/kits/soak-{v.lower()}"), dev)
                self.assertEqual(testkit.kit_u_boot_variant(kit), v)
        self.assertEqual({k: x for k, x in kits["T2"].items() if k not in ("name", "comment", "u_boot_variant")},
                         {k: x for k, x in kits["T3"].items() if k not in ("name", "comment", "u_boot_variant")})


class BuiltLoader(unittest.TestCase):
    """The chip's mainline variants T1, T2 and T3, their pins file and lock, and the builds in work/ when present."""

    def test_variants_t1_t2_t3_are_their_pins_files_builds(self):
        chip = locks.read(ROOT, "chips/rk3326/chip.json")
        variants = chip["u_boot"]["variants"]
        self.assertEqual({v: bootini.variant_trust(e) for v, e in variants.items()},
                         {"D": "optee", "DB": "bl31", "T1": "bl31", "T2": "bl31", "T3": "bl31"})
        self.assertEqual({k: variants["DB"][k] for k in ("package", "output", "config", "sha256")},
                         {k: variants["D"][k] for k in ("package", "output", "config", "sha256")}, "DB is D's U-Boot")
        for name, loader in (("T1", "t1"), ("T2", "t2"), ("T3", "t3")):
            m = variants[name]
            self.assertEqual((m["pins_file"], m["default_dir"], m["loader"]),
                             (f"{HERE}/pins.json", "work/loader-build/rk3326", loader))
            files = bootini.mainline_variant_files(name, m)
            self.assertEqual(files["slot_pin"]["path"], f"work/loader-build/rk3326/{loader}/uboot.img")
            self.assertIs(m["malloc_clear"], False, "as U-Boot D: the malloc area is not cleared at start")
            with self.assertRaisesRegex(common.BuildError, "trust"):
                bootini.mainline_variant_files(name, dict(m, trust="optee"))
        self.assertEqual(chip["device_defaults"]["boot"]["u_boot"]["variant"], "D", "D stays the default")
        for dev in ("a10mini-v4", "r36s"):
            self.assertEqual(json.loads(read(f"devices/{dev}/default.json"))["default"]["loader"]["variant"], "D")

    def test_the_builds_in_work_are_the_pinned_ones(self):
        for name in ("T1", "T2", "T3"):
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
        command = bootini.mainline_boot_command(img)
        self.assertEqual(command, env_vars(read(f"{HERE}/paperplane.env"))["pp_boot"])
        env = bootini.mainline_environment(img)
        self.assertEqual(env["scriptaddr"], 0x00500000)
        with open(os.path.join(folder, "u-boot.dtb"), "rb") as fh:
            dtb = fh.read()
        reserved = [(a, b) for a, b, _w in bootini.dtb_reserved_regions(dtb)]
        self.assertEqual(reserved, [])
        self.assertIn(b"\0verify=n\0", img[:bootini.UBOOT_SLOT_COPY_BYTES])
        with open(os.path.join(folder, ".config")) as fh:
            config = fh.read()
        for line in ("CONFIG_SILENT_U_BOOT_ONLY=y", "# CONFIG_SYS_MALLOC_CLEAR_ON_INIT is not set"):
            self.assertIn(line + "\n", config)
        self.assertEqual("CONFIG_PAPERPLANE_NO_PRERELOC_SCAN=y\n" in config, name in ("T2", "T3"))
        self.assertEqual("CONFIG_PAPERPLANE_BOARD_F_DCACHE=y\n" in config, name == "T3")


if __name__ == "__main__":
    unittest.main()
