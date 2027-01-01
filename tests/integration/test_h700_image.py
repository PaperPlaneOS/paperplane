#!/usr/bin/env python3
"""Host checks of tools/build_image.py --device rg-sp (RG SP images and test images).

Run with: python3 -I tests/integration/test_h700_image.py

Inputs from outside the repository (kernel Images, DTBs, the default loader, a minimal frontend) are stand-ins made
here, laid out as the kernel build's folder is; the rest (system/, devices/rg-sp/, the build cache) is used as it is.
Needs mke2fs, mformat, mcopy, lz4 and cc. Passing shows the layout, not that the RG SP boots it.
"""

import contextlib
import copy
import glob
import gzip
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
import tempfile
import unittest
import unittest.mock
import zipfile

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SECTOR = 512


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
import make_panel_h700  # noqa: E402
h700 = load("image.boot.extlinux", "image/boot/extlinux.py")
common = sys.modules["image.common"]
games_lib = sys.modules["image.games"]
ports_lib = sys.modules["image.ports"]
root_lib = sys.modules["image.root"]
wireless_lib = sys.modules["image.wireless"]
bt_lib = sys.modules["image.bluetooth"]
H700_FIRMWARE = "manifest/h700-firmware.json"   # the H700's firmware manifest (wireless.firmware_manifest)
testkit = sys.modules["image.testkit"]  # the test kits, imported by the family module
inspector = load("inspect_image", "tools/inspect_image.py")
v4 = sys.modules["image.common"]
elf_deps = common.elf_deps
DEVICE = os.path.join(ROOT, "devices", "rg-sp")
# An entries file with a kernel for the fallback alone (RepositoryEntries).
ENTRIES_FALLBACK = os.path.join(ROOT, "tests", "fixtures", "h700-entries", "rg-sp-fallback.json")
# The test kit the stand-in builds start from (a current kit; each test changes a copy as it needs).
KIT = os.path.join(ROOT, "tests", "kits", "rg-sp-test")
OVERLAY = os.path.join(DEVICE, "overlay")
SYSTEM = os.path.join(ROOT, "system")
DEFAULT = os.path.join(DEVICE, "default.json")
# The pins are a chip-wide part and a part per device (load_pins merges them), and only the kernel h1 and its trees
# are pinned: no fallback kernels.


def device_pins(device: str) -> dict:
    """A device's merged pins (load_pins on the part its device.json names); the module's MANIFEST is put back."""
    saved = h700.MANIFEST
    try:
        with open(os.path.join(ROOT, "devices", device, "device.json")) as fh:
            h700.MANIFEST = json.load(fh)["pins"]
        return h700.load_pins()
    finally:
        h700.MANIFEST = saved


FRONTEND_NAME = "h700test"
# A real panel table (the RG SP's, 720x480) for a scratch device: the builder reads its timing.
with open(os.path.join(ROOT, "devices", "rg-sp", "firmware", "panels", "anbernic,rg34xx-sp-v2-panel.panel"), "rb") as _fh:
    RG_SP_TABLE = _fh.read()
# The words of an entry on BOOT (a kit with a sequence); in the system's /boot the root word is the loader's
# (SYSTEM_WORDS).
BASE_WORDS = ["root=/dev/mmcblk0p2", "rootfstype=ext4", "rootwait", "ro", "init=/init",
              "fbcon=logo-pos:center,logo-count:1", "console=tty0", "quiet", "loglevel=3",
              "print-fatal-signals=1", "consoleblank=0", "vt.global_cursor_default=0",
              "video=HDMI-A-1:d"]  # the TV's word in the boot section
SYSTEM_WORDS = ["root=/dev/mmcblk0p${pp_slot}", "${pp_bc}"] + BASE_WORDS[1:]
# The panel's size, from the RG SP's display.width_px and height_px: after frontend= on every entry.
SCREEN_WORD = "pp_screen=720x480"
# The stand-in kernels' entries (stand_in_kernels): every kernel format, with and without the HDMI driver.
KERNEL_ENTRIES = [("trim", "Image-trim", "rg-sp.dtb", [], 2),
               ("trim2", "Image-trim2", "rg-sp.dtb", [], 2),
               ("trim2-initcall", "Image-trim2", "rg-sp.dtb", ["initcall_debug", "log_buf_len=4M"], 1),
               ("trim-hdmi", "Image-trimhdmi", "rg-sp-hdmi.dtb", [], 2),
               ("trim-gz", "Image-trim.gz", "rg-sp.dtb", [], 2),
               ("trim-lz4", "Image-trim.lz4", "rg-sp.dtb", [], 2)]
# lz4 1.10 declares a smaller block size in the frame for inputs under 2 MiB; the real trim
# kernel's frame has 4 MiB blocks (FLG 0x64 BD 0x70), so the stand-in trim kernel is this large.
TRIM_SIZE = 2560 * 1024
HDMI_YES = "CONFIG_DRM_SUN8I_DW_HDMI=y\n"
# The rails the stand-in loader's pin states and the RG SP's data gives (h700.MEMORY_DETECT), in uV.
RAILS = {"lpddr3": 1200000, "lpddr4": 1100000}


def typed(tree: str, kind: str = "lpddr3") -> str:
    """A tree's file on BOOT for one memory type (h700.memory_trees); the stand-in trees state LPDDR3's rail."""
    return f"{tree[:-len('.dtb')]}-{kind}.dtb"


def both(tree: str) -> set:
    """A tree's files on BOOT, one per memory type."""
    return {typed(tree, kind) for kind in h700.MEMORY_TYPES}


def fdt(tree: str) -> str:
    """extlinux's FDT path for a tree: the type U-Boot trained picks the file."""
    return f"{tree[:-len('.dtb')]}-${{memory_type}}.dtb"
HDMI_NO = "# CONFIG_DRM_SUN8I_DW_HDMI is not set\n"


# ------------------------------------------------------------- stand-ins ---

def fake_kernel(label: str, with_stamp: bool = True, size: int = 96 * 1024) -> bytes:
    """An arm64 Image header (Documentation/arch/arm64/booting.rst) and the strings the builder reads."""
    body = b"Linux version 7.2.0-pp-" + label.encode() + b" (stand-in) #1 SMP\0"
    if with_stamp:
        body += (b"pp_boot: cntfrq=%u prekernel_ms=%u hidden_kernel_ms=%u\0pp_boot: early_us %u\0"
                 b"pp_boot: panel prepare ms=%u\0pp_boot: panel enable ms=%u\0"
                 b"panels/anbernic,rg34xx-sp-v2-panel.panel\0")
    blob = bytearray(size)
    struct.pack_into("<IIQQQ", blob, 0, 0x14000000, 0, 0, size + 0x40000, 0x0A)
    blob[56:60] = b"ARM\x64"
    blob[64:64 + len(body)] = body
    return bytes(blob)


def lz4_frame(data: bytes) -> bytes:
    """LZ4 frame as the kernel build makes it (lz4 -9; 4 MiB independent blocks)."""
    result = subprocess.run(["lz4", "-9", "-B7", "-BI", "-q", "-c"], input=data, capture_output=True, check=True)
    return result.stdout


def u32(*values) -> bytes:
    return b"".join(struct.pack(">I", v) for v in values)


def dts_source(vdd_dram=1200000, reserved=True, no_map=True, hdmi=False) -> dict:
    """The small source: nested {name: (properties, children)} for fdt_blob."""
    secmon_props = {"reg": u32(0, 0x40000000, 0, 0x40000)}
    if no_map:
        secmon_props["no-map"] = b""
    root_children = {}
    if reserved:
        root_children["reserved-memory"] = (
            {"#address-cells": u32(2), "#size-cells": u32(2), "ranges": b""},
            {"secmon@40000000": (secmon_props, {})})
    status = b"okay\0" if hdmi else b"disabled\0"
    root_children["connector"] = ({"compatible": b"hdmi-connector\0", "status": status}, {})
    root_children["soc"] = ({"#address-cells": u32(1), "#size-cells": u32(1)}, {
        "hdmi@6000000": ({"compatible": b"allwinner,sun50i-h616-dw-hdmi\0", "status": status}, {}),
        "i2c@7081400": ({}, {"pmic@34": ({}, {"regulators": ({}, {
            "dcdc3": ({"regulator-name": b"vdd-dram\0",
                       "regulator-min-microvolt": u32(vdd_dram),
                       "regulator-max-microvolt": u32(vdd_dram)}, {}),
            "aldo1": ({"regulator-name": b"vcc-1v8\0"}, {})})})})})
    return ({"model": b"Anbernic RG-SP (stand-in)\0", "compatible": b"anbernic,rg-sp\0allwinner,sun50i-h700\0",
             "#address-cells": u32(2), "#size-cells": u32(2)}, root_children)


def fdt_blob(source: tuple) -> bytes:
    """A packed version 17 flattened device tree, as dtc writes one."""
    strings, offsets = bytearray(), {}
    structure = bytearray()

    def name_off(name):
        if name not in offsets:
            offsets[name] = len(strings)
            strings.extend(name.encode() + b"\0")
        return offsets[name]

    def node(name, value):
        props, children = value
        structure.extend(u32(1) + name.encode() + b"\0")
        while len(structure) % 4:
            structure.append(0)
        for pname, data in props.items():
            structure.extend(u32(3, len(data), name_off(pname)) + data)
            while len(structure) % 4:
                structure.append(0)
        for cname, cvalue in children.items():
            node(cname, cvalue)
        structure.extend(u32(2))

    node("", source)
    structure.extend(u32(9))
    rsvmap = bytes(16)
    off_rsvmap = 40
    off_struct = off_rsvmap + len(rsvmap)
    off_strings = off_struct + len(structure)
    total = off_strings + len(strings)
    header = u32(0xD00DFEED, total, off_struct, off_strings, off_rsvmap, 17, 16, 0, len(strings), len(structure))
    return header + rsvmap + bytes(structure) + bytes(strings)


def loader_config(command: str = None, **options) -> bytes:
    """A stand-in loader build's .config: CONFIG_BOOTCOMMAND (default: the one the layout needs) and the options
    check_loader_boot_command wants, each changed or left out (None) by options."""
    values = dict(h700.LOADER_CONFIG_NEEDS, CONFIG_BOOTCOMMAND=f'"{command or h700.LOADER_BOOT_COMMAND}"', **options)
    return "".join(f"{k}={v}\n" for k, v in values.items() if v is not None).encode()


LOADER_SPL = 8192   # the stand-in loader's first stage


def fake_bare_loader(size: int = 100001, spl_length: int = LOADER_SPL, checksum_ok: bool = True,
                     branch: int = 0xEA000016) -> bytes:
    """A u-boot-sunxi-with-spl.bin stand-in: an eGON header as U-Boot's mkimage writes it (tools/
    sunxi_egon.c: branch, magic, checksum over the SPL with the stamp value in its place, length),
    then bytes that end in a non-zero byte."""
    data = bytearray(size)
    seed = b"bare loader"
    for at in range(32, size, 32):
        seed = hashlib.sha256(seed).digest()
        data[at:at + 32] = seed[:min(32, size - at)]
    data[size - 1] = 0x5A
    struct.pack_into("<I8sII", data, 0, branch, b"eGON.BT0", h700.BROM_STAMP_VALUE, spl_length)
    total = sum(struct.unpack_from(f"<{spl_length // 4}I", data, 0)) & 0xFFFFFFFF
    struct.pack_into("<I", data, 12, total if checksum_ok else total ^ 1)
    return bytes(data)


def static_elf() -> bytes:
    """An ELF64 AArch64 executable header with one PT_LOAD and nothing dynamic."""
    eh = bytearray(64)
    eh[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<HHIQQQIHHHHHH", eh, 16, 2, 183, 1, 0x400000, 64, 0, 0, 64, 56, 1, 64, 0, 0)
    ph = struct.pack("<IIQQQQQQ", 1, 5, 0, 0x400000, 0x400000, 184, 184, 0x1000)
    return bytes(eh) + ph + bytes(64)


def dynamic_elf() -> bytes:
    """The same with a PT_INTERP: a program that needs ld-linux and libraries."""
    interp = b"/lib/ld-linux-aarch64.so.1\0"
    eh = bytearray(64)
    eh[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<HHIQQQIHHHHHH", eh, 16, 2, 183, 1, 0x400000, 64, 0, 0, 64, 56, 2, 64, 0, 0)
    data_at = 64 + 2 * 56
    ph = struct.pack("<IIQQQQQQ", 3, 4, data_at, data_at, data_at, len(interp), len(interp), 1)
    ph += struct.pack("<IIQQQQQQ", 1, 5, 0, 0x400000, 0x400000, data_at + len(interp),
                      data_at + len(interp), 0x1000)
    return bytes(eh) + ph + interp


# The small start-up BusyBox (manifest busybox_boot). Builds here use a stand-in: a static ELF whose
# applet table is the pinned list, and a pin naming it by path, which quiet_build and DefaultInputs.build give
# the builder (games.load_busybox_boot_pin and games.busybox_boot_file mocked: the real pin names the build cache's
# file, packages/busybox). The real pin and file: BusyBoxBootPin.
BB_APPLETS = ["ash", "busybox", "insmod", "mkdir", "mkfifo", "mount", "rm", "setsid", "sh", "sleep", "stty"]
BB_BOOT_SHA256 = "b16c83fb72202dd0f7223d97cc5bf61954355732b16027ac481de07e1c714e6f"   # WP1's musl build


def fake_busybox_boot(applets=tuple(BB_APPLETS)) -> bytes:
    return static_elf() + b"busybox-boot stand-in\0" + games_lib.applet_table(list(applets))


def busybox_boot_pin(path: str, applets=tuple(BB_APPLETS)) -> dict:
    """The pin load_busybox_boot_pin would return for the file at path."""
    with open(path, "rb") as fh:
        data = fh.read()
    return {"path": path, "variant": "musl", "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
            "applets": sorted(applets), "pins_file": "packages/busybox/pins.json"}


def fake_frontend(path: str, binary: bytes) -> None:
    """A minimal frontend folder as common.load_frontend reads it."""
    os.makedirs(os.path.join(path, "overlay", "frontend", FRONTEND_NAME))
    os.makedirs(os.path.join(path, "release"))
    with open(os.path.join(path, "overlay", "frontend", FRONTEND_NAME, "start.sh"), "w") as fh:
        fh.write("#!/bin/sh\nexec /frontend/h700test/home/menu\n")
    zip_path = os.path.join(path, "release", "h700test.zip")
    with zipfile.ZipFile(zip_path, "w") as archive:
        info = zipfile.ZipInfo("menu", date_time=(2026, 11, 12, 0, 0, 0))
        info.external_attr = (stat.S_IFREG | 0o755) << 16
        archive.writestr(info, binary)
    with open(zip_path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    spec = {"format": 1, "name": FRONTEND_NAME, "build_prefix": "ht",
            "release": {"asset": "h700test.zip", "cache_path": "release/h700test.zip", "sha256": digest},
            "zip_prefix": "", "root_path": f"/frontend/{FRONTEND_NAME}/home", "files": ["menu"],
            "game_partition_dirs": ["Roms", "Roms/GBA"]}
    with open(os.path.join(path, "frontend.json"), "w") as fh:
        json.dump(spec, fh, indent=1)


class Inputs:
    """The stand-ins in one temporary folder; kdir is laid out as the H700 kernel build's folder."""

    def __init__(self, tmp: str) -> None:
        self.tmp = tmp
        self.kdir = os.path.join(tmp, "kernel")
        for label, config in (("control", HDMI_YES), ("trim", HDMI_NO), ("trim2", HDMI_NO),
                              ("trim-hdmi", HDMI_YES), ("trim2-hdmi", HDMI_YES)):
            self.put(f"{label}/Image", fake_kernel(label, size=TRIM_SIZE if label in ("trim", "trim2-hdmi")
                                                   else 96 * 1024))
            self.put(f"{label}/.config", ("CONFIG_ARM64=y\n" + config).encode())
        for label in ("trim", "trim2-hdmi"):
            raw = self.read(f"{label}/Image")
            self.put(f"{label}/Image.gz", gzip.compress(raw, mtime=0))
            self.put(f"{label}/Image.lz4", lz4_frame(raw))
        self.put("rg-sp.dtb", fdt_blob(dts_source()))
        self.put("rg-sp-hdmi.dtb", fdt_blob(dts_source(hdmi=True)))
        self.frontend = os.path.join(tmp, "frontend")
        fake_frontend(self.frontend, static_elf())
        self.busybox_boot = os.path.join(tmp, "busybox-build", "musl", "busybox-boot")
        os.makedirs(os.path.dirname(self.busybox_boot))
        with open(self.busybox_boot, "wb") as fh:
            fh.write(fake_busybox_boot())
        self.bb_pin = busybox_boot_pin(self.busybox_boot)
        self.count = 0
        self.dflt = None

    def put(self, rel: str, data: bytes) -> str:
        path = os.path.join(self.kdir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def read(self, rel: str) -> bytes:
        with open(os.path.join(self.kdir, rel), "rb") as fh:
            return fh.read()

    def write(self, name: str, data: bytes) -> str:
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def kit(self, change=None, base: str = KIT) -> str:
        """A copy of a test kit's folder (its kit.json), changed by change(spec), in the temporary folder."""
        with open(os.path.join(base, testkit.KIT_FILE)) as fh:
            spec = json.load(fh)
        if change:
            change(spec)
        self.count += 1
        path = os.path.join(self.tmp, f"kit-{self.count}")
        os.makedirs(path)
        with open(os.path.join(path, testkit.KIT_FILE), "w") as fh:
            json.dump(spec, fh)
        return path

    def default(self) -> "DefaultInputs":
        """The stand-ins of the repository's default (its loader, kernel and device tree), made once."""
        if self.dflt is None:
            self.dflt = DefaultInputs(self)
        return self.dflt


def stand_in_kernels(spec: dict) -> None:
    """A kit change: the kit's own kernels and device trees, the stand-ins (KERNEL_ENTRIES), in place of the default
    pair."""
    spec["kernels"] = {"Image-trim": {"source": "trim/Image"}, "Image-trim2": {"source": "trim2/Image"},
                       "Image-trimhdmi": {"source": "trim-hdmi/Image"},
                       "Image-trim.gz": {"source": "trim/Image.gz", "format": "gzip", "unpacks_to": "trim/Image"},
                       "Image-trim.lz4": {"source": "trim/Image.lz4", "format": "lz4", "unpacks_to": "trim/Image"}}
    spec["device_trees"] = {"rg-sp.dtb": {"source": "rg-sp.dtb", "hdmi": False},
                            "rg-sp-hdmi.dtb": {"source": "rg-sp-hdmi.dtb", "hdmi": True}}
    spec["entries"] = [{"name": n, "kernel": k, "dtb": t, "args": list(a), "boots": b} for n, k, t, a, b in KERNEL_ENTRIES]


def kit_entries(kit_dir: str, device: dict = None) -> dict:
    """The entries a kit folder gives on the repository's default slot (testkit.kit_entries), without a build."""
    device = device or h700.load_device_record(h700.load_pins())
    slot = h700.load_default(DEFAULT, device)["default"]
    return testkit.kit_entries(testkit.load_kit(kit_dir, "rg-sp"), device, h700, slot)


def quiet_build(inputs: Inputs, out: str, work: str, kit: str = None, bb_pin: dict = None, pins: dict = None,
                loader_pins: dict = None, **kw):
    """h700.build from the stand-ins: a test kit (kit, default: KIT as it is), or with from_default=True the plain
    image, on the stand-in default loader and pair (Inputs.default), with the stand-in busybox-boot pinned (or bb_pin).
    pins: the pins to build with (default: h700.load_pins(), as the caller may have patched it), with the stand-in
    default pair's pins added; loader_pins: the loader builds pinned (default: the stand-in default loader's)."""
    dflt = inputs.default()
    args = dict(kernel_dir=inputs.kdir, frontend_dir=inputs.frontend, loader_dir=dflt.loader_dir,
                default_path=dflt.path)
    if not kw.get("from_default"):
        args["kit_dir"] = kit or inputs.kit()
    args.update(kw)
    pins = dflt.pinned(pins or h700.load_pins())
    with unittest.mock.patch.object(h700, "load_built_loader_pins",
                                    return_value=dflt.loader_pins() if loader_pins is None else loader_pins), \
            unittest.mock.patch.object(h700, "load_pins", return_value=pins), \
            unittest.mock.patch.object(games_lib, "load_busybox_boot_pin", return_value=bb_pin or inputs.bb_pin), \
            unittest.mock.patch.object(games_lib, "busybox_boot_file", lambda pin, repo_root: pin["path"]), \
            contextlib.redirect_stdout(io.StringIO()):
        return h700.build(out, work, args.pop("kernel_dir"), **args)


def copy_device_overlay(path: str) -> str:
    """A copy of the device's own overlay folder, for a test's --device-overlay: an empty folder when the device has
    none (the RG SP has none)."""
    if os.path.isdir(OVERLAY):
        shutil.copytree(OVERLAY, path, symlinks=True)
    else:
        os.makedirs(path)
    return path


def need_tools():
    for tool in ("mke2fs", "mformat", "mcopy", "lz4", "cc"):
        try:
            v4.find_tool(tool)
        except v4.BuildError:
            raise unittest.SkipTest(f"{tool} not found (brew install e2fsprogs mtools lz4)")


def read_image(path: str) -> dict:
    with open(path, "rb") as fh:
        image = fh.read()
    img = inspector.Image(path)
    p1 = image[h700.LAYOUT.p1_start * SECTOR:(h700.LAYOUT.p1_start + h700.LAYOUT.p1_sectors) * SECTOR]
    reader = inspector.FatReader(img, h700.LAYOUT.p1_start * SECTOR, inspector.parse_bpb(p1[:SECTOR]), [])
    # The reader shows a short name as stored (EXTLINUX); the entry's lower-case flag makes it
    # extlinux for Linux, macOS and U-Boot (fs/fat/fat.c get_name), which also matches without case.
    fat = {lower_folder(e["path"].lstrip("/")): b"".join(reader.read_file(e["first_cluster"], e["size"]))
           for e in reader.walk() if not e["dir"]}
    dirs = {e["path"].lstrip("/") for e in reader.walk() if e["dir"]}
    p2 = bytearray(image[h700.LAYOUT.p2_start * SECTOR:(h700.LAYOUT.p2_start + h700.LAYOUT.p2_fs_sectors) * SECTOR])
    fs = v4.Ext4(p2)
    tree = fs.walk()
    # The system's /boot (the plain image and a kit without a sequence): {path below /boot: bytes}.
    system = {path[len("/boot/"):]: fs.read(ino) for path, ino in tree.items()
              if path.startswith("/boot/") and stat.S_ISREG(fs.inode(ino)["mode"])}
    return {"image": image, "fat": fat, "dirs": dirs, "p1": p1, "fs": fs, "tree": tree, "system": system}


# ------------------------------------------------------------- the loader's boot command ---

class LoaderBootCommand(unittest.TestCase):
    """check_loader_boot_command: the default loader's .config (beside its file, pinned) has the boot command this
    layout needs and the options it uses."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.loader = os.path.join(self.tmp.name, "m3i", "u-boot-sunxi-with-spl.bin")
        os.makedirs(os.path.dirname(self.loader))

    def check(self, config: bytes, pin_config: bytes = None):
        with open(os.path.join(os.path.dirname(self.loader), ".config"), "wb") as fh:
            fh.write(config)
        pin = {"config_sha256": hashlib.sha256(config if pin_config is None else pin_config).hexdigest()}
        return h700.check_loader_boot_command(self.loader, "m3i", pin)

    def test_the_layouts_command(self):
        report = self.check(loader_config())
        self.assertEqual(report["boot_command"], h700.LOADER_BOOT_COMMAND)
        self.assertTrue(report["boot_command"].startswith("ppslot select mmc 0; sysboot mmc 0:${pp_slot} any "))
        self.assertIn("ppslot other && sysboot mmc 0:${pp_slot}", report["boot_command"])

    def test_the_pinned_m3i_has_it(self):
        path = os.path.join(ROOT, "work", "loader-build", "h700", "m3i", "u-boot-sunxi-with-spl.bin")
        built = h700.load_built_loader_pins(h700.load_pins())
        if not os.path.isfile(path) or "m3i" not in built:
            self.skipTest("no m3i build in work/loader-build/h700 (tools/build_loader_h700.sh)")
        self.assertEqual(h700.check_loader_boot_command(path, "m3i", built["m3i"])["boot_command"],
                         h700.LOADER_BOOT_COMMAND)

    def test_refusals(self):
        old = "sysboot mmc 0:1 any ${scriptaddr} /extlinux/extlinux.conf; run distro_bootcmd"
        for config, pin_config, why in (
                (loader_config(old), None, "is not the one this layout needs"),
                (loader_config(h700.LOADER_BOOT_COMMAND.replace("ppslot other && ", "")), None, "not the one"),
                (loader_config(CONFIG_CMD_PPSLOT=None), None, r"lacks CONFIG_CMD_PPSLOT=y"),
                (loader_config(CONFIG_FS_EXT4="n"), None, r"lacks CONFIG_FS_EXT4=y"),
                (loader_config(), b"other", "is not the pinned build's .config")):
            with self.subTest(why):
                with self.assertRaisesRegex(h700.BuildError, why):
                    self.check(config, pin_config)
        with self.assertRaisesRegex(h700.BuildError, "its pins name no .config"):
            h700.check_loader_boot_command(self.loader, "m3i", {})
        os.unlink(os.path.join(os.path.dirname(self.loader), ".config"))
        with self.assertRaisesRegex(h700.BuildError, r"\.config is missing"):
            h700.check_loader_boot_command(self.loader, "m3i", {"config_sha256": "0" * 64})


# ------------------------------------------------------------- a kit without a sequence ---

class KitWithoutSequence(unittest.TestCase):
    """A kit with "sequence": false: one entry, booted from the system's /boot as the plain image is, with the entry's
    test words (and pp_entry=) in APPEND; BOOT has the README, the kit's test files (its boot-extra.json) and the empty
    extlinux/ folder only."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.dflt = cls.inputs.default()
        kit = os.path.join(cls.tmpdir.name, "kit-flat")
        os.makedirs(kit)
        with open(os.path.join(kit, testkit.KIT_FILE), "w") as fh:
            json.dump({"format": 1, "name": "flat", "devices": ["rg-sp"], "sequence": False,
                       "entries": [{"name": "test", "args": ["pp_testlog=1"]}],
                       "readme": ["A test image: every start is a test boot."]}, fh)
        # Test files for BOOT: one at the top, one in a folder of its own.
        cls.extra = {"setting.cfg": b'video_shader_enable = "false"\n', "kit/global.glslp": b"shaders = 1\n"}
        files = []
        for name, data in cls.extra.items():
            source = name.replace("/", "-")
            with open(os.path.join(kit, source), "wb") as fh:
                fh.write(data)
            files.append({"name": name, "source": source, "sha256": hashlib.sha256(data).hexdigest()})
        with open(os.path.join(kit, testkit.BOOT_EXTRA_SPEC), "w") as fh:
            json.dump({"format": 1, "label": "flat", "files": files}, fh)
        out = os.path.join(cls.tmpdir.name, "out-flat")
        cls.manifest = quiet_build(cls.inputs, out, os.path.join(cls.tmpdir.name, "work-flat"), kit=kit)
        for key, value in read_image(os.path.join(out, cls.manifest["image"])).items():
            setattr(cls, key, value)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_the_system_boot_has_the_entry(self):
        d = self.dflt
        self.assertEqual(set(self.system), {d.boot_kernel, "extlinux/extlinux.conf"} | both(d.boot_tree))
        lines = self.system["extlinux/extlinux.conf"].decode().splitlines()
        self.assertEqual(lines[:3], ["LABEL test", f"  LINUX /boot/{d.boot_kernel}", f"  FDT /boot/{fdt(d.boot_tree)}"])
        words = lines[3].split()[1:]
        self.assertEqual(words[:len(SYSTEM_WORDS)], SYSTEM_WORDS)
        self.assertIn("pp_testlog=1", words)
        self.assertEqual(words[-1], "pp_entry=test")

    def test_boot_has_the_readme_and_the_kits_files_only(self):
        self.assertEqual(set(self.fat), {"README.txt", "card.txt"} | set(self.extra))
        self.assertEqual(self.fat["README.txt"], b"A test image: every start is a test boot.\n")
        for name, data in self.extra.items():
            self.assertEqual(self.fat[name], data, name)
        self.assertIn("kit", {x.lower() for x in self.dirs})
        # A kit's image: a development version, and the release keys then the development key trusted
        # (image/release.py).
        self.assertEqual((self.manifest["release"]["version"], self.manifest["release"]["development"]),
                         ("0.0.1", True))
        self.assertEqual(self.manifest["release"]["update_keys"]["trusted"], ["release-1", "release-2", "development"])
        self.assertIn("extlinux", {x.lower() for x in self.dirs}, "the panel swap file's folder")
        self.assertEqual(self.manifest["entries_file"]["options"],
                         {"first_entry_own_file": False, "pp_entry_word": True, "sequence": False})
        self.assertIsNone(self.manifest["sequence"])
        self.assertIsNone(self.manifest["fallback"])

    def test_refusals(self):
        for change, why in ((dict(sequence=True), "sequence is false or absent"),
                            (dict(entries=[{"name": "a", "args": []}, {"name": "b", "args": []}]),
                             "a kit without a sequence has one entry"),
                            (dict(entries=[{"name": "a", "args": [], "boots": 2}]), "boots without a sequence")):
            with self.subTest(why), tempfile.TemporaryDirectory() as tmp:
                spec = {"format": 1, "name": "flat", "devices": ["rg-sp"], "sequence": False,
                        "entries": [{"name": "test", "args": []}], "readme": ["x"]}
                spec.update(change)
                with open(os.path.join(tmp, testkit.KIT_FILE), "w") as fh:
                    json.dump(spec, fh)
                with self.assertRaisesRegex(h700.BuildError, why):
                    kit_entries(tmp)

    def test_the_kits_files_never_replace_the_images(self):
        """A test file named as one of BOOT's own (README.txt, card.txt, any case) or in its extlinux/ folder: no image."""
        for name in ("readme.TXT", "card.txt", "extlinux/x.conf"):
            with self.subTest(name):
                kit = os.path.join(self.tmpdir.name, f"kit-bad-{len(name)}")
                os.makedirs(kit)
                with open(os.path.join(kit, testkit.KIT_FILE), "w") as fh:
                    json.dump({"format": 1, "name": "flat", "devices": ["rg-sp"], "sequence": False,
                               "entries": [{"name": "test", "args": ["pp_testlog=1"]}], "readme": ["x"]}, fh)
                with open(os.path.join(kit, "f"), "wb") as fh:
                    fh.write(b"x")
                with open(os.path.join(kit, testkit.BOOT_EXTRA_SPEC), "w") as fh:
                    json.dump({"format": 1, "label": "x", "files": [
                        {"name": name, "source": "f", "sha256": hashlib.sha256(b"x").hexdigest()}]}, fh)
                with self.assertRaisesRegex(h700.BuildError, "already on BOOT|is also a file name"):
                    quiet_build(self.inputs, os.path.join(self.tmpdir.name, f"out-bad-{len(name)}"),
                                os.path.join(self.tmpdir.name, f"work-bad-{len(name)}"), kit=kit)


# ------------------------------------------------------------- the image ---

class BuiltImage(unittest.TestCase):
    """The test kit KIT built from stand-ins on the device's default loader and pair."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.dflt = cls.inputs.default()
        with open(os.path.join(KIT, testkit.KIT_FILE)) as fh:
            cls.kit = json.load(fh)
        cls.names = [e["name"] for e in cls.kit["entries"]]
        out = os.path.join(cls.tmpdir.name, "out-a")
        cls.manifest = quiet_build(cls.inputs, out, os.path.join(cls.tmpdir.name, "work-a"))
        cls.path = os.path.join(out, cls.manifest["image"])
        for key, value in read_image(cls.path).items():
            setattr(cls, key, value)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def root_file(self, path):
        self.assertIn(path, self.tree)
        return self.fs.read(self.tree[path])

    def extlinux(self, name):
        return self.fat[name].decode("ascii")

    def test_ppupdate_on_every_root(self):
        pin = h700.load_pins()["update"]["binaries"]["ppupdate"]
        self.assertEqual(hashlib.sha256(self.root_file("/usr/sbin/ppupdate")).hexdigest(), pin["sha256"])
        self.assertEqual(self.fs.inode(self.tree["/usr/sbin/ppupdate"])["mode"] & 0o777, 0o755)
        self.assertEqual(self.manifest["update"]["sha256"], pin["sha256"])
        self.assertIn("/usr/share/paperplane/games/Update", self.tree)

    def test_ppbootctl_on_every_root(self):
        pin = h700.load_pins()["boot_control"]["binaries"]["ppbootctl"]
        self.assertEqual(hashlib.sha256(self.root_file("/usr/sbin/ppbootctl")).hexdigest(), pin["sha256"])
        self.assertEqual(self.fs.inode(self.tree["/usr/sbin/ppbootctl"])["mode"] & 0o777, 0o755)
        self.assertEqual(self.manifest["boot_control"]["sha256"], pin["sha256"])

    def test_the_loader_upgrade_on_every_root(self):
        """pploader from the build cache, the image's own loader's first stage and the loaders it may replace."""
        pin = h700.load_pins()["loader_upgrade"]["binaries"]["pploader"]
        self.assertEqual((pin["package"], pin["output"]), ("pploader", "pploader"))
        self.assertEqual(hashlib.sha256(self.root_file("/usr/sbin/pploader")).hexdigest(), pin["sha256"])
        self.assertEqual(self.fs.inode(self.tree["/usr/sbin/pploader"])["mode"] & 0o777, 0o755)
        loader, old = self.dflt.loader_bytes, self.dflt.old_loader
        stage = self.root_file("/usr/share/paperplane/loader/first-stage.bin")
        self.assertEqual(stage, self.image[8192:8192 + LOADER_SPL])
        conf = self.root_file("/usr/share/paperplane/loader/upgrade.conf")
        sha = lambda data: hashlib.sha256(data).hexdigest()
        self.assertEqual([line for line in conf.decode().splitlines() if not line.startswith("#")],
                         [f"bytes={len(loader)}", f"to={sha(loader)}", f"from={sha(old)}"])
        self.assertEqual(sha(stage + old[LOADER_SPL:]), sha(loader))
        upgrade = self.manifest["loader"]["upgrade"]
        self.assertEqual((upgrade["tool"], upgrade["sha256"], upgrade["from"]), ("/usr/sbin/pploader", pin["sha256"], ["old"]))
        self.assertEqual({path: item["sha256"] for path, item in upgrade["files"].items()},
                         {"/usr/share/paperplane/loader/first-stage.bin": sha(stage),
                          "/usr/share/paperplane/loader/upgrade.conf": sha(conf)})

    def test_pphold_on_every_root(self):
        """Tap to power: pphold from the build cache, and the chip's factory hold in the facts for the menu and
        boot.sh."""
        pin = h700.load_pins()["power_hold"]["binaries"]["pphold"]
        self.assertEqual((pin["package"], pin["output"]), ("pphold", "pphold"))
        self.assertEqual(hashlib.sha256(self.root_file("/usr/sbin/pphold")).hexdigest(), pin["sha256"])
        self.assertEqual(self.fs.inode(self.tree["/usr/sbin/pphold"])["mode"] & 0o777, 0o755)
        self.assertEqual((self.manifest["power_hold"]["tool"], self.manifest["power_hold"]["sha256"],
                          self.manifest["power_hold"]["factory_ms"]), ("/usr/sbin/pphold", pin["sha256"], 1000))
        self.assertIn("PP_POWER_ON_HOLD_MS='1000'\n", self.root_file("/etc/paperplane-device").decode())

    def test_a_sequence_keeps_every_boot_file_on_boot(self):
        """A kit with a boot sequence: the kernel, trees and entry files on BOOT as before (sequence.sh rewrites BOOT's
        extlinux.conf; the loader reaches it because the system has no /boot/extlinux/extlinux.conf), root=/dev/
        mmcblk0p2 literal, and no /boot on the root."""
        self.assertFalse([p for p in self.tree if p == "/boot" or p.startswith("/boot/")])
        self.assertEqual(self.system, {})
        self.assertIn("extlinux/extlinux.conf", self.fat)
        for name, data in self.fat.items():
            if name.startswith("extlinux/extlinux.conf"):
                text = data.decode()
                self.assertIn(" root=/dev/mmcblk0p2 ", text, name)
                self.assertNotIn("${pp_slot}", text, name)
                self.assertNotIn("LINUX /boot/", text, name)
        self.assertIsNone(self.manifest["system_boot"]["files"])
        self.assertIn("a boot sequence", self.manifest["system_boot"]["why"])

    def test_name_and_size(self):
        self.assertRegex(self.manifest["image"], r"^rgsp-h700test-ht-[0-9a-f]{8}\.img$")
        self.assertEqual(len(self.image), (h700.LAYOUT.p2_start + h700.LAYOUT.p2_fs_sectors) * SECTOR)
        with open(self.path + ".sha256") as fh:
            self.assertEqual(fh.read().split()[0], hashlib.sha256(self.image).hexdigest())
        manifest_path = self.path[:-len(".img")] + ".manifest.json"
        self.assertTrue(os.path.exists(manifest_path))
        self.assertEqual(self.manifest["entries_file"]["name"], self.kit["name"])

    def test_partition_table(self):
        mbr = self.image[:SECTOR]
        self.assertEqual(mbr[510:512], b"\x55\xaa")
        self.assertEqual(mbr[:440], common.MBR_MARKER.ljust(440, b"\0"), "the marker, no boot code")
        entries = [mbr[446 + 16 * i:462 + 16 * i] for i in range(4)]
        self.assertEqual((entries[0][0], entries[0][4]), (0, 0x0B), "p1 FAT32, not marked active")
        self.assertEqual(struct.unpack("<II", entries[0][8:16]), (32768, 524288))
        self.assertEqual((entries[1][0], entries[1][4]), (0, 0x83))
        self.assertEqual(struct.unpack("<II", entries[1][8:16]), (557056, 2097152))   # SYSTEM-A, 1 GiB
        self.assertEqual(entries[2], bytes(16), "no GAMES in the image: the first boot makes it")
        self.assertEqual((entries[3][0], entries[3][4]), (0, 0x83))
        self.assertEqual(struct.unpack("<II", entries[3][8:16]), (2654208, 2097152))  # SYSTEM-B, not in the image
        self.assertEqual(self.image[8 * SECTOR:9 * SECTOR], bytes(SECTOR), "the boot control record: zero")
        self.assertEqual(mbr[440:444], bytes.fromhex(self.manifest["build_id"][3:])[:4])

    def test_partition_layout_is_every_devices(self):
        """common.LAYOUT (SYSTEM-A and SYSTEM-B 1 GiB, the root's file system 640 MiB, GAMES' start after SYSTEM-B),
        passed as data, checked."""
        self.assertIs(h700.LAYOUT, v4.LAYOUT)
        self.assertEqual(h700.LAYOUT.fields(), {"P1_START": 32768, "P1_SECTORS": 524288, "P2_START": 557056,
                                                "P2_SECTORS": 2097152, "P2_FS_SECTORS": 1310720,
                                                "P4_START": 2654208, "P4_SECTORS": 2097152, "P3_START": 4751360,
                                                "P1_TYPE": 0x0B, "P2_TYPE": 0x83, "P4_TYPE": 0x83})
        self.assertEqual(h700.LOADER_END_SECTOR, h700.LAYOUT.p1_start)
        h700.LAYOUT.check(h700.LOADER_END_SECTOR)
        with self.assertRaisesRegex(v4.BuildError, "P3_START 4751361 is not a 4 MiB boundary"):
            v4.Layout(32768, 524288, 557056, 2097152, 1310720, 2654208, 2097152, 4751361).check(32768)

    def test_loader_at_byte_8192(self):
        """The default loader (a kit card has no other), at sector 16, zeros after it up to p1."""
        loader = self.dflt.loader_bytes
        self.assertEqual(self.image[SECTOR:8192], bytes(8192 - SECTOR), "sectors 1-15 are zero")
        self.assertEqual(self.image[8192:8192 + len(loader)], loader)
        self.assertEqual(self.image[8192 + len(loader):32768 * SECTOR], bytes(32768 * SECTOR - 8192 - len(loader)))
        self.assertEqual(loader[4:12], b"eGON.BT0")
        ldr = self.manifest["loader"]
        self.assertEqual((ldr["kind"], ldr["pinned_build"], ldr["pinned_in"], ldr["memory_maps_checked"]),
                         ("bare", self.dflt.variant, DefaultInputs.LOADER_SET, [self.dflt.variant]))
        self.assertFalse([w for w in self.manifest["warnings"] if "loader" in w])

    def test_boot_files(self):
        """The default pair, one file per entry, the fallback (the default pair outside the sequence), the sequence
        and the README."""
        d = self.dflt
        names = {f"extlinux/extlinux.conf.{n}" for n in self.names}
        self.assertEqual(set(self.fat), {d.boot_kernel, "README.txt", "card.txt", "extlinux/extlinux.conf",
                                         "extlinux/extlinux.conf.default", "extlinux/sequence.txt",
                                         "extlinux/sequence.state"} | names | both(d.boot_tree))
        self.assertEqual(self.fat[d.boot_kernel], self.inputs.read(d.kernel["file"]))
        self.assertEqual(self.fat[typed(d.boot_tree)], self.inputs.read(d.tree))
        self.assertEqual((self.manifest["fallback"]["kernel"], self.manifest["fallback"]["dtb"]),
                         (d.boot_kernel, d.boot_tree))
        self.assertEqual(self.manifest["device_default"]["notices"], [])
        self.assertEqual(p1_label(self.image), b"BOOT       ")

    def test_extlinux_folder_is_lower_case(self):
        self.assertEqual(self.dirs, {"EXTLINUX"})
        folder = [e for e in fat_root_entries(self.p1) if e[:11] == b"EXTLINUX   "]
        self.assertEqual(len(folder), 1)
        self.assertEqual(folder[0][11] & 0x10, 0x10, "a folder")
        self.assertEqual(folder[0][12] & 0x08, 0x08, "lower-case name flag: shows as extlinux")

    def test_every_entry_file(self):
        d = self.dflt
        for entry in self.kit["entries"]:
            name = entry["name"]
            with self.subTest(entry=name):
                text = self.extlinux(f"extlinux/extlinux.conf.{name}")
                lines = text.splitlines()
                self.assertEqual(lines[:3], [f"LABEL {name}", f"  LINUX /{d.boot_kernel}", f"  FDT /{fdt(d.boot_tree)}"])
                self.assertEqual(len(lines), 4)
                self.assertEqual(lines[3].split()[1:],
                                 BASE_WORDS + entry["args"] + [f"frontend={FRONTEND_NAME}", SCREEN_WORD,
                                                                 f"pp_entry={name}"])
                self.assertLessEqual(len(text.encode()), 512, "one sector: sequence.sh copies it")
                for key in ("FDTOVERLAYS", "INITRD", "DEFAULT", "TIMEOUT", "MENU", "$"):
                    self.assertNotIn(key, text.upper().split())
        fallback = self.extlinux("extlinux/extlinux.conf.default").splitlines()
        self.assertEqual(fallback[:3], ["LABEL default", f"  LINUX /{d.boot_kernel}", f"  FDT /{fdt(d.boot_tree)}"])
        self.assertEqual(fallback[3].split()[1:], BASE_WORDS + [f"frontend={FRONTEND_NAME}", SCREEN_WORD],
                         "no pp_entry, no test word")

    def test_extlinux_conf_is_the_first_entry(self):
        self.assertEqual(self.fat["extlinux/extlinux.conf"], self.fat[f"extlinux/extlinux.conf.{self.names[0]}"])
        self.assertEqual(self.manifest["extlinux_conf_is"], self.names[0])

    def test_sequence_files(self):
        self.assertEqual(self.fat["extlinux/sequence.txt"].decode(),
                         "".join(f"{e['name']} {e['boots']}\n" for e in self.kit["entries"]))
        self.assertEqual(self.fat["extlinux/sequence.state"].decode(),
                         "".join(f"{n} 0 0 pending\n" for n in self.names))

    def test_readme(self):
        text = self.fat["README.txt"].decode()
        boots = sum(e["boots"] for e in self.kit["entries"]) + 1   # and the set-up boot, which does not count
        self.assertEqual(text, "\n".join(self.kit["readme"]).replace("@TESTS@", str(len(self.names)))
                         .replace("@BOOTS@", str(boots)) + "\n")
        self.assertIn(f"{boots} boots.", text)
        self.assertNotIn("@", text)
        for name in re.findall(r"extlinux\.conf\.([a-z0-9-]+)", text):
            self.assertIn(f"extlinux/extlinux.conf.{name}", self.fat, "README names a file that is there")

    def test_loader_record_for_the_logger(self):
        conf = self.root_file("/etc/paperplane-loader").decode()
        sectors = (len(self.dflt.loader_bytes) + SECTOR - 1) // SECTOR
        want = hashlib.sha256(self.image[8192:8192 + sectors * SECTOR]).hexdigest()
        self.assertIn("LOADER_FIRST_SECTOR=16\n", conf)
        self.assertIn(f"LOADER_SECTORS={sectors}\n", conf)
        self.assertIn(f"LOADER_SHA256={want}\n", conf)


    def test_kernel_words_are_the_ones_system_reads(self):
        """init=/init is system/init; root= is what common.sh card_partition parses; frontend= is what
        boot.sh's frontend_from_cmdline takes; pp_entry= is what the logger's boot-record.sh reads (system/'s), and
        common.sh's sequence_card (shutdown.sh's and the logger's sequence step, system/'s)."""
        with open(os.path.join(SYSTEM, "lib", "paperplane", "common.sh")) as fh:
            common = fh.read()
        self.assertIn("root=/dev/*p[0-9])", common)
        self.assertIn("frontend=*) FRONTEND=${word#frontend=}", common)
        self.assertIn('case " $LINE " in *" pp_entry="*) return 0 ;; esac', common)
        logger = self.root_file("/lib/paperplane/boot-record.sh").decode()
        self.assertIn("pp_entry=*) ENTRY=${word#pp_entry=}", logger)
        self.assertIn("/init", self.tree)
        for rel in v4.overlay_files(SYSTEM):
            # system/ has sequence.sh, which names the word in its record lines (the logger reads it and passes the
            # entry), common.sh (sequence_card) and the logger (boot-record.sh reads it, logger.sh's comment names it);
            # no other file names it.
            if rel[0] in ("lib/paperplane/sequence.sh", "lib/paperplane/common.sh", "lib/paperplane/boot-record.sh",
                          "lib/paperplane/logger.sh"):
                continue
            with open(os.path.join(SYSTEM, rel[0]), "rb") as fh:
                self.assertNotIn(b"pp_entry", fh.read(), rel[0])

    def test_root_holds_system_with_the_overlay(self):
        overlay = {rel for rel, _m in v4.overlay_files(OVERLAY)}
        # A frontend image: no text menu, no reboot, soak, slot or sleep test, no Bluetooth audio measurement.
        absent = (v4.TEXT_MENU_FILES + v4.REBOOT_TEST_FILES + v4.SOAK_TEST_FILES + v4.SLOT_TEST_FILES
                  + v4.SLEEP_TEST_FILES + v4.BT_AUDIO_TEST_FILES)
        for rel in absent:
            self.assertNotIn("/" + rel, self.tree)
        for rel, _mode in v4.overlay_files(SYSTEM):
            if rel in absent:
                continue
            source = OVERLAY if rel in overlay else SYSTEM
            with open(os.path.join(source, rel), "rb") as fh:
                self.assertEqual(self.root_file("/" + rel), fh.read(), rel)
        for rel in overlay:
            with open(os.path.join(OVERLAY, rel), "rb") as fh:
                self.assertEqual(self.root_file("/" + rel), fh.read(), rel)
        # No copy of a system/ file is left (tests/unit/test_repo.py OVERLAY_SHADOWS_ALLOWED is empty; the builder
        # refuses one in the device's own overlay folder, test_own_overlay_holds_no_system_file).
        self.assertEqual(self.manifest["root"]["device_overlay_replaces"], [])
        self.assertEqual(self.manifest["root"]["device_overlay_sha256"], {})
        # init and boot.sh are system/'s on the RG SP too, and so are common.sh, shutdown.sh, logger.sh (and
        # boot-record.sh), reboottest (PP_CAP_REBOOT_TEST 0: the note and exit 1) and ppwifi (the same file as the
        # V4's; the RG SP's switches are its facts). /etc/paperplane-modules is the builder's
        # (test_the_modules_list_is_the_builders).
        for rel in ("init", "lib/paperplane/boot.sh", "lib/paperplane/common.sh", "lib/paperplane/shutdown.sh",
                    "lib/paperplane/logger.sh", "lib/paperplane/boot-record.sh", "lib/paperplane/reboottest",
                    "etc/paperplane-modules", "lib/paperplane/ppwifi"):
            self.assertNotIn(rel, overlay)
        self.assertEqual(sorted(overlay), [])
        self.assertFalse(os.path.exists(OVERLAY), "the overlay folder went with its last file")
        with open(os.path.join(SYSTEM, "lib", "paperplane", "ppwifi"), "rb") as fh:
            self.assertEqual(self.root_file("/lib/paperplane/ppwifi"), fh.read())
        # The RG SP's own three files are system/'s (every image carries them).
        for name in ("sequence.sh", "startup-record.sh", "sleep-record.sh"):
            self.assertNotIn("lib/paperplane/" + name, overlay)
            self.assertTrue(os.path.exists(os.path.join(SYSTEM, "lib", "paperplane", name)), name)

    def test_device_facts_on_the_root(self):
        """/etc/paperplane-device is devices/rg-sp/device.json as the builder writes it (0644, in the manifest's
        report); the RG SP has no hooks file."""
        pins = h700.load_pins()
        facts = v4.load_device_facts(os.path.join(ROOT, pins["device"]["path"]), pins)
        self.assertEqual(self.root_file("/etc/paperplane-device"), facts["text"].encode())
        self.assertEqual(self.fs.inode(self.tree["/etc/paperplane-device"])["mode"] & 0o777, 0o644)
        self.assertNotIn("/lib/paperplane/device-hooks.sh", self.tree)
        report = self.manifest["root"]["device_facts"]
        self.assertEqual((report["file"], report["keys"], report["hooks"]), ("/etc/paperplane-device", 48, None))  # with PP_CAP_HDMI, PP_CAP_BLUETOOTH, PP_CAP_STICKS, PP_POWER_ON_HOLD_MS
        self.assertIn("PP_RESTART_WORD='Restarting'\n", facts["text"])

    def test_overlay_names_and_modes(self):
        # The input names are the device's facts (menu.sh reads them); no overlay common.sh sets its own JOYPAD_NAME
        # or PWRKEY_NAME.
        common = self.root_file("/lib/paperplane/common.sh").decode()
        self.assertNotRegex(common, r"\b(JOYPAD_NAME|PWRKEY_NAME)\b")
        facts = self.root_file("/etc/paperplane-device").decode()
        self.assertIn("PP_INPUT_JOYPAD='gpio-keys-gamepad'\n", facts)
        self.assertIn("PP_INPUT_POWER='axp20x-pek'\n", facts)
        self.assertEqual(self.root_file("/etc/paperplane-modules"), b"")
        for path, mode in (("/lib/paperplane/logger.sh", 0o755), ("/lib/paperplane/shutdown.sh", 0o755),
                           ("/lib/paperplane/sequence.sh", 0o755), ("/lib/paperplane/common.sh", 0o644),
                           ("/etc/paperplane-modules", 0o644), ("/init", 0o755), ("/lib/paperplane/boot.sh", 0o755),
                           ("/lib/paperplane/startup-record.sh", 0o755), ("/bin/busybox-boot", 0o755)):
            self.assertEqual(self.fs.inode(self.tree[path])["mode"] & 0o777, mode, path)

    def test_the_modules_list_is_the_builders(self):
        """/etc/paperplane-modules is written by the builder from its data (none; games.stage_modules_list), not
        taken from an overlay file."""
        self.assertEqual(games_lib.MODULES_BEFORE_FRAME, ())
        self.assertEqual(games_lib.MODULES_LIST_FILE, v4.MODULES_LIST_CONF)
        self.assertFalse(os.path.exists(os.path.join(OVERLAY, *v4.MODULES_LIST_CONF.split("/"))))
        self.assertEqual(self.root_file("/" + v4.MODULES_LIST_CONF), b"")
        self.assertEqual(self.fs.inode(self.tree["/" + v4.MODULES_LIST_CONF])["mode"] & 0o777, 0o644)
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "etc"))
            with open(os.path.join(tmp, "etc", "paperplane-modules"), "w") as fh:
                fh.write("/lib/modules/x.ko\n")
            v4.write_modules_list(tmp, games_lib.MODULES_BEFORE_FRAME)
            with open(os.path.join(tmp, "etc", "paperplane-modules"), "rb") as fh:
                self.assertEqual(fh.read(), b"", "the builder's list replaces one already there")
            v4.write_modules_list(tmp, ["lib/modules/a.ko", "lib/modules/b.ko"])
            with open(os.path.join(tmp, "etc", "paperplane-modules"), "rb") as fh:
                self.assertEqual(fh.read(), b"/lib/modules/a.ko\n/lib/modules/b.ko\n")

    def test_busybox_boot_on_the_root(self):
        """/bin/busybox-boot is the pinned file, 0755, a regular file with no link to it; /bin/busybox,
        /bin/sh and the applet links are the full BusyBox as before; the three start-up scripts run it."""
        self.assertEqual(self.root_file("/bin/busybox-boot"), fake_busybox_boot())
        self.assertTrue(stat.S_ISREG(self.fs.inode(self.tree["/bin/busybox-boot"])["mode"]))
        links = [p for p in self.tree if stat.S_ISLNK(self.fs.inode(self.tree[p])["mode"])]
        self.assertFalse([p for p in links if b"busybox-boot" in self.root_file(p)])
        self.assertEqual(self.root_file("/bin/sh"), b"busybox")
        self.assertEqual(hashlib.sha256(self.root_file("/bin/busybox")).hexdigest(),
                         h700.load_pins()["busybox"]["binary_sha256"])
        bb = self.manifest["busybox_boot"]
        self.assertEqual((bb["path"], bb["mode"], bb["links"], bb["sha256"], bb["applets"]),
                         ("/bin/busybox-boot", "0755", [], self.inputs.bb_pin["sha256"], sorted(BB_APPLETS)))
        for rel in ("/init", "/lib/paperplane/boot.sh"):
            self.assertTrue(self.root_file(rel).startswith(b"#!/bin/busybox-boot sh\n"), rel)
        start = self.manifest["startup_path"]
        self.assertEqual(sorted(start), ["/frontend/h700test/start.sh", "/init", "/lib/paperplane/boot.sh"])
        self.assertEqual((start["/init"]["resolves_to"], start["/init"]["applet"]), ("/bin/busybox-boot", "sh"))
        self.assertIn(["/bin/busybox-boot", "mount"], start["/init"]["applets_named"])
        self.assertEqual((start["/frontend/h700test/start.sh"]["resolves_to"],
                          start["/frontend/h700test/start.sh"]["applet"]), ("/bin/busybox", "sh"),
                         "the stand-in frontend's #!/bin/sh: the link to the full BusyBox")

    def test_no_rockchip_register_reads_on_the_root(self):
        for rel in ("/lib/paperplane/shutdown.sh", "/lib/paperplane/logger.sh", "/lib/paperplane/sequence.sh"):
            text = "\n".join(line for line in self.root_file(rel).decode().splitlines()
                             if not line.lstrip().startswith("#"))
            self.assertNotIn("devmem", text, rel)
            self.assertNotRegex(text, r"0xff[0-9a-f]{6}", rel)
            self.assertNotIn("rk8xx_dbg", text, rel)
        # reboottest is system/'s; the V4's reads (the reset reason, the PMIC's source line) are its hooks, and the
        # RG SP has no hooks file. It is on no H700 root; system/'s file is read here.
        with open(os.path.join(SYSTEM, "lib", "paperplane", "reboottest"), encoding="utf-8") as fh:
            source = fh.read()
        text = "\n".join(line for line in source.splitlines()
                         if not line.lstrip().startswith("#"))
        for name in ("source: on=", "/sys/kernel/boot_mode", "kernel/boot_mode", "rk808", "rk8"):
            self.assertNotIn(name, text, name)
        self.assertNotIn("/lib/paperplane/device-hooks.sh", self.tree)

    def test_frontend_and_games_setup(self):
        self.assertEqual(self.root_file(f"/frontend/{FRONTEND_NAME}/home/menu"), static_elf())
        self.assertIn(f"/frontend/{FRONTEND_NAME}/start.sh", self.tree)
        self.assertIn("/usr/sbin/ppgrow", self.tree)
        layout = self.root_file("/etc/paperplane-games").decode()
        self.assertIn("P1_START=32768\n", layout)
        self.assertIn("P2_SECTORS=2097152\nP4_START=2654208\nP4_SECTORS=2097152\n", layout)
        self.assertIn("P3_START=4751360\n", layout)
        self.assertIn("/usr/share/paperplane/games/Roms/GBA", self.tree)
        self.assertEqual(self.root_file("/usr/share/paperplane/games/README.txt").decode(),
                         root_lib.games_readme_text(True, "RG SP"))

    def test_no_libraries_and_no_wifi(self):
        for path in self.tree:
            self.assertFalse(path.startswith(("/usr/lib/aarch64-linux-gnu/", "/lib/aarch64-linux-gnu/")) and
                             path not in ("/usr/lib/aarch64-linux-gnu",), path)
            self.assertFalse(path.startswith("/etc/ppwifi"), path)
            self.assertNotEqual(path, "/usr/sbin/wpa_supplicant")
        self.assertEqual(self.root_file("/etc/paperplane-build-id").decode().strip(), self.manifest["build_id"])

    def test_build_twice_gives_the_same_bytes(self):
        out = os.path.join(self.tmpdir.name, "out-b")
        second = quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-b"))
        self.assertEqual(second["image"], self.manifest["image"])
        with open(os.path.join(out, second["image"]), "rb") as fh:
            self.assertEqual(fh.read(), self.image)


class CandidateOnly(unittest.TestCase):
    """A device whose default.json has no default yet, only a candidate (a new device before its first
    boot record): a test kit builds on the candidate pair, so the first test image can be made; the plain image is
    refused unless asked for on the candidate. The candidate here is the repository's default pair, relabelled as not
    booted."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.dflt = cls.inputs.default()
        with open(DEFAULT) as fh:
            spec = json.load(fh)
        candidate = {part: dict(spec["default"][part]) for part in h700.DEFAULT_PARTS}
        spec["default"], spec["candidate"] = None, dict(candidate, picked="the test")
        cls.path = cls.inputs.write("default-candidate.json", json.dumps(spec).encode())

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_a_test_image_builds_on_the_candidate_pair(self):
        out = os.path.join(self.tmpdir.name, "out-card")
        manifest = quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-card"), default_path=self.path)
        dflt = manifest["device_default"]
        self.assertIsNone(dflt["default"])
        self.assertEqual(dflt["pair"], "candidate")
        self.assertFalse(dflt["built_from_default"])
        self.assertTrue(dflt["summary"].startswith("none yet (no boot record); candidate: loader "))
        self.assertEqual(len(dflt["notices"]), 2)
        self.assertRegex(dflt["notices"][0], r"^the device has no default yet \(.*default-candidate\.json\): this "
                                             "card boots the candidate pair$")
        self.assertEqual(dflt["notices"][1], "no extlinux/extlinux.conf.default: the device has no default yet")
        fat = read_image(os.path.join(out, manifest["image"]))["fat"]
        self.assertNotIn("extlinux/extlinux.conf.default", fat, "no default pair to fall back to")
        self.assertIn(self.dflt.boot_kernel, fat, "the candidate's kernel, named as the plain image names it")
        self.assertLessEqual(both(self.dflt.boot_tree), set(fat))
        conf = fat["extlinux/extlinux.conf"].decode("ascii")
        self.assertIn(f"/{self.dflt.boot_kernel}", conf)
        self.assertIn(f"/{fdt(self.dflt.boot_tree)}", conf)

    def test_the_plain_image_is_refused_unless_asked_for_on_the_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(h700.BuildError, "names no default yet \\(a candidate only\\): its plain "
                                        "image is built on the candidate only when asked \\(--candidate\\)"):
                quiet_build(self.inputs, os.path.join(tmp, "out"), os.path.join(tmp, "work"), from_default=True,
                            default_path=self.path)

    def test_the_plain_image_on_the_candidate_is_the_plain_image_of_that_pair(self):
        """Built on the candidate, the plain image boots what the same pair gives as a default: the same BOOT and the
        same system /boot, one entry, no README, no pp_ word. Only the manifest tells them apart."""
        work = os.path.join(self.tmpdir.name, "work-plain")
        out_c, out_d = os.path.join(self.tmpdir.name, "out-plain-c"), os.path.join(self.tmpdir.name, "out-plain-d")
        manifest = quiet_build(self.inputs, out_c, work, from_default=True, candidate=True, default_path=self.path)
        as_default = quiet_build(self.inputs, out_d, work, from_default=True)
        dflt = manifest["device_default"]
        self.assertIsNone(dflt["default"])
        self.assertEqual(dflt["pair"], "candidate")
        self.assertTrue(dflt["built_from_default"])
        self.assertEqual(len(dflt["notices"]), 1)
        self.assertRegex(dflt["notices"][0], r"^the device has no default yet \(.*default-candidate\.json\): this "
                                             "card boots the candidate pair$")
        self.assertEqual(dflt["pins_matched"], as_default["device_default"]["pins_matched"])
        self.assertEqual(manifest["entries_file"]["options"],
                         {"first_entry_own_file": False, "pp_entry_word": False, "sequence": False})
        self.assertIn("          this image is the candidate (no default yet); no README.txt on BOOT",
                      h700.summary_lines(manifest))
        self.assertIn("the candidate (no default yet) of the device's default", manifest["status"])
        image, plain = (read_image(os.path.join(out, m["image"])) for out, m in ((out_c, manifest), (out_d, as_default)))
        self.assertEqual(image["fat"], plain["fat"])
        self.assertEqual(image["system"], plain["system"])
        self.assertNotIn("README.txt", image["fat"])
        self.assertNotIn("pp_entry=", image["system"]["extlinux/extlinux.conf"].decode("ascii"))

    def test_candidate_is_only_for_the_plain_image_of_a_device_with_no_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, work = os.path.join(tmp, "out"), os.path.join(tmp, "work")
            with self.assertRaisesRegex(h700.BuildError, r"^--candidate: .*default\.json has a default\)$"):
                quiet_build(self.inputs, out, work, from_default=True, candidate=True)
            with self.assertRaisesRegex(h700.BuildError, r"^--candidate: .* with a test kit\)$"):
                quiet_build(self.inputs, out, work, candidate=True, default_path=self.path)
            self.assertFalse(os.path.exists(out))

    def test_a_candidate_with_two_kernels_gives_no_pair(self):
        with open(self.path) as fh:
            spec = json.load(fh)
        kernel = spec["candidate"].pop("kernel")
        spec["candidate"]["kernels"] = [kernel, dict(kernel, name="other", file="other/Image.lz4",
                                                     unpacks_to="other/Image")]
        path = self.inputs.write("default-two.json", json.dumps(spec).encode())
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(h700.BuildError, "its candidate has no single kernel to boot"):
                quiet_build(self.inputs, os.path.join(tmp, "out"), os.path.join(tmp, "work"), default_path=path)


class MemoryDetect(unittest.TestCase):
    """The H700 loader detects the memory type (h700.MEMORY_DETECT): the card carries each device tree once per type,
    the type whose rail the tree states with the tree's own bytes and the other type with only vdd-dram's minimum and
    maximum changed, each checked at its type's rail; extlinux's FDT path names ${memory_type}; the tree is never on
    BOOT under its own name. The loader's pin must state both rails, equal to the device's data."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.dflt = cls.inputs.default()
        cls.device = h700.load_device_record(h700.load_pins())

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_the_card_carries_the_tree_once_per_type(self):
        out = os.path.join(self.tmpdir.name, "out-detect")
        manifest = quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-detect"))
        fat = read_image(os.path.join(out, manifest["image"]))["fat"]
        tree = self.dflt.boot_tree
        self.assertNotIn(tree, fat, "never under its own name: U-Boot loads only a typed file")
        own, other = fat[typed(tree, "lpddr3")], fat[typed(tree, "lpddr4")]
        self.assertEqual(own, self.inputs.read(self.dflt.tree), "the type whose rail the tree states: its own bytes")
        self.assertEqual(len(own), len(other))
        self.assertLessEqual(sum(a != b for a, b in zip(own, other)), 8, "only the two values differ")
        self.assertEqual(h700.check_dtb(other, dict(self.device, vdd_dram=1100000))["vdd_dram"]["microvolt"], 1100000)
        with self.assertRaisesRegex(h700.BuildError, r"vdd-dram .* is 1100000-1100000 uV, not 1200000-1200000"):
            h700.check_dtb(other, dict(self.device, vdd_dram=1200000))
        for name, data in fat.items():
            if name.startswith("extlinux/extlinux.conf"):
                self.assertIn(f"FDT /{fdt(tree)}\n", data.decode("ascii"), name)
        self.assertEqual(manifest["memory_detect"]["rails_uv"], RAILS)
        files = manifest["device_trees"][tree]["memory_detect"]["files"]
        self.assertEqual({f: (r["memory_type"], r["vdd_dram"]["microvolt"]) for f, r in files.items()},
                         {typed(tree, "lpddr3"): ("lpddr3", 1200000), typed(tree, "lpddr4"): ("lpddr4", 1100000)})

    def test_refusals(self):
        pin = dict(self.dflt.loader_pins()[self.dflt.variant])
        for change, pattern in (
                ({"vdd_dram_mv_lpddr4": None}, r"detects the memory type, and its pin has no vdd_dram_mv_lpddr4"),
                ({"vdd_dram_mv_lpddr3": 1100}, r"sets 1100 mV for lpddr3, and .* memory\.vdd_dram_mv\.lpddr3 says "
                                               r"1200 mV"),
                ({"memory_type": "lpddr3"}, r"is pinned with memory_type lpddr3, not detect"),
                ({"memory_type": None}, r"is pinned with memory_type None, not detect")):
            changed = {k: v for k, v in dict(pin, **change).items() if v is not None}
            with self.subTest(pattern=pattern), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaisesRegex(h700.BuildError, pattern):
                    quiet_build(self.inputs, os.path.join(tmp, "out"), os.path.join(tmp, "work"),
                                loader_pins={self.dflt.variant: changed})
        with tempfile.TemporaryDirectory() as tmp:
            # The default's loader is refused first (check_default_loader); check_loader_memory refuses any other.
            with self.assertRaisesRegex(h700.BuildError, r"default: loader m3i is not a build pinned in"):
                quiet_build(self.inputs, os.path.join(tmp, "out"), os.path.join(tmp, "work"), loader_pins={})
        with self.assertRaisesRegex(h700.BuildError, r"only a loader build pinned in .* goes on the card"):
            h700.check_loader_memory({"kind": "bare", "variant": None, "file_sha256": "0" * 64}, self.device,
                                     h700.load_pins())

    def test_the_twin_is_the_other_rail_value_only(self):
        self.assertEqual(h700.vdd_dram_twin(fdt_blob(dts_source(1200000)), 1100000), fdt_blob(dts_source(1100000)))
        with self.assertRaisesRegex(h700.BuildError, r"0 regulators named vdd-dram"):
            source = dts_source()
            source[1]["soc"][1]["i2c@7081400"][1]["pmic@34"][1]["regulators"][1].pop("dcdc3")
            h700.vdd_dram_twin(fdt_blob(source), 1100000)

    def test_a_tree_at_lpddr4s_rail(self):
        """A tree built at LPDDR4's rail (the RG34XX's, the RG40XXH's) is LPDDR4's file; LPDDR3's is its twin."""
        blob = fdt_blob(dts_source(1100000))
        self.assertEqual(h700.tree_memory_type(blob, self.device), "lpddr4")
        self.assertEqual(h700.tree_memory_type(fdt_blob(dts_source(1200000)), self.device), "lpddr3")
        tree = {"blob": blob, "memory_type": "lpddr4"}
        files = h700.memory_trees("x.dtb", tree, self.device, h700.load_pins())
        self.assertEqual(files["x-lpddr4.dtb"]["blob"], blob)
        self.assertEqual(files["x-lpddr3.dtb"]["blob"], fdt_blob(dts_source(1200000)))
        self.assertEqual(tree["fdt"], "x-${memory_type}.dtb")
        with self.assertRaisesRegex(h700.BuildError, r"is 1000000-1000000 uV, no memory type's rail"):
            h700.tree_memory_type(fdt_blob(dts_source(1000000)), self.device)


class KitKernels(unittest.TestCase):
    """KIT with its own kernels and device trees (stand_in_kernels), built from stand-ins: raw, gzip and LZ4 kernels,
    with and without the HDMI driver, on two trees; no default pair on the card."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        out = os.path.join(cls.tmpdir.name, "out-k")
        cls.manifest = quiet_build(cls.inputs, out, os.path.join(cls.tmpdir.name, "work-k"),
                                   cls.inputs.kit(stand_in_kernels))
        for key, value in read_image(os.path.join(out, cls.manifest["image"])).items():
            setattr(cls, key, value)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_boot_files(self):
        names = {f"extlinux/extlinux.conf.{n}" for n, *_r in KERNEL_ENTRIES}
        self.assertEqual(set(self.fat) - both("rg-sp.dtb") - both("rg-sp-hdmi.dtb"),
                                        {"Image-trim", "Image-trim2", "Image-trimhdmi", "Image-trim.gz",
                                         "Image-trim.lz4", "README.txt", "card.txt",
                                         "extlinux/extlinux.conf", "extlinux/sequence.txt",
                                         "extlinux/sequence.state"} | names)
        for name, rel in (("Image-trim", "trim/Image"), ("Image-trim2", "trim2/Image"),
                          ("Image-trimhdmi", "trim-hdmi/Image"), ("Image-trim.gz", "trim/Image.gz"),
                          ("Image-trim.lz4", "trim/Image.lz4"), (typed("rg-sp.dtb"), "rg-sp.dtb"),
                          (typed("rg-sp-hdmi.dtb"), "rg-sp-hdmi.dtb")):
            self.assertEqual(self.fat[name], self.inputs.read(rel), name)

    def test_every_entry_file(self):
        for name, kernel, dtb, args, _boots in KERNEL_ENTRIES:
            with self.subTest(entry=name):
                text = self.fat[f"extlinux/extlinux.conf.{name}"].decode("ascii")
                lines = text.splitlines()
                self.assertEqual(lines[:3], [f"LABEL {name}", f"  LINUX /{kernel}", f"  FDT /{fdt(dtb)}"])
                self.assertEqual(len(lines), 4)
                self.assertEqual(lines[3].split()[1:],
                                 BASE_WORDS + args + [f"frontend={FRONTEND_NAME}", SCREEN_WORD, f"pp_entry={name}"])
                self.assertLessEqual(len(text.encode()), 512, "one sector: sequence.sh copies it")
        self.assertEqual(self.fat["extlinux/extlinux.conf"], self.fat["extlinux/extlinux.conf.trim"])
        self.assertEqual(self.manifest["extlinux_conf_is"], "trim")

    def test_sequence_files(self):
        self.assertEqual(self.fat["extlinux/sequence.txt"].decode(),
                         "".join(f"{n} {b}\n" for n, *_r, b in KERNEL_ENTRIES))
        self.assertEqual(self.fat["extlinux/sequence.state"].decode(),
                         "".join(f"{n} 0 0 pending\n" for n, *_r in KERNEL_ENTRIES))
        self.assertEqual(sum(b for *_r, b in KERNEL_ENTRIES), 11)

    def test_compressed_kernels_unpack_to_trim(self):
        trim = hashlib.sha256(self.inputs.read("trim/Image")).hexdigest()
        for name, fmt in (("Image-trim.gz", "gzip"), ("Image-trim.lz4", "lz4")):
            report = self.manifest["kernels"][name]
            self.assertEqual(report["format"], fmt)
            self.assertEqual(report["unpacked_sha256"], trim)
            self.assertEqual(report["sha256"], hashlib.sha256(self.fat[name]).hexdigest())
            self.assertEqual(report["unpack_area"][0], "0x44000000")
        self.assertEqual(self.manifest["kernels"]["Image-trim.lz4"]["frame"]["bd"], "0x70")

    def test_hdmi_pairing_in_the_manifest(self):
        by_name = {e["name"]: e for e in self.manifest["entries"]}
        self.assertTrue(by_name["trim-hdmi"]["dtb_hdmi_on"])
        self.assertTrue(by_name["trim-hdmi"]["kernel_hdmi_driver"])
        for name in ("trim", "trim2", "trim2-initcall", "trim-gz", "trim-lz4"):
            self.assertFalse(by_name[name]["dtb_hdmi_on"], name)
        self.assertEqual(set(self.manifest["device_trees"]["rg-sp-hdmi.dtb"]["hdmi_nodes"].values()), {"okay"})
        self.assertEqual(set(self.manifest["device_trees"]["rg-sp.dtb"]["hdmi_nodes"].values()), {"disabled"})

    def test_pins_are_reported(self):
        self.assertTrue(any("has no pin" in w or "not the pinned build" in w for w in self.manifest["warnings"]))

    def test_the_default_is_recorded_with_its_notices(self):
        """A card without the default kernel: the default and the candidate in its manifest; a notice, not a refusal,
        that none of its kernels is the default kernel, and no fallback entry."""
        d = self.inputs.default()
        dflt = self.manifest["device_default"]
        self.assertFalse(dflt["built_from_default"])
        self.assertEqual(dflt["candidate"], d.candidate)
        self.assertEqual(dflt["notices"], [
            f"none of this card's kernels is the default kernel ({d.kernel['name']}, {d.raw})",
            f"no extlinux/extlinux.conf.default: this card does not hold the default pair ({d.kernel['file']}, "
            f"{d.slot['device_tree']['file']}) on BOOT"])
        self.assertIsNone(self.manifest["fallback"]["file"])


class GamesReadmeName(unittest.TestCase):
    """GAMES's README.txt names the H700 device by its title (image/boot/extlinux.py load_boot): no brand, the
    RG34XX's its own name."""

    def test_each_h700_device_by_its_title(self):
        for device, first in (("rg-sp", "RG SP game partition."), ("rg34xx", "RG34XX game partition.")):
            with self.subTest(device=device):
                title = common.device_data(ROOT, device)["facts"]["PP_TITLE"]
                for frontend in (False, True):
                    self.assertTrue(root_lib.games_readme_text(frontend, title).startswith(first + " Safe to read"))


KERNEL_SUFFIX = {"raw": ("", ""), "gzip": ("-gz", ".gz"), "lz4": ("-lz4", ".lz4")}   # (entry, BOOT file)
# A candidate for the synthetic cases (a changed copy of default.json): picked, never booted.
SYNTH_CANDIDATE = {"kernel": {"name": "cand9", "file": "cand9/Image.lz4", "format": "lz4", "unpacks_to": "cand9/Image"},
                   "picked": "the test"}


def with_candidate(spec: dict) -> dict:
    """A default.json changed to have the synthetic candidate; returns the candidate."""
    spec["candidate"] = copy.deepcopy(SYNTH_CANDIDATE)
    return spec["candidate"]


# Two candidate kernels (kernels, a list, in place of kernel).
SYNTH_CANDIDATES = {"picked": "the test",
                    "kernels": [SYNTH_CANDIDATE["kernel"],
                                {"name": "cand8", "file": "cand8/Image.lz4", "format": "lz4", "unpacks_to": "cand8/Image"}]}


def with_candidates(spec: dict) -> dict:
    """A default.json changed to have the two synthetic candidate kernels; returns the candidate."""
    spec["candidate"] = copy.deepcopy(SYNTH_CANDIDATES)
    return spec["candidate"]


class DefaultInputs:
    """Stand-ins for a device default: a default.json (the repository's, or a changed copy), a
    stand-in for every kernel and device tree it names (the default's and the candidate's, by the
    file's own names; a kernel's banner is 7.2.0-pp-<its folder>), the default loader variant's file
    under a loader folder, and pins (the loader's and the manifest's) that name the stand-ins'
    hashes. Nothing here names the default's values: they come from the file, so a change of the
    default (one edit of default.json) needs no change here."""

    LOADER_SET = "outputs"   # the set the stand-in loader's pin is recorded in

    def __init__(self, inputs: Inputs, path: str = None) -> None:
        self.inputs = inputs
        self.tmp = inputs.tmp
        self.path = path or DEFAULT
        with open(self.path) as fh:
            self.spec = json.load(fh)
        self.slot, self.candidate = self.spec["default"], self.spec.get("candidate")
        self.variant = self.slot["loader"]["variant"]
        self.kernel = self.slot["kernel"]
        self.raw = self.kernel.get("unpacks_to", self.kernel["file"])
        self.tree = self.slot["device_tree"]["file"]
        self.boot_tree = self.tree.rpartition("/")[2]   # the tree may be in a kernel's folder (sd2/...)
        entry_suffix, boot_suffix = KERNEL_SUFFIX[self.kernel["format"]]
        self.entry = self.kernel["name"] + entry_suffix
        self.boot_kernel = "Image-" + self.kernel["name"] + boot_suffix
        self.uname = self.banner(self.raw)
        self.stand_ins(self.spec)
        self.loader_dir = os.path.join(self.tmp, "loader-build-default")
        self.loader = os.path.join(self.loader_dir, self.variant, "u-boot-sunxi-with-spl.bin")
        os.makedirs(os.path.dirname(self.loader), exist_ok=True)
        with open(self.loader, "wb") as fh:
            fh.write(fake_bare_loader(size=120003))
        with open(self.loader, "rb") as fh:
            self.loader_bytes = fh.read()
        # The build's .config beside it: the boot command and options the layout needs (check_loader_boot_command).
        self.loader_config = loader_config()
        with open(os.path.join(os.path.dirname(self.loader), ".config"), "wb") as fh:
            fh.write(self.loader_config)
        # The loaders it may replace in place: one that differs in its first stage alone.
        self.old_loader = fake_bare_loader(size=120003, branch=0xEA000017)[:LOADER_SPL] + self.loader_bytes[LOADER_SPL:]
        self.upgrades = {"format": 1, "first_stage_bytes": LOADER_SPL, "from": {"old": {
            "sha256": hashlib.sha256(self.old_loader).hexdigest(), "size": len(self.old_loader)}}}
        self.count = 0

    @staticmethod
    def banner(raw: str) -> str:
        return "7.2.0-pp-" + raw.split("/")[0]   # fake_kernel's banner for the folder

    def stand_ins(self, spec: dict) -> None:
        """A stand-in for each kernel file, raw Image and device tree spec names (default and
        candidate) that the kernel folder does not have yet (Inputs' own are kept)."""
        for slot in (spec.get("default") or {}, spec.get("candidate") or {}):
            for item in [slot.get("kernel")] + list(slot.get("kernels") or []):   # a candidate's kernels
                if not item:
                    continue
                raw = item.get("unpacks_to", item["file"])
                folder = raw.split("/")[0]
                if not os.path.exists(os.path.join(self.inputs.kdir, raw)):
                    self.inputs.put(raw, fake_kernel(folder, size=TRIM_SIZE))
                if not os.path.exists(os.path.join(self.inputs.kdir, folder, ".config")):
                    self.inputs.put(f"{folder}/.config", ("CONFIG_ARM64=y\n" + HDMI_YES).encode())
                if not os.path.exists(os.path.join(self.inputs.kdir, item["file"])):
                    data = self.inputs.read(raw)
                    pack = {"lz4": lz4_frame, "gzip": lambda d: gzip.compress(d, mtime=0)}[item["format"]]
                    self.inputs.put(item["file"], pack(data))
            tree = (slot.get("device_tree") or {}).get("file")
            if tree and not os.path.exists(os.path.join(self.inputs.kdir, tree)):
                # Its own bytes (the model names the file): a stand-in with another tree's hash would be
                # taken for that tree by the pins (kernel.pairings match files by their pinned hash).
                source = dts_source(hdmi=True)
                source[0]["model"] = f"Anbernic RG-SP (stand-in {tree})\0".encode()
                self.inputs.put(tree, fdt_blob(source))

    def loader_pins(self, **change) -> dict:
        pin = {"sha256": hashlib.sha256(self.loader_bytes).hexdigest(), "size": len(self.loader_bytes),
               "set": self.LOADER_SET, "memory_type": h700.MEMORY_DETECT,
               "config_sha256": hashlib.sha256(self.loader_config).hexdigest(),
               "spl_sha256": hashlib.sha256(self.loader_bytes[:LOADER_SPL]).hexdigest(),
               **{f"vdd_dram_mv_{kind}": uv // 1000 for kind, uv in RAILS.items()}}
        pins = {self.variant: pin}
        pins.update(change)
        return {k: v for k, v in pins.items() if v is not None}

    def pinned(self, pins: dict) -> dict:
        """A copy of pins with the stand-in default kernel file, raw Image and device tree pinned, the kernel's
        uname_r and the loaders the stand-in loader may replace."""
        pins = copy.deepcopy(pins)
        pins["loader_upgrade"]["loaders"] = self.upgrades_file(self.upgrades, "upgrades.json")
        sha = lambda rel: hashlib.sha256(self.inputs.read(rel)).hexdigest()
        pins["kernel"]["pins"].update({rel: sha(rel) for rel in (self.kernel["file"], self.raw, self.tree)})
        pins["kernel"]["uname_r"][self.raw] = self.uname
        return pins

    def upgrades_file(self, spec: dict, name: str) -> str:
        path = os.path.join(self.tmp, name)
        with open(path, "w") as fh:
            json.dump(spec, fh)
        return path

    def pins(self, kernel_pins: dict = None, uname: dict = None) -> dict:
        pins = self.pinned(h700.load_pins())
        for table, changes in ((pins["kernel"]["pins"], kernel_pins), (pins["kernel"]["uname_r"], uname)):
            for rel, value in (changes or {}).items():
                if value is None:
                    table.pop(rel, None)
                else:
                    table[rel] = value
        return pins

    def default(self, change=None, raw: bytes = None, stand_ins: bool = False) -> str:
        """A copy of this default.json, changed by change(spec), or raw bytes; with stand_ins, a
        stand-in for each file the copy names (a refusal test of a missing file leaves it off)."""
        self.count += 1
        path = os.path.join(self.tmp, f"default-{self.count}.json")
        if raw is None:
            spec = copy.deepcopy(self.spec)
            if change:
                change(spec)
            if stand_ins:
                self.stand_ins(spec)
            raw = json.dumps(spec).encode()
        with open(path, "wb") as fh:
            fh.write(raw)
        return path

    def build(self, out: str, work: str, default: str = None, loader_pins: dict = None, pins: dict = None, **kw):
        args = dict(kernel_dir=self.inputs.kdir, frontend_dir=self.inputs.frontend, loader_dir=self.loader_dir,
                    from_default=True, default_path=default or self.path)
        args.update(kw)
        with unittest.mock.patch.object(h700, "load_built_loader_pins",
                                        return_value=self.loader_pins() if loader_pins is None else loader_pins), \
                unittest.mock.patch.object(h700, "load_pins", return_value=pins or self.pins()), \
                unittest.mock.patch.object(games_lib, "load_busybox_boot_pin", return_value=self.inputs.bb_pin), \
                unittest.mock.patch.object(games_lib, "busybox_boot_file", lambda pin, repo_root: pin["path"]), \
                contextlib.redirect_stdout(io.StringIO()):
            return h700.build(out, work, args.pop("kernel_dir"), **args)


class DefaultImage(unittest.TestCase):
    """--default: the plain image of the default slot of the repository's default.json, from stand-ins.
    The expected loader, kernel, entry and candidate are read from the file."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.dflt = DefaultInputs(cls.inputs)
        out = os.path.join(cls.tmpdir.name, "out-default")
        cls.manifest = cls.dflt.build(out, os.path.join(cls.tmpdir.name, "work-default"))
        cls.path = os.path.join(out, cls.manifest["image"])
        for key, value in read_image(cls.path).items():
            setattr(cls, key, value)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_the_default_loader_at_sector_16(self):
        loader = self.dflt.loader_bytes
        self.assertEqual(self.image[SECTOR:8192], bytes(8192 - SECTOR), "sectors 1-15 are zero")
        self.assertEqual(self.image[8192:8192 + len(loader)], loader)
        self.assertEqual(self.image[8192 + len(loader):32768 * SECTOR], bytes(32768 * SECTOR - 8192 - len(loader)))
        ldr = self.manifest["loader"]
        self.assertEqual((ldr["kind"], ldr["pinned_build"], ldr["pinned_in"]),
                         ("bare", self.dflt.variant, DefaultInputs.LOADER_SET))
        self.assertEqual(ldr["memory_maps_checked"], [self.dflt.variant])
        self.assertEqual(self.manifest["warnings"], [])

    def test_partition_table(self):
        mbr = self.image[:SECTOR]
        self.assertEqual(mbr[:440], common.MBR_MARKER.ljust(440, b"\0"))
        self.assertEqual(mbr[510:512], b"\x55\xaa")
        entries = [struct.unpack_from("<B3xB3xII", mbr, 446 + 16 * i) for i in range(4)]
        self.assertEqual(entries, [(0, 0x0B, 32768, 524288), (0, 0x83, 557056, 2097152), (0, 0, 0, 0),
                                   (0, 0x83, 2654208, 2097152)])
        self.assertEqual(mbr[440:444], bytes.fromhex(self.manifest["build_id"][3:]))

    def test_one_entry_no_sequence_no_readme(self):
        d = self.dflt
        # The kernel, the trees and extlinux.conf in the system's /boot; BOOT has only card.txt and the empty
        # extlinux/ folder, where Linux keeps the panel swap file.
        self.assertEqual(set(self.system), {d.boot_kernel, "extlinux/extlinux.conf"} | both(d.boot_tree))
        self.assertEqual((set(self.fat), {x.lower() for x in self.dirs}), ({"card.txt"}, {"extlinux"}))
        self.assertEqual(self.fat["card.txt"], f"LAYOUT=1\nLOADER={self.dflt.variant}\nLOADER_CAPS=ppslot\n".encode())
        release = self.manifest["release"]
        # The release key only (manifest/update-keys.json), never the development key.
        self.assertEqual((release["development"], release["device"], release["chip"], release["update_keys"]["trusted"]),
                         (False, "rg-sp", "h700", ["release-1", "release-2"]))
        # The project's https update URLs (manifest/release.json), never a test server's.
        self.assertEqual(release["update"], sys.modules["image.release"].load_update_urls(False)["release_json"])
        self.assertTrue(all(url.startswith("https://") for url in release["update"].values()))
        self.assertEqual(self.manifest["boot_files"]["card.txt"]["sha256"], hashlib.sha256(self.fat["card.txt"]).hexdigest())
        self.assertEqual(self.system[d.boot_kernel], self.inputs.read(d.kernel["file"]))
        self.assertEqual(self.system[typed(d.boot_tree)], self.inputs.read(d.tree))
        lines = self.system["extlinux/extlinux.conf"].decode().splitlines()
        self.assertEqual(lines[:3], [f"LABEL {d.entry}", f"  LINUX /boot/{d.boot_kernel}",
                                     f"  FDT /boot/{fdt(d.boot_tree)}"])
        # No pp_ word on the plain image's command line but the panel's size and the loader's (no pp_entry=, no test
        # word): the root partition and the start's words come from the boot control record.
        self.assertEqual(lines[3].split()[1:], SYSTEM_WORDS + [f"frontend={FRONTEND_NAME}", SCREEN_WORD])
        self.assertNotIn("pp_", lines[3].replace(SCREEN_WORD, "").replace("${pp_slot}", "").replace("${pp_bc}", ""))
        self.assertEqual(self.manifest["system_boot"],
                         {f"/boot/{n}": {"sha256": hashlib.sha256(b).hexdigest(), "bytes": len(b)}
                          for n, b in self.system.items()})
        self.assertEqual(set(self.manifest["boot_files"]), {"card.txt"})
        self.assertEqual(len(lines), 4)
        self.assertIsNone(self.manifest["boot_readme_sha256"])
        self.assertIsNone(self.manifest["sequence"])
        self.assertEqual([e["name"] for e in self.manifest["entries"]], [d.entry])
        self.assertEqual(list(self.manifest["kernels"]), [d.boot_kernel], "never the candidate")

    def test_a_turned_panels_words(self):
        out = os.path.join(self.tmpdir.name, "turned")
        with unittest.mock.patch.object(h700, "panel_rotation", return_value=270):
            manifest = self.dflt.build(out, os.path.join(self.tmpdir.name, "work-turned"))
        text = read_image(os.path.join(out, manifest["image"]))["system"]["extlinux/extlinux.conf"].decode()
        self.assertEqual(text.splitlines()[3].split()[1:],
                         SYSTEM_WORDS + [f"frontend={FRONTEND_NAME}", SCREEN_WORD, "pp_rotate=270"])

    def test_the_kernel_runs_where_the_default_loader_unpacks_it(self):
        """Placed by the default loader's own memory map (the boot section's by_loader)."""
        kernel = self.manifest["kernels"][self.dflt.boot_kernel]
        self.assertEqual(kernel["unpacked_sha256"], hashlib.sha256(self.inputs.read(self.dflt.raw)).hexdigest())
        device = h700.load_device_record(h700.load_pins())
        mem = device["memory_maps"][self.dflt.variant]
        [place] = kernel["placement"]
        self.assertEqual((place["loader_map"], place["loaded_at"]), (self.dflt.variant, hex(mem["kernel_addr_r"])))
        if self.dflt.kernel["format"] != "raw" and mem["compressed_runs_unpacked"]:
            self.assertEqual((place["runs_at"], place["moves_in_memory"]), (hex(mem["kernel_comp_addr_r"]), []))

    def test_manifest_records_the_default(self):
        dflt = self.manifest["device_default"]
        with open(DEFAULT, "rb") as fh:
            self.assertEqual(dflt["sha256"], hashlib.sha256(fh.read()).hexdigest())
        self.assertTrue(dflt["built_from_default"])
        self.assertEqual(dflt["notices"], [])
        self.assertEqual(dflt["default"], self.dflt.slot)
        self.assertEqual(dflt["candidate"], self.dflt.candidate)
        self.assertEqual((dflt["default"]["loader"]["variant"], dflt["default"]["kernel"]["name"], dflt["uname_r"]),
                         (self.dflt.variant, self.dflt.kernel["name"], self.dflt.uname))
        self.assertEqual(dflt["pins_matched"],
                         list(dict.fromkeys([self.dflt.kernel["file"], self.dflt.raw, self.dflt.tree])))
        self.assertEqual(self.manifest["entries_file"]["options"],
                         {"first_entry_own_file": False, "pp_entry_word": False, "sequence": False})

    def test_the_root_is_unchanged_and_the_sequence_leaves_the_card_alone(self):
        """The overlay is the repository's; the image's sequence.sh (system/'s), with the image's common.sh and facts,
        given this BOOT's extlinux folder, finds no sequence and changes nothing at a power-off (step) or another
        record (show)."""
        for rel, _m in v4.overlay_files(OVERLAY):
            with open(os.path.join(OVERLAY, rel), "rb") as fh:
                self.assertEqual(self.fs.read(self.tree["/" + rel]), fh.read(), rel)
        with tempfile.TemporaryDirectory() as tmp:
            boot = os.path.join(tmp, "extlinux")
            os.makedirs(boot)
            conf = os.path.join(boot, "extlinux.conf")
            with open(conf, "wb") as fh:
                fh.write(self.system["extlinux/extlinux.conf"])
            for rel in ("/lib/paperplane/common.sh", "/lib/paperplane/sequence.sh", "/etc/paperplane-device"):
                os.makedirs(os.path.dirname(tmp + rel), exist_ok=True)
                with open(tmp + rel, "wb") as fh:
                    fh.write(self.fs.read(self.tree[rel]))
            env = {"PAPERPLANE_ROOT": tmp, "PAPERPLANE_LIB": tmp + "/lib/paperplane", "PAPERPLANE_PATH": "/bin:/usr/bin",
                   "PATH": "/bin:/usr/bin"}
            script = tmp + "/lib/paperplane/sequence.sh"
            for args in (["step", boot, self.dflt.entry, "1", "0"], ["show", boot, self.dflt.entry]):
                result = subprocess.run(["sh", script] + args, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                        env=env)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "none on this card\n", ""),
                                 args)
            self.assertEqual(os.listdir(boot), ["extlinux.conf"])
            with open(conf, "rb") as fh:
                self.assertEqual(fh.read(), self.system["extlinux/extlinux.conf"])

    def test_the_default_image_carries_busybox_boot(self):
        self.assertEqual(self.fs.read(self.tree["/bin/busybox-boot"]), fake_busybox_boot())
        self.assertEqual(self.fs.inode(self.tree["/bin/busybox-boot"])["mode"] & 0o7777, 0o755)
        self.assertEqual(self.manifest["busybox_boot"]["sha256"], self.inputs.bb_pin["sha256"])
        self.assertEqual(self.manifest["startup_path"]["/init"]["resolves_to"], "/bin/busybox-boot")

    def test_build_twice_gives_the_same_bytes(self):
        out = os.path.join(self.tmpdir.name, "out-default-b")
        second = self.dflt.build(out, os.path.join(self.tmpdir.name, "work-default-b"))
        self.assertEqual(second["image"], self.manifest["image"])
        with open(os.path.join(out, second["image"]), "rb") as fh:
            self.assertEqual(fh.read(), self.image)

    def test_with_a_candidate_or_without_only_the_default_is_built(self):
        """Synthetic copies of default.json: one with a candidate kernel (its stand-in is in the
        kernel folder), one with none. Each builds the default slot alone, the same BOOT files as the
        repository's, and records the candidate as the file has it."""
        for name, change in (("with", with_candidate), ("two", with_candidates),
                             ("without", lambda s: s.update(candidate=None)), ("absent", lambda s: s.pop("candidate"))):
            with self.subTest(candidate=name):
                path = self.dflt.default(change, stand_ins=True)
                out = os.path.join(self.tmpdir.name, f"out-default-{name}")
                manifest = self.dflt.build(out, os.path.join(self.tmpdir.name, f"work-default-{name}"), default=path)
                fat = read_image(os.path.join(out, manifest["image"]))["fat"]
                self.assertEqual(fat, self.fat)
                self.assertEqual(list(manifest["kernels"]), [self.dflt.boot_kernel])
                expected = {"with": SYNTH_CANDIDATE, "two": SYNTH_CANDIDATES}.get(name)
                self.assertEqual(manifest["device_default"]["candidate"], expected)
                for kernel in ([expected["kernel"]] if name == "with" else expected["kernels"]) if expected else []:
                    self.assertTrue(os.path.isfile(os.path.join(self.inputs.kdir, kernel["file"])),
                                    "the candidate's stand-in is there, and still not built")
                    self.assertNotIn("Image-" + kernel["name"] + ".lz4", fat)

    def test_a_kernel_carried_for_the_fallback_alone(self):
        """Every entry on a candidate kernel, the default kernel on no entry ("fallback": true). The card
        carries it, extlinux.conf.default boots it with the default tree, no entry's file names it; a kernel so marked
        that is not the default kernel is refused. Stand-ins: the default pair and the candidate kernels of the
        repository's default.json, pinned by their stand-in hashes, the candidate paired with the default tree."""
        d = self.dflt
        cand = (d.candidate or {}).get("kernels") or ([d.candidate["kernel"]] if d.candidate else [])
        if not cand:        # the repository's default.json has none: the synthetic candidate
            spec = copy.deepcopy(d.spec)
            cand = [with_candidate(spec)["kernel"]]
            d.stand_ins(spec)
        c = cand[0]
        sha = lambda rel: hashlib.sha256(self.inputs.read(rel)).hexdigest()
        pins = d.pins(kernel_pins={c["unpacks_to"]: sha(c["unpacks_to"]), c["file"]: sha(c["file"])},
                      uname={c["unpacks_to"]: d.banner(c["unpacks_to"])})
        rules = pins["kernel"]["pairings"]
        rules["kernels"][c["unpacks_to"]] = {"device_trees": [d.tree]}
        if c["unpacks_to"] not in rules["device_trees"].setdefault(d.tree, {"kernels": []})["kernels"]:
            rules["device_trees"][d.tree]["kernels"].append(c["unpacks_to"])
        ck, dk = "Image-" + c["name"] + ".lz4", d.boot_kernel

        def card(spec):
            spec["kernels"] = {dk: {"source": d.kernel["file"], "format": d.kernel["format"], "unpacks_to": d.raw,
                                    "fallback": True},
                               ck: {"source": c["file"], "format": "lz4", "unpacks_to": c["unpacks_to"]}}
            spec["device_trees"] = {d.boot_tree: {"source": d.tree, "hdmi": True}}
            spec["entries"] = [{"name": "cand", "kernel": ck, "dtb": d.boot_tree, "args": [], "boots": 1}]
            spec["readme"] = ["Copy extlinux/extlinux.conf.default over extlinux/extlinux.conf."]

        def build(kit, n):
            out = os.path.join(self.tmpdir.name, f"out-fallback-{n}")
            return out, quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, f"work-fallback-{n}"), kit,
                                    pins=pins, default_path=d.path, loader_dir=d.loader_dir)
        out, manifest = build(self.inputs.kit(card), 1)
        fat = read_image(os.path.join(out, manifest["image"]))["fat"]
        self.assertEqual(fat[dk], self.inputs.read(d.kernel["file"]), "the default kernel is on BOOT")
        self.assertEqual((manifest["fallback"]["kernel"], manifest["fallback"]["dtb"]), (dk, d.boot_tree))
        self.assertIn(f"LINUX /{dk}\n", fat["extlinux/extlinux.conf.default"].decode())
        self.assertNotIn(dk, fat["extlinux/extlinux.conf.cand"].decode())
        self.assertNotIn("none of this card's kernels is the default kernel", " ".join(manifest["device_default"]["notices"]))
        # Marked, but not the default kernel: refused.
        other = self.inputs.kit(lambda s: (card(s), s["kernels"][dk].update(source=c["file"], unpacks_to=c["unpacks_to"])))
        with self.assertRaisesRegex(v4.BuildError, rf"{re.escape(dk)} is on no entry and carried for the fallback, but "
                                                   r"extlinux/extlinux\.conf\.default does not boot it"):
            build(other, 2)


class DefaultNotices(unittest.TestCase):
    def setUp(self):
        self.device = h700.load_device_record(h700.load_pins())
        self.record = h700.load_default(DEFAULT, self.device)
        slot = self.record["default"]
        self.variant, self.name = slot["loader"]["variant"], slot["kernel"]["name"]
        self.raw = slot["kernel"].get("unpacks_to", slot["kernel"]["file"])
        self.pins = {"kernel": {"pins": {self.raw: "a" * 64}}}

    def kernels(self, *raws):
        return {f"k{i}": {"report": {"sha256": "f" * 64, "unpacked_sha256": raw, "source": "x"}}
                for i, raw in enumerate(raws)}

    def test_notices(self):
        notices = lambda loader, kernels: h700.default_notices(self.record, loader, kernels, self.pins)
        bare = lambda v: {"kind": "bare", "variant": v}
        other = "x0"
        self.assertNotEqual(other, self.variant)
        self.assertEqual(notices(bare(self.variant), self.kernels("b" * 64, "a" * 64)), [])
        self.assertEqual(notices(bare(other), self.kernels("a" * 64)),
                         [f"this card's loader ({other}) is not the default loader ({self.variant})"])
        self.assertEqual(notices(bare(None), self.kernels("a" * 64)),
                         [f"this card's loader (not a pinned build) is not the default loader ({self.variant})"])
        self.assertEqual(notices(bare(self.variant), self.kernels("b" * 64)),
                         [f"none of this card's kernels is the default kernel ({self.name}, {self.raw})"])
        raw = {"k": {"report": {"sha256": "a" * 64, "source": self.raw}}}
        self.assertEqual(notices(bare(self.variant), raw), [], "the raw Image is the default kernel in another format")

    def test_summary_with_a_candidate_and_without(self):
        slot = self.record["default"]
        pair = (f"loader {self.variant}, kernel {self.name} ({slot['kernel']['file']}), "
                f"device tree {slot['device_tree']['file']}")
        with tempfile.TemporaryDirectory() as tmp:
            spec = copy.deepcopy(self.record["spec"])
            cand = with_candidate(spec)
            path = os.path.join(tmp, "with.json")
            with open(path, "w") as fh:
                json.dump(spec, fh)
            record = h700.load_default(path, self.device)
        self.assertEqual(h700.default_summary(record),
                         f"{pair}; candidate: kernel {cand['kernel']['name']} ({cand['kernel']['file']})")
        self.assertEqual(h700.default_summary(dict(self.record, candidate=None)), f"{pair}; candidate: none")
        self.assertTrue(h700.default_summary(self.record).startswith(pair + "; candidate: "))
        two = copy.deepcopy(SYNTH_CANDIDATES)
        self.assertEqual(h700.default_summary(dict(self.record, candidate=two)),
                         f"{pair}; candidate: kernels cand9 (cand9/Image.lz4), cand8 (cand8/Image.lz4)")

    def test_summary_and_the_command_line_lines(self):
        summary = h700.default_summary(self.record)
        notice = f"this card's loader (x) is not the default loader ({self.variant})"
        manifest = {"build_id": "pp-00000000", "image": "x.img", "image_sha256": "0" * 64, "image_bytes": 1,
                    "loader": {"kind": "bare", "file_sha256": "0" * 64, "pinned_build": "x", "file_bytes": 1},
                    "warnings": [], "device_default": {"summary": summary, "file": "devices/rg-sp/default.json",
                                                       "built_from_default": False, "notices": [notice]}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for line in h700.summary_lines(manifest):
                print(line)
        self.assertIn(f"Default:  {summary} (devices/rg-sp/default.json)\n", out.getvalue())
        self.assertIn(f"Notice:   {notice}\n", out.getvalue())
        self.assertIn("Loader:   000000000000 (x, 1 bytes at sector 16)\n", out.getvalue())

    def test_the_command_line_names_no_input(self):
        """One CLI for every device (tools/build_image.py): no entries file, loader, kernel folder or library set on
        the command line; a test image is a test kit (--test KIT) on the device's default."""
        for extra in (["--entries", "x"], ["--loader", "x"], ["--loader-bin", "x"], ["--libs", "x"],
                      ["--kernel-dir", "x"], ["--default"]):
            with self.subTest(extra=extra[0]):
                result = subprocess.run(
                    [sys.executable, "-I", os.path.join(ROOT, "tools", "build_image.py"), "--device", "rg-sp",
                     "--out", os.path.join(self.id(), "never")] + extra,
                    capture_output=True, text=True, stdin=subprocess.DEVNULL)
                self.assertEqual(result.returncode, 2)
                self.assertIn("unrecognized arguments", result.stderr)
                self.assertFalse(os.path.exists(self.id()))


class DefaultRefusals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.dflt = DefaultInputs(cls.inputs)
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def refused(self, pattern, **kw):
        type(self).n += 1
        out = os.path.join(self.tmpdir.name, f"never-{self.n}")
        with self.assertRaisesRegex(v4.BuildError, pattern):
            self.dflt.build(out, os.path.join(self.tmpdir.name, "work-r"), **kw)
        self.assertFalse(os.path.exists(out) and os.listdir(out), "nothing written")

    def test_default_file_missing_or_malformed(self):
        self.refused(r"default: .*absent\.json is missing", default=os.path.join(self.tmpdir.name, "absent.json"))
        self.refused(r"default: cannot read", default=self.dflt.default(raw=b"{not json"))
        d = lambda s: s["default"]
        c = with_candidate   # the candidate cases change the synthetic candidate
        for change, pattern in (
                (lambda s: s.update(format=1), r"format 1 is not one"),
                (lambda s: s.pop("default"), r"has format, default and an optional candidate"),
                (lambda s: s.update(sha256="0" * 64), r"has format, default"),
                (lambda s: d(s).pop("device_tree"), r"default has exactly"),
                (lambda s: d(s).update(decided="x"), r"default has exactly"),
                (lambda s: d(s)["loader"].update(variant="default"), r"default\.loader\.variant must be"),
                (lambda s: d(s)["loader"].update(sha256="0" * 64), r"default\.loader has only"),
                (lambda s: d(s)["kernel"].update(name="Trim2"), r"default\.kernel\.name must be"),
                (lambda s: d(s)["kernel"].update(file="other0/Image.lz4"), r"must be paths in one kernel folder"),
                (lambda s: d(s)["kernel"].update(unpacks_to="../Image"), r"must be paths in one kernel folder"),
                (lambda s: d(s)["kernel"].update(format="lz4") or d(s)["kernel"].pop("unpacks_to", None),
                 r"a compressed kernel names its raw Image"),
                (lambda s: d(s)["kernel"].update(format="raw", unpacks_to="x/Image"), r"a raw one does not"),
                (lambda s: d(s)["kernel"].update(format="xz"), r"default\.kernel\.format 'xz'"),
                (lambda s: d(s)["device_tree"].update(file="../rg-sp-hdmi.dtb"), r"default\.device_tree\.file must be"),
                (lambda s: d(s)["device_tree"].update(file="sd2/x/rg-sp-hdmi.dtb"), r"default\.device_tree\.file must be"),
                (lambda s: s.update(candidate={"kernel": c(s)["kernel"]}), r"candidate is null, or has picked"),
                (lambda s: s.update(candidate={"picked": "x"}), r"candidate is null, or has picked"),
                (lambda s: c(s).update(note="x"), r"candidate is null, or has picked"),
                (lambda s: c(s)["kernel"].update(run="x"), r"candidate\.kernel has only"),
                (lambda s: with_candidates(s).update(kernel=SYNTH_CANDIDATE["kernel"]), r"candidate is null, or has picked"),
                (lambda s: with_candidates(s).update(kernels=[]), r"candidate\.kernels must be a non-empty list"),
                (lambda s: with_candidates(s).update(kernels={"a": 1}), r"candidate\.kernels must be a non-empty list"),
                (lambda s: (lambda c2: c2["kernels"].append(copy.deepcopy(c2["kernels"][0])))(with_candidates(s)),
                 r"candidate\.kernels names a name twice"),
                # default.json has no history key.
                (lambda s: s.update(history="devices/rg-sp/history.json"),
                 r"has format, default and an optional candidate; found")):
            with self.subTest(pattern=pattern):
                self.refused(rf"default: .*default-\d+\.json: .*{pattern}", default=self.dflt.default(change))

    def test_a_default_part_with_another_key_is_refused(self):
        for part in ("loader", "kernel", "device_tree"):
            with self.subTest(part=part):
                self.refused(rf"default\.{part} has only",
                             default=self.dflt.default(lambda s, p=part: s["default"][p].update(run="x")))

    def test_a_candidate_may_be_untested_or_absent(self):
        device = h700.load_device_record(h700.load_pins())
        for change in (lambda s: s.update(candidate=None), lambda s: s.pop("candidate")):
            record = h700.load_default(self.dflt.default(change), device)
            self.assertIsNone(record["candidate"])
        record = h700.load_default(self.dflt.default(with_candidate), device)
        self.assertEqual(record["candidate"]["kernel"]["name"], "cand9")
        record = h700.load_default(self.dflt.default(with_candidates), device)
        self.assertEqual([k["name"] for k in record["candidate"]["kernels"]], ["cand9", "cand8"])
        self.assertEqual(h700.load_default(DEFAULT, device)["candidate"], self.dflt.candidate)

    def test_loader_not_pinned_missing_or_mismatched(self):
        v = self.dflt.variant
        self.refused(rf"default: loader {re.escape(v)} is not a build pinned in", loader_pins={})
        self.refused(rf"default: loader {re.escape(v)}: .*{re.escape(v)}/u-boot-sunxi-with-spl\.bin is missing",
                     loader_dir=os.path.join(self.tmpdir.name, "no-loaders"))
        pin = self.dflt.loader_pins()[v]
        self.refused(rf"default: .* is not the pinned {re.escape(v)} build \(000000000000",
                     loader_pins={v: dict(pin, sha256="0" * 64)})
        self.refused(rf"has the {re.escape(v)} build's hash but not its size",
                     loader_pins={v: dict(pin, size=pin["size"] + 1)})

    def test_loader_upgrade_that_does_not_fit_the_loader(self):
        spec, pin = self.dflt.upgrades, self.dflt.loader_pins()[self.dflt.variant]
        old = spec["from"]["old"]
        for n, (change, pattern) in enumerate((
                (dict(first_stage_bytes=4096), r"first_stage_bytes 4096, but .*'s SPL has 8192 bytes"),
                (dict(format=2), "format 1 with the loaders to replace"),
                ({"from": {}}, "format 1 with the loaders to replace"),
                ({"from": {"old": dict(old, size=1)}}, r"old has 1 bytes and .* only a loader that differs"),
                ({"from": {"old": dict(old, sha256=pin["sha256"])}}, "old: sha256 must be that of an earlier loader"))):
            pins = self.dflt.pins()
            pins["loader_upgrade"]["loaders"] = self.dflt.upgrades_file(dict(spec, **change), f"upgrades-{n}.json")
            self.refused(pattern, pins=pins)
        self.refused(r"first 8192 bytes are not its pinned sunxi-spl\.bin",
                     loader_pins={self.dflt.variant: dict(pin, spl_sha256="0" * 64)})

    def test_loader_upgrades_file_fits_the_pinned_loader(self):
        pins = h700.load_pins()
        with open(os.path.join(ROOT, pins["loader_upgrade"]["loaders"])) as fh:
            spec = json.load(fh)
        with open(os.path.join(ROOT, "locks", pins["loader"]["built"]["pins_file"])) as fh:
            (locked,) = json.load(fh)["locked"]["outputs"].values()
        self.assertEqual(spec["first_stage_bytes"], locked["sunxi-spl.bin"]["size"])
        for name, item in spec["from"].items():
            self.assertEqual(item["size"], locked["u-boot-sunxi-with-spl.bin"]["size"], name)
            self.assertNotEqual(item["sha256"], locked["u-boot-sunxi-with-spl.bin"]["sha256"], name)
        (variant, pin), = h700.load_built_loader_pins(pins).items()
        path = os.path.join(ROOT, "work", "loader-build", "h700", variant, "u-boot-sunxi-with-spl.bin")
        if not os.path.isfile(path):
            self.skipTest(f"no {variant} build in work/loader-build/h700 (tools/build_loader_h700.sh)")
        upgrade = h700.load_loader_upgrade(h700.read_bare_loader(path, pins), pin, pins)
        self.assertEqual(hashlib.sha256(upgrade["first_stage"]).hexdigest(), locked["sunxi-spl.bin"]["sha256"])

    def test_loader_without_a_memory_map(self):
        """stamps uses the default map only by assumption; the default loader needs its own entry."""
        self.refused(r"default: loader stamps has no memory map in devices/rg-sp/device\.json boot u_boot_memory",
                     default=self.dflt.default(lambda s: s["default"]["loader"].update(variant="stamps")),
                     loader_pins=self.dflt.loader_pins(stamps=self.dflt.loader_pins()[self.dflt.variant]))

    def test_kernel_and_device_tree_pins(self):
        f, r, t = (re.escape(x) for x in (self.dflt.kernel["file"], self.dflt.raw, self.dflt.tree))
        kfile, raw, tree = self.dflt.kernel["file"], self.dflt.raw, self.dflt.tree
        other = "7.2.0-pp1-" + self.dflt.kernel["name"]
        self.assertNotEqual(other, self.dflt.uname)
        cases = [({kfile: None}, None, rf"{f} has no pin in"),
                 ({kfile: "1" * 64}, None, rf"{f} is [0-9a-f]{{12}}, not the pinned build 111111111111"),
                 ({tree: "3" * 64}, None, rf"{t} is [0-9a-f]{{12}}, not the pinned build"),
                 (None, {raw: None}, rf"{r} has no uname_r"),
                 (None, {raw: other}, rf"banner names {re.escape(self.dflt.uname)}, .* says {re.escape(other)}")]
        if raw != kfile:
            cases += [({raw: None}, None, rf"{r} has no pin in"),
                      ({raw: "2" * 64}, None, rf"{r} is [0-9a-f]{{12}}, not the pinned build 222222222222")]
        for kernel_pins, uname, pattern in cases:
            with self.subTest(pattern=pattern):
                self.refused(rf"default: ({r}'s )?{pattern}", pins=self.dflt.pins(kernel_pins, uname))
        # The default tree with no pin: h1's is the panel's only tree pin, so the device part's panels check refuses
        # it first.
        self.refused(rf"panels: [a-z0-9-]+: {re.escape(os.path.basename(tree))} is pinned under no kernel",
                     pins=self.dflt.pins({tree: None}, None))

    def test_kernel_or_device_tree_file_missing(self):
        self.refused(r"rg-sp-dark\.dtb: .*rg-sp-dark\.dtb is missing",
                     default=self.dflt.default(lambda s: s["default"]["device_tree"].update(file="rg-sp-dark.dtb")))
        self.refused(r"nokernel9/Image\.lz4 is missing", default=self.dflt.default(
            lambda s: s["default"]["kernel"].update(name="nokernel9", format="lz4", file="nokernel9/Image.lz4",
                                                    unpacks_to="nokernel9/Image")))

    def test_the_update_kit(self):
        """update-rg-sp: one entry booted from the system's /boot with the test word and the menu's Power word, no slot
        test, a plain ASCII README."""
        device = h700.load_device_record(h700.load_pins())
        kit = testkit.load_kit(os.path.join(ROOT, "tests", "kits", "update-rg-sp"), "rg-sp")
        dflt = h700.load_default(os.path.join(ROOT, "devices", "rg-sp", "default.json"), device)
        entries = testkit.kit_entries(kit, device, h700, dflt["default"])
        self.assertEqual([e["args"] for e in entries["entries"]], [["pp_testlog=1", "pp_ignore_power=1"]])
        self.assertIn("pp_ignore_power=1", device["frontend_args"])
        self.assertFalse(entries["options"]["sequence"])
        self.assertNotIn("slot_test", kit["spec"])
        self.assertTrue(testkit.readme_text(entries).startswith("PaperPlane update test image for the RG SP\n"))

    def test_the_tester_kits(self):
        """tester-<device> for every H700 device: one entry booted from the system's /boot with the test word only
        (every boot is a test boot; Power as on the plain image), no text menu, reboot, soak or slot test, a plain
        ASCII README that names the device. A candidate-only device's README has the first-boot test steps."""
        device = h700.load_device_record(h700.load_pins())
        candidates = ("rg35xx-h", "rg35xx-plus", "rg35xx-pro", "rg35xx-sp", "rg40xxv", "rgcubexx")
        h700_devices = sorted(d for d in os.listdir(os.path.join(ROOT, "devices"))
                              if os.path.isfile(os.path.join(ROOT, "devices", d, "device.json"))
                              and json.load(open(os.path.join(ROOT, "devices", d, "device.json")))["chip"] == "h700")
        self.assertEqual(h700_devices, sorted(("rg-sp", "rg28xx", "rg34xx", "rg34xx-sp", "rg40xxh") + candidates))
        for name in h700_devices:
            with self.subTest(device=name):
                kit = testkit.load_kit(os.path.join(ROOT, "tests", "kits", f"tester-{name}"), name)
                spec = kit["spec"]
                self.assertEqual(spec["devices"], [name])
                self.assertEqual(spec["entries"], [{"name": "test", "args": ["pp_testlog=1"]}])
                self.assertIs(spec["sequence"], False)
                self.assertFalse({"text_menu", "reboot_test", "soak_test", "slot_test"} & set(spec))
                self.assertEqual(common.root_extras({"name": "paperplane"}, kit, {}, "d"),
                                 {"text_menu": False, "reboot_test": False, "soak_test": False, "slot_test": False})
                readme = testkit.readme_text({"spec": spec, "options": {"sequence": False}, "where": kit["where"]})
                self.assertTrue(readme.startswith("PaperPlane test image for the "), readme.splitlines()[0])
                if name in candidates:
                    steps = [line for line in readme.splitlines() if line.startswith(
                        ("Boot 1:", "Boots 2 to 4:", "Boot 5:", "Boot 6:", "Boot 7:"))]
                    self.assertEqual(len(steps), 5)
                self.assertIn("Every boot writes a test log.", " ".join(readme.split()))
                self.assertNotIn("pp_ignore_power", json.dumps(spec))
        kit = testkit.load_kit(os.path.join(ROOT, "tests", "kits", "tester-rg-sp"), "rg-sp")
        dflt = h700.load_default(os.path.join(ROOT, "devices", "rg-sp", "default.json"), device)
        entries = testkit.kit_entries(kit, device, h700, dflt["default"])
        self.assertEqual([e["args"] for e in entries["entries"]], [["pp_testlog=1"]])
        self.assertFalse(entries["options"]["sequence"])

    def test_test_words_come_from_the_manifest(self):
        """The test words are the manifest's (and the boot section's) pp_ words; pm_async=off, initcall_debug,
        log_buf_len=4M, frontend= and pp_entry= are not. They are PaperPlane's one list for every device
        (manifest/test-words.json), and each of this family's own must be in it: a new pp_ word in the manifest is
        refused until the list has it, and then it is a test word at once."""
        device = h700.load_device_record(h700.load_pins())
        names = testkit.test_word_names(device)
        self.assertEqual(names, {"pp_hwtest", "pp_sleeploop", "pp_sleeploop_gap", "pp_testlog", "pp_ignore_power",
                                 "pp_livelog"})
        self.assertEqual(testkit.own_test_word_names(device), {"pp_hwtest", "pp_sleeploop", "pp_sleeploop_gap",
                                                               "pp_testlog", "pp_ignore_power", "pp_livelog"})
        self.assertLessEqual(testkit.own_test_word_names(device), names)
        for word in ("pm_async", "initcall_debug", "log_buf_len", "frontend", "pp_entry", "root"):
            self.assertNotIn(word, names)
        pins = h700.load_pins()
        pins["frontend_args"] = pins["frontend_args"] + [{"arg": "pp_newtest=1", "why": "w"}]
        pins["entry_args"] = pins["entry_args"] + [{"arg": "notpp=1", "why": "w"}]
        with self.assertRaisesRegex(v4.BuildError, r"^pp_newtest: a test word of manifest/rg-sp-image-inputs\.json or "
                                    r"devices/rg-sp/device\.json boot that manifest/test-words\.json does not list$"):
            h700.load_device_record(pins)
        pins["test_words"] = dict(pins["test_words"], words=pins["test_words"]["words"] + ["pp_newtest"])
        names = testkit.test_word_names(h700.load_device_record(pins))
        self.assertIn("pp_newtest", names)
        self.assertNotIn("notpp", names)

    def test_no_test_word_on_the_plain_image(self):
        """--default refuses a command line with a test word (any value) or pp_entry=, wherever it came
        from: the boot section's kernel_args is the one place it could (every image gets those words). Nothing written; the
        command line exits 2. A test image (--entries) with the same word on its entry builds."""
        real = h700.load_device_record

        def with_words(words):
            def load(pins):
                device = real(pins)
                return dict(device, kernel_args=device["kernel_args"] + words)
            return load
        for words in (["pp_testlog=1"], ["pp_testlog=0"], ["pp_hwtest=1"], ["pp_sleeploop=5"]):
            with self.subTest(words=words), unittest.mock.patch.object(h700, "load_device_record", with_words(words)):
                self.refused(r"default: \S+: the plain image \(--default\) takes no test word, and its command line "
                             rf"would carry {re.escape(words[0])} \(manifest/test-words.json; "
                             r"manifest/rg-sp-image-inputs.json frontend_args, "
                             r"entry_args, overlay_args; the boot section's kernel_args\)")
        with unittest.mock.patch.object(h700, "load_device_record", with_words(["pp_entry=x"])):
            self.refused(r"the plain image \(--default\) takes no pp_entry=x: pp_entry= marks a test image")
        with unittest.mock.patch.object(h700, "load_device_record", with_words(["pm_async=off"])):
            type(self).n += 1
            out = os.path.join(self.tmpdir.name, f"plain-pm-async-{self.n}")
            manifest = self.dflt.build(out, os.path.join(self.tmpdir.name, "work-r"))
            text = read_image(os.path.join(out, manifest["image"]))["system"]["extlinux/extlinux.conf"].decode()
            self.assertIn(" pm_async=off ", text, "the kernel's own word is not a test word")
            self.assertNotIn("pp_", text.replace(SCREEN_WORD, "").replace("${pp_slot}", "").replace("${pp_bc}", ""))
        err = io.StringIO()
        out = os.path.join(self.tmpdir.name, "never-cli-word")
        real_loader = h700.default_loader
        with unittest.mock.patch.object(h700, "load_device_record", with_words(["pp_testlog=1"])), \
                unittest.mock.patch.object(h700, "default_loader",
                                           lambda r, p, d, loader_dir=None: real_loader(r, p, d, self.dflt.loader_dir)), \
                unittest.mock.patch.object(h700, "load_built_loader_pins", return_value=self.dflt.loader_pins()), \
                unittest.mock.patch.object(h700, "load_pins", return_value=self.dflt.pins()), \
                unittest.mock.patch.object(games_lib, "load_busybox_boot_pin", return_value=self.inputs.bb_pin), \
                unittest.mock.patch.object(games_lib, "busybox_boot_file", lambda pin, repo_root: pin["path"]), \
                unittest.mock.patch.object(h700, "DEFAULT_NAME", os.path.relpath(self.dflt.path, DEVICE)), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(v4.BuildError, "^default: .*takes no test word, and its command line would "
                                                       "carry pp_testlog=1"):
                h700.build(out, os.path.join(self.tmpdir.name, "work-cli"), self.inputs.kdir, self.inputs.frontend,
                           from_default=True)
        self.assertFalse(os.path.exists(out) and os.listdir(out), "nothing written")

    def test_the_default_or_a_kit_never_both_nor_neither(self):
        """An H700 image is the plain image of the device's default or a test kit on it: nothing else builds."""
        self.refused(r"^a test kit is built on the device's default: no --default$", kit_dir=KIT)
        self.refused(r"^an H700 image is the device's default \(from_default\) or a test kit on it \(kit_dir\)$",
                     from_default=False)


def lower_folder(path: str) -> str:
    folder, sep, rest = path.partition("/")
    return folder.lower() + sep + rest if sep else path


def fat_root_entries(p1: bytes) -> list:
    reserved = struct.unpack("<H", p1[14:16])[0]
    fat_sectors = struct.unpack("<I", p1[36:40])[0]
    root = (reserved + p1[16] * fat_sectors) * SECTOR  # root cluster 2 is the first data cluster
    entries = []
    for pos in range(root, root + 64 * 32, 32):
        if p1[pos] == 0:
            break
        entries.append(p1[pos:pos + 32])
    return entries


def p1_label(image: bytes) -> bytes:
    boot = image[h700.LAYOUT.p1_start * SECTOR:(h700.LAYOUT.p1_start + 1) * SECTOR]
    return boot[71:82]


# ------------------------------------------------------------ refusals ---

def set_source(kind: str, name: str, rel: str):
    def change(spec):
        spec[kind][name]["source"] = rel
    return change


class Refusals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.device = h700.load_device_record(h700.load_pins())

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def refused(self, pattern, change=None, **kw):
        """KIT with the stand-in kernels (stand_in_kernels), changed by change(spec), refused by the build."""
        kit = self.inputs.kit(lambda s: (stand_in_kernels(s), change and change(s)))
        out = os.path.join(self.tmpdir.name, "never-" + os.path.basename(kit))
        with self.assertRaisesRegex(v4.BuildError, pattern):
            quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-r"), kit, **kw)
        self.assertFalse(os.path.exists(out) and os.listdir(out), "nothing written")

    # Device trees.
    def test_dtb_with_no_memory_types_rail(self):
        self.inputs.put("bad/vdd.dtb", fdt_blob(dts_source(vdd_dram=1150000)))
        self.refused(r"rg-sp.dtb: DTB: vdd-dram .* is 1150000-1150000 uV, no memory type's rail \(devices/rg-sp/"
                     r"device\.json memory\.vdd_dram_mv: lpddr3 1200000, lpddr4 1100000 uV\)",
                     set_source("device_trees", "rg-sp.dtb", "bad/vdd.dtb"))

    def test_dtb_without_the_bl31_reservation(self):
        self.inputs.put("bad/noreserve.dtb", fdt_blob(dts_source(reserved=False)))
        self.refused(r"no /reserved-memory node", set_source("device_trees", "rg-sp.dtb", "bad/noreserve.dtb"))

    def test_dtb_with_the_reservation_but_no_no_map(self):
        self.inputs.put("bad/nonomap.dtb", fdt_blob(dts_source(no_map=False)))
        self.refused(r"covers BL31 but has no no-map", set_source("device_trees", "rg-sp.dtb", "bad/nonomap.dtb"))

    def test_hdmi_dtb_gets_the_same_checks(self):
        self.inputs.put("bad/hdmi-vdd.dtb", fdt_blob(dts_source(vdd_dram=1000000, hdmi=True)))
        self.refused(r"rg-sp-hdmi.dtb: DTB: vdd-dram", set_source("device_trees", "rg-sp-hdmi.dtb",
                                                                  "bad/hdmi-vdd.dtb"))

    def test_hdmi_flag_must_match_the_blob(self):
        self.refused(r"says hdmi True, the blob has", set_source("device_trees", "rg-sp-hdmi.dtb", "rg-sp.dtb"))

    def test_dtb_check_passes_on_the_good_source(self):
        report = h700.check_dtb(fdt_blob(dts_source()), dict(self.device, vdd_dram=RAILS["lpddr3"]))
        self.assertEqual(report["vdd_dram"]["node"], "/soc/i2c@7081400/pmic@34/regulators/dcdc3")
        self.assertEqual(report["bl31_reserved"][0]["node"], "/reserved-memory/secmon@40000000")

    # HDMI pairing.
    def test_kernel_without_the_hdmi_driver_never_gets_the_hdmi_tree(self):
        def change(spec):
            spec["entries"][3]["kernel"] = "Image-trim2"
            spec["kernels"].pop("Image-trimhdmi")
        self.refused(r"trim-hdmi: Image-trim2 has no HDMI driver \(CONFIG_DRM_SUN8I_DW_HDMI is not y", change)

    def test_compressed_trim_never_gets_the_hdmi_tree(self):
        def change(spec):
            spec["entries"][4]["dtb"] = "rg-sp-hdmi.dtb"
        self.refused(r"trim-gz: Image-trim.gz has no HDMI driver", change)

    def test_no_config_and_the_hdmi_tree_is_refused(self):
        self.inputs.put("noconfig/Image", fake_kernel("noconfig"))
        self.refused(r"has no \.config beside it", set_source("kernels", "Image-trimhdmi", "noconfig/Image"))

    def test_hdmi_kernel_with_the_plain_tree_is_allowed(self):
        kernel = {"name": "k", "hdmi_driver": True}
        h700.check_pairing({"name": "e"}, kernel, {"name": "rg-sp.dtb", "hdmi_on": False})
        h700.check_pairing({"name": "e"}, kernel, {"name": "rg-sp-hdmi.dtb", "hdmi_on": True})
        for driver in (False, None):
            with self.assertRaises(v4.BuildError):
                h700.check_pairing({"name": "e"}, {"name": "k", "hdmi_driver": driver},
                                   {"name": "t", "hdmi_on": True})
            h700.check_pairing({"name": "e"}, {"name": "k", "hdmi_driver": driver},
                               {"name": "t", "hdmi_on": False})

    # Kernels.
    def test_kernel_without_the_stamps(self):
        self.inputs.put("nostamp/Image", fake_kernel("nostamp", with_stamp=False))
        self.refused(r"Image-trim2 kernel has no \"pp_boot:\"", set_source("kernels", "Image-trim2", "nostamp/Image"))

    def test_kernel_without_one_of_the_manifest_strings(self):
        self.inputs.put("nopanel/Image", fake_kernel("trim").replace(b"pp_boot: panel enable", b"xx"))
        self.refused(r"has no \"pp_boot: panel enable\"", set_source("kernels", "Image-trim2", "nopanel/Image"))

    def test_raw_kernel_that_is_compressed(self):
        self.refused(r"Image-trim2 kernel is compressed", set_source("kernels", "Image-trim2", "trim/Image.gz"))

    def test_gzip_that_unpacks_to_another_kernel(self):
        self.inputs.put("other/Image.gz", gzip.compress(fake_kernel("other"), mtime=0))
        self.refused(r"Image-trim.gz \(gzip\): unpacks to .*, not trim/Image",
                     set_source("kernels", "Image-trim.gz", "other/Image.gz"))

    def test_gzip_with_bytes_after_it(self):
        self.inputs.put("tail/Image.gz", self.inputs.read("trim/Image.gz") + b"\0junk")
        self.refused(r"bytes after it", set_source("kernels", "Image-trim.gz", "tail/Image.gz"))

    def test_gzip_truncated(self):
        self.inputs.put("cut/Image.gz", self.inputs.read("trim/Image.gz")[:-20])
        self.refused(r"truncated gzip stream", set_source("kernels", "Image-trim.gz", "cut/Image.gz"))

    def test_lz4_that_unpacks_to_another_kernel(self):
        self.inputs.put("other/Image.lz4", lz4_frame(fake_kernel("other", size=TRIM_SIZE)))
        self.refused(r"Image-trim.lz4 \(lz4\): unpacks to", set_source("kernels", "Image-trim.lz4", "other/Image.lz4"))

    def test_lz4_legacy_format(self):
        legacy = subprocess.run(["lz4", "-9", "-l", "-q", "-c"], input=self.inputs.read("trim/Image"),
                                capture_output=True, check=True).stdout
        self.inputs.put("legacy/Image.lz4", legacy)
        self.refused(r"not an LZ4 frame", set_source("kernels", "Image-trim.lz4", "legacy/Image.lz4"))

    def test_lz4_with_dependent_blocks(self):
        # The frame with its independent-blocks bit (FLG bit 5) cleared: ulz4fn refuses linked blocks
        # (lib/lz4_wrapper.c), and lz4 1.10's command line does not make them.
        linked = bytearray(self.inputs.read("trim/Image.lz4"))
        linked[4] &= ~0x20
        self.inputs.put("linked/Image.lz4", bytes(linked))
        self.refused(r"Image-trim.lz4 \(lz4\): .*the V4 builder's LZ4 check",
                     set_source("kernels", "Image-trim.lz4", "linked/Image.lz4"))

    def test_lz4_truncated(self):
        self.inputs.put("cut/Image.lz4", self.inputs.read("trim/Image.lz4")[:-50])
        self.refused(r"Image-trim.lz4 \(lz4\)", set_source("kernels", "Image-trim.lz4", "cut/Image.lz4"))

    def test_compressed_without_its_raw_twin(self):
        def change(spec):
            spec["kernels"]["Image-trim.gz"]["unpacks_to"] = "absent/Image"
        self.refused(r"its raw Image .*absent/Image is missing", change)

    def test_compressed_file_must_fit_below_the_unpack_area(self):
        device = dict(self.device, kernel_comp_addr_r=self.device["kernel_addr_r"] + 1024)
        item = {"source": "trim/Image.gz", "format": "gzip", "unpacks_to": "trim/Image"}
        with self.assertRaisesRegex(v4.BuildError, r"reach the unpack area"):
            h700.load_kernel("Image-trim.gz", item, self.inputs.kdir, device, (), self.tmpdir.name)
        with self.assertRaisesRegex(v4.BuildError, r"more than the 0x1000 bytes before the device tree"):
            h700.gunzip_one_member(self.inputs.read("trim/Image.gz"), "x", 0x1000)
        with self.assertRaisesRegex(v4.BuildError, r"ulz4fn refuses it"):
            h700.unlz4_with_uboot(self.inputs.read("trim/Image.lz4"), "x", 0x1000, self.tmpdir.name)

    # The entries file.
    def test_entries_file_mistakes(self):
        def entry(i, **kw):
            def change(spec):
                spec["entries"][i].update(kw)
            return change
        cases = [
            (entry(1, kernel="Image-none"), r"kernel 'Image-none' is not in kernels"),
            (entry(1, dtb="none.dtb"), r"dtb 'none.dtb' is not in device_trees"),
            (entry(1, name="trim"), r"entry name 'trim'"),
            (entry(1, name="Trim2"), r"entry name 'Trim2'"),
            (entry(1, boots=0), r"boots must be 1-9"),
            (entry(1, args=["quiet"]), r"must each be one of .*entry_args"),
            (entry(1, args=["pp_entry=x"]), r"must each be one of .*entry_args"),
            (lambda s: s["entries"][1].pop("boots"), r"boots must be 1-9"),
            (lambda s: s["kernels"].update({"Image-extra": {"source": "trim/Image"}}), r"Image-extra: on no entry"),
            (lambda s: s["kernels"]["Image-trim.gz"].pop("unpacks_to"), r"names its raw Image in unpacks_to"),
            (lambda s: s["kernels"]["Image-trim.gz"].update(format="zstd"), r"format 'zstd' is not one of"),
            (lambda s: s["kernels"]["Image-trim"].update(source="../trim/Image"), r"source must be a path inside"),
            (lambda s: s["readme"].append("@NOPE@"), r"readme has a placeholder left"),
        ]
        for change, pattern in cases:
            with self.subTest(pattern=pattern):
                self.refused(pattern, change)
        # The entries' own options and format (a kit sets neither: testkit.kit_entries), on the entries record.
        spec = kit_entries(self.inputs.kit(stand_in_kernels), self.device)["spec"]
        for change, pattern in ((lambda s: s.update(pp_entry_word=False), r"a sequence needs pp_entry_word"),
                                (lambda s: s.update(format=2), r"format 2 is not one this builder knows")):
            changed = copy.deepcopy(spec)
            change(changed)
            with self.subTest(pattern=pattern), self.assertRaisesRegex(v4.BuildError, pattern):
                testkit.load_entries_spec(changed, "0" * 64, "t", self.device, h700)

    def test_sequence_needs_the_script_on_the_root(self):
        """sequence.sh is system/'s: with neither system/ nor the overlay holding it, a sequence is refused."""
        system = os.path.join(self.tmpdir.name, "system-noseq")
        if not os.path.exists(system):
            shutil.copytree(SYSTEM, system)
            os.unlink(os.path.join(system, "lib", "paperplane", "sequence.sh"))
        pins = copy.deepcopy(h700.load_pins())
        pins["system"] = system
        with unittest.mock.patch.object(h700, "load_pins", return_value=pins):
            self.refused(r"a sequence needs lib/paperplane/sequence.sh on the root: in system/ or the device overlay")

    def test_sequence_facts_must_be_what_the_builder_writes(self):
        """sequence.sh reads its folder, file names, size limit and first word from the device's facts; the builder
        refuses facts that differ from what it writes, and a sequence without the capability."""
        pins = h700.load_pins()
        facts = v4.load_device_facts(os.path.join(ROOT, pins["device"]["path"]), pins)
        with open(os.path.join(ROOT, h700.TEMPLATE_PATH)) as fh:
            template = fh.read()
        self.assertEqual(testkit.check_sequence_facts(facts["facts"], template, True, h700),
                         {"PP_SEQ_DIR": "extlinux", "PP_SEQ_CONF": "extlinux.conf", "PP_SEQ_ENTRY_MAX": "512",
                          "PP_SEQ_LABEL": "LABEL"})
        for key, value in (("PP_SEQ_DIR", "boot"), ("PP_SEQ_CONF", "boot.ini"), ("PP_SEQ_ENTRY_MAX", "1024"),
                           ("PP_SEQ_LABEL", "label")):
            with self.subTest(key=key):
                with self.assertRaisesRegex(v4.BuildError, rf"{key} '{value}', this builder writes"):
                    testkit.check_sequence_facts(dict(facts["facts"], **{key: value}), template, False, h700)
        off = dict(facts["facts"], PP_CAP_SEQUENCE="0")
        self.assertEqual(testkit.check_sequence_facts(off, template, False, h700), {})
        with self.assertRaisesRegex(v4.BuildError, r"a sequence needs PP_CAP_SEQUENCE 1 in the device's facts"):
            testkit.check_sequence_facts(off, template, True, h700)
        # In a build: the device's facts as loaded, with one name changed.
        wrong = dict(facts, facts=dict(facts["facts"], PP_SEQ_ENTRY_MAX="511"))
        with unittest.mock.patch.object(common, "load_device_facts", return_value=wrong):
            self.refused(r"PP_SEQ_ENTRY_MAX '511', this builder writes '512'")

    def test_entry_file_over_one_sector(self):
        with self.assertRaisesRegex(v4.BuildError, r"612 bytes, over 512 \(one sector\)"):
            h700.extlinux_text("LABEL @LABEL@\n  LINUX /@KERNEL@\n  FDT /@DTB@\n  APPEND @APPEND@\n",
                               "x", "Image", "a=" + "b" * 60 + (" c" * 250), "rg-sp.dtb")

    # Loader.
    def bare(self, name, data):
        path = os.path.join(self.tmpdir.name, "bare", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def test_bare_loader_refusals(self):
        no_magic = bytearray(fake_bare_loader())
        no_magic[4:12] = b"NOTEGON!"
        cases = [
            ("missing", None, r"default: loader [a-z0-9-]+: .*/u-boot-sunxi-with-spl\.bin is missing"),
            ("toolarge", fake_bare_loader(size=h700.LOADER_RANGE_BYTES + 1), r"16769025 bytes; sectors 16-32767 hold 16769024"),
            ("nomagic", bytes(no_magic), r"no eGON\.BT0 header at byte 4"),
            ("badsum", fake_bare_loader(checksum_ok=False), r"eGON checksum .* the boot ROM would not start it"),
            ("notbranch", fake_bare_loader(branch=0x14000000), r"is not an ARM branch"),
            ("oddlength", fake_bare_loader(spl_length=8000), r"eGON length 8000 is not a multiple of 512"),
            ("pastend", fake_bare_loader(size=8192, spl_length=8192)[:4096], r"eGON length 8192 is not a multiple"),
            ("tiny", b"\0" * 100, r"100 bytes, too short"),
        ]
        variant = self.inputs.default().variant
        for name, data, pattern in cases:
            with self.subTest(case=name):
                # The default loader's file, pinned by its own hash: read_bare_loader refuses it before the pin check.
                loader_dir = os.path.join(self.tmpdir.name, f"loaders-{name}")
                pins = self.inputs.default().loader_pins()
                if data is not None:
                    path = os.path.join(loader_dir, variant, h700.LOADER_BIN_NAME)
                    os.makedirs(os.path.dirname(path))
                    with open(path, "wb") as fh:
                        fh.write(data)
                    pins = {variant: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                                      "set": DefaultInputs.LOADER_SET}}
                self.refused(pattern, loader_dir=loader_dir, loader_pins=pins)

    def test_bare_loader_that_fills_the_gap_exactly(self):
        path = self.bare("full.bin", fake_bare_loader(size=h700.LOADER_RANGE_BYTES))
        loader = h700.read_bare_loader(path, h700.load_pins())
        self.assertEqual(loader["sectors"], 32768 - 16)
        self.assertEqual(len(loader["data"]), h700.LOADER_RANGE_BYTES)

    def test_bare_loader_pinned_by_the_loader_pins(self):
        path = self.bare("pinned.bin", fake_bare_loader())
        with open(path, "rb") as fh:
            data = fh.read()
        digest = hashlib.sha256(data).hexdigest()
        pins = h700.load_pins()
        with unittest.mock.patch.object(h700, "load_built_loader_pins",
                                        return_value={"recipe": {"sha256": "0" * 64, "size": len(data)},
                                                      "stamps": {"sha256": digest, "size": len(data)}}):
            loader = h700.read_bare_loader(path, pins)
            self.assertEqual((loader["variant"], loader["warnings"]), ("stamps", []))
        with unittest.mock.patch.object(h700, "load_built_loader_pins",
                                        return_value={"stamps": {"sha256": digest, "size": len(data) + 1}}):
            with self.assertRaisesRegex(v4.BuildError, r"has the stamps build's hash but not its size"):
                h700.read_bare_loader(path, pins)

    def test_the_loader_pins_file_is_read(self):
        """The H700 loader pins: m3i, every device's default, with each memory type's rail and the panel read
        (panel_read pe6)."""
        built = h700.load_built_loader_pins(h700.load_pins())
        if not built:
            self.skipTest("chips/h700/loader/pins.json not in this tree")
        self.assertEqual({v: item["set"] for v, item in built.items()},
                         {"m3i": "outputs"})
        for variant, item in built.items():
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$", variant)
            self.assertIsInstance(item["size"], int, variant)
        self.assertEqual(built["m3i"], {"sha256": "4f67f67cd800dfe7046c8ae15652562e4fe8e2717c1c04221a2559de402ac77b",
                                        "size": 558080, "set": "outputs", "memory_type": "detect",
                                        "panel_read": "pe6", "vdd_dram_mv_lpddr3": 1200, "vdd_dram_mv_lpddr4": 1100,
                                    "config_sha256": "4d9ca343e780be4710dd4e24f955c044883e4f817088f46daf17178e62d17ff8",
                                    "spl_sha256": "fd7a5ea074f15cb0c759151fb24de2b73a19172dceb7786571a8ea48916bcfcf"})

    def pins_file(self, record):
        path = os.path.join(self.tmpdir.name, f"pins-{len(os.listdir(self.tmpdir.name))}.json")
        with open(path, "w") as fh:
            json.dump(record, fh)
        pins = copy.deepcopy(h700.load_pins())
        pins["loader"]["built"]["pins_file"] = path
        return pins

    def test_both_pin_sets_are_read(self):
        item = lambda sha: {h700.LOADER_BIN_NAME: {"sha256": sha, "size": 10}, "bl31.bin": {"sha256": "x"}}
        pins = self.pins_file({"outputs": {"a": item("1" * 64)},
                               "outputs_m3": {"b": item("2" * 64), "note": "not a build", "c": {"other": 1}},
                               "outputs_m9": {"z": item("9" * 64), "note": "a new set, read like the others"},
                               "ours": {"y": item("8" * 64)}, "note": "not a set"})
        self.assertEqual(h700.load_built_loader_pins(pins), {"a": {"sha256": "1" * 64, "size": 10, "set": "outputs"},
                                                             "b": {"sha256": "2" * 64, "size": 10, "set": "outputs_m3"},
                                                             "z": {"sha256": "9" * 64, "size": 10, "set": "outputs_m9"}})
        pins = self.pins_file({"outputs_m4": {"m3c": item("4" * 64)}, "outputs_m3": {"m3c": item("4" * 64)}})
        self.assertEqual(h700.load_built_loader_pins(pins)["m3c"]["set"], "outputs_m3", "the sets by name")
        pins = self.pins_file({"outputs": {"a": item("1" * 64)}, "outputs_m3": {"a": item("1" * 64)}})
        self.assertEqual(set(h700.load_built_loader_pins(pins)), {"a"}, "the same build in both sets")
        pins = self.pins_file({"outputs": {"a": item("1" * 64)}, "outputs_m3": {"a": item("3" * 64)}})
        with self.assertRaisesRegex(v4.BuildError, r"variant a is pinned twice, with different hashes"):
            h700.load_built_loader_pins(pins)
        pins = self.pins_file({"outputs": {"a": item("1" * 64)}})
        self.assertEqual(set(h700.load_built_loader_pins(pins)), {"a"}, "no outputs_m3 set")

    def test_memory_maps(self):
        maps = self.device["memory_maps"]
        self.assertEqual(sorted(maps), ["default", "m3i"])
        for name, mem in maps.items():
            self.assertEqual(mem["name"], name)
            self.assertIsInstance(mem["compressed_runs_unpacked"], bool, name)
            for key in ("fdt_addr_r", "kernel_comp_addr_r", "kernel_comp_size", "bootm_top"):
                self.assertEqual(mem[key], maps["default"][key], f"{name} {key}")
        self.assertEqual((maps["default"]["kernel_addr_r"], maps["default"]["compressed_runs_unpacked"]),
                         (0x40080000, False))
        self.assertEqual((maps["m3i"]["kernel_addr_r"], maps["m3i"]["compressed_runs_unpacked"]), (0x40200000, True))
        self.assertEqual(maps["m3i"]["bootm_top"], 0x4A000000)
        pick = lambda **loader: [m["name"] for m in h700.loader_memory_maps(self.device, loader)]
        self.assertEqual(pick(kind="bare", variant="m3i"), ["m3i"])

    def test_place_kernel(self):
        maps = self.device["memory_maps"]
        header = {"text_offset": 0, "image_size": 0x1870000, "bytes": 24258568}
        raw = h700.place_kernel("k", header, maps["m3i"], self.device)
        self.assertEqual((raw["runs_at"], raw["runs_end"], raw["moves_in_memory"]), ("0x40200000", "0x41a70000", []))
        raw = h700.place_kernel("k", header, maps["default"], self.device)
        self.assertEqual((raw["runs_at"], raw["moves_in_memory"]), ("0x40200000", ["Image 0x40080000 -> 0x40200000"]))
        comp = h700.place_kernel("k", header, maps["m3i"], self.device, compressed_bytes=10726389)
        self.assertEqual((comp["runs_at"], comp["runs_end"], comp["moves_in_memory"]),
                         ("0x44000000", "0x45870000", []))
        big = dict(header, image_size=0x4A000000 - 0x44000000)
        with self.assertRaisesRegex(v4.BuildError, r"m3i loader map\): runs at 0x44000000 to 0x4a000000, leaving "
                                                   r"under 0x100000 below 0x4a000000"):
            h700.place_kernel("k", big, maps["m3i"], self.device, compressed_bytes=10726389)
        h700.place_kernel("k", big, maps["default"], self.device, compressed_bytes=10726389)
        self.assertEqual(h700.booti_run_address(0x40080000, 0x80000), 0x40080000)
        self.assertEqual(h700.booti_run_address(0x40080000, 0), 0x40200000)

    def test_device_record_by_loader_mistakes(self):
        good = h700.device_data(h700.load_pins())
        pins = h700.load_pins()
        for change, pattern in (
                (lambda r: r["u_boot_memory"]["by_loader"]["m3i"].update(why="x"), r"by_loader\.m3i: kernel_addr_r"),
                (lambda r: r["u_boot_memory"]["by_loader"]["m3i"].update(compressed_runs_unpacked="yes"),
                 r"by_loader\.m3i"),
                (lambda r: r["u_boot_memory"]["by_loader"].update(default={}), r"by_loader\.default"),
                (lambda r: r["u_boot_memory"].update(by_loader=[]), r"by_loader must be an object")):
            data = copy.deepcopy(good)
            change(data["data"]["boot"])
            with self.subTest(pattern=pattern), unittest.mock.patch.object(h700, "device_data", return_value=data):
                with self.assertRaisesRegex(v4.BuildError, pattern):
                    h700.load_device_record(pins)

    # Kernel words.
    def test_rockchip_and_v4_words(self):
        kernels = {"trim": fake_kernel("trim")}
        for word in ("fiq_debugger.console_enable=0", "swiotlb=4096", "max_cpufreq=1296", "fbcon=rotate:2",
                     "max_ddrfreq=666", "rockchip.foo=1", "pp_sdtune=1,2,3", "net.ifnames=0"):
            with self.assertRaisesRegex(v4.BuildError, "Rockchip or V4 word"):
                h700.check_kernel_words(["quiet", word], kernels, "test")

    def test_reserved_doubled_and_unsafe_words(self):
        kernels = {"trim": fake_kernel("trim")}
        for words, pattern in ((["frontend=x"], "set by the builder"), (["pp_entry=x"], "set by the builder"),
                               (["pp_rotate=270"], "set by the builder"),
                               (["quiet", "quiet"], "given twice"),
                               (["a=$x"], "not one plain word"), (["a b"], "not one plain word"),
                               (["pp_sdpw=1"], r"has no \"pp_sdpw=\"")):
            with self.assertRaisesRegex(v4.BuildError, pattern):
                h700.check_kernel_words(words, kernels, "test")

    def test_the_device_record_words_pass(self):
        """The boot section's words pass on any kernel; the manifest's entry_args too. A kernel word needs a kernel
        whose Image holds "<name>="."""
        manifest_words = [w["arg"] for w in h700.load_pins()["entry_args"] if "values" not in w]
        # video=HDMI-A-1:d, the HDMI connector forced off from boot, on test entries only.
        self.assertEqual(manifest_words, ["regulator_ignore_unused", "pm_async=off", "sunxi_mmc.log_recovery=1",
                                          "video=HDMI-A-1:d"])
        self.assertEqual(h700.check_kernel_words(["video=HDMI-A-1:d"], {"trim": fake_kernel("trim")}, "test"),
                         [{"arg": "video=HDMI-A-1:d", "in_kernel_image": None}])
        self.assertEqual(self.device["entry_ranges"], {}, "no ranged entry word is in use (RangedEntryWords)")
        boot_words = [w for w in self.device["entry_args"] if w not in manifest_words]
        self.assertEqual(self.device["entry_args"], boot_words + manifest_words)
        report = h700.check_kernel_words(self.device["kernel_args"] + boot_words + ["pm_async=off"],
                                         {"trim": fake_kernel("trim")}, "test")
        self.assertEqual(len(report), len(self.device["kernel_args"]) + 3)
        with self.assertRaisesRegex(v4.BuildError, r'pp_sdpw=1: the trim Image has no "pp_sdpw="'):
            h700.check_kernel_words(["pp_sdpw=1"], {"trim": fake_kernel("trim")}, "test")
        pm1 = fake_kernel("pm1")[:-64] + b"pp_sdpw=\0" + bytes(55)
        self.assertEqual(h700.check_kernel_words(["pp_sdpw=1"], {"pm1": pm1}, "test"),
                         [{"arg": "pp_sdpw=1", "in_kernel_image": True}])

    def test_frontend_that_needs_libraries(self):
        frontend = os.path.join(self.tmpdir.name, "dynamic-frontend")
        if not os.path.exists(frontend):
            fake_frontend(frontend, dynamic_elf())
        self.refused(r"no libraries.*ld-linux-aarch64", frontend_dir=frontend)

    def test_command_line_refusal_exit_code(self):
        result = subprocess.run(
            [sys.executable, "-I", os.path.join(ROOT, "tools", "build_image.py"), "--device", "rg-sp",
             "--out", os.path.join(self.tmpdir.name, "never-cli"), "--test", os.path.join(self.tmpdir.name, "no-kit")],
            capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Build refused: test kit: cannot read", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir.name, "never-cli")))


class BusyBoxBootPin(unittest.TestCase):
    """The repository's pin of the small start-up BusyBox, and the real file when it is there."""

    def test_the_two_pins_agree(self):
        pins = h700.load_pins()
        pin = games_lib.load_busybox_boot_pin(pins, h700.MANIFEST, h700.REPO_ROOT)
        self.assertEqual((pin["package"], pin["output"], pin["variant"], pin["sha256"], pin["bytes"]),
                         ("busybox", "busybox-boot", "musl", BB_BOOT_SHA256, 394976))
        self.assertEqual(pin["applets"], sorted(BB_APPLETS), "the stand-ins' list is the pinned one")
        record = locks.read(ROOT, "packages/busybox/pins.json")
        self.assertEqual(record["outputs"]["musl"]["sha256"], BB_BOOT_SHA256)
        self.assertEqual(record["use"]["install_as"], "/bin/busybox-boot, mode 0755, no links")

    def test_the_pins_must_agree(self):
        pins = copy.deepcopy(h700.load_pins())
        for change, pattern in ((lambda b: b.update(sha256="0" * 64), r"the two pins disagree"),
                                (lambda b: b.update(bytes=1), r"the two pins disagree"),
                                (lambda b: b.update(variant="glibc"), r"the two pins disagree"),
                                (lambda b: b.pop("pins_file"), r"busybox_boot needs exactly"),
                                (lambda b: b.update(path="work/busybox-boot"), r"busybox_boot needs exactly"),
                                (lambda b: b.update(package=1), r"a package and its output"),
                                (lambda b: b.update(pins_file="packages/busybox/none.json"), r"cannot read its pins file")):
            with self.subTest(pattern=pattern):
                changed = copy.deepcopy(pins)
                change(changed["busybox_boot"])
                with self.assertRaisesRegex(v4.BuildError, pattern):
                    games_lib.load_busybox_boot_pin(changed, h700.MANIFEST, h700.REPO_ROOT)
        changed = copy.deepcopy(pins)
        changed.pop("busybox_boot")
        with self.assertRaisesRegex(v4.BuildError, r"busybox_boot needs exactly"):
            games_lib.load_busybox_boot_pin(changed, h700.MANIFEST, h700.REPO_ROOT)

    def test_the_real_file(self):
        """The build cache's busybox-boot (packages/busybox; tools/pkg.py builds it when missing)."""
        pin = games_lib.load_busybox_boot_pin(h700.load_pins(), h700.MANIFEST, h700.REPO_ROOT)
        path = games_lib.busybox_boot_file(pin, h700.REPO_ROOT)
        report = games_lib.read_busybox_boot(path, pin, h700.MANIFEST)["report"]
        self.assertEqual((report["sha256"], report["bytes"], report["applets"]), (BB_BOOT_SHA256, 394976,
                                                                                  sorted(BB_APPLETS)))
        with open(path, "rb") as fh:
            info = elf_deps.parse_elf(fh.read())
        self.assertEqual((info.get("machine"), info.get("interp"), info.get("needed") or []), ("AArch64", None, []))

    def test_reading_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "busybox-boot")
            with open(path, "wb") as fh:
                fh.write(fake_busybox_boot())
            pin = busybox_boot_pin(path)
            self.assertEqual(games_lib.read_busybox_boot(path, pin, h700.MANIFEST)["report"]["mode"], "0755")
            with self.assertRaisesRegex(v4.BuildError, r"busybox-boot: .*absent is missing"):
                games_lib.read_busybox_boot(os.path.join(tmp, "absent"), pin, h700.MANIFEST)
            with self.assertRaisesRegex(v4.BuildError, r"is [0-9a-f]{12} \(\d+ bytes\), not the pinned musl build 000000000000"):
                games_lib.read_busybox_boot(path, dict(pin, sha256="0" * 64), h700.MANIFEST)
            # The pinned list must be the binary's table, exactly: one applet more or less is refused.
            for applets in (BB_APPLETS[:-1], BB_APPLETS + ["tail"]):
                with open(path, "wb") as fh:
                    fh.write(fake_busybox_boot(applets))
                with self.assertRaisesRegex(v4.BuildError, r"no applet table equal to the pinned list"):
                    games_lib.read_busybox_boot(path, dict(busybox_boot_pin(path), applets=sorted(BB_APPLETS)), h700.MANIFEST)
            with open(path, "wb") as fh:
                fh.write(b"#!/bin/sh\n" + games_lib.applet_table(BB_APPLETS))
            with self.assertRaisesRegex(v4.BuildError, r"is not an ELF file"):
                games_lib.read_busybox_boot(path, busybox_boot_pin(path), h700.MANIFEST)

    def test_shebang_and_links(self):
        self.assertEqual(games_lib.shebang(b"#!/bin/busybox-boot sh\nx"), ("/bin/busybox-boot", "sh"))
        self.assertEqual(games_lib.shebang(b"#! /bin/sh\n"), ("/bin/sh", None))
        self.assertEqual(games_lib.shebang(b"#!/bin/x  a b \n"), ("/bin/x", "a b"))
        self.assertIsNone(games_lib.shebang(b"#!\n"))
        self.assertIsNone(games_lib.shebang(b"echo\n"))
        with tempfile.TemporaryDirectory() as stage:
            os.makedirs(os.path.join(stage, "bin"))
            open(os.path.join(stage, "bin", "busybox"), "wb").close()
            os.symlink("busybox", os.path.join(stage, "bin", "sh"))
            os.symlink("/bin/sh", os.path.join(stage, "bin", "abs"))
            os.symlink("../../outside", os.path.join(stage, "bin", "out"))
            os.symlink("loop", os.path.join(stage, "bin", "loop"))
            self.assertEqual(games_lib.resolve_on_stage(stage, "/bin/sh"), "bin/busybox")
            self.assertEqual(games_lib.resolve_on_stage(stage, "/bin/abs"), "bin/busybox")
            for path in ("/bin/out", "/bin/loop", "/bin/none", "/bin/../bin/sh"):
                self.assertIsNone(games_lib.resolve_on_stage(stage, path), path)


class StartUpRefusals(unittest.TestCase):
    """A broken start-up path is a black screen with no record: the builder refuses it. Each case is
    a copy of the overlay (or the frontend) with one change, built from the stand-ins."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def overlay(self, rel, change):
        type(self).n += 1
        path = copy_device_overlay(os.path.join(self.tmpdir.name, f"overlay-{self.n}"))
        # init and boot.sh are system/'s: the changed copy goes in the overlay copy.
        if not os.path.exists(os.path.join(path, rel)):
            os.makedirs(os.path.dirname(os.path.join(path, rel)), exist_ok=True)
            shutil.copy(os.path.join(SYSTEM, rel), os.path.join(path, rel))
        with open(os.path.join(path, rel)) as fh:
            text = fh.read()
        with open(os.path.join(path, rel), "w") as fh:
            fh.write(change(text))
        return path

    def refused(self, pattern, **kw):
        type(self).n += 1
        out = os.path.join(self.tmpdir.name, f"never-{self.n}")
        with self.assertRaisesRegex(v4.BuildError, pattern):
            quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-s"), **kw)
        self.assertFalse(os.path.exists(out) and os.listdir(out), "nothing written")

    def test_busybox_boot_missing_or_another_build(self):
        self.refused(r"busybox-boot: .*no-such-file is missing",
                     bb_pin=dict(self.inputs.bb_pin, path=os.path.join(self.tmpdir.name, "no-such-file")))
        self.refused(r"busybox-boot: .* not the pinned musl build 111111111111",
                     bb_pin=dict(self.inputs.bb_pin, sha256="1" * 64))
        self.refused(r"busybox-boot: .*no applet table equal to the pinned list",
                     bb_pin=dict(self.inputs.bb_pin, applets=sorted(BB_APPLETS + ["tail"])))
        other = os.path.join(self.tmpdir.name, "other-busybox-boot")
        with open(other, "wb") as fh:
            fh.write(fake_busybox_boot() + b"x")
        self.refused(r"busybox-boot: .*other-busybox-boot is [0-9a-f]{12} .*, not the pinned", busybox_boot=other)

    def test_a_script_naming_a_missing_interpreter(self):
        swap = lambda new: (lambda text: new + text.split("\n", 1)[1])
        cases = [("init", swap("#!/bin/busybox-small sh\n"), r"/init names the interpreter /bin/busybox-small, "
                                                              r"which is not on the root"),
                 ("lib/paperplane/boot.sh", swap("#!/bin/bash\n"), r"/lib/paperplane/boot\.sh names the interpreter /bin/bash"),
                 ("init", swap("#!sh\n"), r"/init names the interpreter sh, which is not on the root"),
                 ("init", swap("# no shebang\n"), r"/init has no #! line"),
                 ("lib/paperplane/boot.sh", swap("#!/lib/paperplane/common.sh\n"),
                  r"its interpreter /lib/paperplane/common\.sh .* is not an executable program")]
        for rel, change, pattern in cases:
            with self.subTest(pattern=pattern):
                self.refused(r"start-up path: .*" + pattern + r".*black screen", device_overlay=self.overlay(rel, change))

    def test_a_missing_applet(self):
        cases = [("init", lambda t: t.replace("#!/bin/busybox-boot sh\n", "#!/bin/busybox-boot hush\n", 1),
                  r"/init: #!/bin/busybox-boot hush runs the applet hush, which /bin/busybox-boot lacks"),
                 ("init", lambda t: t.replace("#!/bin/busybox-boot sh\n", "#!/bin/busybox-boot\n", 1),
                  r"/init: #!/bin/busybox-boot names no applet"),
                 ("init", lambda t: t.replace("/bin/busybox-boot mount -t proc", "/bin/busybox-boot mountpoint -t proc"),
                  r"/init:\d+ runs /bin/busybox-boot mountpoint, an applet it lacks"),
                 ("lib/paperplane/boot.sh", lambda t: t.replace("\nLIB=", "\n/bin/busybox-boot tail -n 1 /x\nLIB=", 1),
                  r"/lib/paperplane/boot\.sh:\d+ runs /bin/busybox-boot tail, an applet it lacks"),
                 ("lib/paperplane/logger.sh", lambda t: t.replace("\nLIB=", "\n/bin/busybox-boot sha256sum x\nLIB=", 1),
                  r"/lib/paperplane/logger\.sh:\d+ runs /bin/busybox-boot sha256sum, an applet it lacks"),
                 ("init", lambda t: t.replace("/bin/busybox sleep 3600", "/bin/busybox nosuchapplet 3600"),
                  r"/init:\d+ runs /bin/busybox nosuchapplet, an applet it lacks")]
        for rel, change, pattern in cases:
            with self.subTest(pattern=pattern):
                self.refused(r"start-up path: .*" + pattern, device_overlay=self.overlay(rel, change))

    def test_comments_are_not_commands(self):
        path = self.overlay("lib/paperplane/boot.sh", lambda t: t.replace("\nLIB=", "\n# /bin/busybox-boot tail is not run\nLIB=", 1))
        manifest = quiet_build(self.inputs, os.path.join(self.tmpdir.name, "out-comment"),
                               os.path.join(self.tmpdir.name, "work-s"), device_overlay=path)
        self.assertEqual(manifest["startup_path"]["/lib/paperplane/boot.sh"]["applets_named"], [["/bin/busybox-boot", "sh"]])

    def test_own_overlay_holds_no_system_file(self):
        """At build time a path of system/ in the device's own overlay folder (devices/<name>/overlay/, the manifest's
        device.overlay) is refused; no own folder at all builds; the same copy given with --device-overlay (these
        tests) is not refused here."""
        own = os.path.join(self.tmpdir.name, "own-overlay")
        os.makedirs(os.path.join(own, "lib", "paperplane"))
        shutil.copy(os.path.join(SYSTEM, "lib", "paperplane", "ppwifi"), os.path.join(own, "lib", "paperplane", "ppwifi"))
        pins = h700.load_pins()
        with_own = copy.deepcopy(pins)
        with_own["device"]["overlay"] = own        # absolute: os.path.join keeps it
        with unittest.mock.patch.object(h700, "load_pins", return_value=with_own):
            self.refused(r"^" + re.escape(own) + r"/lib/paperplane/ppwifi is also in system/: a device's own "
                         r"overlay may not hold a copy of a shared file \(1 found\)$")
        none = copy.deepcopy(pins)
        none["device"]["overlay"] = os.path.join(self.tmpdir.name, "no-such-overlay")
        with unittest.mock.patch.object(h700, "load_pins", return_value=none):
            manifest = quiet_build(self.inputs, os.path.join(self.tmpdir.name, "out-no-overlay"),
                                   os.path.join(self.tmpdir.name, "work-s"))
        self.assertEqual(manifest["root"]["device_overlay_sha256"], {})
        manifest = quiet_build(self.inputs, os.path.join(self.tmpdir.name, "out-given"),
                               os.path.join(self.tmpdir.name, "work-s"), device_overlay=own)
        self.assertEqual(manifest["root"]["device_overlay_replaces"], ["lib/paperplane/ppwifi"])
        with open(os.path.join(own, "x"), "w"):
            pass
        self.refused(r"device overlay .*/x is not a folder", device_overlay=os.path.join(own, "x"))

    def test_the_frontends_start_script(self):
        frontend = os.path.join(self.tmpdir.name, "frontend-bad-start")
        fake_frontend(frontend, static_elf())
        start = os.path.join(frontend, "overlay", "frontend", FRONTEND_NAME, "start.sh")
        with open(start, "w") as fh:
            fh.write("#!/bin/busybox-boot ash\n/bin/busybox-boot sync\nexec /frontend/h700test/home/menu\n")
        self.refused(r"start-up path: /frontend/h700test/start\.sh:2 runs /bin/busybox-boot sync, an applet it lacks",
                     frontend_dir=frontend)


class FrontendWords(unittest.TestCase):
    """pp_hwtest=1 (manifest frontend_args): accepted on an entry, on that entry's line only, when a
    frontend file holds "pp_hwtest="; refused when none does. Not a kernel word."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.frontend = os.path.join(cls.tmpdir.name, "frontend-hwtest")
        fake_frontend(cls.frontend, static_elf() + b"pp_hwtest=\0")

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    @staticmethod
    def on_second(spec):
        spec["entries"][1]["args"] = ["pp_hwtest=1"]

    def test_the_manifest_word(self):
        device = h700.load_device_record(h700.load_pins())
        # The manifest's plain frontend words (pp_sleeploop and its gap take a value range).
        self.assertEqual(device["frontend_args"], ["pp_livelog=1", "pp_ignore_power=1", "pp_hwtest=1"])
        self.assertNotIn("pp_hwtest=1", device["entry_args"])
        report = h700.check_kernel_words(device["kernel_args"] + ["pp_hwtest=1"], {"trim": fake_kernel("trim")}, "t",
                                         ("pp_hwtest=1",))
        self.assertEqual(report[-1], {"arg": "pp_hwtest=1", "in_kernel_image": None, "read_by": "frontend"})
        with self.assertRaisesRegex(v4.BuildError, r"has no \"pp_hwtest=\""):
            h700.check_kernel_words(["pp_hwtest=1"], {"trim": fake_kernel("trim")}, "t")

    def test_on_one_entry_only(self):
        kit = self.inputs.kit(self.on_second)
        out = os.path.join(self.tmpdir.name, "out-hwtest")
        manifest = quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-h"), kit,
                               frontend_dir=self.frontend)
        fat = read_image(os.path.join(out, manifest["image"]))["fat"]
        names = [e["name"] for e in kit_entries(kit)["entries"]]
        second = names[1]
        for name in names:
            words = fat[f"extlinux/extlinux.conf.{name}"].decode().splitlines()[3].split()[1:]
            self.assertEqual("pp_hwtest=1" in words, name == second, name)
            if name == second:
                self.assertEqual(words[-4:], ["pp_hwtest=1", f"frontend={FRONTEND_NAME}", SCREEN_WORD,
                                              f"pp_entry={name}"])
        self.assertNotIn(b"pp_hwtest", fat["extlinux/extlinux.conf"])
        self.assertEqual(manifest["frontend_words"], {"pp_hwtest=1": [f"/frontend/{FRONTEND_NAME}/home/menu"]})

    def test_refused_when_no_frontend_file_reads_it(self):
        kit = self.inputs.kit(self.on_second)
        out = os.path.join(self.tmpdir.name, "never-hwtest")
        with self.assertRaisesRegex(v4.BuildError, r"pp_hwtest=1: no file of the frontend \(/frontend/h700test\) "
                                                   r"holds \"pp_hwtest=\""):
            quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-h"), kit)
        self.assertFalse(os.path.exists(out) and os.listdir(out))

    def test_r1_words(self):
        """pp_sleeploop=<1..200> (a frontend word with a range), read by the menu, never looked for in a kernel
        Image; it needs pp_testlog=1 on the same entry (manifest frontend_args "needs"); out of range, a leading zero, or
        no frontend file that reads it: refused."""
        device = h700.load_device_record(h700.load_pins())
        self.assertEqual(device["frontend_ranges"], {"pp_sleeploop": (1, 200), "pp_sleeploop_gap": (500, 60000)})
        self.assertEqual(device["word_needs"], {"pp_livelog=1": ["pp_testlog=1"], "pp_sleeploop": ["pp_testlog=1"],
                                                "pp_sleeploop_gap": ["pp_testlog=1", "pp_sleeploop"]})
        self.assertNotIn("pp_sleeploop", device["entry_ranges"])
        frontend = os.path.join(self.tmpdir.name, "frontend-r1")
        fake_frontend(frontend, static_elf() + b"\0pp_sleeploop\0")

        def words(args):
            def change(spec):
                spec["entries"][1]["args"] = args
            return self.inputs.kit(change)
        good = ["pp_testlog=1", "pp_sleeploop=30"]
        out = os.path.join(self.tmpdir.name, "out-r1")
        manifest = quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-r1"), words(good),
                               frontend_dir=frontend)
        second = kit_entries(KIT)["entries"][1]["name"]
        fat = read_image(os.path.join(out, manifest["image"]))["fat"]
        line = fat[f"extlinux/extlinux.conf.{second}"].decode().splitlines()[3].split()[1:]
        self.assertEqual(line[-5:], good + [f"frontend={FRONTEND_NAME}", SCREEN_WORD, f"pp_entry={second}"])
        self.assertNotIn(b"pp_sleeploop", fat["extlinux/extlinux.conf"])
        self.assertEqual(manifest["frontend_words"], {"pp_sleeploop=30": [f"/frontend/{FRONTEND_NAME}/home/menu"]})
        rep = next(e for e in manifest["entries"] if e["name"] == second)
        self.assertIn({"arg": "pp_sleeploop=30", "in_kernel_image": None, "read_by": "frontend"}, rep["words"])
        for n in ("1", "200"):
            kit_entries(words(["pp_testlog=1", f"pp_sleeploop={n}"]), device)
        for args in (["pp_testlog=1", "pp_sleeploop=0"], ["pp_testlog=1", "pp_sleeploop=201"],
                     ["pp_testlog=1", "pp_sleeploop=030"], ["pp_testlog=1", "pp_sleeploop="],
                     ["pp_testlog=1", "pp_ra_norestart=0"]):
            with self.subTest(args=args), self.assertRaisesRegex(v4.BuildError, r"must each be one of .*pp_sleeploop=<1\.\.200>"):
                kit_entries(words(args), device)
        for args in (["pp_sleeploop=30"], ["pp_sleeploop=30", "pp_hwtest=1"]):
            with self.subTest(args=args), self.assertRaisesRegex(v4.BuildError, r"needs pp_testlog=1 on the same entry"):
                kit_entries(words(args), device)
        with self.assertRaisesRegex(v4.BuildError, r"pp_sleeploop=30: no file of the frontend \(/frontend/h700test\) "
                                                   r"holds \"pp_sleeploop=\""):
            quiet_build(self.inputs, os.path.join(self.tmpdir.name, "never-r1"), os.path.join(self.tmpdir.name, "work-r1"),
                        words(["pp_testlog=1", "pp_sleeploop=30"]), frontend_dir=self.frontend)

    def test_d1_gap_word(self):
        """pp_sleeploop_gap=<500..60000> needs pp_testlog=1 and pp_sleeploop=<n> on the same entry (refused alone or
        with either missing); built when a frontend file reads it."""
        device = h700.load_device_record(h700.load_pins())

        def words(args):
            def change(spec):
                spec["entries"][1]["args"] = args
            return self.inputs.kit(change)
        loop = ["pp_testlog=1", "pp_sleeploop=100"]
        for n in ("500", "2000", "60000"):
            kit_entries(words(loop + [f"pp_sleeploop_gap={n}"]), device)
        for bad in ("499", "60001", "02000", ""):
            with self.subTest(bad=bad), self.assertRaisesRegex(v4.BuildError, r"must each be one of .*pp_sleeploop_gap=<500\.\.60000>"):
                kit_entries(words(loop + [f"pp_sleeploop_gap={bad}"]), device)
        for args, need in ((["pp_sleeploop_gap=2000"], "pp_testlog=1, pp_sleeploop"),
                           (["pp_testlog=1", "pp_sleeploop_gap=2000"], "pp_sleeploop"),
                           (["pp_sleeploop_gap=2000", "pp_sleeploop=100"], "pp_testlog=1")):
            with self.subTest(args=args), self.assertRaisesRegex(v4.BuildError, f"pp_sleeploop_gap=2000 needs {need} on the same entry"):
                kit_entries(words(args), device)
        frontend = os.path.join(self.tmpdir.name, "frontend-d1")
        fake_frontend(frontend, static_elf() + b"\0pp_sleeploop\0pp_sleeploop_gap\0")
        out = os.path.join(self.tmpdir.name, "out-d1")
        manifest = quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-d1"),
                               words(loop + ["pp_sleeploop_gap=2000"]), frontend_dir=frontend)
        self.assertIn("pp_sleeploop_gap=2000", manifest["frontend_words"])
        with self.assertRaisesRegex(v4.BuildError, r"pp_sleeploop_gap=2000: no file of the frontend"):
            fake = os.path.join(self.tmpdir.name, "frontend-r1only")
            fake_frontend(fake, static_elf() + b"\0pp_sleeploop\0")
            quiet_build(self.inputs, os.path.join(self.tmpdir.name, "never-d1"), os.path.join(self.tmpdir.name, "work-d1"),
                        words(loop + ["pp_sleeploop_gap=2000"]), frontend_dir=fake)

    def test_word_needs_checked(self):
        """The manifest's "needs": a list of plain words an entry may carry, never the word itself."""
        items, needs = testkit.check_word_needs([{"arg": "pp_x=1", "why": "w", "needs": ["pp_testlog=1"]},
                                              {"arg": "pp_y=1", "why": "w"}], "t")
        self.assertEqual(needs, {"pp_x=1": ["pp_testlog=1"]})
        self.assertEqual(items[0], {"arg": "pp_x=1", "why": "w"})
        for bad in ([], ["a b"], "pp_testlog=1", ["pp_testlog=1", "pp_testlog=1"], ["pp_x=1"]):
            with self.subTest(bad=bad), self.assertRaises(v4.BuildError):
                testkit.check_word_needs([{"arg": "pp_x=1", "why": "w", "needs": bad}], "t")
        pins = h700.load_pins()
        pins["frontend_args"] = pins["frontend_args"] + [{"arg": "pp_z=1", "why": "w",
                                                          "needs": ["pp_nothing=1"]}]
        with self.assertRaisesRegex(v4.BuildError, r"pp_z=1 needs pp_nothing=1, which no entry may carry"):
            h700.load_device_record(pins)
        pins = h700.load_pins()
        pins["frontend_args"] = pins["frontend_args"] + [{"arg": "pm_async", "values": {"min": 0, "max": 1},
                                                          "why": "w"}]
        with self.assertRaisesRegex(v4.BuildError, r"frontend_args: pm_async is also another list's word"):
            h700.load_device_record(pins)

    def test_other_words_stay_refused(self):
        def change(spec):
            spec["entries"][1]["args"] = ["pp_hwtest=2"]
        out = os.path.join(self.tmpdir.name, "never-hwtest2")
        with self.assertRaisesRegex(v4.BuildError, r"must each be one of .*entry_args or .*frontend_args"):
            quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-h"), self.inputs.kit(change),
                        frontend_dir=self.frontend)


class RangedEntryWords(unittest.TestCase):
    """A kernel word with a range (the manifest's entry_args item with "values" and a bare name as arg; none is in
    use): the mechanism, on made-up items. A word no list offers is refused at load."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.device = h700.load_device_record(h700.load_pins())

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_values(self):
        """Digits only, no leading zero, inside the range."""
        _words, ranges = testkit.check_entry_args([{"arg": "pp_spkwait", "values": {"min": 0, "max": 700}, "why": "w"}],
                                                "t")
        for word, value in (("pp_spkwait=0", 0), ("pp_spkwait=50", 50), ("pp_spkwait=150", 150), ("pp_spkwait=700", 700)):
            self.assertEqual(testkit.range_word(word, ranges), ("pp_spkwait", value), word)
        for word in ("pp_spkwait=701", "pp_spkwait=-1", "pp_spkwait=050", "pp_spkwait=00", "pp_spkwait=+5",
                     "pp_spkwait=7e2", "pp_spkwait=300ms", "pp_spkwait=", "pp_spkwait", "pp_spkwait=0x10",
                     "pp_spkwaitx=5", "pp_sdpw=0", None, 300):
            self.assertIsNone(testkit.range_word(word, ranges), word)

    def test_a_word_no_list_offers_is_refused(self):
        def with_args(args):
            def change(spec):
                spec["entries"][1]["args"] = args
            return self.inputs.kit(change)
        self.assertEqual(self.device["entry_ranges"], {})
        for bad in ("pp_spkwait=300", "pp_spkwait=701", "pp_spkwait", "pp_gamesleep=1"):
            with self.assertRaisesRegex(v4.BuildError, r"must each be one of") as caught:
                kit_entries(with_args([bad]), self.device)
            self.assertNotIn(bad.split("=")[0], str(caught.exception).split("must each be one of", 1)[1], "not offered")

    def test_only_on_a_kernel_that_reads_it(self):
        with self.assertRaisesRegex(v4.BuildError, r'pp_spkwait=300: the small2 Image has no "pp_spkwait=" \(the patch '
                                                   r"that reads it is not in that kernel\)"):
            h700.check_kernel_words(["quiet", "pp_spkwait=300"], {"small2": fake_kernel("small2")}, "t")
        spk1 = fake_kernel("spk1")[:-64] + b"pp_spkwait=\0" + bytes(52)
        self.assertEqual(h700.check_kernel_words(["pp_spkwait=50"], {"spk1": spk1}, "t"),
                         [{"arg": "pp_spkwait=50", "in_kernel_image": True}])
        with self.assertRaisesRegex(v4.BuildError, r"pp_spkwait is given twice"):
            h700.check_kernel_words(["pp_spkwait=50", "pp_spkwait=300"], {"spk1": spk1}, "t")

    def test_malformed_items_refused(self):
        good = {"arg": "pp_x", "values": {"min": 0, "max": 9}, "why": "w"}
        plain = {"arg": "quiet", "why": "w"}
        self.assertEqual(testkit.check_entry_args([plain, good], "t"), (["quiet"], {"pp_x": (0, 9)}))
        for bad, pattern in (([dict(good, arg="pp_x=1")], r"names the word alone"),
                             ([dict(good, values={"min": 0})], r"values must be"),
                             ([dict(good, values={"min": 5, "max": 4})], r"values must be"),
                             ([dict(good, values={"min": -1, "max": 4})], r"values must be"),
                             ([dict(good, values={"min": False, "max": 4})], r"values must be"),
                             ([dict(good, values={"min": 0, "max": "9"})], r"values must be"),
                             ([dict(good, extra=1)], r"exactly arg, values and why"),
                             ([dict(good, why=" ")], r"has no why"),
                             ([good, good], r"pp_x is given twice"),
                             ([good, dict(plain, arg="pp_x=1")], r"pp_x is given both with values and as a word"),
                             ([], r"non-empty list")):
            with self.assertRaisesRegex(v4.BuildError, pattern):
                testkit.check_entry_args(bad, "t")


class HdmiBluetoothKernels(unittest.TestCase):
    """The H700 kernel's HDMI and Bluetooth additions (in h1). Everything added is a module: the resolved config differs
    from the kernel's without them by the release name and new =m lines (and the sub-options Kconfig then shows, off)
    only (SharedH700Kernel). The audio hub driver is Batocera's Linux 7.2 file, unchanged but for one Origin line, and
    touches only sound/soc/."""
    H7 = os.path.join(ROOT, "chips", "h700", "kernel", "patches")
    NEW_M = {"CONFIG_UHID", "CONFIG_HID_NINTENDO", "CONFIG_HID_MICROSOFT", "CONFIG_SND_SOC_SUNXI_AHUB",
             "CONFIG_SND_SOC_SUNXI_AHUB_DAM", "CONFIG_SND_SOC_SUNXI_MACH"}

    @staticmethod
    def settings(path):
        out = {}
        with open(path) as fh:
            for line in fh:
                m = re.match(r"^(CONFIG_\w+)=(.*)$", line) or re.match(r"^# (CONFIG_\w+) is not set$", line)
                if m:
                    out[m.group(1)] = m.group(2) if m.lastindex == 2 else "n"
        return out

    def test_the_audio_hub_patch_is_batoceras_file(self):
        # The audio hub is 2014 of the H700 series; Batocera's device-tree patch 0204 is not carried; its credit and
        # hash are in the include's header.
        names = sorted(os.listdir(self.H7))
        self.assertIn("2014-sound-soc-Add-sunxi_v2-for-h616-ahub.patch", names)
        self.assertIn("2015-hid-nintendo-register-the-input-device-last.patch", names)
        # PaperPlane's own hid-nintendo patch: one file, hid-nintendo, and the registration only moved.
        with open(os.path.join(self.H7, "2015-hid-nintendo-register-the-input-device-last.patch")) as fh:
            ours = fh.read()
        self.assertEqual(re.findall(r"(?m)^\+\+\+ b/(\S+)", ours), ["drivers/hid/hid-nintendo.c"])
        self.assertEqual([l for l in ours.splitlines() if l.startswith(("-", "+")) and "input_register_device" in l],
                         ["-\tret = input_register_device(ctlr->input);", "+\tret = input_register_device(ctlr->input);"])
        with open(os.path.join(self.H7, "2014-sound-soc-Add-sunxi_v2-for-h616-ahub.patch"), "rb") as fh:
            data = fh.read()
        origin, _, body = data.partition(b"\n")
        self.assertTrue(origin.startswith(b"Origin: batocera-linux/batocera.linux commit "
                                          b"fa0c8ef3cf25e7dc0c074a7701cbe57f81576c49"))
        self.assertEqual(hashlib.sha256(body).hexdigest(),
                         "810c92d0a50122a524ddf76fe2b1c175a488c3f7c2155c0f31182feb414d977a")
        files = re.findall(rb"(?m)^diff --git a/(\S+) b/", body)
        self.assertTrue(files)
        self.assertTrue(all(f.startswith(b"sound/soc/") for f in files), files)
        self.assertEqual([f for f in files if not f.startswith(b"sound/soc/sunxi_v2/")],
                         [b"sound/soc/Kconfig", b"sound/soc/Makefile"])
        with open(os.path.join(ROOT, "chips", "h700", "kernel", "dts", "sun50i-h700-pp-hdmi-audio.dtsi")) as fh:
            self.assertIn("cbc3b96a8b07063dcb341ce6b4dbc6f2bc3c1134f3a66ce9fd9e463270576283", fh.read())
        with open(os.path.join(ROOT, "THIRD_PARTY.md")) as fh:
            self.assertIn("batocera-linux/batocera.linux", fh.read())

    def test_the_recipe_applies_hb1s_patches_then_0127_then_the_orientation_fix(self):
        """The H700 series ends with the HDMI and Bluetooth patches (2014 and 2015: the audio hub, hid-nintendo's fix),
        ROCKNIX's 0127 (2016), PaperPlane's (2017: the RGB output's panel orientation before registration), ROCKNIX's
        joypad driver for the stick models (2018), PaperPlane's dw-hdmi fix (2019: a force cleared by a "detect"
        reaches the driver, so its unplug interrupts are not left masked), then PaperPlane's codec shutdown (2020: the
        speaker amplifier off, then the card powered down, before a power-off or reboot), the joypad driver's
        learnt stick centre and range (2021), i2c-mv64xxx refusing transfers while suspended (2022), sunxi-mmc
        leaving a power sequence to the card scan (2023), gpio-keys reading a held key again (2025), both pad
        drivers reporting through pp_dpad_event (2026) and ROCKNIX's fix for the second slot's controller, which no
        longer waits on a busy card (2027)."""
        data = json.load(open(os.path.join(ROOT, "chips", "h700", "kernel", "kernels.json")))
        series = [(e["file"], e["fuzz"]) for e in data["patches"]]
        self.assertEqual(series[-13:], [("2014-sound-soc-Add-sunxi_v2-for-h616-ahub.patch", 0),
                                        ("2015-hid-nintendo-register-the-input-device-last.patch", 0),
                                        ("2016-enable-mmc1-for-RG35XX-2024.patch", 2),
                                        ("2017-drm-sun4i-rgb-set-the-panel-orientation-before-registration.patch", 0),
                                        ("2018-input-joystick-add-the-rocknix-singleadc-joypad-driver.patch", 0),
                                        ("2019-drm-bridge-dw-hdmi-drop-a-stale-force-on-detect.patch", 0),
                                        ("2020-asoc-sun4i-codec-speaker-amplifier-off-at-shutdown.patch", 0),
                                        ("2021-input-rocknix-singleadc-joypad-learnt-stick-centre-and-range.patch", 0),
                                        ("2022-i2c-mv64xxx-mark-the-adapter-suspended-in-noirq-suspend.patch", 0),
                                        ("2023-mmc-sunxi-mmc-leave-a-power-sequence-to-the-card-scan.patch", 0),
                                        ("2025-input-gpio-keys-read-a-held-key-again-until-it-is-released.patch", 0),
                                        ("2026-input-gpio-keys-rocknix-joypad-the-d-pad-as-the-left-stick.patch", 0),
                                        ("2027-mmc-sunxi-mmc-mask-data0-when-updating-the-clock-on-h616-emmc.patch", 2)])


class SharedH700Kernel(unittest.TestCase):
    """h1, one kernel for every H700 device: hb1 plus the RG34XX's two panel tables. Its resolved config is hb1's but
    the release name and CONFIG_EXTRA_FIRMWARE (r34a's list); its recipe (chips/h700/kernel/kernels.json) applies hb1's
    patches and builds the trees of every H700 device with both includes filled, each pinned. Pinned
    in both manifests, and the default on both, with boot records from each."""
    H7 = os.path.join(ROOT, "chips", "h700", "kernel", "patches")

    @staticmethod
    def lines(path):
        with open(path) as fh:
            return fh.read().split("\n")

    @staticmethod
    def json_file(*parts):
        with open(os.path.join(ROOT, *parts)) as fh:
            return json.load(fh)

    def test_config_has_hb1s_modules_and_every_panel_table(self):
        """h1's config: hb1's (the release name and the RG34XX's panel tables apart):
        the pads' HID drivers and the audio hub as modules, the sub-options Kconfig then shows off, and every H700
        device's panel table built in."""
        h1 = HdmiBluetoothKernels.settings(os.path.join(ROOT, "chips", "h700", "kernel", "linux.config"))
        self.assertEqual(h1["CONFIG_LOCALVERSION"], '"-pp1-h1"')
        for sym in HdmiBluetoothKernels.NEW_M:
            self.assertEqual(h1[sym], "m", sym)
        for sym in ("CONFIG_NINTENDO_FF", "CONFIG_SND_SOC_SUNXI_AAUDIO"):
            self.assertEqual(h1.get(sym, "n"), "n", sym)
        self.assertEqual(sorted(h1["CONFIG_EXTRA_FIRMWARE"].strip('"').split()),
                         ["panels/anbernic,rg28xx-panel.panel", "panels/anbernic,rg34xx-panel.panel",
                          "panels/anbernic,rg34xx-sp-panel.panel", "panels/anbernic,rg34xx-sp-v2-panel.panel",
                          "panels/anbernic,rg35xx-plus-panel.panel", "panels/anbernic,rg35xx-plus-rev6-panel.panel",
                          "panels/anbernic,rg35xx-sp-v2-panel.panel", "panels/anbernic,rg40xx-panel.panel",
                          "panels/anbernic,rg40xx-v2-panel.panel", "panels/anbernic,rgcubexx-panel.panel"])

    def test_the_recipe_builds_every_devices_trees(self):
        """h1's recipe builds every H700 device's trees (devices "all"), and each has its pin."""
        recipes = self.json_file("chips", "h700", "kernel", "kernels.json")["kernels"]
        self.assertEqual(recipes["h1"]["devices"], "all")
        prefix = "sun50i-h700-pp-"
        for path in glob.glob(os.path.join(ROOT, "devices", "*", "dts", prefix + "*.dts")):
            name = path.split(os.sep)[-3]
            tree = os.path.basename(path)[len(prefix):-len(".dts")]
            self.assertIn(f"h1/{tree}.dtb", device_pins(name)["kernel"]["pins"], name)

    def test_the_default_on_both(self):
        """Each device's default kernel is h1 with its own default-shape tree; no candidate; the loaders unchanged; each manifest pins the default's files with h1's
        uname_r and pairs them; h1's module sets are the same archive in both manifests, with the TV's sound and
        Bluetooth; --default builds h1 on both, with Bluetooth when Wi-Fi and the libraries are there."""
        trees = {"rg-sp": "h1/rg-sp-hdmi-wifi-gpu.dtb", "rg34xx": "h1/rg34xx-hdmi-wifi-gpu.dtb"}
        loaders = {"rg-sp": "m3i", "rg34xx": "m3i"}
        sets = {}
        for name, tree in trees.items():
            spec = self.json_file("devices", name, "default.json")
            self.assertIsNone(spec["candidate"], name)
            loader = loaders[name]
            slot = spec["default"]
            self.assertEqual((slot["kernel"]["name"], slot["kernel"]["file"], slot["kernel"]["unpacks_to"],
                              slot["device_tree"]["file"], slot["loader"]["variant"]),
                             ("h1", "h1/Image.lz4", "h1/Image", tree, loader), name)
            pins = device_pins(name)
            k = pins["kernel"]
            # The default tree is one panel version's tree (the device's panels: device.json display.panels).
            panels = h700.common.device_data(ROOT, name)["data"]["display"]["panels"]
            self.assertIn(os.path.basename(tree), [p["tree"] for p in panels], name)
            for rel in ("h1/Image", "h1/Image.lz4", tree):
                self.assertRegex(k["pins"][rel], r"^[0-9a-f]{64}$", name)
            self.assertEqual(k["uname_r"]["h1/Image"], "7.2.0-pp1-h1")
            self.assertIn(tree, k["pairings"]["kernels"]["h1/Image"]["device_trees"])
            self.assertIn("h1/Image", k["pairings"]["device_trees"][tree]["kernels"])
            self.assertIn("default.json", pins["device"]["files"], name)  # named, not pinned
            sets[name] = (pins["games"]["modules"]["h1"], pins["bluetooth"]["modules"]["h1"])
            self.assertIn("hdmi_audio", sets[name][0])
            bt = h700.default_bluetooth(spec, pins, True, True)
            self.assertEqual((bt["on"], bt["build"]), (True, "h1"), name)
        self.assertEqual(sets["rg-sp"], sets["rg34xx"])


class FrontendStatic(unittest.TestCase):
    """Manifest frontend_static: the menu's helper /frontend/paperplane/pp-media must be a static,
    executable AArch64 program on the root, even with games on; absent (a frontend without it), nothing changes."""

    KERNELS = {"k": {"page_size": 4096, "report": {"banner": "Linux version 7.2.0-pp1-small2 (x) #1"}}}
    PATH = "/frontend/paperplane/pp-media"

    def test_the_manifest_list(self):
        pins = h700.load_pins()
        listed = root_lib.check_frontend_static_list(pins.get("frontend_static"), "t")
        self.assertEqual(sorted(listed), [self.PATH])
        self.assertEqual(root_lib.check_frontend_static_list(None, "t"), {})
        good = {"path": "/frontend/x/y", "why": "w"}
        for bad, pattern in (([], r"non-empty list"), ([dict(good, other=1)], r"exactly path and why"),
                             ([dict(good, path="/usr/bin/y")], r"not a file path under /frontend/"),
                             ([dict(good, path="/frontend/x")], r"not a file path under /frontend/"),
                             ([dict(good, path="/frontend/x/../y")], r"not a file path under /frontend/"),
                             ([dict(good, why="")], r"has no why"), ([good, dict(good)], r"given twice")):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(v4.BuildError, pattern):
                root_lib.check_frontend_static_list(bad, "t")

    def test_the_check(self):
        with tempfile.TemporaryDirectory() as stage:
            listed = {self.PATH: "w"}
            self.assertEqual(root_lib.check_frontend_static(stage, listed, self.KERNELS, h700.MANIFEST), {self.PATH: {"present": False}})
            full = os.path.join(stage, "frontend", "paperplane", "pp-media")
            os.makedirs(os.path.dirname(full))
            with open(full, "wb") as fh:
                fh.write(elf_with())
            os.chmod(full, 0o755)
            got = root_lib.check_frontend_static(stage, listed, self.KERNELS, h700.MANIFEST)[self.PATH]
            self.assertEqual((got["present"], got["static"], got["mode"], got["sha256"]),
                             (True, True, "755", hashlib.sha256(elf_with()).hexdigest()))
            os.chmod(full, 0o644)
            with self.assertRaisesRegex(v4.BuildError, r"frontend_static: .*pp-media has mode 644, not executable"):
                root_lib.check_frontend_static(stage, listed, self.KERNELS, h700.MANIFEST)
            with open(full, "wb") as fh:
                fh.write(elf_with(interp=True))
            os.chmod(full, 0o755)
            with self.assertRaisesRegex(v4.BuildError, r"must be static: .*pp-media would not run.*needs /lib/ld-linux"):
                root_lib.check_frontend_static(stage, listed, self.KERNELS, h700.MANIFEST)
            os.unlink(full)
            os.symlink("/bin/busybox", full)
            with self.assertRaisesRegex(v4.BuildError, r"pp-media is not a regular file"):
                root_lib.check_frontend_static(stage, listed, self.KERNELS, h700.MANIFEST)


class RepositoryEntries(unittest.TestCase):
    """The two entries files in the repository, as data."""

    def setUp(self):
        self.device = h700.load_device_record(h700.load_pins())

    def test_default(self):
        """default.json: well formed; its loader a pinned build with its own memory map; its kernel
        file, raw Image and device tree pinned here, with the kernel's uname_r; the candidate, if any,
        pinned too and not required to have booted; no hash in the file."""
        pins = h700.load_pins()
        record = h700.load_default(DEFAULT, self.device)
        slot, candidate = record["default"], record["candidate"]
        self.assertIn("default.json", pins["device"]["files"])
        with open(DEFAULT) as fh:
            self.assertNotRegex(fh.read(), r"[0-9a-f]{64}", "hashes stay where they are pinned")
        built = h700.load_built_loader_pins(pins)
        kernel_pins, uname = pins["kernel"]["pins"], pins["kernel"]["uname_r"]

        def pinned(item, where):
            if "variant" in item:
                self.assertIn(item["variant"], self.device["memory_maps"], f"{where}: no memory map")
                if built:
                    self.assertIn(item["variant"], built, f"{where}: loader not pinned")
            elif "name" in item:
                raw = item.get("unpacks_to", item["file"])
                for rel in (item["file"], raw):
                    self.assertRegex(kernel_pins.get(rel, ""), r"^[0-9a-f]{64}$", f"{where}: {rel}")
                self.assertTrue(uname.get(raw, "").endswith("-" + item["name"]), f"{where}: uname_r of {raw}")
            else:
                self.assertRegex(kernel_pins.get(item["file"], ""), r"^[0-9a-f]{64}$", f"{where}: {item['file']}")

        for part in ("loader", "kernel", "device_tree"):
            pinned(slot[part], f"default.{part}")
        for part in ("loader", "kernel", "device_tree"):
            if candidate and part in candidate:
                pinned(candidate[part], f"candidate.{part}")
        for i, item in enumerate((candidate or {}).get("device_trees", [])):
            pinned(item, f"candidate.device_trees[{i}]")
        for i, item in enumerate((candidate or {}).get("kernels", [])):
            pinned(item, f"candidate.kernels[{i}]")
        self.assertEqual(h700.default_entries(record)["entries"],
                         [{"name": slot["kernel"]["name"] + h700.ENTRY_SUFFIX[slot["kernel"]["format"]],
                           "kernel": "Image-" + slot["kernel"]["name"] + h700.BOOT_SUFFIX[slot["kernel"]["format"]],
                           "dtb": slot["device_tree"]["file"].rpartition("/")[2], "args": []}])

    def test_a_kernel_for_the_fallback_alone(self):
        """An entries file may carry a kernel on no entry only with "fallback": true (build() then checks that
        extlinux.conf.default boots it, FallbackKernel); fallback is true or absent, and never on a kernel an entry uses."""
        with open(ENTRIES_FALLBACK) as fh:
            base = json.load(fh)
        cases = ((lambda s: s["kernels"]["Image-k1.lz4"].pop("fallback"), r"Image-k1\.lz4: on no entry"),
                 (lambda s: s["kernels"]["Image-k1.lz4"].update(fallback=False), r"Image-k1\.lz4: fallback is true or absent"),
                 (lambda s: s["kernels"]["Image-k2.lz4"].update(fallback=True),
                  r"Image-k2\.lz4: fallback is for a kernel on no entry"))
        for change, pattern in cases:
            spec = copy.deepcopy(base)
            change(spec)
            with self.subTest(pattern=pattern), self.assertRaisesRegex(v4.BuildError, pattern):
                testkit.load_entries_spec(spec, "0" * 64, "rg-sp-fallback.json", self.device, h700)

    def test_the_overlay_word(self):
        """Overlay words (manifest overlay_args): allowed on an entry, read by the overlay. pp_testlog=1 is the one left.
        The kernel_config mechanism stays (a word allowed only on a kernel whose .config has its symbols), shown with a
        stand-in word."""
        self.assertEqual(self.device["overlay_args"], {"pp_testlog=1": []})
        report = h700.check_kernel_words(["quiet", "pp_testlog=1"], {"k": fake_kernel("k")}, "t", (), ("pp_testlog=1",))
        self.assertEqual(report[-1], {"arg": "pp_testlog=1", "in_kernel_image": None, "read_by": "overlay"})
        with self.assertRaisesRegex(v4.BuildError, r"has no \"pp_testlog=\""):
            h700.check_kernel_words(["pp_testlog=1"], {"k": fake_kernel("k")}, "t")
        device = dict(self.device, overlay_args=dict(self.device["overlay_args"], **{"pp_x=1": ["CONFIG_PM_SLEEP_DEBUG"]}))
        entry = {"name": "e", "args": ["pp_x=1"]}
        with self.assertRaisesRegex(v4.BuildError, r"has no \.config beside it"):
            testkit.check_overlay_word_kernel(entry, {"name": "x", "config_values": None}, device, "t")
        testkit.check_overlay_word_kernel({"name": "e", "args": []}, {"name": "x", "config_values": None}, device, "t")
        testkit.check_overlay_word_kernel({"name": "e", "args": ["pp_testlog=1"]}, {"name": "x", "config_values": None},
                                       self.device, "t")
        with tempfile.TemporaryDirectory() as stage:
            os.makedirs(os.path.join(stage, "lib", "paperplane"))
            with self.assertRaisesRegex(v4.BuildError, r"no file of /lib/paperplane holds \"pp_testlog=\""):
                testkit.check_overlay_words(stage, ["pp_testlog=1"])
            for name in ("common.sh", "logger.sh", "startup-record.sh", "shutdown.sh", "ppwifi"):
                # system/'s: startup-record.sh, common.sh, shutdown.sh, logger.sh and ppwifi (its comments name the
                # word where dhcp_ask_start counts the discovers).
                shutil.copy(os.path.join(SYSTEM, "lib", "paperplane", name), os.path.join(stage, "lib", "paperplane"))
            self.assertEqual(testkit.check_overlay_words(stage, ["pp_testlog=1"]),
                             {"pp_testlog=1": ["/lib/paperplane/common.sh", "/lib/paperplane/logger.sh", "/lib/paperplane/ppwifi",
                                               "/lib/paperplane/shutdown.sh", "/lib/paperplane/startup-record.sh"]})
        for bad in ([{"arg": "pp_x=1", "why": "w", "kernel_config": ["PM_DEBUG"]}],
                    [{"arg": "pp_x=1", "why": "w", "other": 1}]):
            with self.assertRaises(v4.BuildError):
                testkit.check_overlay_args(bad, "t")


# ------------------------------------------------------ the device folder ---

class DeviceFolder(unittest.TestCase):
    def test_pins_match_the_device_files(self):
        common.device_file_hashes(h700.REPO_ROOT, h700.load_pins(), h700.MANIFEST)

    # No devices/<name>/overlay/ path may shadow a path of system/ (tests/unit/test_repo.py DeviceOverlays, on what the
    # next commit holds). test_root_holds_system_with_the_overlay checks the image's side; the builder refuses a copy
    # in the device's own overlay folder (StartUpRefusals.test_own_overlay_holds_no_system_file).

    def test_overlay_scripts_parse(self):
        for rel, _mode in v4.overlay_files(OVERLAY):
            if rel.startswith("etc/"):
                continue
            result = subprocess.run(["sh", "-n", os.path.join(OVERLAY, rel)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, f"{rel}: {result.stderr}")

    def test_logger_reads_and_checks_the_loader(self):
        """read_loader under the host's sh against a fixture card, as tests/behaviour/test_diag_shell.py runs the
        V4's scripts: a stand-in BusyBox answers sha256sum with the host's shasum."""
        with tempfile.TemporaryDirectory() as tmp:
            for d in ("dev", "etc", "run/paperplane", "proc"):
                os.makedirs(os.path.join(tmp, d))
            loader = bytes(range(256)) * 20 + b"\0" * 1000
            card = bytearray(64 * SECTOR)
            card[16 * SECTOR:16 * SECTOR + len(loader)] = loader
            with open(os.path.join(tmp, "dev", "mmcblk0"), "wb") as fh:
                fh.write(card)
            sectors = (5120 + SECTOR - 1) // SECTOR
            good = hashlib.sha256(bytes(card[16 * SECTOR:(16 + sectors) * SECTOR])).hexdigest()
            stub = os.path.join(tmp, "fake-busybox")
            with open(stub, "w") as fh:
                fh.write('#!/bin/sh\n[ "$1" = sha256sum ] || exit 9\nshift\nexec shasum -a 256 "$@"\n')
            os.chmod(stub, 0o755)
            # The RG SP's /lib/paperplane as its root holds it: system/'s common.sh and boot-record.sh, the
            # logger's record code.
            lib = os.path.join(tmp, "lib")
            os.makedirs(lib)
            shutil.copy(os.path.join(SYSTEM, "lib", "paperplane", "boot-record.sh"), lib)
            shutil.copy(os.path.join(SYSTEM, "lib", "paperplane", "common.sh"), lib)
            code = ('. "$PAPERPLANE_LIB/common.sh"; eval "$(sed -n \'/^read_loader() {/,/^}/p\' '
                    '"$PAPERPLANE_LIB/boot-record.sh")"; BOOT_DEV=$PAPERPLANE_ROOT/dev/mmcblk0p1; '
                    'LOADER_CONF=$PAPERPLANE_LOADER_CONF; LOADER_STATUS=$RUN_DIR/loader; read_loader; cat "$LOADER_STATUS"')
            for want, expect in ((good, "match=yes"), ("0" * 64, "match=no")):
                conf = os.path.join(tmp, "etc", "paperplane-loader")
                with open(conf, "w") as fh:
                    fh.write(f"# x\nLOADER_FIRST_SECTOR=16\nLOADER_SECTORS={sectors}\nLOADER_SHA256={want}\n")
                for name in ("loader", "loader.time"):
                    path = os.path.join(tmp, "run", "paperplane", name)
                    if os.path.exists(path):
                        os.unlink(path)
                env = {"PAPERPLANE_ROOT": tmp, "PAPERPLANE_LIB": lib,
                       "PAPERPLANE_BUSYBOX": stub, "PAPERPLANE_LOADER_CONF": conf, "PAPERPLANE_PATH": "/bin:/usr/bin",
                       "PATH": "/bin:/usr/bin"}
                result = subprocess.run(["sh", "-c", code], env=env, capture_output=True, text=True,
                                        stdin=subprocess.DEVNULL)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"loader=sha256:{good} sectors=16+{sectors} {expect}", result.stdout)

    def test_logger_writes_nothing_to_sysfs(self):
        for rel in ("logger.sh", "boot-record.sh", "sequence.sh"):
            with open(os.path.join(SYSTEM, "lib", "paperplane", rel)) as fh:
                text = fh.read()
            self.assertNotRegex(text, r'>\s*"?\$SYS', rel)
            self.assertNotRegex(text, r'>\s*"?\$DEBUGFS', rel)

    def test_sequence_script_writes_only_in_its_folder(self):
        """Every path sequence.sh writes, moves or removes is $STATE, $CONF or a name under them,
        and those are all $DIR/...: BOOT's extlinux folder as logger.sh passes it (system/'s sequence.sh, $CONF's
        name from the device's facts)."""
        with open(os.path.join(SYSTEM, "lib", "paperplane", "sequence.sh")) as fh:
            text = fh.read()
        for var in ("LIST", "STATE", "CONF"):
            self.assertRegex(text, rf"\n{var}=\$DIR/(?:[a-z.]+|\$CONF_NAME)\n")
        self.assertIn("\nCONF_NAME=${PP_SEQ_CONF:-}\n", text)
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        for m in re.finditer(r'(?:>|mv -f|cp|rm -f)\s+("?\$[^ \n;|]+"?(?:\s+"?\$[^ \n;|]+"?)*)', code):
            for target in re.findall(r'\$\{?([A-Za-z_]+)', m.group(1)):
                self.assertIn(target, ("STATE", "CONF", "src"), m.group(0))
        # The folder the logger passes: BOOT's PP_SEQ_DIR (the RG SP's extlinux; check_sequence_facts ties it to the
        # builder's EXTLINUX_DIR), from system/'s boot-record.sh.
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot-record.sh")) as fh:
            self.assertIn('"$LIB/sequence.sh" step "$BOOT_MNT/$PP_SEQ_DIR"', fh.read())

    def test_no_private_paths(self):
        home = "/" + "Users" + "/"
        tilde = "~/" + os.path.relpath(os.path.dirname(ROOT), os.path.expanduser("~"))
        for base in (DEVICE, os.path.join(ROOT, "image", "boot", "extlinux.py"),
                     os.path.abspath(__file__),
                     os.path.join(ROOT, "tests", "behaviour", "test_h700_sequence.py"),
                     os.path.join(ROOT, "chips", "h700", "chip.json"),
                     os.path.join(ROOT, "manifest", "rg-sp-image-inputs.json"),
                     os.path.join(ROOT, "manifest", "rg34xx-image-inputs.json"),
                     os.path.join(ROOT, "image", "games.py"),
                     os.path.join(ROOT, "image", "ports.py"),
                     os.path.join(ROOT, "image", "wireless.py")):
            files = [base] if os.path.isfile(base) else [os.path.join(d, n) for d, _s, ns in os.walk(base) for n in ns]
            for path in files:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                self.assertNotIn(home, text, path)
                self.assertNotIn(tilde, text, path)


# ----------------------------------------------------------------- games ---
# The games libraries (--libs): synthetic ELF files with the dynamic tables the builder reads, a stand-in library set
# and Mesa tree with their manifests, a stand-in kernel with a vermagic string and its modules.tgz.

def elf_so(soname=None, needed=(), defines=(), versions=(), needs=(), interp=None, machine=183,
           runpath=None, e_type=3) -> bytes:
    """An ELF64 AArch64 file with a dynamic section. defines: [(symbol, version or None)], versions: the
    version names it defines (index 2 on; index 1 is PaperPlane); needs: undefined symbols [(symbol, file,
    version or None, weak symbol)], each versioned one with its version need on file."""
    strtab = bytearray(b"\0")

    def s(text):
        off = len(strtab)
        strtab.extend(text.encode() + b"\0")
        return off

    vd_index = {name: i + 2 for i, name in enumerate(versions)}
    vn = {}
    for _sym, file, version, _weak in needs:
        if version:
            vn.setdefault(file, {}).setdefault(version, 100 + sum(len(v) for v in vn.values()))
    syms = [(name, True, vd_index.get(ver, 1), False) for name, ver in defines] + \
        [(name, False, (vn[file][ver] if ver else 1), weak) for name, file, ver, weak in needs]
    sym_offs = [s(name) for name, _d, _v, _w in syms]
    need_offs = [s(n) for n in needed]
    soname_off = s(soname) if soname else None
    run_off = s(runpath) if runpath is not None else None
    vd_names = [s(soname or "base")] + [s(v) for v in versions]
    vn_files = {f: s(f) for f in vn}
    vn_names = {(f, v): s(v) for f in vn for v in vn[f]}
    interp_bytes = (interp.encode() + b"\0") if interp else b""
    nph = 3 if interp else 2
    blobs, at = [], 64 + 56 * nph

    def place(data):
        nonlocal at
        at = (at + 7) // 8 * 8
        where = at
        blobs.append((where, bytes(data)))
        at += len(data)
        return where

    interp_at = place(interp_bytes) if interp else None
    str_at = place(strtab)
    symtab = bytearray(24)
    for (name, defined, ver, weak), off in zip(syms, sym_offs):
        symtab += struct.pack("<IBBHQQ", off, ((2 if weak else 1) << 4) | 2, 0, 7 if defined else 0, 0, 0)
    sym_at = place(symtab)
    nsyms = len(syms) + 1
    hash_at = place(struct.pack("<II", 1, nsyms) + struct.pack("<I", 0) + bytes(4 * nsyms))
    versym_at = place(struct.pack(f"<{nsyms}H", 0, *[v for _n, _d, v, _w in syms]))
    verdef = bytearray()
    names = vd_names
    for i, name_off in enumerate(names):
        last = i == len(names) - 1
        verdef += struct.pack("<HHHHIII", 1, 1 if i == 0 else 0, i + 1, 1, 0, 20, 0 if last else 28)
        verdef += struct.pack("<II", name_off, 0)
    verdef_at = place(verdef) if versions else None
    verneed = bytearray()
    files = list(vn)
    for i, f in enumerate(files):
        items = list(vn[f].items())
        verneed += struct.pack("<HHIII", 1, len(items), vn_files[f], 16, 0 if i == len(files) - 1 else 16 + 16 * len(items))
        for j, (version, index) in enumerate(items):
            weak = any(w for n, ff, v, w in needs if ff == f and v == version and n.startswith("weakver_"))
            verneed += struct.pack("<IHHII", 0, 2 if weak else 0, index, vn_names[(f, version)],
                                   0 if j == len(items) - 1 else 16)
    verneed_at = place(verneed) if vn else None
    dyn = bytearray()
    for off in need_offs:
        dyn += struct.pack("<qQ", 1, off)
    if soname_off is not None:
        dyn += struct.pack("<qQ", 14, soname_off)
    if run_off is not None:
        dyn += struct.pack("<qQ", 29, run_off)
    for tag, val in ((5, str_at), (6, sym_at), (11, 24), (4, hash_at), (0x6ffffff0, versym_at)):
        dyn += struct.pack("<qQ", tag, val)
    if verdef_at is not None:
        dyn += struct.pack("<qQ", 0x6ffffffc, verdef_at) + struct.pack("<qQ", 0x6ffffffd, len(names))
    if verneed_at is not None:
        dyn += struct.pack("<qQ", 0x6ffffffe, verneed_at) + struct.pack("<qQ", 0x6fffffff, len(files))
    dyn += struct.pack("<qQ", 0, 0)
    dyn_at = place(dyn)
    total = at
    out = bytearray(total)
    out[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<HHIQQQIHHHHHH", out, 16, e_type, machine, 1, 0, 64, 0, 0, 64, 56, nph, 64, 0, 0)
    ph = 64
    if interp:
        struct.pack_into("<IIQQQQQQ", out, ph, 3, 4, interp_at, interp_at, interp_at, len(interp_bytes),
                         len(interp_bytes), 1)
        ph += 56
    struct.pack_into("<IIQQQQQQ", out, ph, 1, 5, 0, 0, 0, total, total, 0x1000)
    struct.pack_into("<IIQQQQQQ", out, ph + 56, 2, 6, dyn_at, dyn_at, dyn_at, len(dyn), len(dyn), 8)
    for where, data in blobs:
        out[where:where + len(data)] = data
    return bytes(out)


LIBDIR = "usr/lib/aarch64-linux-gnu"
INTERP = "/lib/ld-linux-aarch64.so.1"


def stand_in_libs() -> dict:
    """{rel: bytes or ('link', target)}: a loader, a libc, a libdrm, ALSA's alsa.conf, and the links."""
    return {
        f"{LIBDIR}/ld-linux-aarch64.so.1": elf_so("ld-linux-aarch64.so.1", defines=[("_dl_find", "GLIBC_2.17")],
                                                  versions=["GLIBC_2.17"]),
        f"{LIBDIR}/libc.so.6": elf_so("libc.so.6", needed=["ld-linux-aarch64.so.1"], interp=INTERP,
                                      defines=[("puts", "GLIBC_2.17"), ("newfn", "GLIBC_2.38")],
                                      versions=["GLIBC_2.17", "GLIBC_2.38"],
                                      needs=[("_dl_find", "ld-linux-aarch64.so.1", "GLIBC_2.17", False)]),
        f"{LIBDIR}/libdrm.so.2.124.0": elf_so("libdrm.so.2", needed=["libc.so.6"], defines=[("drmOpen", None)],
                                              needs=[("puts", "libc.so.6", "GLIBC_2.17", False)]),
        f"{LIBDIR}/libdrm.so.2": ("link", "libdrm.so.2.124.0"),
        "usr/lib/ld-linux-aarch64.so.1": ("link", "aarch64-linux-gnu/ld-linux-aarch64.so.1"),
        "lib/ld-linux-aarch64.so.1": ("link", "../usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1"),
        "usr/share/alsa/alsa.conf": b"# stand-in alsa.conf\n",
    }


def stand_in_mesa() -> dict:
    gal = elf_so("libgallium-26.2.4.so", needed=["libdrm.so.2", "libc.so.6"], defines=[("gal_x", None)],
                 needs=[("drmOpen", "libdrm.so.2", None, False), ("newfn", "libc.so.6", "GLIBC_2.38", False)])
    return {
        f"{LIBDIR}/libgallium-26.2.4.so": gal,
        f"{LIBDIR}/libEGL.so.1.0.0": elf_so("libEGL.so.1", needed=["libgallium-26.2.4.so"], defines=[("eglX", None)],
                                            needs=[("gal_x", "libgallium-26.2.4.so", None, False)]),
        f"{LIBDIR}/libEGL.so.1": ("link", "libEGL.so.1.0.0"),
        f"{LIBDIR}/libEGL.so": ("link", "libEGL.so.1"),
        f"{LIBDIR}/gbm/dri_gbm.so": elf_so("dri_gbm.so", needed=["libgallium-26.2.4.so", "libc.so.6"]),
        f"{LIBDIR}/pkgconfig/egl.pc": b"prefix=/usr\n",
        "usr/include/EGL/egl.h": b"/* stand-in */\n",
    }


def write_tree(root: str, tree: dict) -> None:
    for rel, item in tree.items():
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if isinstance(item, tuple):
            os.symlink(item[1], path)
        else:
            with open(path, "wb") as fh:
                fh.write(item)


def libs_manifest(tree: dict, modes=None) -> dict:
    files = []
    for rel, item in sorted(tree.items()):
        if rel == "lib/ld-linux-aarch64.so.1":
            continue
        if isinstance(item, tuple):
            files.append({"path": rel, "link": item[1]})
        else:
            files.append({"path": rel, "size": len(item), "sha256": hashlib.sha256(item).hexdigest(),
                          "mode": (modes or {}).get(rel, "0o644")})
    return {"packages": [{"name": "stand-in", "files": files}],
            "added_links": [{"path": "lib/ld-linux-aarch64.so.1", "target": tree["lib/ld-linux-aarch64.so.1"][1]}]}


def mesa_manifest(tree: dict) -> dict:
    return {"install": {
        "files": [{"path": r, "size": len(i), "sha256": hashlib.sha256(i).hexdigest()}
                  for r, i in sorted(tree.items()) if not isinstance(i, tuple)],
        "links": [{"path": r, "target": i[1]} for r, i in sorted(tree.items()) if isinstance(i, tuple)]}}


GAMES_UNAME = "7.2.0-pp-games"
GAMES_MAGIC = GAMES_UNAME + " SMP preempt mod_unload modversions aarch64"
MODS = {"kernel/drivers/gpu/drm/drm_shmem_helper.ko": [], "kernel/drivers/gpu/drm/scheduler/gpu-sched.ko": [],
        "kernel/drivers/gpu/drm/panfrost/panfrost.ko": ["kernel/drivers/gpu/drm/drm_shmem_helper.ko",
                                                        "kernel/drivers/gpu/drm/scheduler/gpu-sched.ko"]}


# The parameters a stand-in declares (parmtype=NAME:TYPE), for those the device data passes at load.
FAKE_PARMTYPES = {"rtw88_core": ["disable_lps_deep:bool"]}


def fake_module(name: str, magic: str = GAMES_MAGIC) -> bytes:
    eh = bytearray(64)
    eh[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<HHI", eh, 16, 1, 183, 1)
    parms = b"".join(b"\0parmtype=" + p.encode() for p in FAKE_PARMTYPES.get(name, []))
    return bytes(eh) + b"\0name=" + name.encode() + b"\0vermagic=" + magic.encode() + parms + b"\0"


def modules_tgz(path: str, uname: str = GAMES_UNAME, mods=None, dep_extra: str = "", magic: str = GAMES_MAGIC) -> dict:
    """A modules.tgz as tools/build_kernel.sh packs one; returns {rel: sha256}."""
    import tarfile
    mods = MODS if mods is None else mods
    prefix = f"lib/modules/{uname}/"
    files = {rel: fake_module(os.path.basename(rel)[:-3], magic) for rel in mods}
    files["kernel/drivers/other/other.ko"] = fake_module("other", magic)
    dep = "".join(f"{rel}: {' '.join(d)}".rstrip() + "\n" for rel, d in mods.items())
    dep = "kernel/drivers/other/other.ko:\n" + dep + dep_extra
    with tarfile.open(path, "w:gz") as archive:
        for rel, data in list(files.items()) + [("modules.dep", dep.encode()), ("modules.alias", b"# none\n")]:
            info = tarfile.TarInfo(prefix + rel)
            info.size, info.mtime = len(data), 0
            archive.addfile(info, io.BytesIO(data))
    return {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items() if rel in mods}


class GamesInputs:
    """The stand-ins for a games build: a kernel folder entry 'games/Image' with a vermagic string, its
    modules.tgz, a library set and a Mesa tree with manifests, and the pins the builder would read."""

    def __init__(self, inputs: Inputs, tmp: str) -> None:
        self.inputs, self.tmp = inputs, tmp
        kernel = bytearray(fake_kernel("games"))
        kernel[8192:8192 + len(GAMES_MAGIC) + 1] = GAMES_MAGIC.encode() + b"\0"
        self.kernel = bytes(kernel)
        inputs.put("games/Image", self.kernel)
        inputs.put("games/.config", ("CONFIG_ARM64=y\n" + HDMI_NO).encode())
        self.module_shas = modules_tgz(os.path.join(inputs.kdir, "games", "modules.tgz"))
        self.libs_dir = os.path.join(tmp, "libs-root")
        self.libs_tree = stand_in_libs()
        write_tree(self.libs_dir, self.libs_tree)
        self.libs_manifest = os.path.join(tmp, "libs.json")
        with open(self.libs_manifest, "w") as fh:
            json.dump(libs_manifest(self.libs_tree, {f"{LIBDIR}/ld-linux-aarch64.so.1": "0o755",
                                                     f"{LIBDIR}/libc.so.6": "0o755"}), fh)
        self.mesa_dir = os.path.join(tmp, "mesa-install")
        self.mesa_tree = stand_in_mesa()
        write_tree(self.mesa_dir, self.mesa_tree)
        self.mesa_manifest = os.path.join(tmp, "mesa.json")
        with open(self.mesa_manifest, "w") as fh:
            json.dump(mesa_manifest(self.mesa_tree), fh)
        self.kit = inputs.kit(self.games_entries)

    @staticmethod
    def games_entries(spec):
        spec["kernels"] = {"Image-games": {"source": "games/Image"}}
        spec["device_trees"] = {"rg-sp.dtb": {"source": "rg-sp.dtb"}}
        spec["entries"] = [{"name": "games", "kernel": "Image-games", "dtb": "rg-sp.dtb", "args": [], "boots": 2}]

    def games_pins(self, **change) -> dict:
        archive = os.path.join(self.inputs.kdir, "games", "modules.tgz")
        item = {"archive": "games/modules.tgz", "archive_sha256": v4.sha256_file(archive),
                "kernel_raw": "games/Image", "uname_r": GAMES_UNAME, "vermagic": GAMES_MAGIC, "load": "panfrost",
                "files": dict(self.module_shas)}
        item.update(change)
        return {"libs": {"manifest": self.libs_manifest, "default_dir": self.libs_dir},
                "mesa": {"manifest": self.mesa_manifest, "default_dir": self.mesa_dir,
                         "device_files": [f"{LIBDIR}/libgallium-26.2.4.so", f"{LIBDIR}/libEGL.so.1.0.0",
                                          f"{LIBDIR}/gbm/dri_gbm.so"]},
                "modules": {"games": item}}

    def build(self, out, work, games_pins=None, kernel_pin=None, **kw):
        real = h700.load_pins()
        pins = copy.deepcopy(real)
        pins["kernel"]["pins"]["games/Image"] = kernel_pin or hashlib.sha256(self.kernel).hexdigest()
        args = dict(kit=self.kit, libs_dir=self.libs_dir, mesa_dir=self.mesa_dir)
        args.update(kw)
        with unittest.mock.patch.object(h700, "load_pins", return_value=pins), \
                unittest.mock.patch.object(games_lib, "load_games_pins", return_value=games_pins or self.games_pins()):
            return quiet_build(self.inputs, out, work, **args)


class GamesImage(unittest.TestCase):
    """A games build from the stand-ins: what is staged, where, with which modes; the modules' list and
    modules.dep; the manifest's records; the same build without --libs has none of it."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.games = GamesInputs(cls.inputs, cls.tmpdir.name)
        cls.out = os.path.join(cls.tmpdir.name, "out")
        cls.manifest = cls.games.build(cls.out, os.path.join(cls.tmpdir.name, "work"))
        cls.img = read_image(os.path.join(cls.out, cls.manifest["image"]))

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def node(self, path):
        fs = self.img["fs"]
        ino = self.img["tree"][path]
        return fs.inode(ino), fs.read(ino)

    def test_libraries_and_mesa_at_their_paths(self):
        for rel, item in list(self.games.libs_tree.items()):
            info, data = self.node("/" + rel)
            if isinstance(item, tuple):
                self.assertTrue(stat.S_ISLNK(info["mode"]), rel)
                self.assertEqual(data.decode(), item[1], rel)
            else:
                self.assertEqual(data, item, rel)
                want = 0o755 if rel.endswith(("ld-linux-aarch64.so.1", "libc.so.6")) else 0o644
                self.assertEqual(stat.S_IMODE(info["mode"]), want, rel)
        for rel in (f"{LIBDIR}/libgallium-26.2.4.so", f"{LIBDIR}/libEGL.so.1.0.0", f"{LIBDIR}/gbm/dri_gbm.so"):
            info, data = self.node("/" + rel)
            self.assertEqual(data, self.games.mesa_tree[rel])
            self.assertEqual(stat.S_IMODE(info["mode"]), 0o644)
        info, data = self.node(f"/{LIBDIR}/libEGL.so.1")
        self.assertEqual(data, b"libEGL.so.1.0.0")
        for rel in (f"/{LIBDIR}/libEGL.so", f"/{LIBDIR}/pkgconfig/egl.pc", "/usr/include/EGL/egl.h"):
            self.assertNotIn(rel, self.img["tree"], "build-only files stay off the card")

    def test_modules_and_their_list(self):
        base = f"/lib/modules/{GAMES_UNAME}/"
        mods = sorted(p[len(base):] for p in self.img["tree"] if p.startswith(base) and p.endswith(".ko"))
        self.assertEqual(mods, sorted(MODS))
        self.assertEqual(sorted(p for p in self.img["tree"] if p.startswith("/lib/modules/") and p.count("/") == 3),
                         [base[:-1]], "one tree: the card's one kernel")
        _info, dep = self.node(base + "modules.dep")
        self.assertEqual(dep.decode().splitlines(),
                         [f"{rel}: {' '.join(d)}".rstrip() for rel, d in MODS.items()])
        self.assertNotIn(base + "modules.alias", self.img["tree"])
        _info, listed = self.node("/etc/paperplane-modules")
        self.assertEqual(listed, b"", "nothing loads before the menu")
        g = self.manifest["games"]
        self.assertIn("/bin/busybox modprobe by the menu after its first frame", self.manifest["root"]["modules_load"])
        self.assertEqual(list(self.manifest["root"]["module_trees"]), [GAMES_UNAME])
        self.assertEqual(self.manifest["root"]["module_trees"][GAMES_UNAME]["uname_r"], GAMES_UNAME)
        self.assertEqual(self.manifest["root"]["module_trees"][GAMES_UNAME]["sets"]["gpu"]["load"], "panfrost")
        self.assertNotIn("wifi", self.manifest["root"]["module_trees"][GAMES_UNAME]["sets"])
        self.assertEqual(g["staged"]["files"][base + "kernel/drivers/gpu/drm/panfrost/panfrost.ko"]["from"], "modules")

    def test_resolution_report(self):
        libs = self.manifest["root"]["libraries"]
        self.assertEqual(libs["search_path"], ["/lib/aarch64-linux-gnu", f"/{LIBDIR}", "/lib", "/usr/lib"])
        egl = libs["consumers"][f"/{LIBDIR}/libEGL.so.1.0.0"]
        self.assertEqual(egl["libraries"]["libgallium-26.2.4.so"], f"/{LIBDIR}/libgallium-26.2.4.so")
        self.assertEqual(egl["libraries"]["libdrm.so.2"], f"/{LIBDIR}/libdrm.so.2.124.0")
        self.assertIn(f"/{LIBDIR}/ld-linux-aarch64.so.1", libs["libraries_used"])
        # Name lookup and TLS are checked on a games root too, with /etc/nsswitch.conf and /etc/hosts.
        lookup = self.manifest["name_lookup_and_tls"]
        users = lookup["name_lookup_users"]
        self.assertEqual(sorted(lookup["files_sha256"] or {}),
                         ["etc/hosts", "etc/nsswitch.conf"] if users["hosts"] or users["users"] else [])
        room = self.manifest["root"]["room"]
        self.assertTrue(room["fits"])
        used = room["after_mke2fs"]["blocks"] - room["after_mke2fs"]["free_blocks"]
        self.assertLessEqual(used, room["blocks_needed_estimate"], "the estimate is an upper one")

    def test_without_libs_nothing_of_it(self):
        out = os.path.join(self.tmpdir.name, "out-plain")
        manifest = quiet_build(self.inputs, out, os.path.join(self.tmpdir.name, "work-plain"))
        self.assertIsNone(manifest["games"])
        self.assertEqual(manifest["root"]["libraries"], "none")
        tree = read_image(os.path.join(out, manifest["image"]))["tree"]
        self.assertFalse([p for p in tree if p.startswith(("/lib/modules", "/usr/share/alsa", f"/{LIBDIR}/"))
                          or p == "/lib/ld-linux-aarch64.so.1"])

    def test_the_build_id_names_the_games_files(self):
        plain = quiet_build(self.inputs, os.path.join(self.tmpdir.name, "out-id"), os.path.join(self.tmpdir.name, "work-id"),
                            kit=self.games.kit)
        self.assertNotEqual(self.manifest["build_id"], plain["build_id"])
        again = self.games.build(os.path.join(self.tmpdir.name, "out-again"), os.path.join(self.tmpdir.name, "work-again"))
        self.assertEqual((again["build_id"], again["image_sha256"]), (self.manifest["build_id"], self.manifest["image_sha256"]),
                         "a second games build is the same image")


AUDIO = {"kernel/sound/soc/sunxi_v2/snd_soc_sunxi_ahub_dam.ko": [],
         "kernel/sound/soc/sunxi_v2/snd_soc_sunxi_ahub.ko": ["kernel/sound/soc/sunxi_v2/snd_soc_sunxi_ahub_dam.ko"],
         "kernel/sound/soc/sunxi_v2/snd_soc_sunxi_machine.ko": []}


class HdmiAudioModules(unittest.TestCase):
    """The TV's sound: a kernel build's hdmi_audio set (manifest games.modules.hb1.hdmi_audio)
    is staged beside the GPU's, with its modules.dep lines, in its order; nothing loads them at boot. The stand-ins'
    archive holds the audio hub's three modules as hb1's does (its modules.dep: ahub needs ahub_dam)."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.games = GamesInputs(cls.inputs, cls.tmpdir.name)
        shas = modules_tgz(os.path.join(cls.inputs.kdir, "games", "modules.tgz"), mods=dict(MODS, **AUDIO))
        cls.games.module_shas = {r: shas[r] for r in MODS}
        cls.audio = {r: shas[r] for r in AUDIO}
        cls.order = list(AUDIO)
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def pins(self, order=None, files=None):
        return self.games.games_pins(hdmi_audio={"order": order or self.order, "files": files or dict(self.audio)})

    def test_staged_with_the_gpu_set(self):
        out = os.path.join(self.tmpdir.name, "out")
        manifest = self.games.build(out, os.path.join(self.tmpdir.name, "work"), games_pins=self.pins())
        img = read_image(os.path.join(out, manifest["image"]))
        base = f"/lib/modules/{GAMES_UNAME}/"
        mods = sorted(p[len(base):] for p in img["tree"] if p.startswith(base) and p.endswith(".ko"))
        self.assertEqual(mods, sorted(list(MODS) + list(AUDIO)))
        dep = img["fs"].read(img["tree"][base + "modules.dep"]).decode().splitlines()
        self.assertEqual(sorted(dep), sorted(f"{rel}: {' '.join(d)}".rstrip() for rel, d in dict(MODS, **AUDIO).items()))
        sets = manifest["root"]["module_trees"][GAMES_UNAME]["sets"]
        self.assertEqual(sets["hdmi_audio"]["order"], self.order)
        self.assertEqual(sets["gpu"]["load"], "panfrost")
        listed = img["fs"].read(img["tree"]["/etc/paperplane-modules"])
        self.assertEqual(listed, b"", "nothing loads before the menu")

    def refused(self, pattern, **kw):
        type(self).n += 1
        out = os.path.join(self.tmpdir.name, f"never-{self.n}")
        with self.assertRaisesRegex(v4.BuildError, pattern):
            self.games.build(out, os.path.join(self.tmpdir.name, "work-r"), **kw)
        self.assertFalse(os.path.exists(out) and os.listdir(out), "nothing written")

    def test_refusals(self):
        # The hub before the module it needs.
        self.refused(r"hdmi_audio's kernel/sound/soc/sunxi_v2/snd_soc_sunxi_ahub\.ko needs .*ahub_dam\.ko",
                     games_pins=self.pins(order=[self.order[1], self.order[0], self.order[2]]))
        # A hash that is not the archive's.
        files = dict(self.audio)
        files[self.order[2]] = "3" * 64
        self.refused(r"snd_soc_sunxi_machine\.ko is [0-9a-f]{12}, pinned 333333333333", games_pins=self.pins(files=files))

    def test_the_manifest_shape(self):
        bad = copy.deepcopy(h700.load_pins())
        audio = bad["games"]["modules"]["h1"]["hdmi_audio"]
        audio["order"] = audio["order"][:2]
        with self.assertRaisesRegex(v4.BuildError, r"games\.modules\.h1\.hdmi_audio: order"):
            games_lib.load_games_pins(bad)

    def test_h1_has_the_set(self):
        games = games_lib.load_games_pins(h700.load_pins())
        # h1, hb1 plus the RG34XX's panel tables (SharedH700Kernel): hb1's three modules.
        self.assertEqual([b for b, item in sorted(games["modules"].items()) if "hdmi_audio" in item], ["h1"])
        for build in ("h1",):
            self.assertEqual(games["modules"][build]["hdmi_audio"]["order"],
                             [f"kernel/sound/soc/sunxi_v2/{m}.ko" for m in ("snd_soc_sunxi_ahub_dam", "snd_soc_sunxi_ahub",
                                                                            "snd_soc_sunxi_machine")], build)


class GamesRefusals(unittest.TestCase):
    """What a games build refuses, each from the stand-ins with one change; nothing is written."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.games = GamesInputs(cls.inputs, cls.tmpdir.name)
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def copy_dir(self, src, change):
        type(self).n += 1
        path = os.path.join(self.tmpdir.name, f"copy-{self.n}")
        if src == OVERLAY:
            copy_device_overlay(path)
        else:
            shutil.copytree(src, path, symlinks=True)
        change(path)
        return path

    def refused(self, pattern, **kw):
        type(self).n += 1
        out = os.path.join(self.tmpdir.name, f"never-{self.n}")
        with self.assertRaisesRegex(v4.BuildError, pattern):
            self.games.build(out, os.path.join(self.tmpdir.name, "work-r"), **kw)
        self.assertFalse(os.path.exists(out) and os.listdir(out), "nothing written")

    def test_a_library_with_another_hash(self):
        def change(path):
            with open(os.path.join(path, LIBDIR, "libdrm.so.2.124.0"), "ab") as fh:
                fh.write(b"x")
        self.refused(r"libs: usr/lib/aarch64-linux-gnu/libdrm\.so\.2\.124\.0 is [0-9a-f]{12} \(\d+ bytes\), .* pins",
                     libs_dir=self.copy_dir(self.games.libs_dir, change))

    def test_a_missing_or_extra_library(self):
        self.refused(r"libs: usr/lib/aarch64-linux-gnu/libc\.so\.6 is missing",
                     libs_dir=self.copy_dir(self.games.libs_dir, lambda p: os.unlink(os.path.join(p, LIBDIR, "libc.so.6"))))
        def extra(path):
            with open(os.path.join(path, LIBDIR, "libextra.so.1"), "wb") as fh:
                fh.write(b"x")
        self.refused(r"libs: usr/lib/aarch64-linux-gnu/libextra\.so\.1 is not in", libs_dir=self.copy_dir(self.games.libs_dir, extra))
        def relink(path):
            os.unlink(os.path.join(path, LIBDIR, "libdrm.so.2"))
            os.symlink("libc.so.6", os.path.join(path, LIBDIR, "libdrm.so.2"))
        self.refused(r"libdrm\.so\.2 is not the link -> libdrm\.so\.2\.124\.0", libs_dir=self.copy_dir(self.games.libs_dir, relink))

    def test_mesa_not_its_pin(self):
        def change(path):
            with open(os.path.join(path, LIBDIR, "libgallium-26.2.4.so"), "ab") as fh:
                fh.write(b"x")
        self.refused(r"mesa: usr/lib/aarch64-linux-gnu/libgallium-26\.2\.4\.so is", mesa_dir=self.copy_dir(self.games.mesa_dir, change))
        pins = self.games.games_pins()
        pins["mesa"]["device_files"].append(f"{LIBDIR}/libGLESv2.so.2.0.0")
        self.refused(r"mesa: usr/lib/aarch64-linux-gnu/libGLESv2\.so\.2\.0\.0 \(games\.mesa\.device_files\) is not in",
                     games_pins=pins)

    def test_a_module_from_another_kernel(self):
        # The entries' kernel is not the raw Image the module set is pinned for.
        self.refused(r"modules: Image-games .* has no pinned module set .*games\.modules", kernel_pin="0" * 64)
        # Pinned for this kernel, but the module files say another kernel.
        other = os.path.join(self.inputs.kdir, "other", "modules.tgz")
        os.makedirs(os.path.dirname(other))
        shas = modules_tgz(other, magic="7.2.0-pp-other SMP preempt mod_unload modversions aarch64")
        self.refused(r"modules: kernel/drivers/gpu/drm/.*\.ko has vermagic '7\.2\.0-pp-other .*', not '7\.2\.0-pp-games",
                     games_pins=self.games.games_pins(archive="other/modules.tgz", archive_sha256=v4.sha256_file(other),
                                                      files=shas))
        # The archive is not the pinned one.
        self.refused(r"modules: .*games/modules\.tgz is [0-9a-f]{12}, not the pinned games archive 111111111111",
                     games_pins=self.games.games_pins(archive_sha256="1" * 64))
        # A module of the right archive with another hash.
        files = dict(self.games.module_shas)
        files["kernel/drivers/gpu/drm/panfrost/panfrost.ko"] = "2" * 64
        self.refused(r"modules: kernel/drivers/gpu/drm/panfrost/panfrost\.ko is [0-9a-f]{12}, pinned 222222222222",
                     games_pins=self.games.games_pins(files=files))
        # The set's uname is not the kernel's.
        self.refused(r"modules: Image-games's banner names 7\.2\.0-pp-games, the games modules are for 7\.2\.0-pp-x",
                     games_pins=self.games.games_pins(uname_r="7.2.0-pp-x", vermagic="7.2.0-pp-x SMP"))

    def test_modules_dep_wider_than_the_pins(self):
        other = os.path.join(self.inputs.kdir, "wider", "modules.tgz")
        os.makedirs(os.path.dirname(other))
        mods = dict(MODS)
        mods["kernel/drivers/gpu/drm/panfrost/panfrost.ko"] = MODS["kernel/drivers/gpu/drm/panfrost/panfrost.ko"] + \
            ["kernel/drivers/other/other.ko"]
        shas = modules_tgz(other, mods=mods)
        self.refused(r"modules: panfrost needs .*other\.ko.* by modules\.dep, the pins name",
                     games_pins=self.games.games_pins(archive="wider/modules.tgz", archive_sha256=v4.sha256_file(other),
                                                      files=shas))

    def test_an_unresolved_needed_library(self):
        frontend = os.path.join(self.tmpdir.name, "frontend-dyn")
        fake_frontend(frontend, elf_so(None, needed=["libc.so.6", "libnone.so.1"], interp=INTERP, e_type=2,
                                       needs=[("puts", "libc.so.6", "GLIBC_2.17", False)]))
        self.refused(r"libraries: /frontend/h700test/home/menu: libnone\.so\.1 \(needed by /frontend/h700test/home/menu\) "
                     r"is not found in /lib/aarch64-linux-gnu, /usr/lib/aarch64-linux-gnu, /lib, /usr/lib",
                     frontend_dir=frontend)

    def test_a_frontend_file_where_the_builder_stages(self):
        frontend = os.path.join(self.tmpdir.name, "frontend-owned")
        fake_frontend(frontend, static_elf())
        os.makedirs(os.path.join(frontend, "overlay", LIBDIR))
        with open(os.path.join(frontend, "overlay", LIBDIR, "libmine.so.1"), "wb") as fh:
            fh.write(b"x")
        self.refused(r"/usr/lib/aarch64-linux-gnu/libmine\.so\.1 is on the root before the games files", frontend_dir=frontend)

    def test_a_module_listed_before_the_menu(self):
        def listed(path):
            os.makedirs(os.path.join(path, "etc"), exist_ok=True)
            with open(os.path.join(path, "etc", "paperplane-modules"), "w") as fh:
                fh.write("/lib/modules/x/panfrost.ko\n")
        # The builder writes the list after the device overlay; a different one there is refused, never dropped.
        overlay = self.copy_dir(OVERLAY, listed)
        self.refused(r"/etc/paperplane-modules from the device overlay is not the builder's list \(none\): no module "
                     r"may load before the menu's first frame", device_overlay=overlay)
        # A frontend's list, staged after the builder's, is refused as before.
        frontend = os.path.join(self.tmpdir.name, "frontend-modules")
        fake_frontend(frontend, static_elf())
        listed(os.path.join(frontend, "overlay"))
        self.refused(r"/etc/paperplane-modules is not empty: no module may load before the menu's first frame",
                     frontend_dir=frontend)

    def test_a_root_too_small(self):
        with unittest.mock.patch.object(common, "ROOT_INODES", 60):
            # The 640 MiB root: 163840 blocks of 4 KiB.
            self.refused(r"the root does not fit its partition: about \d+ of 163840 blocks .* and \d+ of 49 inodes")

    def test_mesa_alone(self):
        with self.assertRaisesRegex(v4.BuildError, r"--mesa goes with --libs"):
            quiet_build(self.inputs, os.path.join(self.tmpdir.name, "never-m"), os.path.join(self.tmpdir.name, "w"),
                        mesa_dir=self.games.mesa_dir)


class GamesGlvnd(unittest.TestCase):
    """The glvnd set (chips/h700/chip.json games.glvnd, its own manifest so that the games set's, which the V4's and
    the R36S's pins name by its packages' hash, stays as it is): staged with the games set and recorded; a path in
    both sets refused."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.games = GamesInputs(cls.inputs, cls.tmpdir.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def glvnd_pins(self, name, tree):
        root = os.path.join(self.tmpdir.name, name)
        write_tree(root, tree)
        manifest = os.path.join(self.tmpdir.name, name + ".json")
        with open(manifest, "w") as fh:
            m = libs_manifest(dict(tree, **{"lib/ld-linux-aarch64.so.1": ("link", "x")}))
            m.pop("added_links")
            json.dump(m, fh)
        pins = self.games.games_pins()
        pins["glvnd"] = {"manifest": manifest, "default_dir": root}
        return pins

    def test_the_glvnd_set_is_staged_with_the_games_set(self):
        tree = {f"{LIBDIR}/libGLdispatch.so.0.0.0": elf_so("libGLdispatch.so.0", needed=["libc.so.6"]),
                f"{LIBDIR}/libGLdispatch.so.0": ("link", "libGLdispatch.so.0.0.0")}
        out = os.path.join(self.tmpdir.name, "out-glvnd")
        manifest = self.games.build(out, os.path.join(self.tmpdir.name, "work-glvnd"),
                                    games_pins=self.glvnd_pins("glvnd", tree))
        self.assertEqual(manifest["games"]["glvnd"]["manifest"], os.path.join(self.tmpdir.name, "glvnd.json"))
        img = read_image(os.path.join(out, manifest["image"]))
        self.assertIn(f"/{LIBDIR}/libGLdispatch.so.0.0.0", img["tree"])
        self.assertIn(f"/{LIBDIR}/libGLdispatch.so.0", img["tree"])
        self.assertIn(f"/{LIBDIR}/libc.so.6", img["tree"], "the games set as before")

    def test_a_path_in_both_sets_is_refused(self):
        tree = {f"{LIBDIR}/libc.so.6": self.games.libs_tree[f"{LIBDIR}/libc.so.6"]}
        out = os.path.join(self.tmpdir.name, "never-glvnd")
        with self.assertRaisesRegex(v4.BuildError, r"libs: \['usr/lib/aarch64-linux-gnu/libc\.so\.6'\] are in both"):
            self.games.build(out, os.path.join(self.tmpdir.name, "work-r"), games_pins=self.glvnd_pins("glvnd-both", tree))
        self.assertFalse(os.path.exists(out) and os.listdir(out), "nothing written")


class GamesResolution(unittest.TestCase):
    """check_games_root on small staged roots of synthetic ELF files: what loads and what does not."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stage = self.tmp.name
        tree = stand_in_libs()
        tree.update({k: v for k, v in stand_in_mesa().items() if "pkgconfig" not in k and "include" not in k
                     and not k.endswith("libEGL.so")})
        write_tree(self.stage, tree)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, rel, data):
        write_tree(self.stage, {rel: data})

    def program(self, **kw):
        args = dict(needed=["libc.so.6", "libEGL.so.1"], interp=INTERP, e_type=2,
                    needs=[("puts", "libc.so.6", "GLIBC_2.17", False), ("eglX", "libEGL.so.1", None, False)])
        args.update(kw)
        return elf_so(None, **args)

    def check(self):
        return games_lib.check_games_root(self.stage, {"name": "pp"})

    def test_a_program_that_loads(self):
        self.put("frontend/pp/retroarch", self.program())
        self.put("frontend/pp/cores/a_libretro.so", elf_so(None, needed=["libc.so.6"],
                                                          needs=[("newfn", "libc.so.6", "GLIBC_2.38", False),
                                                                 ("maybe", "libc.so.6", None, True)]))
        report = self.check()
        ra = report["consumers"]["/frontend/pp/retroarch"]
        self.assertEqual(ra["interp_resolves_to"], f"/{LIBDIR}/ld-linux-aarch64.so.1")
        self.assertEqual(ra["scope"][:3], ["/frontend/pp/retroarch", f"/{LIBDIR}/libc.so.6", f"/{LIBDIR}/libEGL.so.1.0.0"])
        self.assertIn("/frontend/pp/cores/a_libretro.so", report["consumers"])
        self.assertEqual(report["warnings"], [])

    def test_a_missing_version(self):
        self.put("frontend/pp/retroarch", self.program(needs=[("newerfn", "libc.so.6", "GLIBC_2.99", False)]))
        with self.assertRaisesRegex(v4.BuildError, r"/frontend/pp/retroarch needs libc\.so\.6 version GLIBC_2\.99, "
                                                   r"which /usr/lib/aarch64-linux-gnu/libc\.so\.6 lacks"):
            self.check()

    def test_a_weak_version_need_passes(self):
        self.put("frontend/pp/retroarch", self.program(needs=[("weakver_x", "libc.so.6", "GLIBC_2.99", True)]))
        self.check()

    def test_an_unbound_symbol(self):
        self.put("frontend/pp/retroarch", self.program(needs=[("nosuch", "libc.so.6", None, False),
                                                              ("puts", "libc.so.6", "GLIBC_2.38", False)]))
        with self.assertRaisesRegex(v4.BuildError, r"/frontend/pp/retroarch: 2 symbols not defined in its libraries: "
                                                   r"nosuch, puts@GLIBC_2\.38"):
            self.check()

    def test_a_library_only_in_the_frontend_folder(self):
        self.put("frontend/pp/libbar.so.1", elf_so("libbar.so.1"))
        self.put("frontend/pp/retroarch", self.program(needed=["libc.so.6", "libbar.so.1"],
                                                       needs=[("puts", "libc.so.6", "GLIBC_2.17", False)]))
        with self.assertRaisesRegex(v4.BuildError, r"libbar\.so\.1 \(needed by /frontend/pp/retroarch\) is not found"):
            self.check()

    def test_interpreter_runpath_machine_and_place(self):
        cases = [("frontend/pp/a", self.program(interp="/lib/ld-musl-aarch64.so.1"),
                  r"/frontend/pp/a names the interpreter /lib/ld-musl-aarch64\.so\.1"),
                 ("frontend/pp/b", self.program(runpath="/opt/lib"), r"/frontend/pp/b has RUNPATH/RPATH \['/opt/lib'\]"),
                 ("frontend/pp/c", self.program(machine=62), r"/frontend/pp/c is not AArch64"),
                 ("usr/bin/d", self.program(), r"/usr/bin/d needs /lib/ld-linux-aarch64\.so\.1 libc\.so\.6 libEGL\.so\.1 "
                                               r"outside the library folder and the frontend's folder")]
        for rel, data, pattern in cases:
            with self.subTest(rel=rel):
                self.put(rel, data)
                with self.assertRaisesRegex(v4.BuildError, pattern):
                    self.check()
                os.unlink(os.path.join(self.stage, rel))
        self.put("frontend/pp/e", self.program(runpath="::::"))
        self.assertIn("RUNPATH of empty entries", self.check()["warnings"][0])

    def test_the_real_manifest_section(self):
        """manifest games: the real section reads; the h1 set names its archive, kernel and three modules."""
        pins = h700.load_pins()
        games = games_lib.load_games_pins(pins)
        h1 = games["modules"]["h1"]
        self.assertEqual(h1["uname_r"], "7.2.0-pp1-h1")
        self.assertEqual(h1["kernel_raw"], "h1/Image")
        self.assertEqual(pins["kernel"]["uname_r"]["h1/Image"], h1["uname_r"])
        self.assertEqual(sorted(os.path.basename(p) for p in h1["files"]),
                         ["drm_shmem_helper.ko", "gpu-sched.ko", "panfrost.ko"])
        bad = copy.deepcopy(pins)
        bad["games"]["modules"]["h1"]["vermagic"] = "7.2.0-pp1-hb1 SMP"
        with self.assertRaisesRegex(v4.BuildError, r"games\.modules\.h1: .*vermagic starting with uname_r"):
            games_lib.load_games_pins(bad)

    def test_root_room(self):
        self.put("big", b"\0" * (5 * 4096 + 1))
        room = games_lib.root_room(self.stage, h700.LAYOUT.p2_sectors)
        self.assertTrue(room["fits"])
        with self.assertRaisesRegex(v4.BuildError, r"the root does not fit its partition: about \d+ of 2 blocks"):
            games_lib.check_root_room(self.stage, 16)


# ------------------------------------------------------------------ Wi-Fi ---
# Two kernels of different builds on one card, each with its own module
# tree (GPU set with games, Wi-Fi set always), the firmware and its licence, the V4's static tools,
# device.conf, the resolv.conf link and the TLS roots. The repository's RG SP wireless section (device data),
# manifest/h700-firmware.json and prebuilt/ tools are used as they are; kernels and modules are
# stand-ins (their module paths are the wireless section's).
RTW = "kernel/drivers/net/wireless/realtek/rtw88/"
CFG, ARC4, MAC = "kernel/net/wireless/cfg80211.ko", "kernel/lib/crypto/libarc4.ko", "kernel/net/mac80211/mac80211.ko"
WIFI_MODS = {CFG: [], ARC4: [], MAC: [CFG, ARC4], RTW + "rtw88_core.ko": [MAC, CFG, ARC4],
             RTW + "rtw88_sdio.ko": [RTW + "rtw88_core.ko", MAC, CFG, ARC4],
             RTW + "rtw88_8821c.ko": [RTW + "rtw88_core.ko", MAC, CFG, ARC4],
             RTW + "rtw88_8821cs.ko": [RTW + "rtw88_8821c.ko", RTW + "rtw88_sdio.ko", RTW + "rtw88_core.ko", MAC, CFG,
                                       ARC4]}
WIFI_ORDER = [CFG, ARC4, MAC, RTW + "rtw88_core.ko", RTW + "rtw88_sdio.ko", RTW + "rtw88_8821c.ko",
              RTW + "rtw88_8821cs.ko"]
PAGES_4K = "CONFIG_ARM64_4K_PAGES=y\n"


class WirelessInputs(GamesInputs):
    """GamesInputs plus a second kernel build (games2), both with the Wi-Fi modules in their archives and
    a 4 KiB page size in their .config, and an entries file with both kernels and "wireless": true."""

    def __init__(self, inputs: Inputs, tmp: str) -> None:
        super().__init__(inputs, tmp)
        self.unames = {"games": GAMES_UNAME, "games2": "7.2.0-pp-games2"}
        self.kernels, self.shas, self.wifi_shas = {}, {}, {}
        for build, uname in self.unames.items():
            magic = uname + " SMP preempt mod_unload modversions aarch64"
            kernel = bytearray(fake_kernel(build))
            kernel[8192:8192 + len(magic) + 1] = magic.encode() + b"\0"
            self.kernels[build] = bytes(kernel)
            inputs.put(f"{build}/Image", self.kernels[build])
            inputs.put(f"{build}/.config", ("CONFIG_ARM64=y\n" + PAGES_4K + HDMI_NO).encode())
            shas = modules_tgz(os.path.join(inputs.kdir, build, "modules.tgz"), uname=uname,
                               mods=dict(MODS, **WIFI_MODS), magic=magic)
            self.shas[build] = {r: v for r, v in shas.items() if r in MODS}
            self.wifi_shas[build] = {r: v for r, v in shas.items() if r in WIFI_MODS}
        self.kit = inputs.kit(self.wifi_entries)

    @staticmethod
    def wifi_entries(spec):
        spec["wireless"] = True
        spec["kernels"] = {"Image-games": {"source": "games/Image"}, "Image-games2": {"source": "games2/Image"}}
        spec["device_trees"] = {"rg-sp.dtb": {"source": "rg-sp.dtb"}}
        spec["entries"] = [{"name": "one", "kernel": "Image-games", "dtb": "rg-sp.dtb", "args": [], "boots": 2},
                           {"name": "two", "kernel": "Image-games2", "dtb": "rg-sp.dtb", "args": [], "boots": 2}]

    def games_pins(self, **change) -> dict:
        pins = super().games_pins(**change)
        for build, uname in self.unames.items():
            archive = os.path.join(self.inputs.kdir, build, "modules.tgz")
            pins["modules"][build] = dict(
                pins["modules"]["games"] if build == "games" else {}, archive=f"{build}/modules.tgz",
                archive_sha256=v4.sha256_file(archive), kernel_raw=f"{build}/Image", uname_r=uname,
                vermagic=uname + " SMP preempt mod_unload modversions aarch64", load="panfrost",
                files=dict(self.shas[build]))
        return pins

    def pins(self, wifi_modules=None):
        pins = copy.deepcopy(h700.load_pins())
        for build, blob in self.kernels.items():
            pins["kernel"]["pins"][f"{build}/Image"] = hashlib.sha256(blob).hexdigest()
        pins["wireless"]["modules"] = wifi_modules if wifi_modules is not None else copy.deepcopy(self.wifi_shas)
        return pins

    def build(self, out, work, games_pins=None, pins=None, libs=True, **kw):
        args = dict(kit=self.kit)
        if libs:
            args.update(libs_dir=self.libs_dir, mesa_dir=self.mesa_dir)
        args.update(kw)
        with unittest.mock.patch.object(h700, "load_pins", return_value=pins or self.pins()), \
                unittest.mock.patch.object(games_lib, "load_games_pins", return_value=games_pins or self.games_pins()):
            return quiet_build(self.inputs, out, work, **args)


def run_device_conf(conf: bytes, release) -> dict:
    """device.conf sourced under dash with a fake /proc/sys/kernel/osrelease (None: no file)."""
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "proc", "sys", "kernel"))
        if release is not None:
            with open(os.path.join(tmp, "proc", "sys", "kernel", "osrelease"), "w") as fh:
                fh.write(release + "\n")
        with open(os.path.join(tmp, "device.conf"), "wb") as fh:
            fh.write(conf)
        r = subprocess.run(["/bin/dash", "-c", f'PROC={tmp}/proc; . {tmp}/device.conf; '
                            'printf "%s|%s|%s|%s\\n" "$PPWIFI_RELEASE" "$PPWIFI_MODULES" "$PPWIFI_MODULE_FILES" '
                            '"$PPWIFI_SLEEP_HOOK"'], capture_output=True, text=True, timeout=30,
                           env={"PATH": "/bin:/usr/bin"})
    assert r.returncode == 0 and r.stderr == "", r.stderr
    release_, modules, files, hook = r.stdout.rstrip("\n").split("|")
    return {"release": release_, "modules": modules.split(), "files": files.split(), "hook": hook}


class WirelessImage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.wifi = WirelessInputs(cls.inputs, cls.tmpdir.name)
        cls.out = os.path.join(cls.tmpdir.name, "out")
        cls.manifest = cls.wifi.build(cls.out, os.path.join(cls.tmpdir.name, "work"))
        cls.img = read_image(os.path.join(cls.out, cls.manifest["image"]))

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def node(self, path):
        fs = self.img["fs"]
        ino = self.img["tree"][path]
        return fs.inode(ino), fs.read(ino)

    def test_one_module_tree_per_kernel(self):
        trees = sorted(p for p in self.img["tree"] if p.startswith("/lib/modules/") and p.count("/") == 3)
        self.assertEqual(trees, sorted(f"/lib/modules/{u}" for u in self.wifi.unames.values()))
        for build, uname in self.wifi.unames.items():
            base = f"/lib/modules/{uname}/"
            mods = sorted(p[len(base):] for p in self.img["tree"] if p.startswith(base) and p.endswith(".ko"))
            self.assertEqual(mods, sorted(list(MODS) + WIFI_ORDER), uname)
            for rel in WIFI_ORDER:
                _info, data = self.node(base + rel)
                self.assertIn((uname + " SMP").encode(), data, "each tree from its own build")
                self.assertEqual(hashlib.sha256(data).hexdigest(), self.wifi.wifi_shas[build][rel])
            _info, dep = self.node(base + "modules.dep")
            want = {r: d for r, d in dict(MODS, **WIFI_MODS).items()}
            self.assertEqual(sorted(dep.decode().splitlines()),
                             sorted(f"{r}: {' '.join(d)}".rstrip() for r, d in want.items()))
            tree = self.manifest["root"]["module_trees"][uname]
            self.assertEqual(tree["sets"]["wifi"]["order"], WIFI_ORDER)
            self.assertEqual(tree["sets"]["gpu"]["load"], "panfrost")
        _info, listed = self.node("/etc/paperplane-modules")
        self.assertEqual(listed, b"", "nothing loads before the menu")

    def test_device_conf_follows_the_running_kernel(self):
        info, conf = self.node("/etc/ppwifi/device.conf")
        self.assertEqual(stat.S_IMODE(info["mode"]), 0o644)
        text = conf.decode()
        for line in ("PPWIFI_CHIP=RTL8821CS", "PPWIFI_USB_ID=", "PPWIFI_SDIO_ID=024c:c821", "PPWIFI_SDIO_MATCH=v024CdC821",
                     "PPWIFI_SDIO_DRIVER=rtw88_8821cs", "PPWIFI_SDIO_HOST=4021000.mmc", "PPWIFI_IFACE=wlan0",
                     "PPWIFI_DRIVER=nl80211", "PPWIFI_SLEEP_HOOK=0"):
            self.assertIn("\n" + line + "\n", text)
        # Deep power save off at rtw88_core's load; the other modules load with nothing.
        params = dict(re.findall(r'(?m)^PPWIFI_PARAMS_([a-z0-9_]+)="(.*)"$', text))
        self.assertEqual(params, dict({os.path.basename(r)[:-3]: "" for r in WIFI_ORDER},
                                      rtw88_core="disable_lps_deep=y"))
        self.assertEqual(self.manifest["root"]["wireless"]["module_parameters"]["rtw88_core"], ["disable_lps_deep=y"])
        names = [os.path.basename(r)[:-3] for r in WIFI_ORDER]
        for uname in self.wifi.unames.values():
            got = run_device_conf(conf, uname)
            self.assertEqual(got["release"], uname)
            self.assertEqual(got["modules"], names)
            self.assertEqual(got["files"], [f"/lib/modules/{uname}/{r}" for r in WIFI_ORDER])
            for path in got["files"]:
                self.assertIn(path, self.img["tree"], "every file ppwifi would insmod is on the root")
        for release in ("7.2.0-pp1-other", None):
            got = run_device_conf(conf, release)
            self.assertEqual((got["release"], got["modules"], got["files"]), ("", [], []),
                             "another kernel: no modules, so ppwifi reports available=0")

    def test_firmware_licence_and_tools(self):
        with open(os.path.join(ROOT, "manifest", "h700-firmware.json")) as fh:
            fw = {}
            for e in json.load(fh)["files"]:
                # The first file of a name (the builder's licence lookup): Wi-Fi's; the Bluetooth copy comes later.
                fw.setdefault(os.path.basename(e["name"]), e)
        for name, image in (("rtw8821c_fw.bin", "/lib/firmware/rtw88/rtw8821c_fw.bin"),
                            ("LICENCE.rtlwifi_firmware.txt", "/lib/firmware/rtw88/LICENCE.rtlwifi_firmware.txt")):
            info, data = self.node(image)
            self.assertEqual(fw[name]["image_path"], image)
            self.assertEqual((hashlib.sha256(data).hexdigest(), len(data)), (fw[name]["sha256"], fw[name]["bytes"]))
            with open(v4.pinned_file(ROOT, fw[name]), "rb") as fh:  # linux-firmware's file, the download cache's
                self.assertEqual(data, fh.read(), "unchanged, uncompressed")
            self.assertEqual(stat.S_IMODE(info["mode"]), 0o644)
        tools = h700.load_pins()["wireless"]["tools"]["binaries"]
        for name in ("wpa_supplicant", "wpa_cli", "ppsntp", "ppxferd"):
            info, data = self.node(f"/usr/sbin/{name}")
            self.assertEqual(hashlib.sha256(data).hexdigest(), tools[name]["sha256"])
            self.assertEqual(stat.S_IMODE(info["mode"]), 0o755)
            check = self.manifest["root"]["wireless"]["tool_checks"][f"/usr/sbin/{name}"]
            self.assertTrue(check["static"])
            self.assertEqual({k["page_size"] for k in check["kernels"].values()}, {4096})
        info, link = self.node("/etc/resolv.conf")
        self.assertTrue(stat.S_ISLNK(info["mode"]))
        self.assertEqual(link, b"/run/ppwifi/resolv.conf")
        _info, bundle = self.node("/etc/ssl/certs/ca-certificates.crt")
        self.assertEqual(hashlib.sha256(bundle).hexdigest(), h700.load_pins()["wireless"]["ca_bundle"]["sha256"])
        wl = self.manifest["root"]["wireless"]
        self.assertEqual((wl["chip"], wl["bus"], wl["host"], wl["host_alias"], wl["sleep_hook"], wl["load_at_boot"]),
                         ("RTL8821CS", "sdio", "4021000.mmc", "mmc2", False, False))
        # The overlay's copy of ppwifi (with the probe retry) is the one on the root.
        _info, ppwifi = self.node("/lib/paperplane/ppwifi")
        self.assertIn(b"probe_retry", ppwifi)

    def test_wifi_without_games(self):
        out = os.path.join(self.tmpdir.name, "out-nogames")
        manifest = self.wifi.build(out, os.path.join(self.tmpdir.name, "work-nogames"), libs=False)
        self.assertIsNone(manifest["games"])
        tree = read_image(os.path.join(out, manifest["image"]))["tree"]
        for uname in self.wifi.unames.values():
            mods = sorted(p.split(f"/lib/modules/{uname}/", 1)[1] for p in tree
                          if p.startswith(f"/lib/modules/{uname}/") and p.endswith(".ko"))
            self.assertEqual(mods, sorted(WIFI_ORDER), "no GPU set without games")
        self.assertFalse([p for p in tree if p.startswith(f"/{LIBDIR}/")])
        self.assertIn("/usr/sbin/wpa_supplicant", tree)

    def test_build_twice_gives_the_same_bytes(self):
        again = self.wifi.build(os.path.join(self.tmpdir.name, "out-again"), os.path.join(self.tmpdir.name, "work-again"))
        self.assertEqual((again["build_id"], again["image_sha256"]),
                         (self.manifest["build_id"], self.manifest["image_sha256"]))


class WirelessRefusals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.wifi = WirelessInputs(cls.inputs, cls.tmpdir.name)
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def refused(self, pattern, **kw):
        type(self).n += 1
        out = os.path.join(self.tmpdir.name, f"never-{self.n}")
        with self.assertRaisesRegex(v4.BuildError, pattern):
            self.wifi.build(out, os.path.join(self.tmpdir.name, "work-r"), **kw)
        self.assertFalse(os.path.exists(out) and os.listdir(out), "nothing written")

    def test_a_kernel_without_its_wifi_set(self):
        mods = copy.deepcopy(self.wifi.wifi_shas)
        del mods["games2"]
        self.refused(r"modules: Image-games2 \(games2\) has no Wi-Fi module set in .*wireless\.modules",
                     pins=self.wifi.pins(mods))

    def test_a_wifi_module_with_another_hash(self):
        mods = copy.deepcopy(self.wifi.wifi_shas)
        mods["games2"][RTW + "rtw88_8821cs.ko"] = "3" * 64
        self.refused(r"modules: .*rtw88_8821cs\.ko is [0-9a-f]{12}, pinned 333333333333", pins=self.wifi.pins(mods))

    def test_the_wrong_set_of_files(self):
        mods = copy.deepcopy(self.wifi.wifi_shas)
        del mods["games"][ARC4]
        self.refused(r"modules: the wireless section's modules .* are not the files pinned for games", pins=self.wifi.pins(mods))

    def test_firmware_not_its_pin_or_licence_left_out(self):
        with open(os.path.join(ROOT, H700_FIRMWARE)) as fh:
            record = json.load(fh)
        bad = copy.deepcopy(record)
        bad["files"][0]["sha256"] = "4" * 64
        path = os.path.join(self.tmpdir.name, "fw-bad.json")
        with open(path, "w") as fh:
            json.dump(bad, fh)
        with unittest.mock.patch.object(wireless_lib, "firmware_manifest", lambda pins: path):
            self.refused(r"firmware: linux-firmware rtw88/rtw8821c_fw\.bin is [0-9a-f]{12} \(139472 bytes\), "
                         r".* pins 444444444444")
        bad = copy.deepcopy(record)
        bad["files"][1]["image_path"] = None
        with open(path, "w") as fh:
            json.dump(bad, fh)
        with unittest.mock.patch.object(wireless_lib, "firmware_manifest", lambda pins: path):
            self.refused(r"firmware: LICENSES/LICENCE\.rtlwifi_firmware\.txt \(licence of rtw88/rtw8821c_fw\.bin\) has "
                         r"image_path None")

    def test_a_frontend_file_where_the_wifi_files_go(self):
        frontend = os.path.join(self.tmpdir.name, "frontend-wpa")
        fake_frontend(frontend, static_elf())
        os.makedirs(os.path.join(frontend, "overlay", "usr", "sbin"))
        with open(os.path.join(frontend, "overlay", "usr", "sbin", "wpa_supplicant"), "wb") as fh:
            fh.write(static_elf())
        self.refused(r"/usr/sbin/wpa_supplicant is on the root before the Wi-Fi files", frontend_dir=frontend)

    def test_a_kernel_with_an_unknown_page_size(self):
        self.inputs.put("games2/.config", ("CONFIG_ARM64=y\n" + HDMI_NO).encode())
        try:
            self.refused(r"wifi tools: wpa-supplicant wpa_supplicant would not run on this image's kernels: "
                         r"Image-games2's page size is not known")
        finally:
            self.inputs.put("games2/.config", ("CONFIG_ARM64=y\n" + PAGES_4K + HDMI_NO).encode())

    def test_wireless_is_true_or_false_and_off_by_default(self):
        """A kit's "wireless" is true or false; a kit without it says nothing (the build then follows the plain
        image: load_boot)."""
        device = h700.load_device_record(h700.load_pins())
        kit = self.inputs.kit(lambda s: s.update(wireless="yes"))
        with self.assertRaisesRegex(v4.BuildError, r"wireless must be true or false"):
            kit_entries(kit, device)
        entries = kit_entries(KIT, device)
        self.assertFalse(entries["wireless"])
        self.assertEqual(entries["kit"], {"wireless": False, "bluetooth": False})


def elf_with(align=0x10000, interp=False, note=None, e_type=2) -> bytes:
    """A static (or not) AArch64 program: one PT_LOAD with p_align, optional PT_INTERP and a GNU ABI note."""
    phs, extra = [], b""
    count = 1 + bool(interp) + bool(note)
    data_at = 64 + 56 * count
    if interp:
        blob = b"/lib/ld-linux-aarch64.so.1\0"
        phs.append(struct.pack("<IIQQQQQQ", 3, 4, data_at, data_at, data_at, len(blob), len(blob), 1))
        extra += blob
    if note:
        desc = struct.pack("<IIII", 0, *note)
        blob = struct.pack("<III", 4, len(desc), 1) + b"GNU\0" + desc
        at = data_at + len(extra)
        phs.append(struct.pack("<IIQQQQQQ", 4, 4, at, at, at, len(blob), len(blob), 4))
        extra += blob
    end = data_at + len(extra)
    phs.append(struct.pack("<IIQQQQQQ", 1, 5, 0, 0x400000, 0x400000, end, end, align))
    eh = bytearray(64)
    eh[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<HHIQQQIHHHHHH", eh, 16, e_type, 183, 1, 0x400000, 64, 0, 0, 64, 56, count, 64, 0, 0)
    return bytes(eh) + b"".join(phs) + extra


class WirelessParts(unittest.TestCase):
    """The parts of the Wi-Fi staging as data: the record, the firmware manifest, the tools' load check,
    the module pins against the real small2 archive, the pairings and the fallback file."""

    KERNELS = {"k": {"page_size": 4096, "report": {"banner": "Linux version 7.2.0-pp1-small2 (x) #1"}}}

    def test_the_default_has_wifi_when_its_tree_has_the_host_on(self):
        """--default: Wi-Fi on exactly when the default tree's mmc@4021000 (the wireless section's host
        4021000.mmc) is okay or has no status; off when disabled, missing, or the tree is unreadable."""
        pins = h700.load_pins()
        record = {"default": {"device_tree": {"file": "t.dtb"}}}

        def tree(status):
            source = dts_source(hdmi=True)
            if status is not None:
                props = {"compatible": b"allwinner,sun50i-h616-mmc\0"}
                if status != "none":
                    props["status"] = status.encode() + b"\0"
                source[1]["soc"][1]["mmc@4021000"] = (props, {})
            return fdt_blob(source)

        with tempfile.TemporaryDirectory() as kdir:
            for status, on in (("okay", True), ("none", True), ("disabled", False), (None, False)):
                with open(os.path.join(kdir, "t.dtb"), "wb") as fh:
                    fh.write(tree(status))
                got = h700.default_wireless(record, kdir, pins)
                self.assertEqual(got["on"], on, status)
                self.assertEqual(got["host"], "4021000.mmc")
                if status is not None:
                    self.assertEqual(got["node"], "/soc/mmc@4021000")
            with open(os.path.join(kdir, "t.dtb"), "wb") as fh:
                fh.write(b"not a tree")
            self.assertFalse(h700.default_wireless(record, kdir, pins)["on"])
            os.unlink(os.path.join(kdir, "t.dtb"))
            self.assertIn("could not be read", h700.default_wireless(record, kdir, pins)["why"])
        nowifi = copy.deepcopy(h700.device_data(pins))
        del nowifi["data"]["wireless"]
        with unittest.mock.patch.object(h700, "device_data", return_value=nowifi):
            self.assertFalse(h700.default_wireless(record, "/nonexistent", pins)["on"])
        # The real default tree, where the kernel build's outputs are here: the Wi-Fi host on.
        real = h700.load_default(DEFAULT, h700.load_device_record(pins))
        kdir = os.path.join(ROOT, pins["kernel"]["default_dir"])
        if os.path.isfile(os.path.join(kdir, real["default"]["device_tree"]["file"])):
            got = h700.default_wireless(real, kdir, pins)
            self.assertEqual((got["on"], got["node"], got["status"]), (True, "/soc/mmc@4021000", "okay"))

    def test_the_real_record(self):
        pins = h700.load_pins()
        wl = h700.wireless_record(pins)
        record = wl["record"]
        self.assertEqual((record["chip"], record["bus"], record["sdio_id"], record["host"], record["host_alias"],
                          record["interface"], record["wpa_driver"], record["bluetooth"]["chip"]),
                         ("RTL8821CS", "sdio", "024c:c821", "4021000.mmc", "mmc2", "wlan0", "nl80211", "RTL8821CS"),
                         "the bluetooth block (BluetoothRecord checks it)")
        self.assertEqual([m["name"] for m in record["modules"]],
                         ["cfg80211", "libarc4", "mac80211", "rtw88_core", "rtw88_sdio", "rtw88_8821c", "rtw88_8821cs"])
        self.assertEqual(record["firmware_files"], ["rtw88/rtw8821c_fw.bin"])
        self.assertNotIn("wireless.json", pins["device"]["files"])
        self.assertEqual(wl["where"], "devices/rg-sp/device.json wireless")
        for change, why in ((lambda r: r.update(bus="usb"), "bus usb, but this chip's Wi-Fi is on sdio"), (lambda r: r.update(bus="pci"), "bus must be one of sdio, usb"), (lambda r: r.update(bluetooth=True), "bluetooth"),
                            (lambda r: r["modules"][0].update(path="kernel/x/../y.ko"), "bad module entry"),
                            (lambda r: r["modules"][0].update(why="x"), "bad module entry"),
                            (lambda r: r.update(facts=[]), "unknown keys"),
                            (lambda r: r.update(interface="wlan0;reboot"), "bad interface")):
            data = copy.deepcopy(h700.device_data(pins))
            change(data["data"]["wireless"])
            with unittest.mock.patch.object(common, "device_data", return_value=data), \
                    self.assertRaisesRegex(v4.BuildError, why):
                h700.wireless_record(pins)

    def test_the_real_firmware_manifest(self):
        fw = wireless_lib.load_firmware(["rtw88/rtw8821c_fw.bin"], "test", H700_FIRMWARE)
        self.assertEqual(sorted(fw["files"]), ["lib/firmware/rtw88/LICENCE.rtlwifi_firmware.txt",
                                               "lib/firmware/rtw88/rtw8821c_fw.bin"])
        self.assertEqual(fw["files"]["lib/firmware/rtw88/rtw8821c_fw.bin"]["sha256"],
                         "2ef409bc418549fcf294061dd0cae1fc22fd9da79b60524950b25de18732f3f0")
        with self.assertRaisesRegex(v4.BuildError, r"names rtw88/none\.bin, which .* does not pin"):
            wireless_lib.load_firmware(["rtw88/none.bin"], "test", H700_FIRMWARE)

    def test_the_real_tools_pass_the_load_check(self):
        """The V4's pinned wpa_supplicant, wpa_cli, ppsntp and ppxferd: static AArch64, 64 KiB-aligned loads,
        ABI notes no newer than 7.2: they run on the RG SP's kernels (4 KiB pages) by the ELF rules."""
        tools = wireless_lib.load_wireless_pins(h700.load_pins())["tools"]
        for name in wireless_lib.WIFI_TOOL_NAMES:
            tool = wireless_lib.read_static_tool(name, tools[name])
            report = wireless_lib.check_static_program(tool["data"], name, self.KERNELS)
            self.assertTrue(report["static"], name)
            self.assertEqual(report["load_align"], [0x10000], name)
        with self.assertRaisesRegex(v4.BuildError, r"wifi tools: wpa-supplicant wpa_cli is [0-9a-f]{12} .* pinned 555555555555"):
            wireless_lib.read_static_tool("wpa_cli", dict(tools["wpa_cli"], sha256="5" * 64))

    def test_the_load_check(self):
        ok = wireless_lib.check_static_program(elf_with(note=(3, 7, 0)), "p", self.KERNELS)
        self.assertEqual((ok["min_kernel"], ok["kernels"]["k"]), ("3.7.0", {"page_size": 4096, "version": "7.2.0"}))
        self.assertTrue(wireless_lib.check_static_program(elf_with(e_type=3), "pie", self.KERNELS)["static"])
        for blob, why in ((elf_with(align=0x800), r"a PT_LOAD aligned to 0x800, under k's 4096-byte pages"),
                          (elf_with(interp=True), r"needs /lib/ld-linux-aarch64\.so\.1"),
                          (elf_with(note=(7, 3, 0)), r"needs kernel 7\.3\.0, k is \(7, 2, 0\)")):
            with self.assertRaisesRegex(v4.BuildError, why):
                wireless_lib.check_static_program(blob, "p", self.KERNELS)
        with self.assertRaisesRegex(v4.BuildError, r"k's page size is not known"):
            wireless_lib.check_static_program(elf_with(), "p", {"k": dict(self.KERNELS["k"], page_size=None)})

    def test_the_h1_wifi_pins_are_its_archive(self):
        # h1's set, the default kernel's.
        pins = h700.load_pins()
        games = games_lib.load_games_pins(pins)
        archive = os.path.join(ROOT, "work", "kernel-build", "h700", games["modules"]["h1"]["archive"])
        files = pins["wireless"]["modules"]["h1"]
        record = h700.wireless_record(pins)["record"]
        self.assertEqual(list(files), [m["path"] for m in record["modules"]])
        if not os.path.exists(archive):
            needs.missing("work/kernel-build/h700/h1/modules.tgz not built here")
        import tarfile
        uname = games["modules"]["h1"]["uname_r"]
        with tarfile.open(archive) as tar:
            dep = tar.extractfile(f"lib/modules/{uname}/modules.dep").read().decode().splitlines()
            for rel, sha in files.items():
                self.assertEqual(hashlib.sha256(tar.extractfile(f"lib/modules/{uname}/{rel}").read()).hexdigest(), sha, rel)
        deps = {l.split(":")[0]: l.split(":")[1].split() for l in dep if ":" in l}
        order = list(files)
        for i, rel in enumerate(order):
            self.assertTrue(set(deps[rel]) <= set(order[:i]), f"{rel} after its dependencies")
        self.assertEqual(games_lib.module_closure(order[-1], deps, "h1"), set(order))

    def pairing_pins(self):
        pins = copy.deepcopy(h700.load_pins())
        kp = pins["kernel"]["pins"]
        kp.update({"k1/Image": "a" * 64, "k2/Image": "b" * 64, "t-k1.dtb": "c" * 64, "t-any.dtb": "d" * 64})
        pins["kernel"]["pairings"] = {"kernels": {"k1/Image": {"device_trees": ["t-k1.dtb"]}},
                                      "device_trees": {"t-k1.dtb": {"kernels": ["k1/Image"]}}}
        return pins

    def test_listed_pairings(self):
        pins = self.pairing_pins()
        h700.check_pairings_record(pins)
        k = lambda name, sha: {"name": name, "report": {"sha256": sha}}
        e = {"name": "e"}
        self.assertEqual(h700.check_listed_pairing(e, k("K1", "a" * 64), k("T", "c" * 64), pins),
                         {"kernel_pins": ["k1/Image"], "device_tree_pins": ["t-k1.dtb"]})
        h700.check_listed_pairing(e, k("K2", "b" * 64), k("T", "d" * 64), pins)   # neither listed: allowed
        with self.assertRaisesRegex(v4.BuildError, r"e: K1 \(k1/Image\) runs only with t-k1\.dtb .*not T \(t-any\.dtb\)"):
            h700.check_listed_pairing(e, k("K1", "a" * 64), k("T", "d" * 64), pins)
        with self.assertRaisesRegex(v4.BuildError, r"e: T \(t-k1\.dtb\) is only for k1/Image .*not K2 \(k2/Image\)"):
            h700.check_listed_pairing(e, k("K2", "b" * 64), k("T", "c" * 64), pins)
        with self.assertRaisesRegex(v4.BuildError, r"runs only with t-k1\.dtb .*not T \(not pinned\)"):
            h700.check_listed_pairing(e, k("K1", "a" * 64), k("T", "e" * 64), pins)
        pins["kernel"]["pairings"]["kernels"]["k1/Image"]["device_trees"] = ["unpinned.dtb"]
        with self.assertRaisesRegex(v4.BuildError, r"kernel\.pairings\.kernels\.k1/Image"):
            h700.check_pairings_record(pins)

    def test_the_fallback_file(self):
        pins = copy.deepcopy(h700.load_pins())
        device = h700.load_device_record(pins)
        dflt = h700.load_default(DEFAULT, device)
        slot = dflt["default"]
        kp = pins["kernel"]["pins"]
        kernel = {"name": "Image-x.lz4", "raw": fake_kernel("x"), "hdmi_driver": True,
                  "report": {"sha256": kp[slot["kernel"]["file"]], "unpacked_sha256": kp[slot["kernel"]["unpacks_to"]]}}
        tree = {"name": "x.dtb", "hdmi_on": True, "report": {"sha256": kp[slot["device_tree"]["file"]]},
                "fdt": fdt("x.dtb")}
        with open(os.path.join(ROOT, h700.TEMPLATE_PATH)) as fh:
            template = fh.read()
        data, report = h700.fallback_extlinux(dflt, {"Image-x.lz4": kernel}, {"x.dtb": tree}, pins, template, device,
                                              "paperplane")
        self.assertEqual(data.decode(), "LABEL default\n  LINUX /Image-x.lz4\n  FDT /x-${memory_type}.dtb\n  APPEND "
                         + " ".join(device["kernel_args"]) + " frontend=paperplane " + SCREEN_WORD + "\n")
        self.assertNotIn(b"pp_entry", data)
        self.assertEqual(report["file"], "extlinux/extlinux.conf.default")
        none, why = h700.fallback_extlinux(dflt, {"Image-x.lz4": dict(kernel, report={"sha256": "0" * 64})},
                                           {"x.dtb": tree}, pins, template, device, "paperplane")
        self.assertIsNone(none)
        self.assertIn("does not hold the default pair", why)

    def test_a_readme_naming_the_fallback_on_a_card_without_it(self):
        need_tools()
        with tempfile.TemporaryDirectory() as tmp:
            inputs = Inputs(tmp)
            kit = inputs.kit(lambda s: (stand_in_kernels(s), s["readme"].append("Copy extlinux.conf.default.")))
            with self.assertRaisesRegex(v4.BuildError, r"the README names extlinux\.conf\.default, and this card has none"):
                quiet_build(inputs, os.path.join(tmp, "out"), os.path.join(tmp, "work"), kit=kit)


# ----------------------------------------------------------------- Bluetooth ---
# The RG SP's Bluetooth modules (its wireless section's bluetooth), with hb1's modules.dep dependencies.
BT_RECORD = h700.common.device_data(ROOT, "rg-sp")["data"]["wireless"]["bluetooth"]
BT_ORDER = [m["path"] for m in BT_RECORD["modules"]]
_SER, _B, _HID = "kernel/drivers/tty/serial/", "kernel/net/bluetooth/", "kernel/drivers/hid/"
BT_MODS = {_SER + "serial_base.ko": [], _SER + "serial_mctrl_gpio.ko": [_SER + "serial_base.ko"],
           _SER + "8250/8250_base.ko": [_SER + "serial_mctrl_gpio.ko", _SER + "serial_base.ko"],
           _SER + "8250/8250.ko": [_SER + "8250/8250_base.ko", _SER + "serial_mctrl_gpio.ko", _SER + "serial_base.ko"],
           _SER + "8250/8250_dw.ko": [_SER + "8250/8250.ko", _SER + "8250/8250_base.ko", _SER + "serial_base.ko"],
           "kernel/lib/crc/crc-ccitt.ko": [], _B + "bluetooth.ko": [],
           "kernel/drivers/bluetooth/btrtl.ko": [_B + "bluetooth.ko"],
           "kernel/drivers/bluetooth/hci_uart.ko": ["kernel/drivers/bluetooth/btrtl.ko", _B + "bluetooth.ko",
                                                    "kernel/lib/crc/crc-ccitt.ko"],
           _HID + "hid.ko": [], _B + "hidp/hidp.ko": [_B + "bluetooth.ko", _HID + "hid.ko"],
           _HID + "uhid.ko": [_HID + "hid.ko"], _HID + "hid-generic.ko": [_HID + "hid.ko"],
           "kernel/drivers/leds/led-class-multicolor.ko": [],
           _HID + "hid-playstation.ko": [_HID + "hid.ko", "kernel/drivers/leds/led-class-multicolor.ko"],
           _HID + "hid-nintendo.ko": [_HID + "hid.ko"], _HID + "hid-microsoft.ko": [_HID + "hid.ko"]}


def bt_modules_tgz(path, uname, magic, mods):
    """modules_tgz with module names as the kernel writes them (KBUILD_MODNAME: '-' becomes '_')."""
    import tarfile
    prefix = f"lib/modules/{uname}/"
    files = {rel: fake_module(os.path.basename(rel)[:-3].replace("-", "_"), magic) for rel in mods}
    dep = "".join(f"{rel}: {' '.join(d)}".rstrip() + "\n" for rel, d in mods.items())
    with tarfile.open(path, "w:gz") as archive:
        for rel, data in list(files.items()) + [("modules.dep", dep.encode())]:
            info = tarfile.TarInfo(prefix + rel)
            info.size, info.mtime = len(data), 0
            archive.addfile(info, io.BytesIO(data))
    return {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()}


def stand_in_bt_libs() -> dict:
    dbus = elf_so("libdbus-1.so.3", needed=["libc.so.6"], defines=[("dbus_bus_get", "LIBDBUS_1_3")],
                  versions=["LIBDBUS_1_3"], needs=[("puts", "libc.so.6", "GLIBC_2.17", False)])
    prog = elf_so(None, needed=["libdbus-1.so.3", "libc.so.6"], interp=INTERP,
                  needs=[("dbus_bus_get", "libdbus-1.so.3", "LIBDBUS_1_3", False), ("puts", "libc.so.6", "GLIBC_2.17", False)])
    return {f"{LIBDIR}/libdbus-1.so.3.38.3": dbus, f"{LIBDIR}/libdbus-1.so.3": ("link", "libdbus-1.so.3.38.3"),
            "usr/libexec/bluetooth/bluetoothd": prog + b"bluetoothd", "usr/bin/dbus-daemon": prog + b"dbus-daemon"}


class BluetoothInputs(WirelessInputs):
    """WirelessInputs whose first build (games) also has the Bluetooth modules, a stand-in BlueZ/D-Bus tree and
    ppbt-agent, and an entries file with "bluetooth": true. games2 has no Bluetooth set (as sd2)."""

    def __init__(self, inputs: Inputs, tmp: str) -> None:
        super().__init__(inputs, tmp)
        uname = self.unames["games"]
        magic = uname + " SMP preempt mod_unload modversions aarch64"
        shas = bt_modules_tgz(os.path.join(inputs.kdir, "games", "modules.tgz"), uname, magic,
                              dict(MODS, **WIFI_MODS, **BT_MODS))
        self.shas["games"] = {r: v for r, v in shas.items() if r in MODS}
        self.wifi_shas["games"] = {r: v for r, v in shas.items() if r in WIFI_MODS}
        self.bt_shas = {"games": {r: v for r, v in shas.items() if r in BT_MODS}}
        self.bt_dir = os.path.join(tmp, "bt-root")
        self.bt_tree = stand_in_bt_libs()
        write_tree(self.bt_dir, self.bt_tree)
        self.bt_manifest = os.path.join(tmp, "bt.json")
        with open(self.bt_manifest, "w") as fh:
            tree = dict(self.bt_tree)
            m = libs_manifest(dict(tree, **{"lib/ld-linux-aarch64.so.1": ("link", "x")}),
                              {"usr/libexec/bluetooth/bluetoothd": "0o755", "usr/bin/dbus-daemon": "0o755"})
            m["added_links"] = []
            json.dump(m, fh)
        self.agent = elf_so(None, needed=["libdbus-1.so.3", "libc.so.6"], interp=INTERP,
                            needs=[("dbus_bus_get", "libdbus-1.so.3", "LIBDBUS_1_3", False)]) + b"ppbt-agent"
        self.agent_path = os.path.join(tmp, "ppbt-agent")
        with open(self.agent_path, "wb") as fh:
            fh.write(self.agent)
        self.kit = inputs.kit(self.bt_entries)

    @classmethod
    def bt_entries(cls, spec):
        cls.wifi_entries(spec)
        spec["bluetooth"] = True

    def bt_pins(self, **change):
        pins = {"libs": {"manifest": self.bt_manifest, "default_dir": self.bt_dir},
                "agent": {"path": self.agent_path, "sha256": hashlib.sha256(self.agent).hexdigest(),
                          "bytes": len(self.agent)},
                "modules": copy.deepcopy(self.bt_shas)}
        pins.update(change)
        return pins

    def build(self, out, work, bt_pins=None, **kw):
        with unittest.mock.patch.object(bt_lib, "load_pins", return_value=bt_pins or self.bt_pins()):
            return super().build(out, work, **kw)


def run_bt_device_conf(conf: bytes, release) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "proc", "sys", "kernel"))
        if release is not None:
            with open(os.path.join(tmp, "proc", "sys", "kernel", "osrelease"), "w") as fh:
                fh.write(release + "\n")
        with open(os.path.join(tmp, "device.conf"), "wb") as fh:
            fh.write(conf)
        r = subprocess.run(["/bin/dash", "-c", f'PROC={tmp}/proc; . {tmp}/device.conf; printf "%s|%s|%s|%s|%s|%s\\n" '
                            '"$PPBT_RELEASE" "$PPBT_MODULES" "$PPBT_MODULE_FILES" "$PPBT_RADIO_MODULE" '
                            '"$PPBT_ENABLE_CHIP:$PPBT_ENABLE_OFFSET:$PPBT_ENABLE_LOW_MS" "$PPBT_HOST:$PPBT_HOST_MATCH"'],
                           capture_output=True, text=True, timeout=30, env={"PATH": "/bin:/usr/bin"})
    assert r.returncode == 0 and r.stderr == "", r.stderr
    rel, mods, files, radio, enable, host = r.stdout.rstrip("\n").split("|")
    return {"release": rel, "modules": mods.split(), "files": files.split(), "radio": radio, "enable": enable,
            "host": host}


class BluetoothImage(unittest.TestCase):
    """A Bluetooth build from the stand-ins: what is staged, where, with which modes; device.conf by kernel; a
    kernel without a set; nothing loads at boot; the same bytes twice."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.bt = BluetoothInputs(cls.inputs, cls.tmpdir.name)
        cls.out = os.path.join(cls.tmpdir.name, "out")
        cls.manifest = cls.bt.build(cls.out, os.path.join(cls.tmpdir.name, "work"))
        cls.img = read_image(os.path.join(cls.out, cls.manifest["image"]))

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def node(self, path):
        fs = self.img["fs"]
        ino = self.img["tree"][path]
        return fs.inode(ino), fs.read(ino)

    def test_files_and_modes(self):
        for rel, mode in (("lib/paperplane/ppbt", 0o755), ("etc/bluetooth/main.conf", 0o644),
                          ("etc/bluetooth/input.conf", 0o644), ("etc/ppbt/dbus.conf", 0o644)):
            info, data = self.node("/" + rel)
            self.assertEqual(stat.S_IMODE(info["mode"]), mode, rel)
            with open(os.path.join(ROOT, "system", rel), "rb") as fh:
                self.assertEqual(data, fh.read(), rel)
        info, data = self.node("/usr/sbin/ppbt-agent")
        self.assertEqual((stat.S_IMODE(info["mode"]), data), (0o755, self.bt.agent))
        for rel in ("usr/libexec/bluetooth/bluetoothd", "usr/bin/dbus-daemon"):
            info, data = self.node("/" + rel)
            self.assertEqual((stat.S_IMODE(info["mode"]), data), (0o755, self.bt.bt_tree[rel]))
        info, link = self.node(f"/{LIBDIR}/libdbus-1.so.3")
        self.assertTrue(stat.S_ISLNK(info["mode"]))
        info, link = self.node("/var/lib/bluetooth")
        self.assertTrue(stat.S_ISLNK(info["mode"]))
        self.assertEqual(link, b"/run/ppbt/lib")
        with open(os.path.join(ROOT, "manifest", "h700-firmware.json")) as fh:
            fw = {e["name"]: e for e in json.load(fh)["files"]}
        for name in ("rtl_bt/rtl8821cs_fw.bin", "rtl_bt/rtl8821cs_config.bin", "rtl_bt/LICENCE.rtlwifi_firmware.txt"):
            info, data = self.node(fw[name]["image_path"])
            self.assertEqual((hashlib.sha256(data).hexdigest(), stat.S_IMODE(info["mode"])), (fw[name]["sha256"], 0o644))
        # Wi-Fi's licence stays where it was.
        _info, data = self.node("/lib/firmware/rtw88/LICENCE.rtlwifi_firmware.txt")
        _info, listed = self.node("/etc/paperplane-modules")
        self.assertEqual(listed, b"", "nothing loads before the menu")
        consumers = self.manifest["root"]["libraries"]["consumers"]
        for rel in ("/usr/sbin/ppbt-agent", "/usr/libexec/bluetooth/bluetoothd", "/usr/bin/dbus-daemon"):
            self.assertEqual(consumers[rel]["libraries"]["libdbus-1.so.3"], f"/{LIBDIR}/libdbus-1.so.3.38.3")
        self.assertEqual(self.manifest["root"]["bluetooth"]["kernels_without_bluetooth"], [self.bt.unames["games2"]])
        self.assertFalse(self.manifest["root"]["bluetooth"]["load_at_boot"])

    def test_modules_and_device_conf(self):
        games, games2 = self.bt.unames["games"], self.bt.unames["games2"]
        base = f"/lib/modules/{games}/"
        for rel in BT_ORDER:
            self.assertIn(base + rel, self.img["tree"])
        self.assertFalse([p for p in self.img["tree"] if p.startswith(f"/lib/modules/{games2}/kernel/drivers/bluetooth")])
        self.assertEqual(self.manifest["root"]["module_trees"][games]["sets"]["bt"]["order"], BT_ORDER)
        _info, conf = self.node("/etc/ppbt/device.conf")
        got = run_bt_device_conf(conf, games)
        self.assertEqual(got["modules"], [m["name"] for m in BT_RECORD["modules"]])
        self.assertEqual(got["files"], [f"/lib/modules/{games}/{r}" for r in BT_ORDER])
        self.assertEqual((got["radio"], got["enable"], got["host"]),
                         ("hci_uart", "300b000.pinctrl:211:1000", "4021000.mmc:v024CdC821"))
        for release in (games2, None):
            got = run_bt_device_conf(conf, release)
            self.assertEqual((got["release"], got["modules"]), ("", []), "no set: ppbt says unavailable")

    def test_wifi_alone_has_no_bluetooth(self):
        out = os.path.join(self.tmpdir.name, "out-wifi")
        kit = self.inputs.kit(self.bt.wifi_entries)
        manifest = self.bt.build(out, os.path.join(self.tmpdir.name, "work-wifi"), kit=kit)
        tree = read_image(os.path.join(out, manifest["image"]))["tree"]
        # ppbt itself is system/'s, on every root: without device.conf it says unavailable.
        self.assertIn("/lib/paperplane/ppbt", tree)
        for path in ("/etc/ppbt/device.conf", "/usr/sbin/ppbt-agent", "/var/lib/bluetooth",
                     "/usr/libexec/bluetooth/bluetoothd", "/lib/firmware/rtl_bt/rtl8821cs_fw.bin"):
            self.assertNotIn(path, tree)
        self.assertFalse([p for p in tree if "/kernel/drivers/bluetooth/" in p])
        self.assertEqual(manifest["root"]["bluetooth"], "none")

    def test_build_twice_gives_the_same_bytes(self):
        again = self.bt.build(os.path.join(self.tmpdir.name, "out-again"), os.path.join(self.tmpdir.name, "work-again"))
        self.assertEqual((again["build_id"], again["image_sha256"]),
                         (self.manifest["build_id"], self.manifest["image_sha256"]))


class DefaultBluetooth(unittest.TestCase):
    """--default: Bluetooth comes with the default kernel whenever its build has a Bluetooth module set (manifest
    bluetooth.modules), with Wi-Fi on and the games libraries; never otherwise. The real records: the default kernel
    of both the RG SP and the RG34XX (h1) has the set."""

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.bt = BluetoothInputs(cls.inputs, cls.tmpdir.name)
        # A default tree with the Wi-Fi host on (default_wireless reads it), in the stand-in kernel's folder.
        source = dts_source(hdmi=False)   # the stand-in kernels have no HDMI driver (check_pairing)
        source[1]["soc"][1]["mmc@4021000"] = ({"compatible": b"allwinner,sun50i-h616-mmc\0", "status": b"okay\0"}, {})
        cls.inputs.put("games/rg-sp-wifi.dtb", fdt_blob(source))
        cls.n = 0
        cls.dflt = DefaultInputs(cls.inputs, cls.default_file("games"))   # the default loader's stand-in, once

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    @classmethod
    def default_file(cls, build):
        """A copy of default.json whose default kernel is the stand-in build's raw Image (games: with a Bluetooth set;
        games2: without), its tree the one above."""
        cls.n += 1
        with open(DEFAULT) as fh:
            spec = json.load(fh)
        spec["default"]["kernel"] = {"name": build, "file": f"{build}/Image", "format": "raw"}
        spec["default"]["device_tree"] = {"file": "games/rg-sp-wifi.dtb"}
        path = os.path.join(cls.tmpdir.name, f"default-bt-{cls.n}.json")
        with open(path, "w") as fh:
            json.dump(spec, fh)
        return path

    def build(self, build="games", libs=True):
        """The --default image of default_file(build)."""
        tmp = self.tmpdir.name
        path = self.default_file(build)
        dflt = self.dflt
        pins = self.bt.pins()
        for rel in (f"{build}/Image", "games/rg-sp-wifi.dtb"):
            pins["kernel"]["pins"][rel] = hashlib.sha256(self.inputs.read(rel)).hexdigest()
        pins["kernel"]["uname_r"][f"{build}/Image"] = self.bt.unames[build]
        out = os.path.join(tmp, f"out-bt-{self.n}")
        with unittest.mock.patch.object(h700, "load_built_loader_pins", return_value=dflt.loader_pins()):
            manifest = self.bt.build(out, os.path.join(tmp, f"work-bt-{self.n}"), kit=None,
                                     from_default=True, default_path=path, loader_dir=dflt.loader_dir, pins=pins,
                                     libs=libs)
        return manifest, read_image(os.path.join(out, manifest["image"]))["tree"]

    def test_the_default_kernel_with_a_set_brings_bluetooth(self):
        manifest, tree = self.build()
        report = manifest["device_default"]["bluetooth"]
        self.assertEqual((report["on"], report["build"]), (True, "games"), report)
        self.assertTrue(manifest["device_default"]["wireless"]["on"])
        for path in ("/etc/ppbt/device.conf", "/lib/paperplane/ppbt", "/usr/sbin/ppbt-agent", "/var/lib/bluetooth"):
            self.assertIn(path, tree)
        self.assertEqual(manifest["root"]["module_trees"][self.bt.unames["games"]]["sets"]["bt"]["order"], BT_ORDER)

    def test_no_set_or_no_libs_no_bluetooth(self):
        for build, libs, why in (("games2", True, "has no Bluetooth module set"), ("games", False, "no --libs")):
            with self.subTest(build=build, libs=libs):
                manifest, tree = self.build(build, libs)
                report = manifest["device_default"]["bluetooth"]
                self.assertFalse(report["on"])
                self.assertIn(why, report["why"])
                self.assertEqual(manifest["root"]["bluetooth"], "none")
                self.assertNotIn("/etc/ppbt/device.conf", tree)

    def test_the_real_defaults(self):
        pins = h700.load_pins()
        rgsp = h700.load_default(DEFAULT, h700.load_device_record(pins))
        got = h700.default_bluetooth(rgsp, pins, True, True)
        self.assertEqual((got["on"], got["build"]), (True, rgsp["default"]["kernel"]["name"]), got)
        self.assertFalse(h700.default_bluetooth(rgsp, pins, False, True)["on"])
        self.assertFalse(h700.default_bluetooth(rgsp, pins, True, False)["on"])
        r34_pins = device_pins("rg34xx")
        with open(os.path.join(ROOT, "devices", "rg34xx", "default.json")) as fh:
            r34 = json.load(fh)
        got = h700.default_bluetooth(r34, r34_pins, True, True)
        # The RG34XX's default kernel is h1, which has a Bluetooth module set (as the RG SP's).
        self.assertEqual((got["on"], got["build"]), (True, r34["default"]["kernel"]["name"]), got)
        self.assertEqual(got["build"], "h1")
        self.assertFalse(h700.default_bluetooth(r34, r34_pins, True, False)["on"])


class BluetoothRefusals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.bt = BluetoothInputs(cls.inputs, cls.tmpdir.name)
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def refused(self, pattern, **kw):
        type(self).n += 1
        base = os.path.join(self.tmpdir.name, f"r{self.n}")
        with self.assertRaisesRegex(v4.BuildError, pattern):
            self.bt.build(os.path.join(base, "out"), os.path.join(base, "work"), **kw)

    def test_bluetooth_needs_wifi(self):
        kit = self.inputs.kit(lambda s: (self.bt.wifi_entries(s), s.update(wireless=False, bluetooth=True)))
        self.refused(r"bluetooth needs wireless", kit=kit)

    def test_bluetooth_needs_the_libraries(self):
        self.refused(r"bluetooth needs --libs", libs=False)

    def test_an_agent_not_its_pin(self):
        self.refused(r"bluetooth: .*ppbt-agent is [0-9a-f]{12} .*pinned", bt_pins=self.bt.bt_pins(
            agent={"path": self.bt.agent_path, "sha256": "0" * 64, "bytes": len(self.bt.agent)}))

    def test_a_module_set_that_is_not_the_records(self):
        mods = copy.deepcopy(self.bt.bt_shas)
        mods["games"].pop(BT_ORDER[-1])
        self.refused(r"bluetooth modules .* are not the files pinned", bt_pins=self.bt.bt_pins(modules=mods))

    def test_no_kernel_with_a_set(self):
        self.refused(r"no kernel of this card has a Bluetooth module set", bt_pins=self.bt.bt_pins(modules={}))

    def test_a_changed_library(self):
        with open(os.path.join(self.bt.bt_dir, "usr", "bin", "dbus-daemon"), "ab") as fh:
            fh.write(b"x")
        try:
            self.refused(r"bluetooth libs: .*usr/bin/dbus-daemon is [0-9a-f]{12}")
        finally:
            with open(os.path.join(self.bt.bt_dir, "usr", "bin", "dbus-daemon"), "wb") as fh:
                fh.write(self.bt.bt_tree["usr/bin/dbus-daemon"])


class BluetoothRecord(unittest.TestCase):
    """The RG SP's wireless section's bluetooth block (chips/h700/chip.json device_defaults) as load_h700_bluetooth
    checks it."""

    def wireless(self, change=None):
        pins = h700.load_pins()
        w = h700.wireless_record(pins)
        w = copy.deepcopy(w)
        if change:
            change(w["record"]["bluetooth"])
        return w

    def test_the_record_loads(self):
        bt = bt_lib.load_record(self.wireless(), H700_FIRMWARE)
        self.assertEqual(bt["record"]["enable"], {"chip": "300b000.pinctrl", "offset": 211, "pin": "PG19", "low_ms": 1000})
        self.assertEqual(bt["record"]["radio_module"], "hci_uart")
        self.assertEqual(bt["firmware_files"], ["rtl_bt/rtl8821cs_fw.bin", "rtl_bt/rtl8821cs_config.bin"])
        pins = h700.load_pins()["bluetooth"]["modules"]
        self.assertEqual(sorted(pins), ["h1"], "h1's only")
        for build in ("h1",):
            self.assertEqual(sorted(pins[build]), sorted(BT_ORDER), build)

    def test_refusals(self):
        for change, pattern in (
                (lambda b: b["enable"].update(offset=210), r"PG19 is line 211"),
                (lambda b: b.update(radio_module="nope"), r"radio_module must be one of its modules"),
                (lambda b: b["modules"].append(dict(b["modules"][0])), r"each module once"),
                (lambda b: b.update(uart="ttyS1"), r"uart must be"),
                (lambda b: b["modules"][0].update(why="x"), r"bad module entry"),
                (lambda b: b.update(extra=1), r"unknown keys")):
            with self.assertRaisesRegex(v4.BuildError, pattern):
                bt_lib.load_record(self.wireless(change), H700_FIRMWARE)


class SplitPins(unittest.TestCase):
    """An H700 device's pins are its own part (manifest/<device>-image-inputs.json, named by its device.json) and the
    chip-wide part that part names (chips/h700/chip.json); load_pins merges them into the one shape the builder reads.
    A new device needs its folder and its part only: here a scratch device, rgfake, with one panel, a tree pinned under
    h1 and the real chip part. Its device.json holds its data (chip, name, memory, panels) on the chip's defaults; the
    part holds its pins."""
    PART = "manifest/rgfake-image-inputs.json"
    DATA = {"format": 2, "chip": "h700", "name": "RG Fake", "title": "RG FAKE",
            "pins": "manifest/rgfake-image-inputs.json", "memory": {"vdd_dram_mv": {"lpddr3": 1200, "lpddr4": 1100}},
            "display": {"backlight_fallback": 80, "width_px": 720, "height_px": 480,
                        "panels": [{"name": "v1", "table": "firmware/panels/acme,rgfake-panel.panel",
                                    "tree": "rgfake.dtb"}]}}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        for rel in ("chips/h700/chip.json", "chips/h700/loader/pins.json", "schema/device.schema.json",
                    "schema/chip.schema.json", "locks/chips/h700/chip.json", "locks/chips/h700/loader/pins.json"):
            os.makedirs(os.path.dirname(os.path.join(self.root, rel)), exist_ok=True)
            shutil.copy(os.path.join(ROOT, rel), os.path.join(self.root, rel))
        os.makedirs(os.path.join(self.root, os.path.dirname(self.PART)))
        dev = os.path.join(self.root, "devices", "rgfake")
        for rel, text in (("device.json", json.dumps(self.DATA)),
                          ("dts/sun50i-h700-pp-rgfake.dts",
                           '#include "sun50i-h700-anbernic-rg35xx-plus.dts"\n\n&panel {\n'
                           '\tcompatible = "acme,rgfake-panel", "panel-mipi-dpi-spi";\n};\n'),
                          ("firmware/panels/acme,rgfake-panel.panel", RG_SP_TABLE)):
            os.makedirs(os.path.dirname(os.path.join(dev, rel)), exist_ok=True)
            with open(os.path.join(dev, rel), "wb") as fh:
                fh.write(text if isinstance(text, bytes) else text.encode())
        self.part = {
            "comment": "The RG Fake's own part (a test).",
            "format": 1,
            "chip": "chips/h700/chip.json",
            "image_prefix": "rgfake",
            "device": {"path": "devices/rgfake", "overlay": "overlay", "files": []},
            "loader": {"built": {"comment": "The RG SP's loaders (a test).", "pins_file": "chips/h700/loader/pins.json",
                                 "default_dir": "work/loader-build/h700", "file_name": "u-boot-sunxi-with-spl.bin"}},
            "kernel": {"pins": {"comment": "Its tree under h1 (a test).", "h1/rgfake.dtb": "a" * 64},
                       "pairings": {"comment": "A test.",
                                    "kernels": {"h1/Image": {"device_trees": ["h1/rgfake.dtb"]}},
                                    "device_trees": {"h1/rgfake.dtb": {"kernels": ["h1/Image"]}}}},
        }
        self.write()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, part=None, rel=None):
        with open(os.path.join(self.root, rel or self.PART), "w") as fh:
            json.dump(self.part if part is None else part, fh, indent=1)

    def pins(self):
        with unittest.mock.patch.object(h700, "REPO_ROOT", self.root), unittest.mock.patch.object(h700, "MANIFEST", self.PART):
            return h700.load_pins()

    def device(self, pins, data=None):
        """The scratch device's record (load_device_record), its device.json data (or DATA) written first."""
        with open(os.path.join(self.root, "devices", "rgfake", "device.json"), "w") as fh:
            json.dump(self.DATA if data is None else data, fh)
        with unittest.mock.patch.object(h700, "REPO_ROOT", self.root), unittest.mock.patch.object(h700, "MANIFEST", self.PART):
            return h700.load_device_record(pins)

    def test_a_new_device_needs_its_folder_and_its_part(self):
        pins = self.pins()
        chip = locks.read(ROOT, "chips/h700/chip.json")
        device = self.device(pins)
        self.assertEqual((pins["device"]["path"], pins["image_prefix"], device["vdd_dram_by_type"]),
                         ("devices/rgfake", "rgfake", RAILS))
        for rel in ("h1/Image", "h1/Image.lz4", "h1/Image.gz"):     # the shared kernel, from the chip part
            self.assertEqual(pins["kernel"]["pins"][rel], chip["kernel"]["pins"][rel], rel)
        self.assertEqual(pins["kernel"]["pins"]["h1/rgfake.dtb"], "a" * 64)
        self.assertEqual(pins["kernel"]["uname_r"], {"h1/Image": "7.2.0-pp1-h1"})
        for key in ("busybox", "busybox_boot", "games_setup", "boot_control", "update", "fat_repair", "system",
                    "frontend_static"):
            self.assertEqual(pins[key], chip[key], key)
        self.assertEqual(sorted(pins["games"]["modules"]), ["h1"])
        self.assertEqual(pins["entry_args"], chip["entry_args"])
        self.assertEqual(pins["loader"]["first_sector"], 16)
        self.assertEqual(pins["loader"]["built"]["pins_file"], "chips/h700/loader/pins.json")
        self.assertTrue(pins["kernel"]["pins"]["comment"].endswith(" Its tree under h1 (a test)."), "texts joined")
        h700.check_pairings_record(pins)
        with unittest.mock.patch.object(h700, "REPO_ROOT", self.root), unittest.mock.patch.object(h700, "MANIFEST", self.PART):
            self.assertEqual(h700.check_panels(pins, device), {"v1": "rgfake.dtb"})
        # tools/build_image.py chooses it by its device.json, as a real device.
        import build_image
        saved = h700.MANIFEST
        try:
            with unittest.mock.patch.object(build_image, "DEVICES_DIR", os.path.join(self.root, "devices")), \
                    unittest.mock.patch.object(h700, "REPO_ROOT", self.root):
                module = build_image.select("rgfake")
                self.assertIs(module, h700)
                self.assertEqual(module.MANIFEST, self.PART)
        finally:
            h700.MANIFEST = saved
        # What a new device's part is, beside its loader pins file: a few dozen lines.
        with open(os.path.join(self.root, self.PART)) as fh:
            self.assertLess(len(fh.read().splitlines()), 70)

    def test_the_real_parts(self):
        for device, panels in (("rg-sp", {"sp-v2": "rg-sp-hdmi-wifi-gpu.dtb"}),
                               ("rg34xx", {"old": "rg34xx-hdmi-wifi-gpu.dtb", "boe": "rg34xx-boe-hdmi-wifi-gpu.dtb"})):
            with open(os.path.join(ROOT, "devices", device, "device.json")) as fh:
                rel = json.load(fh)["pins"]
            self.assertEqual(rel, f"manifest/{device}-image-inputs.json")
            with unittest.mock.patch.object(h700, "MANIFEST", rel):
                pins = h700.load_pins()
                record = h700.load_device_record(pins)
                self.assertEqual(record["vdd_dram_by_type"], RAILS, device)
                self.assertEqual(h700.check_panels(pins, record), panels, device)
            self.assertEqual(pins["chip"], "chips/h700/chip.json")
            # The default's tree is a panel's (the RG34XX's boe tree: pinned, no default, no candidate).
            with open(os.path.join(ROOT, "devices", device, "default.json")) as fh:
                spec = json.load(fh)
            self.assertIn(os.path.basename(spec["default"]["device_tree"]["file"]), panels.values(), device)
            self.assertIsNone(spec["candidate"], device)

    def test_the_panel_words(self):
        """A quarter-turned panel's rotation reaches the command line beside its size; no other model gets the word."""
        rotated = {}
        for name in sorted(os.listdir(os.path.join(ROOT, "devices"))):
            if not os.path.isdir(os.path.join(ROOT, "devices", name)):
                continue
            with open(os.path.join(ROOT, "devices", name, "device.json")) as fh:
                data = json.load(fh)
            if data["chip"] != "h700":
                continue
            with unittest.mock.patch.object(h700, "MANIFEST", data["pins"]):
                pins = h700.load_pins()
                record = h700.load_device_record(pins)
            record["rotation"] = h700.panel_rotation(pins, record)
            size, *more = h700.screen_words(record)
            self.assertEqual(size, f"pp_screen={data['display']['width_px']}x{data['display']['height_px']}")
            if more:
                rotated[name] = more
        self.assertEqual(rotated, {"rg28xx": ["pp_rotate=270"]})

    def test_the_rotation_of_a_models_panels(self):
        pins = self.pins()
        folder = os.path.join(self.root, "devices", "rgfake", "firmware", "panels")
        for rotations, want in (((0,), 0), ((90,), 90), ((180,), 0), ((270,), 270), ((270, 270), 270), ((270, 90), 0),
                                ((270, 0), 0)):
            panels = []
            for i, rotation in enumerate(rotations):
                desc = dict(make_panel_h700.show(RG_SP_TABLE), rotation=rotation, file=f"{i}.panel")
                with open(os.path.join(folder, desc["file"]), "wb") as fh:
                    fh.write(make_panel_h700.panel_bytes(desc))
                panels.append({"table": f"firmware/panels/{i}.panel"})
            with self.subTest(rotations=rotations), unittest.mock.patch.object(h700, "REPO_ROOT", self.root):
                self.assertEqual(h700.panel_rotation(pins, {"panels": panels}), want)

    def test_merge_refusals(self):
        chip = locks.read(ROOT, "chips/h700/chip.json")
        cases = (
            (lambda p: p["kernel"]["pins"].update({"h1/Image": "b" * 64}), r"kernel\.pins\.h1/Image is in both"),
            (lambda p: p.update(busybox={}), r"busybox: not a key of a device part"),
            (lambda p: p.update(entry_args=[dict(chip["entry_args"][0])]), r"entry_args: a word in both parts"),
            (lambda p: p.update(memory_type="lpddr3"), r"memory_type: not a key of a device part"),
            (lambda p: p.update(panels=[]), r"panels: not a key of a device part"),
            (lambda p: p.update(chip=self.PART), r"chip must name the chip-wide pins file"),
            (lambda p: p.update(chip="chip.json"), r"chip must name the chip-wide pins file"),
            (lambda p: p.pop("image_prefix"), r"a device part has its own image_prefix"),
            (lambda p: p["loader"].update(first_sector=16), r"loader holds built"),
            (lambda p: p.update(format=2), r"format 2 is not one this builder knows"),
        )
        for change, pattern in cases:
            with self.subTest(pattern=pattern):
                part = copy.deepcopy(self.part)
                change(part)
                self.write(part)
                with self.assertRaisesRegex(v4.BuildError, pattern):
                    self.pins()
        self.write()
        with open(os.path.join(ROOT, "chips", "h700", "chip.json")) as fh:  # the file itself (its lock is beside)
            bad = dict(json.load(fh), device={"path": "devices/rgfake"})
        self.write(bad, "chips/h700/chip.json")
        with self.assertRaisesRegex(v4.BuildError, r"a chip part names no chip and no device"):
            self.pins()

    def test_panel_and_memory_refusals(self):
        pins = self.pins()
        # The data's form (device.schema.json), then the builder's checks of it.
        for change, pattern in (
                (lambda d: d["memory"]["vdd_dram_mv"].update(ddr5=1500), r"memory\.vdd_dram_mv: ddr5 is not a key of this object"),
                (lambda d: d["memory"]["vdd_dram_mv"].pop("lpddr4"), r"memory\.vdd_dram_mv: lpddr4 is missing"),
                (lambda d: d.pop("memory"), r"memory\.vdd_dram_mv must give each memory type \(lpddr3, lpddr4\) its "
                                            r"own rail value in mV"),
                (lambda d: d["memory"]["vdd_dram_mv"].update(lpddr4=1200), r"memory\.vdd_dram_mv must give each"),
                (lambda d: d["display"].update(panels=[]), r"display\.panels: 0 items, out of range"),
                (lambda d: d["display"]["panels"][0].update(table="panels/acme,rgfake-panel.panel"),
                 r"display\.panels\[0\]\.table: .* does not match"),
                (lambda d: d["display"]["panels"][0].update(tree="h1/rgfake.dtb"), r"display\.panels\[0\]\.tree: .* does not match"),
                (lambda d: d["display"].pop("width_px"), r"display: width_px is missing")):
            with self.subTest(pattern=pattern):
                data = copy.deepcopy(self.DATA)
                change(data)
                with self.assertRaisesRegex(v4.BuildError, pattern):
                    self.device(pins, data)
        twice = copy.deepcopy(self.DATA)
        twice["display"]["panels"].append(dict(twice["display"]["panels"][0], name="v2"))
        device = self.device(pins, twice)
        with unittest.mock.patch.object(h700, "REPO_ROOT", self.root), \
                self.assertRaisesRegex(v4.BuildError, r"display\.panels: a table given twice"):
            h700.check_panels(pins, device)
        device = self.device(pins)
        dev = os.path.join(self.root, "devices", "rgfake")
        dts = os.path.join(dev, "dts", "sun50i-h700-pp-rgfake.dts")
        with open(dts) as fh:
            text = fh.read()

        def refused(pattern, p=pins):
            with unittest.mock.patch.object(h700, "REPO_ROOT", self.root), \
                    unittest.mock.patch.object(h700, "MANIFEST", self.PART), \
                    self.assertRaisesRegex(v4.BuildError, pattern):
                h700.check_panels(p, device)

        os.rename(os.path.join(dev, "firmware", "panels", "acme,rgfake-panel.panel"), os.path.join(dev, "x"))
        refused(r"v1: devices/rgfake/firmware/panels/acme,rgfake-panel\.panel is missing")
        os.rename(os.path.join(dev, "x"), os.path.join(dev, "firmware", "panels", "acme,rgfake-panel.panel"))
        with open(dts, "w") as fh:
            fh.write(text.replace("acme,rgfake-panel", "acme,other-panel"))
        refused(r"v1: devices/rgfake/dts/sun50i-h700-pp-rgfake\.dts does not name the panel acme,rgfake-panel")
        with open(dts, "w") as fh:
            fh.write(text)
        with open(os.path.join(dev, "dts", "sun50i-h700-pp-rgfake-boe.dts"), "w") as fh:
            fh.write(text)
        refused(r"the trees rgfake\.dtb, but devices/rgfake/dts/ builds rgfake-boe\.dtb, rgfake\.dtb: one panel per tree")
        os.remove(os.path.join(dev, "dts", "sun50i-h700-pp-rgfake-boe.dts"))
        # The table's timing (its preferred one) against display.width_px and height_px.
        small = copy.deepcopy(self.DATA)
        small["display"].update(width_px=640, height_px=480)
        small_device = self.device(pins, small)
        with unittest.mock.patch.object(h700, "REPO_ROOT", self.root), \
                unittest.mock.patch.object(h700, "MANIFEST", self.PART), \
                self.assertRaisesRegex(v4.BuildError, r"v1: its table's timing is 720x480, but the device's "
                                                      r"display\.width_px and height_px are 640x480"):
            h700.check_panels(pins, small_device)
        device = self.device(pins)
        unpinned = copy.deepcopy(pins)
        del unpinned["kernel"]["pins"]["h1/rgfake.dtb"]
        refused(r"v1: rgfake\.dtb is pinned under no kernel", unpinned)
        os.remove(dts)
        refused(r"its tree's source devices/rgfake/dts/sun50i-h700-pp-rgfake\.dts is missing")


# Ports (frontend.json "ports": true; image/root.py and image/ports.py): stand-ins for the
# Ports library tree (bash, libtinfo, python3.13 with one compiled module and one .py), the build tree (the
# four SDL libraries, a .pyc) and loop/squashfs in the kernel's modules.tgz.

PORTS_MODS = {"kernel/drivers/block/loop.ko": [], "kernel/lib/xxhash.ko": [],
              "kernel/fs/squashfs/squashfs.ko": ["kernel/lib/xxhash.ko"]}
DYNLOAD = "usr/lib/python3.13/lib-dynload/_ctypes.cpython-313-aarch64-linux-gnu.so"


def stand_in_ports_libs() -> dict:
    return {
        "usr/bin/bash": elf_so(None, needed=["libtinfo.so.6", "libc.so.6"], interp=INTERP, e_type=2,
                               needs=[("puts", "libc.so.6", "GLIBC_2.17", False), ("tgetent", "libtinfo.so.6", None, False)]),
        f"{LIBDIR}/libtinfo.so.6.5": elf_so("libtinfo.so.6", needed=["libc.so.6"], defines=[("tgetent", None)]),
        f"{LIBDIR}/libtinfo.so.6": ("link", "libtinfo.so.6.5"),
        "usr/bin/python3.13": elf_so(None, needed=["libc.so.6"], interp=INTERP, e_type=2, defines=[("PyLong_FromLong", None)],
                                     needs=[("puts", "libc.so.6", "GLIBC_2.17", False)]),
        DYNLOAD: elf_so("_ctypes.cpython-313-aarch64-linux-gnu.so", needed=["libc.so.6"],
                        needs=[("PyLong_FromLong", None, None, False)]),
        "usr/lib/python3.13/os.py": b"# stand-in\n",
        "usr/bin/pgrep": elf_so(None, needed=["libc.so.6"], interp=INTERP, e_type=2,
                                needs=[("puts", "libc.so.6", "GLIBC_2.17", False)]),
        "usr/bin/pkill": ("link", "pgrep"),
        "usr/bin/taskset": elf_so(None, needed=["libc.so.6"], interp=INTERP, e_type=2,
                                  needs=[("puts", "libc.so.6", "GLIBC_2.17", False)]),
        "usr/bin/curl": elf_so(None, needed=["libcurl.so.4", "libc.so.6"], interp=INTERP, e_type=2,
                               needs=[("puts", "libc.so.6", "GLIBC_2.17", False),
                                      ("curl_easy_init", "libcurl.so.4", None, False)]),
        f"{LIBDIR}/libcurl.so.4.8.0": elf_so("libcurl.so.4", needed=["libc.so.6"], defines=[("curl_easy_init", None)]),
        f"{LIBDIR}/libcurl.so.4": ("link", "libcurl.so.4.8.0"),
        "usr/bin/openssl": elf_so(None, needed=["libssl.so.3", "libc.so.6"], interp=INTERP, e_type=2,
                                  needs=[("puts", "libc.so.6", "GLIBC_2.17", False),
                                         ("SSL_connect", "libssl.so.3", None, False)]),
        f"{LIBDIR}/libssl.so.3": elf_so("libssl.so.3", needed=["libc.so.6"], defines=[("SSL_connect", None)]),
        "usr/bin/dbus-run-session": elf_so(None, needed=["libc.so.6"], interp=INTERP, e_type=2,
                                           needs=[("puts", "libc.so.6", "GLIBC_2.17", False)]),
        "usr/share/dbus-1/session.conf": b"<busconfig><type>session</type></busconfig>\n",
        # What the Ports links lead to (PORTS_LIB_LINKS; libEGL.so.1 is the games stand-in's).
        f"{LIBDIR}/libopenal.so.1": elf_so("libopenal.so.1", needed=["libc.so.6"]),
        f"{LIBDIR}/libGLESv2.so.2": elf_so("libGLESv2.so.2", needed=["libc.so.6"]),
        f"{LIBDIR}/libGLESv1_CM.so.1": elf_so("libGLESv1_CM.so.1", needed=["libc.so.6"]),
    }


def stand_in_ports_build() -> dict:
    tree = {"usr/lib/python3.13/__pycache__/os.cpython-313.pyc": b"pyc"}
    for lib in ("SDL2-2.0", "SDL2_image-2.0", "SDL2_ttf-2.0", "SDL2_mixer-2.0"):
        tree[f"{LIBDIR}/lib{lib}.so.0.1.0"] = elf_so(f"lib{lib}.so.0", needed=["libc.so.6"], defines=[(lib.replace("-", "_"), None)])
        tree[f"{LIBDIR}/lib{lib}.so.0"] = ("link", f"lib{lib}.so.0.1.0")
    tree[f"{LIBDIR}/ports/libudev.so.1"] = elf_so("libudev.so.1", needed=["libc.so.6"], versions=["LIBUDEV_183"],
                                                  defines=[("udev_new", "LIBUDEV_183")])
    return tree


class PortsInputs(GamesInputs):
    """GamesInputs with the Ports trees, their manifests, loop and squashfs in modules.tgz, and a frontend asking
    for Ports."""

    def __init__(self, inputs: Inputs, tmp: str) -> None:
        super().__init__(inputs, tmp)
        shas = modules_tgz(os.path.join(inputs.kdir, "games", "modules.tgz"), mods=dict(MODS, **PORTS_MODS))
        self.module_shas = {r: s for r, s in shas.items() if r in MODS}
        self.ports_module_shas = {r: s for r, s in shas.items() if r in PORTS_MODS}
        self.ports_libs_dir = os.path.join(tmp, "ports-libs-root")
        self.ports_libs_tree = stand_in_ports_libs()
        write_tree(self.ports_libs_dir, self.ports_libs_tree)
        self.ports_libs_manifest = os.path.join(tmp, "ports-libs.json")
        with open(self.ports_libs_manifest, "w") as fh:
            m = libs_manifest(dict(self.ports_libs_tree, **{"lib/ld-linux-aarch64.so.1": ("link", "x")}),
                              {"usr/bin/bash": "0o755", "usr/bin/python3.13": "0o755", "usr/bin/pgrep": "0o755",
                               "usr/bin/taskset": "0o755", "usr/bin/curl": "0o755",
                               "usr/bin/openssl": "0o755", "usr/bin/dbus-run-session": "0o755"})
            m.pop("added_links")
            json.dump(m, fh)
        self.ports_build_dir = os.path.join(tmp, "ports-build")
        self.ports_build_tree = stand_in_ports_build()
        write_tree(self.ports_build_dir, self.ports_build_tree)
        self.ports_build_manifest = os.path.join(tmp, "ports-build.json")
        with open(self.ports_build_manifest, "w") as fh:
            json.dump(mesa_manifest(self.ports_build_tree), fh)
        self.frontend = os.path.join(tmp, "frontend-ports")
        fake_frontend(self.frontend, static_elf())
        spec_path = os.path.join(self.frontend, "frontend.json")
        with open(spec_path) as fh:
            spec = json.load(fh)
        spec["ports"] = True
        with open(spec_path, "w") as fh:
            json.dump(spec, fh)

    def ports_pins(self, **change) -> dict:
        pins = {"libs": {"manifest": self.ports_libs_manifest, "default_dir": self.ports_libs_dir},
                "build": {"manifest": self.ports_build_manifest, "default_dir": self.ports_build_dir},
                "modules": {"games": dict(self.ports_module_shas)}}
        pins.update(change)
        return pins

    def build(self, out, work, ports_pins=None, **kw):
        kw.setdefault("frontend_dir", self.frontend)
        with unittest.mock.patch.object(ports_lib, "load_ports_pins", return_value=ports_pins or self.ports_pins()):
            return super().build(out, work, **kw)


class PortsImage(unittest.TestCase):
    """A games build with Ports: the Ports trees, links, os-release and modules staged; the libraries resolved
    (a Python module against python3.13's own symbols); nothing of it without "ports"; the refusals."""
    n = 0

    @classmethod
    def setUpClass(cls):
        need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = Inputs(cls.tmpdir.name)
        cls.ports = PortsInputs(cls.inputs, cls.tmpdir.name)
        cls.out = os.path.join(cls.tmpdir.name, "out")
        cls.manifest = cls.ports.build(cls.out, os.path.join(cls.tmpdir.name, "work"))
        cls.img = read_image(os.path.join(cls.out, cls.manifest["image"]))

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def node(self, path):
        fs = self.img["fs"]
        ino = self.img["tree"][path]
        return fs.inode(ino), fs.read(ino)

    def link(self, path):
        info, data = self.node(path)
        self.assertTrue(stat.S_ISLNK(info["mode"]), path)
        return data.decode()

    def refused(self, pattern, **kw):
        type(self).n += 1
        out = os.path.join(self.tmpdir.name, f"never-{self.n}")
        with self.assertRaisesRegex(v4.BuildError, pattern):
            self.ports.build(out, os.path.join(self.tmpdir.name, "work-r"), **kw)
        self.assertFalse(os.path.exists(out) and os.listdir(out), "nothing written")

    def test_trees_links_and_os_release(self):
        for tree in (self.ports.ports_libs_tree, self.ports.ports_build_tree):
            for rel, item in tree.items():
                if isinstance(item, tuple):
                    self.assertEqual(self.link("/" + rel), item[1], rel)
                else:
                    self.assertEqual(self.node("/" + rel)[1], item, rel)
        self.assertEqual(stat.S_IMODE(self.node("/usr/bin/bash")[0]["mode"]), 0o755)
        self.assertEqual(self.link("/bin/bash"), "/usr/bin/bash")
        self.assertEqual(self.link("/usr/bin/python3"), "python3.13")
        self.assertEqual(self.link("/roms"), "/mnt/games/Roms")
        for lib in ("libSDL2-2.0.so.0", "libSDL2_image-2.0.so.0", "libSDL2_ttf-2.0.so.0", "libSDL2_mixer-2.0.so.0"):
            self.assertEqual(self.link("/usr/lib/" + lib), "aarch64-linux-gnu/" + lib)
        # The unversioned names ports open, and glibc where PortMaster's device_info looks for it.
        for rel, target in ports_lib.PORTS_LIB_LINKS.items():
            self.assertEqual(self.link("/" + rel), target, rel)
        # SoLoud (Apotris's sound) opens SDL2 as libSDL2.so: without it Apotris crashes on a game's start.
        self.assertEqual(self.link("/usr/lib/aarch64-linux-gnu/libSDL2.so"), "libSDL2-2.0.so.0")
        self.assertEqual(self.link("/usr/lib/libc.so.6"), "aarch64-linux-gnu/libc.so.6")
        self.assertEqual(self.node("/etc/os-release")[1], b'NAME="PaperPlane"\nID=paperplane\nPRETTY_NAME="PaperPlane"\n')
        for name in ("awk", "sed", "env", "tee", "unzip"):
            self.assertEqual(self.link("/usr/bin/" + name), "/bin/busybox", name)
        for name in ("reboot", "poweroff", "init", "grep"):  # system tools never; /bin's own stay /bin's
            self.assertNotIn("/usr/bin/" + name, self.img["tree"], name)
        self.assertNotIn("/usr/lib/ssl/cert.pem", self.img["tree"], "the TLS roots' link only with Wi-Fi")
        p = self.manifest["ports"]
        self.assertEqual(p["staged"]["links"]["/bin/bash"]["from"], "links")
        self.assertEqual(p["staged"]["files"]["/etc/os-release"]["from"], "os-release")
        self.assertEqual(self.node("/" + ports_lib.PORTS_FONTS_CONF)[1].decode(), ports_lib.PORTS_FONTS_XML)
        # The device's gamepad for SDL (image/ports.py gamepad_line).
        self.assertEqual(self.node("/" + ports_lib.GAMEPAD_DB)[1].decode(), ports_lib.gamepad_line(
            common.device_data(ROOT, "rg-sp")["data"]["input"], "rg-sp"))
        self.assertEqual(p["staged"]["files"]["/" + ports_lib.GAMEPAD_DB]["from"], "gamepad")

    def test_libraries_resolve_with_python_first(self):
        libs = self.manifest["root"]["libraries"]["consumers"]
        self.assertEqual(libs["/usr/bin/bash"]["libraries"]["libtinfo.so.6"], f"/{LIBDIR}/libtinfo.so.6.5")
        self.assertEqual(libs["/" + DYNLOAD]["scope"][0], "/usr/bin/python3.13")
        self.assertIn("/usr/bin/pgrep", libs, "pgrep is checked as a consumer")
        self.assertIn("/usr/bin/taskset", libs, "taskset is checked as a consumer")
        self.assertIn("/usr/bin/dbus-run-session", libs, "dbus-run-session is checked as a consumer")
        self.assertEqual(libs["/usr/bin/curl"]["libraries"]["libcurl.so.4"], f"/{LIBDIR}/libcurl.so.4.8.0",
                         "curl is checked as a consumer")
        self.assertIn("libssl.so.3", libs["/usr/bin/openssl"]["libraries"], "openssl is checked as a consumer")

    def test_ports_only_libudev(self):
        # libudev-zero's libudev.so.1 is staged in the Ports-only folder and loads there; that folder is not on the
        # loader's default path, so libudev.so.1 found the default way (bluetoothd's) is never this one.
        only = "/" + ports_lib.PORTS_ONLY_LIB_DIR + "/libudev.so.1"
        self.assertEqual(self.manifest["ports"]["staged"]["files"][only]["from"], "build")
        self.assertIn(only, self.manifest["root"]["libraries"]["consumers"])
        self.assertNotIn(ports_lib.PORTS_ONLY_LIB_DIR, games_lib.GAMES_SEARCH_PATH)
        self.assertEqual(ports_lib.PORTS_ONLY_LIB_DIR, LIBDIR + "/ports")  # the menu's ports.c names this folder

    def test_modules(self):
        base = f"/lib/modules/{GAMES_UNAME}/"
        mods = sorted(p[len(base):] for p in self.img["tree"] if p.startswith(base) and p.endswith(".ko"))
        self.assertEqual(mods, sorted(list(MODS) + list(PORTS_MODS)))
        sets = self.manifest["root"]["module_trees"][GAMES_UNAME]["sets"]
        self.assertEqual(sets["ports"]["load"], ["loop", "squashfs", "xxhash"])
        self.assertEqual(self.node("/etc/paperplane-modules")[1], b"", "nothing loads before the menu")

    def test_without_ports_nothing_of_it(self):
        out = os.path.join(self.tmpdir.name, "out-noports")
        manifest = GamesInputs.build(self.ports, out, os.path.join(self.tmpdir.name, "work-np"))
        self.assertIsNone(manifest["ports"])
        tree = read_image(os.path.join(out, manifest["image"]))["tree"]
        for path in ("/usr/bin/bash", "/bin/bash", "/roms", "/etc/os-release", "/usr/bin/awk", "/" + ports_lib.GAMEPAD_DB,
                     "/" + ports_lib.PORTS_FONTS_CONF,
                     f"/lib/modules/{GAMES_UNAME}/kernel/drivers/block/loop.ko"):
            self.assertNotIn(path, tree)

    def test_refusals(self):
        self.refused(r"Ports need games on", libs_dir=None, mesa_dir=None)
        broken = dict(self.ports.ports_pins())
        broken["modules"] = {"other": dict(self.ports.ports_module_shas)}
        self.refused(r"has no Ports module set", ports_pins=broken)
        narrow = self.ports.ports_pins(modules={"games": {"kernel/fs/squashfs/squashfs.ko":
                                                           self.ports.ports_module_shas["kernel/fs/squashfs/squashfs.ko"]}})
        self.refused(r"the Ports modules need .*xxhash", ports_pins=narrow)
        extra = os.path.join(self.tmpdir.name, "ports-extra")
        shutil.copytree(self.ports.ports_build_dir, extra, symlinks=True)
        with open(os.path.join(extra, "usr", "lib", "python3.13", "x.py"), "w") as fh:
            fh.write("#")
        self.refused(r"ports build: usr/lib/python3\.13/x\.py is not in", ports_build_dir=extra)
        no_udev = os.path.join(self.tmpdir.name, "ports-no-udev")
        shutil.copytree(self.ports.ports_build_dir, no_udev, symlinks=True)
        os.unlink(os.path.join(no_udev, *ports_lib.PORTS_ONLY_LIB_DIR.split("/"), "libudev.so.1"))
        tree = {k: v for k, v in self.ports.ports_build_tree.items() if not k.endswith("/ports/libudev.so.1")}
        manifest = os.path.join(self.tmpdir.name, "ports-no-udev.json")
        with open(manifest, "w") as fh:
            json.dump(mesa_manifest(tree), fh)
        self.refused(r"ports build: usr/lib/aarch64-linux-gnu/ports/libudev\.so\.1 is missing",
                     ports_pins=self.ports.ports_pins(build={"manifest": manifest, "default_dir": no_udev}))
        missing_sym = os.path.join(self.tmpdir.name, "ports-sym")
        shutil.copytree(self.ports.ports_libs_dir, missing_sym, symlinks=True)
        blob = elf_so("_ctypes.cpython-313-aarch64-linux-gnu.so", needed=["libc.so.6"], needs=[("PyNone", None, None, False)])
        with open(os.path.join(missing_sym, *DYNLOAD.split("/")), "wb") as fh:
            fh.write(blob)
        tree = dict(self.ports.ports_libs_tree, **{DYNLOAD: blob})
        manifest = os.path.join(self.tmpdir.name, "ports-sym.json")
        with open(manifest, "w") as fh:
            m = libs_manifest(dict(tree, **{"lib/ld-linux-aarch64.so.1": ("link", "x")}),
                              {"usr/bin/bash": "0o755", "usr/bin/python3.13": "0o755", "usr/bin/pgrep": "0o755",
                               "usr/bin/taskset": "0o755", "usr/bin/curl": "0o755",
                               "usr/bin/openssl": "0o755", "usr/bin/dbus-run-session": "0o755"})
            m.pop("added_links")
            json.dump(m, fh)
        self.refused(r"symbols not defined in its libraries: PyNone",
                     ports_pins=self.ports.ports_pins(libs={"manifest": manifest, "default_dir": missing_sym}))


if __name__ == "__main__":
    unittest.main()
