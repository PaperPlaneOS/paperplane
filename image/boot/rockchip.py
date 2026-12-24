#!/usr/bin/env python3
"""The RK3326 boot module (family rk3326-extlinux): the loader range and BOOT of the device's image, Linux 7.2 started
by mainline U-Boot through extlinux. Run through tools/build_image.py --device NAME.

These are the chip's own steps of image/pipeline.py; the root is image/root.py's. The loader range holds the rkbin DDR
blob and miniloader (idbloader), U-Boot proper in its slot and the BL31-only trust image. U-Boot's built-in boot
command (chips/rk3326/loader-mainline/paperplane.env) reads the SD tuning cache from BOOT, then boots the system
partition the card's boot control record names (ppslot): its /boot/extlinux/extlinux.conf (the LZ4 uImage through
bootm), then /boot/extlinux/fallback.conf (the raw Image through booti); after a trial start that returned, the good
slot's two files; last, BOOT's extlinux/extlinux.conf and extlinux/fallback.conf.

bootm resets the board, with no fallback, on a payload that fails to decode or is too large, so the builder checks
that the U-Boot build boots the LZ4 uImage (check_lz4_support), that the uImage decodes to the kernel with room below
its load address (check_lz4_uimage), that the slot's boot command reads the files written here at the addresses
checked here (check_boot_command, check_memory), and that the slot holds the chosen U-Boot (check_uboot_slot).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.dont_write_bytecode = True
from image import common  # noqa: E402
from image import devicedata  # noqa: E402  (the device data: chip defaults and device.json)
from image.common import (  # noqa: E402
    SECTOR, UIMAGE_NAME, BuildError, sha256_bytes, sha256_file, find_tool, parse_address,
    check_lz4_frame, build_lz4_host_decoder, host_decode_lz4, fdt_nodes, fdt_cells, tool_version,
    SCREEN_WORD, check_display_size_record,
)
from image import pipeline  # noqa: E402  (the build's one sequence)
from image import release as release_lib  # noqa: E402  (BOOT's card.txt)
from image import testkit  # noqa: E402  (the test kits: test words, test files on BOOT)
from image import wireless as wireless_lib  # noqa: E402  (WIRELESS_KEY, PAGE_SIZE_SYMBOLS)
import rk_trustimage  # noqa: E402  (tools/rk_trustimage.py on the path common.py sets: the trust image, as data)

# tools/rk_trustimage.py: the trust image is read as data for the manifest and its check.
CODE_EXTRA = ("tools/rk_trustimage.py",)

LAYOUT = common.LAYOUT
LOADER_FIRST_SECTOR = 64
LOADER_END_SECTOR = 32768  # exclusive
BOOT_README_NAME = "README.txt"
BOOT_README = """PaperPlane

Put this card in the device and turn it on before adding games.
The first start prepares the GAMES drive, which then shows up here.
"""
KERNEL_NAME = "Image"
DTB_FILE_NAME = re.compile(r"[A-Za-z0-9._-]+\.dtb")
# Linux 7.2's device tree on BOOT: rk3326-pp-<the build's file stem>.dtb.
KERNEL_TREE_NAME = "rk3326-pp-{stem}.dtb"
DEFAULT_NAME = "default.json"
DEFAULT_PARTS = ("loader", "kernel", "device_tree")
# SD tuning cache (kernel patch 1010). The device writes the kernel's 24-byte record to BOOT as SDTUNE_NAME after the
# first frame. U-Boot's boot command zeroes SDTUNE_BYTES at SDTUNE_ADDR, loads the file there and reads it with setexpr
# as three 64-bit words into pp_sdtune (hex digits only, so no file content can add other words); extlinux.conf's
# APPEND passes it to the kernel (EXTLINUX_SDTUNE). A missing file leaves pp_sdtune empty. The cache is off for a
# card whose extlinux files have no EXTLINUX_SDTUNE (build's sdtune False, or the word deleted by hand on BOOT).
SDTUNE_NAME = "sdtune.bin"
SDTUNE_TEMP_NAME = "sdtune.tmp"
SDTUNE_ADDR = 0x01100000
SDTUNE_BYTES = 24
# Boot options (load_boot_record): the boot section of the device's data (chips/rk3326/chip.json device_defaults with
# devices/<name>/device.json; image/devicedata.py).
BOOT_RECORD_KEY = "boot"
# The kernel on BOOT: the LZ4 uImage, which extlinux.conf boots, beside the raw Image of the fallback.
KERNEL_FORMATS = ("lz4",)
SOAK_STATES = ("pending", "passed")
# The trust image (the loader piece at TRUST_SECTOR): rkbin's BL31 only, no BL32 (OP-TEE); trust_report checks it.
TRUST_SECTOR = 24576
# A U-Boot variant (chips/rk3326/chip.json u_boot.variants) is a build of tools/build_loader_rk3326.sh (mainline U-Boot
# proper), named by its build's pins file (pins_file, its loader's outputs) and default_dir
# (work/loader-build/rk3326/<loader>/): uboot.img goes in the slot (the loader piece UBOOT_SLOT_PIECE), .config is read
# for the facts the boot needs, u-boot.dtb for its memory reservations. The device data names its variant
# (boot.u_boot.variant); a test kit may name another (testkit.kit_u_boot_variant). The images of two variants differ
# in the U-Boot slot only.
UBOOT_SLOT_PIECE = "u_boot_slot"
VARIANT_TRUST = "bl31"
# The built-in boot command: BOOT_VAR's value in the slot's default environment.
BOOT_VAR = b"pp_boot="
# The slot holds four identical copies of 1 MiB (tools/rk_loaderimage.py); the environment is read from the first.
UBOOT_SLOT_COPY_BYTES = 1024 * 1024
SLOT_FILE = "uboot.img"
CONFIG_FILE = ".config"
UBOOT_DTB_FILE = "u-boot.dtb"
EXTLINUX_DIR = "extlinux"
EXTLINUX_NAME = "extlinux/extlinux.conf"
EXTLINUX_FALLBACK_NAME = "extlinux/fallback.conf"
EXTLINUX_LABEL = "paperplane"
# The system partition's extlinux files (in its /boot), which the boot command reads from the partition the card's boot
# control record names (ppslot select sets pp_slot, 2 or 4; packages/ppbootctl/ppbc.h): BOOT_SYSBOOTS in this order,
# the two of the chosen slot, the two of the good slot after a trial start that returned (ppslot other), then BOOT's.
SYSTEM_BOOT_DIR = common.SYSTEM_BOOT_DIR
SYSTEM_EXTLINUX_NAME = f"{SYSTEM_BOOT_DIR}/{EXTLINUX_NAME}"
SYSTEM_EXTLINUX_FALLBACK_NAME = f"{SYSTEM_BOOT_DIR}/{EXTLINUX_FALLBACK_NAME}"
BOOT_CONTROL_SELECT = "ppslot select mmc 0"
BOOT_CONTROL_OTHER = "ppslot other"
BOOT_SYSBOOTS = (("${pp_slot}", f"/{SYSTEM_EXTLINUX_NAME}"), ("${pp_slot}", f"/{SYSTEM_EXTLINUX_FALLBACK_NAME}"),
                 ("${pp_slot}", f"/{SYSTEM_EXTLINUX_NAME}"), ("${pp_slot}", f"/{SYSTEM_EXTLINUX_FALLBACK_NAME}"),
                 ("1", f"/{EXTLINUX_NAME}"), ("1", f"/{EXTLINUX_FALLBACK_NAME}"))
# The SD tuning cache's word as the boot command leaves it (pp_sdtune=<three hex words>, or nothing without
# sdtune.bin); U-Boot expands it in APPEND (boot/pxe_utils.c, cli_simple_process_macros). The only "$" an APPEND has.
EXTLINUX_SDTUNE = "${pp_sdtune}"
# U-Boot copies APPEND into a CONFIG_SYS_CBSIZE buffer (1024) with its NUL, before and after the expansion.
EXTLINUX_APPEND_MAX = 1023 - 64
# Memory no load address of the boot may touch: BL31 (the first 2 MiB).
FORBIDDEN = ((0x00000000, 0x00200000, "BL31"),)
# Its DRAM: 1 GiB on both devices.
DRAM_END = 0x40000000
# The load addresses in the environment, each with the room it is given: a file's own size where the builder knows it
# (the kernel tree, extlinux.conf, the uImage, the raw Image), else the room listed here (for what this boot never
# loads: the PXE file, overlays, a ramdisk), and kernel_comp_size for kernel_comp_addr_r.
ADDRESS_VARS = ("scriptaddr", "pxefile_addr_r", "fdt_addr_r", "fdtoverlay_addr_r", "kernel_addr_r",
                "ramdisk_addr_r", "kernel_comp_addr_r", "kernel_comp_size")
UNUSED_ROOM = {"pxefile_addr_r": 0x10000, "fdtoverlay_addr_r": 0x10000, "ramdisk_addr_r": 0x2000000}
# The SD power cut before a warm reboot (boot.reboot_sd_powercut; check_sd_powercut_record).
# A device without the field gets no SD_POWERCUT_CONF, and shutdown.sh reboots as before.
SD_POWERCUT_KEY = "reboot_sd_powercut"
SD_POWERCUT_FIELDS = {"host", "second_host", "driver", "cut_ms", "regulator"}
SD_POWERCUT_CONF = "etc/paperplane-sd-powercut"
SD_POWERCUT_MS = (1, 5000)
SD_HOST_NAME = re.compile(r"[0-9a-f]{1,16}\.[a-z][a-z0-9_-]{0,31}")
SD_DRIVER_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
# The card's regulator by its regulator-name (V4 vcc_sd): only named in the record and the kernel log.
SD_REGULATOR_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
# Legacy uImage header (include/image.h in u-boot/): image_header_t, big-endian, 64 bytes.
IH_MAGIC = 0x27051956
IH_OS_LINUX = 5
IH_ARCH_ARM64 = 22
IH_TYPE_KERNEL = 2
IH_COMP_LZ4 = 5
IH_NMLEN = 32
UIMAGE_HEADER = ">IIIIIIIBBBB32s"
# The header's time field: a fixed stamp, so the same kernel always gives the same uImage.
UIMAGE_TIME = 1791157934
# The LZ4 frame U-Boot's ulz4fn takes (lib/lz4_wrapper.c): magic, version 1, independent
# blocks. The builder asks for exactly the tested one: FLG 0x64 (version 1, independent
# blocks, content checksum, no block checksums, no content size), BD 0x70 (4 MiB blocks).
# ulz4fn reads neither checksum.
LZ4_ARGS = ("-12", "-B7", "-BI", "-c", "-q")
# The decompressed kernel may use at most this share of each limit (check_lz4_uimage).
LZ4_MARGIN = 0.5
# U-Boot's slot on the card.
UBOOT_SLOT_SECTOR = 16384
UBOOT_SLOT_SECTORS = 8192
# Kernel command-line words a device turns on for itself (boot.kernel_args;
# check_kernel_args_record). They follow frontend= in bootargs, in the record's order. A device
# without the field gets none. Each is one name=value of plain characters: no space, quote, "$" or ";" can come from
# the record into extlinux's APPEND.
KERNEL_ARGS_KEY = "kernel_args"
KERNEL_ARG = re.compile(r"([a-z][a-z0-9_.]{0,31})=[A-Za-z0-9_.,:-]{1,32}")
# Names the builder or the boot command sets itself: never from a record.
KERNEL_ARG_RESERVED = ("frontend", "pp_lz", "pp_sdtune", "pp_dev", "pp_rotate", "pp_screen")
# The screen's rotation (display.rotation_degrees; check_display_rotation_record): 180 degrees, the A10 Mini
# V4's, is BOOTARGS's fbcon=rotate:2 and no word for the menu, which turns its frames 180 degrees unless told
# otherwise; 0 (the R36S V30) is fbcon=rotate:0 and ROTATE_WORD, after frontend=, which the custom menu reads
# from the kernel command line before its first frame (paperplane-menu src/core/main.c, pp_rotate). Every RK3326
# device gives it (a device without it is refused: a panel mounted the other way must never be turned silently).
DISPLAY_ROTATION_KEY = "rotation_degrees"
DEFAULT_ROTATION = 180
FBCON_ROTATE = {180: "fbcon=rotate:2", 0: "fbcon=rotate:0"}
ROTATE_WORD = "pp_rotate=0"
# The screen's size for the custom menu: image/common.py (DISPLAY_SIZE_KEYS, SCREEN_WORD, check_display_size_record),
# shared with the H700's builder; checked here against the kernel tree's native timing (check_display_size_dtb).
# A test boot: the last pp_testlog= word of the kernel command line is exactly pp_testlog=1, read at run time
# (system/lib/paperplane/common.sh testlog_on); only then is the boot record written to BOOT. A test image and a plain
# one have the same root and differ only in the extlinux files. The builder adds the word, last in bootargs, to a
# test image (testkit.choose_testlog: the text-menu image and --boot-extra kits by default) and never to a plain one
# (a frontend image by default).
TESTLOG_WORD = testkit.TESTLOG_WORD
TESTLOG_CHOICES = testkit.TESTLOG_CHOICES
# Linux 7.2's command line. In order: the root, read-only, init=/init; fbcon=rotate:2 (rotate:0 with display_rotation
# 0, the R36S); console on tty0; loglevel=3: error lines stay off the screen; where the logo goes
# (fbcon=logo-pos:center,logo-count:1, as the H700's boot words), used only by a console that is not deferred
# (fbcon=nodefer); log_buf_len=256K, so a test boot's record holds the whole kernel log. Then frontend=, the device
# record's words and the test word (compose_bootargs); extlinux_conf adds the SD tuning cache's word and pp_lz=.
BOOTARGS = (
    "root=/dev/mmcblk0p2 rootfstype=ext4 rootwait ro init=/init net.ifnames=0 fbcon=rotate:2 "
    "console=tty0 quiet loglevel=3 print-fatal-signals=1 consoleblank=0 vt.global_cursor_default=0 "
    "fbcon=logo-pos:center,logo-count:1 log_buf_len=256K"
)
# Where the fallback's raw Image is read (booti moves it to its 2 MiB run address) and where the kernel tree is read.
LOADADDR = 0x02080000
DTB_LOADADDR = 0x01F00000
ARM64_IMAGE_MAGIC = b"ARM\x64"
SZ_2M = 0x200000
# The repository: three folders above this file (image/boot/); tests point it at a copy of the inputs.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# This module's family, as chips/rk3326/chip.json names it.
FAMILY = "rk3326-extlinux"
# The pins of the device being built: the device part its devices/<name>/device.json names ("pins"), set by
# tools/build_image.py; it names the chip part as "chip" (load_pins). This default is the A10 Mini V4's.
MANIFEST = os.path.join("manifest", "a10mini-v4-image-inputs.json")
DEVICE_PART_KEYS = {"comment", "format", common.CHIP_KEY, "image_prefix", "device", "kernel"}
# Test words: never in a plain image's extlinux files (testkit.check_test_words), never in a device record
# (check_kernel_args_record). PaperPlane's one list for every device, manifest/test-words.json
# (common.test_word_names); load_pins puts the record in the pins, so the build id covers it.
TEST_WORD_NAMES = tuple(sorted(common.test_word_names(common.load_test_words(), FAMILY)))


# -------------------------------------------------------------- prebuilt/ ---

def verify_prebuilt(repo_root: str, rel: str) -> dict:
    """Checks every file listed in prebuilt/PREBUILT.json against its hash and returns the list."""
    with open(os.path.join(repo_root, rel)) as fh:
        listing = json.load(fh)
    base = os.path.dirname(os.path.join(repo_root, rel))
    for name, entry in listing["files"].items():
        found = sha256_file(os.path.join(base, name))
        if found != entry["sha256"]:
            raise BuildError(f"prebuilt/{name}: hash {found}, expected {entry['sha256']}")
    return listing


def assemble_loader(repo_root: str, spec: dict, variant: dict) -> bytes:
    """Builds sectors 64-32767 from the pieces: files in prebuilt/ (path), and the U-Boot variant's slot image (its
    slot_pin: the build in work/loader-build) for the piece UBOOT_SLOT_PIECE. Everything between them is zero. The
    range is checked against the variant's loader_range_sha256."""
    first, last = spec["range_sectors"]
    loader = bytearray((last + 1 - first) * SECTOR)
    end = 0
    for piece in sorted(spec["pieces"], key=lambda item: item["sector"]):
        pin = variant["slot_pin"] if piece.get(UBOOT_SLOT_PIECE) is True else piece
        if piece.get(UBOOT_SLOT_PIECE) is True and piece["sector"] != UBOOT_SLOT_SECTOR:
            raise BuildError(f"the U-Boot slot piece is at sector {piece['sector']}, not {UBOOT_SLOT_SECTOR}")
        with open(common.pinned_file(repo_root, pin), "rb") as fh:
            data = fh.read()
        at = (piece["sector"] - first) * SECTOR
        if at < end or at + len(data) > len(loader):
            raise BuildError(f"{common.pin_label(pin)} does not fit at sector {piece['sector']}")
        loader[at:at + len(data)] = data
        end = at + len(data)
    if sha256_bytes(bytes(loader)) != variant["loader_range_sha256"]:
        raise BuildError("bootloader sectors do not match the pinned hash")
    return bytes(loader)


def trust_report(loader: bytes) -> dict:
    """The trust image in a loader range (sectors 64-32767): its components, read as data. Only BL31: a BL32 (OP-TEE)
    is refused (Linux and U-Boot reserve no memory for one)."""
    at = (TRUST_SECTOR - LOADER_FIRST_SECTOR) * SECTOR
    data = loader[at:at + rk_trustimage.COPIES * rk_trustimage.COPY_BYTES]
    try:
        parsed = rk_trustimage.read(data)
    except rk_trustimage.TrustImageError as exc:
        raise BuildError(f"the trust image at sector {TRUST_SECTOR}: {exc}")
    ids = [c["id"] for c in parsed["components"]]
    if not ids or set(ids) != {"BL31"}:
        raise BuildError(f"the trust image at sector {TRUST_SECTOR} holds {ids}: only BL31")
    return {"sha256": sha256_bytes(data), "sector": TRUST_SECTOR, "kind": VARIANT_TRUST,
            "components": [{"id": c["id"], "load": hex(c["load"]), "bytes": len(c["data"]),
                            "sha256": sha256_bytes(c["data"])} for c in parsed["components"]]}


# ---------------------------------------------------------------- kernel ---

def inspect_kernel(blob: bytes, dtb_size: int) -> dict:
    """Checks the arm64 Image header and where booti would place it.

    Follows booti_setup() in U-Boot's cmd/booti.c. This shows the layout, not that it boots.
    """
    if blob[:2] == b"\x1f\x8b":
        raise BuildError("kernel is gzip compressed; booti needs an uncompressed Image")
    if blob[56:60] != ARM64_IMAGE_MAGIC:
        raise BuildError("kernel has no arm64 Image magic")
    text_offset, image_size, flags = struct.unpack("<QQQ", blob[8:32])
    if not image_size:
        raise BuildError("kernel header has no image_size")
    if image_size < len(blob):
        raise BuildError(f"image_size {image_size} is below the file size {len(blob)}")
    if not flags & 8:
        raise BuildError("kernel header lacks the placement-anywhere flag")
    dst = (LOADADDR - text_offset + SZ_2M - 1) // SZ_2M * SZ_2M + text_offset
    if DTB_LOADADDR + dtb_size > LOADADDR:
        raise BuildError("DTB overlaps the kernel load address")
    banner = re.search(rb"Linux version [^\0\n]*", blob)
    if not banner:
        raise BuildError("kernel has no version banner")
    return {"text_offset": hex(text_offset), "image_size": hex(image_size), "flags": hex(flags),
            "file_bytes": len(blob), "booti_run_address": hex(dst),
            "booti_run_end": hex(dst + image_size),
            "banner": banner.group(0).decode("ascii", "replace")}


# ------------------------------------------------------------- U-Boot ---

def read_kconfig(path: str) -> dict:
    """A U-Boot .config as {CONFIG_X: value}; "# CONFIG_X is not set" gives "n"."""
    found = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            unset = re.fullmatch(r"# (CONFIG_\w+) is not set", line)
            if unset:
                found[unset.group(1)] = "n"
            elif line.startswith("CONFIG_") and "=" in line:
                key, value = line.split("=", 1)
                found[key] = value.strip('"')
    return found


def variant_files(name: str, variant: dict) -> dict:
    """A variant's build by tools/build_loader_rk3326.sh: its slot image, .config and U-Boot tree in its build folder
    (default_dir/<loader>/), each pinned by its pins file's outputs (with that file's lock); the variant's own sha256
    and config_sha256 (chip lock) must be that build's. Returns {"slot_pin", "config_path", "config_rel",
    "config_sha256", "pins_file", "loader", "dtb_pin"}."""
    pins_file, loader = variant.get("pins_file"), variant.get("loader")
    if not (isinstance(pins_file, str) and isinstance(loader, str) and isinstance(variant.get("default_dir"), str)):
        raise BuildError(f"u_boot.variants.{name}: a variant names pins_file, loader and default_dir")
    record = common.read_locked(REPO_ROOT, pins_file)
    outputs = (record.get("outputs") or {}).get(loader) or {}
    pinned = {}
    for file_name in (SLOT_FILE, CONFIG_FILE, UBOOT_DTB_FILE):
        item = outputs.get(file_name)
        if not (isinstance(item, dict) and isinstance(item.get("sha256"), str)):
            raise BuildError(f"{pins_file}: outputs.{loader}.{file_name} has no sha256")
        pinned[file_name] = item
    if outputs.get("trust") != VARIANT_TRUST:
        raise BuildError(f"u_boot.variants.{name}: {pins_file} built {loader} for the trust image "
                         f"{outputs.get('trust')!r}, not {VARIANT_TRUST}")
    if pinned[CONFIG_FILE]["sha256"] != variant.get("config_sha256"):
        raise BuildError(f"u_boot.variants.{name}: config_sha256 {variant.get('config_sha256')} is not {pins_file}'s "
                         f"{CONFIG_FILE} {pinned[CONFIG_FILE]['sha256']}")
    if pinned[SLOT_FILE]["sha256"] != variant.get("sha256"):
        raise BuildError(f"u_boot.variants.{name}: sha256 {variant.get('sha256')} is not {pins_file}'s "
                         f"{SLOT_FILE} {pinned[SLOT_FILE]['sha256']}")
    folder = f"{variant['default_dir']}/{loader}"
    slot = pinned[SLOT_FILE]
    return {"slot_pin": {"path": f"{folder}/{SLOT_FILE}", "sha256": slot["sha256"], "bytes": slot.get("size")},
            "config_path": os.path.join(REPO_ROOT, folder, CONFIG_FILE),
            "config_rel": f"{folder}/{CONFIG_FILE}",
            "config_sha256": pinned[CONFIG_FILE]["sha256"], "pins_file": pins_file, "loader": loader,
            "dtb_pin": {"path": f"{folder}/{UBOOT_DTB_FILE}", "sha256": pinned[UBOOT_DTB_FILE]["sha256"]}}


def load_boot_record(device_dir: str, pins: dict, kit_variant: str = None) -> dict:
    """The device's boot section (its data's boot, image/devicedata.py: the chip's defaults with its device.json),
    checked against the U-Boot variants in the manifest and the variant's built .config; with the display's rotation
    and size. Every RK3326 device has one, and a soak status.
    Returns a dict with the record, the variant entry, its build's files and .config, and the warnings to print.
    kit_variant: the variant a test kit names (testkit.kit_u_boot_variant) in place of the record's; the record is
    still checked.

        {"kernel_format": "lz4", "kernel_addr_c": "0x03e80000",
         "u_boot": {"variant": "T4", "slot_sha256": "...", "malloc_clear": false},
         "soak": {"status": "pending" | "passed"}, "reboot_sd_powercut": {...}, "kernel_args": [...]}
    """
    variants = pins["u_boot"]["variants"]
    repo_root, device = common.device_folder(device_dir, pins)
    data = common.device_data(repo_root, device)
    record = data["data"][BOOT_RECORD_KEY]
    source = data["where"]
    where = f"{source} {BOOT_RECORD_KEY}"
    if record.get("kernel_format") not in KERNEL_FORMATS:
        raise BuildError(f"{where}: kernel_format {record.get('kernel_format')!r}: "
                         f"only {', '.join(KERNEL_FORMATS)}")
    ub = record.get("u_boot") or {}
    name = ub.get("variant")
    if name not in variants:
        raise BuildError(f"{where}: U-Boot variant {name!r} is not in the manifest's u_boot.variants")
    variant = variants[name]
    if ub.get("slot_sha256") != variant["sha256"]:
        raise BuildError(f"{where}: slot_sha256 {ub.get('slot_sha256')} is not variant {name}'s "
                         f"{variant['sha256']}")
    if ub.get("malloc_clear") is not variant["malloc_clear"]:
        raise BuildError(f"{where}: malloc_clear {ub.get('malloc_clear')!r}, but variant {name} has "
                         f"{variant['malloc_clear']}")
    if pins["loader"]["range_sha256"] != variant["loader_range_sha256"]:
        raise BuildError(f"bootloader sectors: loader.range_sha256 is not the device's variant {name}'s "
                         "loader_range_sha256")
    chosen_by = where
    if kit_variant is not None and kit_variant != name:
        if kit_variant not in variants:
            raise BuildError(f"the test kit's U-Boot variant {kit_variant!r} is not in the chip's u_boot.variants "
                             f"({', '.join(sorted(variants))})")
        name, variant = kit_variant, variants[kit_variant]
        chosen_by = "the test kit"
    files = variant_files(name, variant)
    if not os.path.isfile(files["config_path"]) or sha256_file(files["config_path"]) != files["config_sha256"]:
        raise BuildError(f"{files['config_rel']}: missing or not the build {files['pins_file']} pins "
                         f"(tools/build_loader_rk3326.sh {files['loader']})")
    config = read_kconfig(files["config_path"])
    if (config.get("CONFIG_SYS_MALLOC_CLEAR_ON_INIT") == "y") is not variant["malloc_clear"]:
        raise BuildError(f"{files['config_rel']}: CONFIG_SYS_MALLOC_CLEAR_ON_INIT does not match "
                         f"malloc_clear {variant['malloc_clear']}")
    options = []
    if not variant["malloc_clear"]:
        options.append(f"U-Boot {name} without the malloc clear")
    options.append("the LZ4 kernel")
    check_sd_powercut_record(record.get(SD_POWERCUT_KEY), where)
    kernel_args = check_kernel_args_record(record.get(KERNEL_ARGS_KEY), where)
    display = data["data"]["display"]
    rotation = check_display_rotation_record(display.get(DISPLAY_ROTATION_KEY), f"{source} display")
    screen = check_display_size_record(display, f"{source} display")
    soak = (record.get("soak") or {}).get("status")
    warnings = []
    if soak not in SOAK_STATES:
        raise BuildError(f"{where}: {' and '.join(options)} need soak.status "
                         f"{' or '.join(SOAK_STATES)}, not {soak!r}")
    if soak == "pending":
        warnings.append(f"{where}: soak pending for {' and '.join(options)}. Not for release until "
                        "the device passes it.")
    return {"record": record, "source": source, "variant_name": name, "variant": variant,
            "slot_sha256": variant["sha256"], "files": files, "variant_chosen_by": chosen_by,
            "config": config, "warnings": warnings, "kernel_args": kernel_args, "rotation": rotation,
            "screen": screen, "sha256": devicedata.canonical_sha256(record),
            "sd_powercut_origin": devicedata.source_of(data, f"{BOOT_RECORD_KEY}.{SD_POWERCUT_KEY}")}


def check_display_size_dtb(screen, blob: bytes, name: str) -> dict:
    """The size the display's width_px and height_px give the menu must be the kernel tree's native timing (hactive x
    vactive). Returns the manifest's report."""
    path, props = native_timing(blob)
    found = (fdt_u32(blob, props, "hactive", path), fdt_u32(blob, props, "vactive", path))
    if found != tuple(screen):
        raise BuildError(f"display {screen[0]}x{screen[1]}, but {name}'s native timing {path} is "
                         f"{found[0]}x{found[1]}")
    return {"word": SCREEN_WORD.format(*screen), "dtb": name, "native_timing": path}


def check_display_rotation_record(degrees, where: str) -> int:
    """The display's rotation_degrees, 0 or 180; none is refused (no silent default)."""
    if degrees is None:
        raise BuildError(f"{where}: no {DISPLAY_ROTATION_KEY}: say how the panel is mounted "
                         f"({' or '.join(str(d) for d in sorted(FBCON_ROTATE))})")
    if isinstance(degrees, bool) or not isinstance(degrees, int) or degrees not in FBCON_ROTATE:
        raise BuildError(f"{where}: {DISPLAY_ROTATION_KEY} {degrees!r}: only "
                         f"{' or '.join(str(d) for d in sorted(FBCON_ROTATE))}")
    return degrees


def check_kernel_args_record(field, where: str) -> list:
    """The boot section's kernel_args (a list of words); returns the words, in order. No field: none.
    Every word reaches extlinux's APPEND, so only KERNEL_ARG's characters pass."""
    if field is None:
        return []
    what = f"{where}: {KERNEL_ARGS_KEY}"
    if not isinstance(field, list):
        raise BuildError(f"{what} must be a list of words")
    builtin = {word.split("=", 1)[0] for word in BOOTARGS.split()}
    args, names = [], set()
    for arg in field:
        match = KERNEL_ARG.fullmatch(arg) if isinstance(arg, str) else None
        if not match:
            raise BuildError(f"{what}: {arg!r} is not one name=value of letters, digits and _ . , : -")
        name = match.group(1)
        if name in TEST_WORD_NAMES:
            raise BuildError(f"{what}: {name} is a test word: never in a device record, which every image "
                             "carries (a test image gets pp_testlog=1 from the builder)")
        if name in builtin or name in KERNEL_ARG_RESERVED:
            raise BuildError(f"{what}: {name} is set by the builder or the boot command, not by a device record")
        if name in names:
            raise BuildError(f"{what}: {name} is given twice")
        names.add(name)
        args.append(arg)
    return args


def check_kernel_args(args: list, kernel_blob: bytes) -> list:
    """A pp_ word is one of this project's kernel patches: the Image must have the string the
    patch registers ("name="), or the word would do nothing and the image would claim it. Other
    words belong to the kernel proper and are not looked up. Returns the report for the manifest."""
    report = []
    for arg in args:
        name = arg.split("=", 1)[0]
        known = None
        if name.startswith("pp_"):
            known = f"{name}=".encode() in kernel_blob
            if not known:
                raise BuildError(f"{KERNEL_ARGS_KEY}: {arg}: the kernel Image has no \"{name}=\" "
                                 "(the patch that reads it is not in this kernel)")
        report.append({"arg": arg, "in_kernel_image": known})
    return report


def check_sd_powercut_record(field, where: str) -> None:
    """The shape of the boot section's reboot_sd_powercut, or nothing to check without one (then the
    image has no SD_POWERCUT_CONF and a reboot is as before). Every value reaches the config that
    shutdown.sh reads, a sysfs path and a sleep: strict patterns only."""
    if field is None:
        return
    what = f"{where}: {SD_POWERCUT_KEY}"
    if not isinstance(field, dict):
        raise BuildError(f"{what} must be an object with host, driver, cut_ms and regulator")
    unknown = set(field) - SD_POWERCUT_FIELDS
    if unknown:
        raise BuildError(f"{what}: unknown keys {sorted(unknown)}")
    if not SD_HOST_NAME.fullmatch(str(field.get("host", ""))):
        raise BuildError(f"{what}: host {field.get('host')!r} is not a platform device name such as "
                         "\"ff370000.dwmmc\" (unit address, a dot, the node name)")
    if "second_host" in field and (not SD_HOST_NAME.fullmatch(str(field["second_host"])) or
                                   field["second_host"] == field["host"]):
        raise BuildError(f"{what}: second_host {field['second_host']!r} is not another slot's platform device name")
    if not SD_DRIVER_NAME.fullmatch(str(field.get("driver", ""))):
        raise BuildError(f"{what}: driver {field.get('driver')!r} is not a platform driver name such as "
                         "\"dwmmc_rockchip\"")
    if not SD_REGULATOR_NAME.fullmatch(str(field.get("regulator", ""))):
        raise BuildError(f"{what}: regulator {field.get('regulator')!r} is not a regulator-name such as "
                         "\"vcc_sd\" (the card's supply, as the device tree names it)")
    ms = field.get("cut_ms")
    if isinstance(ms, bool) or not isinstance(ms, int) or not SD_POWERCUT_MS[0] <= ms <= SD_POWERCUT_MS[1]:
        raise BuildError(f"{what}: cut_ms {ms!r} must be a whole number of milliseconds, "
                         f"{SD_POWERCUT_MS[0]} to {SD_POWERCUT_MS[1]}")


def check_sd_powercut(field: dict, dtb: bytes, dtb_name: str, kernel_blob: bytes) -> dict:
    """The record's hosts against the DTB the kernel boots, and their driver against the kernel:
    each host is a node <name>@<address> that is not disabled, and the driver's name is in the
    Image (built in: it serves the card the root is on). Returns the facts checked."""
    def host_node(key):
        address, name = field[key].split(".", 1)
        wanted = f"{name}@{address}"
        found = [(path, props) for path, props in fdt_nodes(dtb) if path.rsplit("/", 1)[-1] == wanted]
        if len(found) != 1:
            raise BuildError(f"{SD_POWERCUT_KEY}: {key} {field[key]}: {len(found)} nodes named {wanted} "
                             f"in {dtb_name}, expected one")
        path, props = found[0]
        if "status" in props:
            offset, length = props["status"]
            status = dtb[offset:offset + length].rstrip(b"\0").decode("ascii", "replace")
            if status not in ("okay", "ok"):
                raise BuildError(f"{SD_POWERCUT_KEY}: {key} {field[key]}: {path} has status {status!r}")
        return path

    path = host_node("host")
    second = {"second_dtb_node": host_node("second_host")} if "second_host" in field else {}
    if field["driver"].encode() + b"\0" not in kernel_blob:
        raise BuildError(f"{SD_POWERCUT_KEY}: driver {field['driver']!r} is not in the kernel Image "
                         "(it must be built in)")
    wanted_reg = field["regulator"].encode() + b"\0"
    regs = [p for p, props in fdt_nodes(dtb) if "regulator-name" in props
            and dtb[props["regulator-name"][0]:props["regulator-name"][0] + props["regulator-name"][1]] == wanted_reg]
    if len(regs) != 1:
        raise BuildError(f"{SD_POWERCUT_KEY}: regulator {field['regulator']!r}: {len(regs)} nodes with that "
                         f"regulator-name in {dtb_name}, expected one")
    return {"dtb_node": path, **second, "dtb": dtb_name, "driver_in_image": True, "regulator_node": regs[0]}


def sd_powercut_conf(field: dict, origin: str) -> str:
    """The file sdcut.sh reads: only values check_sd_powercut_record accepted. origin: where the section comes from
    (devicedata.source_of)."""
    return "\n".join([
        f"# Written by tools/build_image.py from {origin}.",
        "# shutdown.sh reboot unbinds host from driver, waits ms, then reboot -f (powercut.sh).",
        f"host={field['host']}",
        f"driver={field['driver']}",
        f"ms={field['cut_ms']}",
        f"regulator={field['regulator']}",
        *([f"second={field['second_host']}"] if "second_host" in field else []),
    ]) + "\n"


def check_lz4_support(boot: dict) -> dict:
    """The variant's .config has what its boot command and extlinux files use (the LZ4 legacy uImage through bootm,
    the raw Image through booti, sysboot, setexpr's 64-bit reads), and its SYS_BOOTM_LEN. Where the uImage is read is
    the device record's kernel_addr_c, which the built boot command must use too (check_boot_command)."""
    config, where = boot["config"], boot["files"]["config_rel"]
    wanted = {"CONFIG_LZ4": "y", "CONFIG_CMD_BOOTM": "y", "CONFIG_CMD_BOOTI": "y", "CONFIG_LEGACY_IMAGE_FORMAT": "y",
              "CONFIG_CMD_SYSBOOT": "y", "CONFIG_CMD_SETEXPR": "y", "CONFIG_ARM64": "y",
              "CONFIG_CMD_FS_GENERIC": "y", "CONFIG_FS_FAT": "y", "CONFIG_HUSH_PARSER": "y",
              "CONFIG_FS_EXT4": "y", "CONFIG_CMD_PPSLOT": "y"}
    for key, value in wanted.items():
        if config.get(key) != value:
            raise BuildError(f"{where}: {key} is not {value}: the boot needs it")
    for key in ("CONFIG_FIT_SIGNATURE",):
        if config.get(key, "n") != "n":
            raise BuildError(f"{where}: {key} is set, so no legacy uImage support")
    try:
        bootm_len = int(config.get("CONFIG_SYS_BOOTM_LEN", ""), 16)
    except ValueError:
        raise BuildError(f"{where}: no CONFIG_SYS_BOOTM_LEN")
    record = boot["record"]
    if "kernel_addr_c" not in record:
        raise BuildError(f"{boot['source']}: kernel_addr_c is missing: where the uImage is read")
    return {"kernel_addr_c": parse_address(record["kernel_addr_c"], f"{boot['source']}: kernel_addr_c"),
            "sys_bootm_len": bootm_len}


def boot_command(slot: bytes) -> str:
    """The built-in boot command of a variant's slot image: BOOT_VAR's value in the default environment (a
    NUL-terminated string in u-boot-dtb.bin), read as data from the slot's first copy."""
    slot = slot[:UBOOT_SLOT_COPY_BYTES]
    at = slot.find(b"\0" + BOOT_VAR)
    if at < 0 or slot.find(b"\0" + BOOT_VAR, at + 1) >= 0:
        raise BuildError(f"the U-Boot slot has no single {BOOT_VAR.decode()} in its environment")
    start = at + 1 + len(BOOT_VAR)
    return slot[start:slot.index(b"\0", start)].decode("ascii")


def check_boot_command(slot: bytes, support: dict, sdtune: bool) -> dict:
    """The boot command built into the slot reads the files this builder writes, at the addresses it checked: the
    SD tuning record from BOOT at SDTUNE_ADDR (SDTUNE_BYTES, three 64-bit words), the kernel tree at DTB_LOADADDR,
    then the system partition the boot control record names (BOOT_CONTROL_SELECT) and its SYSTEM_EXTLINUX_NAME (the
    uImage at kernel_addr_c, its room below checked by check_lz4_uimage) and SYSTEM_EXTLINUX_FALLBACK_NAME (the raw
    Image at LOADADDR); on a trial start that returned, the good slot's two files the same way (BOOT_CONTROL_OTHER);
    last, BOOT's two files. Every sysboot (BOOT_SYSBOOTS) with the kernel address its file needs. Returns the command,
    what was checked and each sysboot's file kind ("uimage" or "image", for check_memory)."""
    text = boot_command(slot)
    want = [
        f"setenv kernel_addr_r 0x{support['kernel_addr_c']:08x};",
        f"setenv fdt_addr_r 0x{DTB_LOADADDR:08x};",
        f"mw.l 0x{SDTUNE_ADDR:08x} 0 {SDTUNE_BYTES // 4:x};",
        f"if load mmc 0:1 0x{SDTUNE_ADDR:08x} {SDTUNE_NAME} 0x{SDTUNE_BYTES:x}; then",
        f"setexpr.q pp_sdt0 *0x{SDTUNE_ADDR:08x};",
        f"setexpr.q pp_sdt1 *0x{SDTUNE_ADDR + 8:08x};",
        f"setexpr.q pp_sdt2 *0x{SDTUNE_ADDR + 16:08x};",
        "setenv pp_sdtune pp_sdtune=${pp_sdt0},${pp_sdt1},${pp_sdt2};",
        "fi;",
        f"{BOOT_CONTROL_SELECT};",
    ]
    addr = {"uimage": f"setenv kernel_addr_r 0x{support['kernel_addr_c']:08x};",
            "image": f"setenv kernel_addr_r 0x{LOADADDR:08x};"}
    sysboots = []
    for n, (part, path) in enumerate(BOOT_SYSBOOTS):
        kind = "uimage" if path.endswith("/extlinux.conf") else "image"
        if n == 2:
            want.append(f"if {BOOT_CONTROL_OTHER}; then")
        if n == 4:
            want.append("fi;")
        if n:
            want.append(addr[kind])
        want.append(f"sysboot mmc 0:{part} any ${{scriptaddr}} {path}" + (";" if n < len(BOOT_SYSBOOTS) - 1 else ""))
        sysboots.append({"partition": part, "file": path, "kernel": kind})
    at = 0
    for part in want:
        found = text.find(part, at)
        if found < 0:
            raise BuildError(f"the U-Boot slot's boot command lacks {part!r} (in this order): {text!r}")
        at = found + len(part)
    if text[at:].strip() or text.count("sysboot ") != len(BOOT_SYSBOOTS):
        raise BuildError(f"the U-Boot slot's boot command runs other sysboots or commands than {len(BOOT_SYSBOOTS)} "
                         f"sysboots: {text!r}")
    return {"command": text, "checked_in_order": want, "sysboots": sysboots,
            "sd_tuning_cache": "read by the boot command; the extlinux APPEND passes it" if sdtune else
                               "read by the boot command; the extlinux APPEND does not pass it"}


def environment(slot: bytes) -> dict:
    """The default environment's address variables (ADDRESS_VARS) in a slot image, read as data: each must be there
    once, as NUL-terminated name=value, in the slot's first copy."""
    slot = slot[:UBOOT_SLOT_COPY_BYTES]
    env = {}
    for name in ADDRESS_VARS:
        key = b"\0" + name.encode() + b"="
        at = slot.find(key)
        if at < 0 or slot.find(key, at + 1) >= 0:
            raise BuildError(f"the U-Boot slot's environment has no single {name}")
        start = at + len(key)
        value = slot[start:slot.index(b"\0", start)].decode("ascii")
        try:
            env[name] = int(value, 16)
        except ValueError:
            raise BuildError(f"the U-Boot slot's environment has {name}={value!r}, not a hex number")
    return env


def check_memory(slot: bytes, command: str, sizes: dict, u_boot_dtb: bytes) -> dict:
    """The whole load-address layout of the boot: the default environment (environment) as the boot command's setenv
    lines change it, before each sysboot. Every range (address, room: sizes by variable, else UNUSED_ROOM,
    kernel_comp_size for kernel_comp_addr_r) lies inside DRAM and above BL31 (FORBIDDEN), and the U-Boot tree reserves
    no memory (the trust image has no OP-TEE). sizes: {variable: bytes} of the files this builder puts there; for
    kernel_addr_r a list, one per sysboot. Returns the layout checked."""
    env = environment(slot)
    reserved = dtb_reserved_regions(u_boot_dtb)
    if reserved:
        raise BuildError(f"the trust image is BL31 only, but U-Boot's tree reserves "
                         f"{[(hex(a), hex(b)) for a, b, _what in reserved]}")
    layouts = []
    sysboots = command.split("sysboot ")[1:]
    if not sysboots:
        raise BuildError("the boot command runs no sysboot")
    current = dict(env)
    head = command.split("sysboot ")[0]
    for n, rest in enumerate(sysboots):
        for name, value in re.findall(r"setenv (\w+) (0x[0-9a-f]+);", head):
            if name in ADDRESS_VARS:
                current[name] = int(value, 16)
        ranges = []
        for name in ADDRESS_VARS:
            if name == "kernel_comp_size":
                continue
            size = sizes.get(name)
            if isinstance(size, list):
                size = size[n]
            if name == "kernel_comp_addr_r":
                size = current["kernel_comp_size"]
            if size is None:
                size = UNUSED_ROOM[name]
            start = current[name]
            ranges.append((start, start + size, name))
            if start + size > DRAM_END:
                raise BuildError(f"{name} {start:#x}+{size:#x} runs past DRAM ({DRAM_END:#x})")
            for f_start, f_end, what in FORBIDDEN:
                if start < f_end and f_start < start + size:
                    raise BuildError(f"{name} {start:#x}-{start + size:#x} overlaps {what} {f_start:#x}-{f_end:#x}")
        layouts.append({"sysboot": n + 1, "ranges": [[hex(a), hex(b), w] for a, b, w in ranges]})
        head = rest
    return {"environment": {k: hex(v) for k, v in env.items()}, "layouts": layouts,
            "forbidden": [[hex(a), hex(b), w] for a, b, w in FORBIDDEN]}


def extlinux_conf(bootargs: str, kernel: str, dtb: str, lz: str, sdtune: bool) -> bytes:
    """One extlinux file for the boot command, in the system's /boot: one label, the kernel file and the kernel tree
    (paths in the system partition, /boot/<file>), APPEND = bootargs, the SD tuning cache's word (sdtune) and
    pp_lz=<lz>. Only the loader's words may be expanded by U-Boot (EXTLINUX_SDTUNE and common.SYSTEM_ROOT_WORDS): the
    rest of bootargs has no "$", quote or backslash."""
    own = " ".join(w for w in bootargs.split(" ") if w not in common.SYSTEM_ROOT_WORDS)
    if re.search(r"[$\"'\\\n\r\t]", own) or any(bootargs.split().count(w) != 1 for w in common.SYSTEM_ROOT_WORDS):
        raise BuildError("bootargs has a character U-Boot's extlinux APPEND would expand or split, or not the "
                         "loader's root words once each")
    append = " ".join([bootargs] + ([EXTLINUX_SDTUNE] if sdtune else []) + [f"pp_lz={lz}"])
    if len(append) > EXTLINUX_APPEND_MAX:
        raise BuildError(f"extlinux APPEND is {len(append)} characters, over {EXTLINUX_APPEND_MAX}")
    for name in (kernel, dtb):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise BuildError(f"{name}: not a plain file name for extlinux")
    text = f"LABEL {EXTLINUX_LABEL}\n  LINUX /{SYSTEM_BOOT_DIR}/{kernel}\n  FDT /{SYSTEM_BOOT_DIR}/{dtb}\n  APPEND {append}\n"
    return text.encode("ascii")


def check_extlinux_files(system: dict) -> dict:
    """The extlinux files in the system's /boot (system: {path below /boot: bytes}), as sysboot reads them: one LABEL
    each; extlinux.conf's LINUX is the uImage and fallback.conf's the raw arm64 Image, both with the same FDT, every
    file /boot/<file> in the system; no other file in extlinux/. Returns {file: {"linux", "fdt"}}."""
    found = {}
    names = sorted(n for n in system if n.lower().startswith(EXTLINUX_DIR + "/"))
    if names != sorted([EXTLINUX_NAME, EXTLINUX_FALLBACK_NAME]):
        raise BuildError(f"/{SYSTEM_BOOT_DIR}/{EXTLINUX_DIR}/ holds {names}, not {EXTLINUX_NAME} and "
                         f"{EXTLINUX_FALLBACK_NAME}")
    prefix = f"/{SYSTEM_BOOT_DIR}/"
    for name, kernel in ((EXTLINUX_NAME, UIMAGE_NAME), (EXTLINUX_FALLBACK_NAME, KERNEL_NAME)):
        lines = system[name].decode("ascii").splitlines()
        keys = [line.split(None, 1)[0] for line in lines if line.strip()]
        if keys != ["LABEL", "LINUX", "FDT", "APPEND"]:
            raise BuildError(f"{name}: lines {keys}, not LABEL, LINUX, FDT, APPEND")
        paths = [lines[1].split(None, 1)[1], lines[2].split(None, 1)[1]]
        if not all(p.startswith(prefix) for p in paths):
            raise BuildError(f"{name}: LINUX and FDT must be files in {prefix} of the system partition: {paths}")
        linux, fdt = (p[len(prefix):] for p in paths)
        if linux != kernel:
            raise BuildError(f"{name}: LINUX {prefix}{linux}, not {prefix}{kernel}")
        for target in (linux, fdt):
            if target not in system:
                raise BuildError(f"{name} names {prefix}{target}, which is not in the system's /{SYSTEM_BOOT_DIR}")
        append = lines[3].split(None, 1)[1].split()
        if any(append.count(w) != 1 for w in common.SYSTEM_ROOT_WORDS) or any(
                w.startswith("root=") and w not in common.SYSTEM_ROOT_WORDS for w in append):
            raise BuildError(f"{name}: APPEND must take the root from the loader ({' '.join(common.SYSTEM_ROOT_WORDS)})")
        found[name] = {"linux": linux, "fdt": fdt}
    if system[KERNEL_NAME][56:60] != ARM64_IMAGE_MAGIC:
        raise BuildError(f"{EXTLINUX_FALLBACK_NAME}: {KERNEL_NAME} is not a raw arm64 Image")
    if found[EXTLINUX_NAME]["fdt"] != found[EXTLINUX_FALLBACK_NAME]["fdt"]:
        raise BuildError("the extlinux files name two kernel trees")
    return found


def make_lz4_uimage(kernel_path: str, kernel_blob: bytes, lz4_tool: str, kernel_info: dict) -> bytes:
    """Image-lz4.uimg: the kernel as an LZ4 frame (LZ4_ARGS) in a legacy uImage whose load and
    entry address are where booti runs it (inspect_kernel), named after the kernel's hash
    (check_lz4_uimage checks the name). The same lz4 version gives the same bytes; the version is in the manifest."""
    if sha256_file(kernel_path) != sha256_bytes(kernel_blob):
        raise BuildError(f"{kernel_path} changed while the image was built")
    result = subprocess.run([lz4_tool, *LZ4_ARGS, kernel_path], capture_output=True,
                            stdin=subprocess.DEVNULL)
    if result.returncode:
        raise BuildError(f"lz4 failed: {result.stderr.decode('ascii', 'replace').strip()}")
    load = int(kernel_info["booti_run_address"], 16)
    return pack_uimage(result.stdout, load, uimage_name(sha256_bytes(kernel_blob)))


def uimage_name(kernel_sha256: str) -> bytes:
    return f"PaperPlane {kernel_sha256[:8]} lz4".encode("ascii")


def pack_uimage(payload: bytes, load: int, name: bytes, ep: int = None) -> bytes:
    if len(name) >= IH_NMLEN:
        raise BuildError("uImage name too long")
    ep = load if ep is None else ep
    fields = [IH_MAGIC, 0, UIMAGE_TIME, len(payload), load, ep, zlib.crc32(payload),
              IH_OS_LINUX, IH_ARCH_ARM64, IH_TYPE_KERNEL, IH_COMP_LZ4, name]
    header = struct.pack(UIMAGE_HEADER, *fields)
    fields[1] = zlib.crc32(header)
    return struct.pack(UIMAGE_HEADER, *fields) + payload


def parse_uimage(blob: bytes) -> dict:
    """Reads a legacy uImage as U-Boot does before bootm loads it (common/image.c
    image_check_hcrc and image_check_dcrc, which bootm skips with verify n)."""
    if len(blob) < 64:
        raise BuildError(f"{UIMAGE_NAME}: shorter than a uImage header")
    (magic, hcrc, when, size, load, ep, dcrc, os_, arch, kind, comp, name) = struct.unpack(UIMAGE_HEADER, blob[:64])
    if magic != IH_MAGIC:
        raise BuildError(f"{UIMAGE_NAME}: no uImage magic")
    if zlib.crc32(blob[:4] + b"\0\0\0\0" + blob[8:64]) != hcrc:
        raise BuildError(f"{UIMAGE_NAME}: header CRC does not match")
    if size != len(blob) - 64:
        raise BuildError(f"{UIMAGE_NAME}: header says {size} data bytes, the file has {len(blob) - 64}")
    if zlib.crc32(blob[64:]) != dcrc:
        raise BuildError(f"{UIMAGE_NAME}: data CRC does not match")
    if (os_, arch, kind, comp) != (IH_OS_LINUX, IH_ARCH_ARM64, IH_TYPE_KERNEL, IH_COMP_LZ4):
        raise BuildError(f"{UIMAGE_NAME}: os {os_} arch {arch} type {kind} comp {comp}, expected "
                         f"Linux {IH_OS_LINUX}, arm64 {IH_ARCH_ARM64}, kernel {IH_TYPE_KERNEL}, LZ4 {IH_COMP_LZ4}")
    return {"time": when, "data_bytes": size, "load": load, "entry": ep, "data_crc32": f"{dcrc:08x}",
            "name": name.rstrip(b"\0").decode("ascii", "replace")}


def dtb_reserved_regions(blob: bytes) -> list:
    """[(start, end, what)] from the DTB's memory reserve map and /reserved-memory nodes
    (2 address and 2 size cells)."""
    regions = []
    off_rsvmap = struct.unpack(">I", blob[16:20])[0]
    while True:
        start, size = struct.unpack(">QQ", blob[off_rsvmap:off_rsvmap + 16])
        if not start and not size:
            break
        regions.append((start, start + size, "/memreserve/"))
        off_rsvmap += 16
    for path, props in fdt_nodes(blob):
        if path.startswith("/reserved-memory/") and "reg" in props:
            cells = fdt_cells(blob, props, "reg", path)
            for i in range(0, len(cells) - 3, 4):
                start = cells[i] << 32 | cells[i + 1]
                size = cells[i + 2] << 32 | cells[i + 3]
                if size:
                    regions.append((start, start + size, path))
    return regions


def check_lz4_uimage(uimg: bytes, kernel_blob: bytes, kernel_info: dict, support: dict,
                     regions: list, decoder: str, work_dir: str) -> dict:
    """The guards for one uImage and the raw kernel beside it.
    regions: [(start, end, what)] that the compressed file must not touch. Returns the
    headroom for the manifest."""
    head = parse_uimage(uimg)
    run = int(kernel_info["booti_run_address"], 16)
    # bootm jumps to the header's entry; booti would run the kernel at run.
    if head["load"] != run or head["entry"] != run:
        raise BuildError(f"{UIMAGE_NAME}: load {head['load']:#x} entry {head['entry']:#x}, but booti runs this "
                         f"kernel at {run:#x}: bootm would start it in the wrong place")
    # Tied to its kernel by name, then by content.
    want = uimage_name(sha256_bytes(kernel_blob)).decode()
    if head["name"] != want:
        raise BuildError(f"{UIMAGE_NAME}: named {head['name']!r}, not {want!r}: it was made from another "
                         "kernel (stale). Rebuild it from this Image")
    frame = check_lz4_frame(uimg[64:])
    image_size = int(kernel_info["image_size"], 16)
    out_bytes = len(kernel_blob)
    addr_c, bootm_len = support["kernel_addr_c"], support["sys_bootm_len"]
    room = addr_c - run
    comp_end = addr_c + len(uimg)
    # Room to decompress, with the margin; the kernel with its BSS below the file.
    if room <= 0 or out_bytes > room * LZ4_MARGIN:
        raise BuildError(f"{UIMAGE_NAME}: the kernel is {out_bytes} bytes, more than {LZ4_MARGIN:.0%} of the "
                         f"{room} bytes between {run:#x} and kernel_addr_c {addr_c:#x}. Past the room the "
                         "output overwrites the file while bootm decodes it. Move kernel_addr_c up")
    if out_bytes > bootm_len * LZ4_MARGIN:
        raise BuildError(f"{UIMAGE_NAME}: the kernel is {out_bytes} bytes, more than {LZ4_MARGIN:.0%} of "
                         f"SYS_BOOTM_LEN {bootm_len}. At the limit bootm resets the board")
    if run + image_size > addr_c:
        raise BuildError(f"{UIMAGE_NAME}: the kernel with its BSS ends at {run + image_size:#x}, past "
                         f"kernel_addr_c {addr_c:#x}")
    for start, end, what in regions:
        if addr_c < end and start < comp_end:
            raise BuildError(f"{UIMAGE_NAME}: loaded at {addr_c:#x}-{comp_end:#x}, it overlaps {what} "
                             f"{start:#x}-{end:#x}")
    # U-Boot's own decoder gives back the kernel, byte for byte.
    decoded = host_decode_lz4(decoder, uimg[64:], bootm_len, work_dir)
    if sha256_bytes(decoded) != sha256_bytes(kernel_blob):
        raise BuildError(f"{UIMAGE_NAME}: U-Boot's ulz4fn gives {len(decoded)} bytes with SHA-256 "
                         f"{sha256_bytes(decoded)}, not the kernel")
    return {"file": UIMAGE_NAME, "sha256": sha256_bytes(uimg), "bytes": len(uimg), "header": head,
            "frame": frame, "kernel_sha256": sha256_bytes(kernel_blob),
            "host_decode": "U-Boot lib/lz4_wrapper.c ulz4fn on the host: the kernel, byte for byte",
            "headroom": {
                "load_address": hex(run), "kernel_addr_c": hex(addr_c),
                "decompressed_bytes": out_bytes, "room_below_kernel_addr_c": room,
                "share_of_room": round(out_bytes / room, 3),
                "sys_bootm_len": bootm_len, "share_of_sys_bootm_len": round(out_bytes / bootm_len, 3),
                "margin": f"each share at most {LZ4_MARGIN}",
                "kernel_end_with_bss": hex(run + image_size),
                "compressed_window": [hex(addr_c), hex(comp_end)],
                "regions_checked": [[hex(s), hex(e), w] for s, e, w in regions],
            }}


def check_uboot_slot(loader: bytes, boot: dict) -> dict:
    """The slot must hold the chosen variant (the device record's, or a test kit's), behind a Rockchip LOADER
    header."""
    first = (UBOOT_SLOT_SECTOR - LOADER_FIRST_SECTOR) * SECTOR
    slot = loader[first:first + UBOOT_SLOT_SECTORS * SECTOR]
    found = sha256_bytes(slot)
    if found != boot["slot_sha256"]:
        raise BuildError(f"U-Boot slot holds {found}, but {boot['variant_chosen_by']} says "
                         f"variant {boot['variant_name']} {boot['slot_sha256']}")
    if slot[:8] != b"LOADER  ":
        raise BuildError("the U-Boot slot does not start with a Rockchip LOADER header")
    return {"variant": boot["variant_name"], "chosen_by": boot["variant_chosen_by"], "slot_sha256": found,
            "malloc_clear": boot["variant"]["malloc_clear"], "config": boot["files"]["config_rel"],
            # What logger.sh prints as u_boot_slot=: the first copy's header CRC field.
            "slot_header_crc32": f"{struct.unpack('<I', slot[0x18:0x1c])[0]:08x}"}


# ------------------------------------------------------------------- DTB ---

def native_timing(blob: bytes) -> tuple:
    """Finds the timing named by display-timings/native-mode: (path, properties)."""
    def cell(props, name):
        offset, length = props[name]
        if length != 4:
            raise BuildError(f"{name} is not one cell")
        return struct.unpack(">I", blob[offset:offset + 4])[0]

    nodes = fdt_nodes(blob)
    found = []
    for path, props in nodes:
        if path.endswith("/display-timings") and "native-mode" in props:
            want = cell(props, "native-mode")
            found += [(p, q) for p, q in nodes
                      if p.startswith(path + "/") and "phandle" in q and cell(q, "phandle") == want]
    if len(found) != 1:
        raise BuildError(f"expected one native display timing, found {len(found)}")
    return found[0]


def fdt_u32(blob: bytes, props: dict, name: str, path: str = "") -> int:
    offset, length = props[name] if name in props else (None, None)
    if offset is None:
        raise BuildError(f"{path}: no {name}")
    if length != 4:
        raise BuildError(f"{path}: {name} is not one cell")
    return struct.unpack(">I", blob[offset:offset + 4])[0]


def kernel_tree_name(pins: dict) -> str:
    """The 7.2 tree's name on BOOT: KERNEL_TREE_NAME with the stem of the pins' kernel.tree (g7/a10mini-v4-g7.dtb:
    rk3326-pp-a10mini-v4-g7.dtb)."""
    stem = os.path.basename(pins["kernel"]["tree"])[:-len(".dtb")]
    name = KERNEL_TREE_NAME.format(stem=stem)
    if not DTB_FILE_NAME.fullmatch(name):
        raise BuildError(f"pins kernel.tree {pins['kernel']['tree']!r}: not a .dtb of plain characters")
    return name


# ------------------------------------------------------- the default pair ---

def load_default(path: str) -> dict:
    """devices/<name>/default.json: the device's default (the loader, kernel and tree that have booted on it) and an
    optional candidate (picked, not booted). Returns {where, sha256, default, candidate}."""
    where = os.path.relpath(path, REPO_ROOT) if os.path.isabs(path) else path
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        spec = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise BuildError(f"default: cannot read {where}: {exc}")
    if not isinstance(spec, dict) or spec.get("format") != 2 or not {"format", "default"} <= set(spec) <= {
            "format", "default", "candidate"}:
        raise BuildError(f"default: {where}: format 2 with default and an optional candidate")
    for key in ("default", "candidate"):
        pair = spec.get(key)
        if pair is not None and not (isinstance(pair, dict) and set(DEFAULT_PARTS) <= set(pair) <= {
                *DEFAULT_PARTS, "picked"} and all(isinstance(pair[p], dict) for p in DEFAULT_PARTS)):
            raise BuildError(f"default: {where}: {key} is null or has {list(DEFAULT_PARTS)}")
    if spec["default"] is None and spec.get("candidate") is None:
        raise BuildError(f"default: {where}: default is null, so the candidate is needed")
    return {"where": where, "sha256": sha256_bytes(raw), "default": spec["default"],
            "candidate": spec.get("candidate")}


def choose_pair(dflt: dict, kit, candidate: bool) -> dict:
    """The pair the image is built on: the default, or the candidate while the device has none (a test image, or the
    plain image asked for with --candidate). Returns dflt with pair and on_candidate."""
    where = dflt["where"]
    if candidate and (kit is not None or dflt["default"] is not None):
        raise BuildError(f"--candidate: only a plain image of a device with no default yet is built on its candidate "
                         f"({where} {'has a default' if dflt['default'] is not None else 'with a test kit'})")
    if kit is None and dflt["default"] is None and not candidate:
        raise BuildError(f"default: {where} names no default yet (a candidate only): its plain image is built on the "
                         "candidate only when asked (--candidate)")
    on_candidate = dflt["default"] is None
    return dict(dflt, pair=dflt["candidate" if on_candidate else "default"], on_candidate=on_candidate)


def check_pair(dflt: dict, pins: dict, variant: str) -> None:
    """The chosen pair must be what the pins build: the device's U-Boot variant, the pinned Image and the device's
    tree."""
    which, pair, kp = "candidate" if dflt["on_candidate"] else "default", dflt["pair"], pins["kernel"]
    for got, want, what in ((pair["loader"].get("variant"), variant, "loader variant"),
                            (pair["kernel"].get("image_sha256"), kp["pins"][kp["image"]], f"kernel ({kp['image']})"),
                            (pair["device_tree"].get("sha256"), kp["pins"][kp["tree"]], f"device tree ({kp['tree']})"),
                            (pair["device_tree"].get("file"), kernel_tree_name(pins), "device tree's name")):
        if got != want:
            raise BuildError(f"default: {dflt['where']}: the {which}'s {what} is {got}, the pins' {want}")


def default_summary(dflt: dict) -> str:
    """One line: the default pair and the candidate (build-tool output)."""
    def pair(p):
        return (f"loader {p['loader']['variant']}, kernel {p['kernel']['release']}, "
                f"device tree {p['device_tree']['file']}")
    return (f"{pair(dflt['default']) if dflt['default'] else 'none yet (no boot record)'}; "
            f"candidate: {pair(dflt['candidate']) if dflt['candidate'] else 'none'}")


# ---------------------------------------------------------- BOOT's texts ---

BOOT_TEXT_NAME = re.compile(r"\.?[A-Za-z0-9][A-Za-z0-9._-]{0,31}")


def check_boot_texts(texts: dict, where: str) -> dict:
    """The data's boot_files: {name: text}, small printable ASCII files written on BOOT as they are."""
    for name, text in texts.items():
        if not BOOT_TEXT_NAME.fullmatch(name) or name.lower() in (KERNEL_NAME.lower(), BOOT_README_NAME.lower()):
            raise BuildError(f"{where}: boot_files: {name!r} is not a plain file name of its own")
        if not isinstance(text, str) or len(text) > 256 or not re.fullmatch(r"[ -~\n]*", text):
            raise BuildError(f"{where}: boot_files: {name} is not short printable ASCII text")
    return dict(texts)


def check_boot_text_names(texts: dict, reserved: set, where: str) -> None:
    """No boot_files name is one the builder writes on BOOT itself (reserved: the kernel, the uImage, Linux's tree, the
    extlinux folder, the SD tuning files, the README), compared without case as FAT does: a data file never replaces
    a file of the image's own."""
    names = {name.lower() for name in reserved}
    for name in texts:
        if name.lower() in names:
            raise BuildError(f"{where}: boot_files: {name} is a file the builder writes on BOOT")


def compose_bootargs(word: str, kernel_args: list, testlog: bool, rotation: int = DEFAULT_ROTATION,
                     screen=None, test_words=()) -> str:
    """The bootargs line: BOOTARGS with the root word as the loader gives it (common.system_root_words: the system
    partition and the start's boot control words), frontend=<word>, the device record's kernel_args, and
    a test kit's frontend words (test_words) and TESTLOG_WORD last in a test image. rotation (display.rotation_degrees) 0: fbcon=rotate:0 in place of
    BOOTARGS's rotate:2, and ROTATE_WORD after frontend=. screen (display.width_px and height_px), (width, height):
    SCREEN_WORD after those; None, no word."""
    base = BOOTARGS
    if rotation != DEFAULT_ROTATION:
        if BOOTARGS.split().count(FBCON_ROTATE[DEFAULT_ROTATION]) != 1:
            raise BuildError(f"BOOTARGS must have {FBCON_ROTATE[DEFAULT_ROTATION]} once")
        base = " ".join(FBCON_ROTATE[rotation] if w == FBCON_ROTATE[DEFAULT_ROTATION] else w for w in BOOTARGS.split())
    words = common.system_root_words(base.split())
    return " ".join([*words, f"frontend={word}", *([ROTATE_WORD] if rotation == 0 else []),
                     *([SCREEN_WORD.format(*screen)] if screen else []), *kernel_args,
                     *(list(test_words) + [TESTLOG_WORD] if testlog else [])])


def check_lz4_on_boot(system: dict, kernel_info: dict, support: dict, regions: list,
                      decoder: str, work_dir: str) -> dict:
    """Every uImage in the system's /boot (system: {path below /boot: bytes}): only the builder's own name, and it
    must be the kernel beside it (check_lz4_uimage, with that Image)."""
    names = [n for n in system if n.lower().endswith(".uimg")]
    if names != [UIMAGE_NAME] or KERNEL_NAME not in system:
        raise BuildError(f"/{SYSTEM_BOOT_DIR} has uImages {names}; only {UIMAGE_NAME}, beside {KERNEL_NAME}")
    return check_lz4_uimage(system[UIMAGE_NAME], system[KERNEL_NAME], kernel_info, support, regions,
                            decoder, work_dir)


# ------------------------------------------------- the family's steps ---
# image/pipeline.py runs them in its order: each takes the build's names as keyword arguments and returns its
# own (locals()).

def check_device_part(part: dict, where: str) -> None:
    """The device part's own keys: chip (the chip-wide pins file), image_prefix, device (its folder and pinned files),
    kernel (the device's 7.2 tree: tree, pins {tree: sha256}). Nothing else: what every RK3326 device takes is in the
    chip part."""
    extra = sorted(set(part) - DEVICE_PART_KEYS)
    if extra:
        raise BuildError(f"{where}: {', '.join(extra)}: not a key of a device part "
                         f"({', '.join(sorted(DEVICE_PART_KEYS))})")
    chip = part.get(common.CHIP_KEY)
    if not (isinstance(chip, str) and common.CHIP_FILE.fullmatch(chip)) or chip == where:
        raise BuildError(f"{where}: chip must name the chip-wide pins file, chips/<chip>/chip.json")
    for key in ("image_prefix", "device", "kernel"):
        if key not in part:
            raise BuildError(f"{where}: a device part has its own {key}")
    kernel = part["kernel"]
    if not isinstance(kernel, dict) or set(kernel) != {"tree", "pins"} or not isinstance(kernel["pins"], dict) or \
            kernel["tree"] not in kernel["pins"] or not common.inside(kernel["tree"]) or \
            not str(kernel["tree"]).endswith(".dtb"):
        raise BuildError(f"{where}: kernel holds the device's 7.2 tree: tree (a .dtb of the kernel folder) and pins "
                         "{tree: sha256}")


def load_pins() -> dict:
    """The device's pins: its own part (MANIFEST, the file its device.json names) merged with the chip part it names
    (common.load_pins_parts), under REPO_ROOT (tests point it at a copy), and the test words (common.load_test_words:
    this repository's manifest/test-words.json, which TEST_WORD_NAMES is made of)."""
    pins = common.load_pins_parts(REPO_ROOT, MANIFEST, check_device_part)
    loader = pins["loader"]
    if tuple(loader["range_sectors"]) != (LOADER_FIRST_SECTOR, LOADER_END_SECTOR - 1):
        raise BuildError(f"{MANIFEST}: loader range {loader['range_sectors']} is not "
                         f"{LOADER_FIRST_SECTOR}-{LOADER_END_SECTOR - 1}")
    slots = [p for p in loader["pieces"] if p.get(UBOOT_SLOT_PIECE) is True]
    if len(slots) != 1:
        raise BuildError(f"{MANIFEST}: the loader range has {len(slots)} pieces {UBOOT_SLOT_PIECE}, expected one")
    pins["test_words"] = common.load_test_words()
    return pins


def kernel_page_size(config_path: str) -> int:
    """The kernel's page size from its .config (CONFIG_ARM64_<n>K_PAGES=y)."""
    found = [size for symbol, size in wireless_lib.PAGE_SIZE_SYMBOLS.items()
             if read_kconfig(config_path).get(symbol) == "y"]
    if len(found) != 1:
        raise BuildError(f"{config_path}: no single CONFIG_ARM64_*K_PAGES=y")
    return found[0]


def load_kernel(pins: dict, kernel_dir: str) -> dict:
    """The pinned 7.2 Image and the device's tree from kernel_dir (default the pins' kernel.default_dir), each its
    pin; the Image's banner names the release the pins give (uname_r); its .config (pins kernel.config) gives the
    page size. Returns {blob, path, tree_blob, tree_path, release, banner, kernels} (kernels: the shared code's view,
    {"Image": {report, raw, page_size}})."""
    kp = pins["kernel"]
    out = {}
    for key, rel in (("image", kp["image"]), ("tree", kp["tree"])):
        path = os.path.join(kernel_dir, *rel.split("/"))
        if not os.path.isfile(path):
            raise BuildError(f"{path} is missing: run {kp['built_by']}")
        with open(path, "rb") as fh:
            blob = fh.read()
        if sha256_bytes(blob) != kp["pins"][rel]:
            raise BuildError(f"{rel}: hash {sha256_bytes(blob)}, not the pinned {kp['pins'][rel]} ({MANIFEST})")
        out[key] = (path, blob)
    config = os.path.join(REPO_ROOT, kp["config"])
    if sha256_file(config) != kp["config_sha256"]:
        raise BuildError(f"{kp['config']}: hash does not match the pins' kernel.config_sha256")
    banner = re.search(rb"Linux version [^\0\n]*", out["image"][1])
    release = kp["uname_r"][kp["image"]]
    if not banner or banner.group(0).decode("ascii", "replace").split()[2] != release:
        raise BuildError(f"{kp['image']}: its banner does not name {release}")
    banner = banner.group(0).decode("ascii", "replace")
    kernels = {KERNEL_NAME: {"report": {"sha256": kp["pins"][kp["image"]], "banner": banner, "source": kp["image"]},
                             "raw": out["image"][1], "page_size": kernel_page_size(config)}}
    return {"path": out["image"][0], "blob": out["image"][1], "tree_path": out["tree"][0], "tree_blob": out["tree"][1],
            "release": release, "banner": banner, "kernels": kernels}


def kit_frontend_words(pins: dict) -> list:
    """The words a test kit may add for the frontend (the chip's frontend_args, each with why; none when
    the chip lists none). check_root finds their reader in the frontend."""
    field = pins.get("frontend_args")
    return testkit.check_arg_entries(field, f"{pins[common.CHIP_KEY]}: frontend_args") if field is not None else []


def load_boot(*, boot_extra_dir, candidate, default_path, device_dir, device_facts, frontend, kernel_dir, kit, pins,
              sdtune, testlog, warnings, **_):
    """BOOT's and the loader range's inputs, all checked before anything is written: the test word (or the test
    kit's), prebuilt/, the device's boot section, BOOT's text files, the loader range and its U-Boot slot and trust
    image, the boot command, the 7.2 kernel and tree, --boot-extra, the SD power cut and the LZ4 uImage. For the root
    (image/root.py): the kernel (kernels, kernel_dir) and Wi-Fi on whenever the device's data has a wireless section
    (its USB chip); no Bluetooth. The pair comes from default.json (choose_pair, check_pair); candidate: the plain
    image of a device with no default yet, on its candidate."""
    if frontend and frontend.get("logo") == "on":
        warnings.append("frontend.json asks for the U-Boot logo: the RK3326 U-Boot shows none; ignored")
    kit_variant = testkit.kit_u_boot_variant(kit)
    frontend_words = []
    if kit is not None:
        if testlog is not None or boot_extra_dir is not None:
            raise BuildError("a test kit says the test words and the test files: no --testlog or --boot-extra with it")
        kit_testlog, frontend_words, boot_extra_dir = testkit.kit_test_words(kit, TESTLOG_WORD,
                                                                             kit_frontend_words(pins))
        testlog = "on" if kit_testlog else "off"
    testlog, testlog_chosen_by = testkit.choose_testlog(testlog, frontend, bool(boot_extra_dir))
    if kit:
        testlog_chosen_by = f"the test kit {kit['name']} ({kit['where']})"

    verify_prebuilt(REPO_ROOT, pins["prebuilt"])
    boot = load_boot_record(device_dir, pins, kit_variant)
    dflt = choose_pair(load_default(default_path or os.path.join(device_dir, DEFAULT_NAME)), kit, candidate)
    notices = [f"the device has no default yet ({dflt['where']}): this image boots the candidate pair"] \
        if dflt["on_candidate"] else []
    # The loader's name on BOOT's card.txt (release.card_text): the U-Boot variant's build, such as t4.
    loader_name = boot["variant"]["loader"]
    # The root's Wi-Fi: the device's USB chip, whenever its data has a wireless section; no Bluetooth on the RK3326.
    wireless_on = wireless_lib.WIRELESS_KEY in device_facts["data"]["data"]
    bluetooth_on = False
    boot_texts = check_boot_texts(device_facts["data"]["data"].get("boot_files") or {}, device_facts["source"])
    warnings += boot["warnings"]
    kernel_format = boot["record"]["kernel_format"]
    lz4_support = check_lz4_support(boot)
    for line in warnings:
        print(f"WARNING: {line}", file=sys.stderr)
    loader = assemble_loader(REPO_ROOT, pins["loader"], dict(boot["variant"], slot_pin=boot["files"]["slot_pin"]))
    u_boot_report = check_uboot_slot(loader, boot)
    u_boot_report["trust"] = trust_report(loader)
    first = (UBOOT_SLOT_SECTOR - LOADER_FIRST_SECTOR) * SECTOR
    slot = loader[first:first + UBOOT_SLOT_SECTORS * SECTOR]
    boot_command_report = check_boot_command(slot, lz4_support, sdtune)
    u_boot_dtb = common.read_pinned(REPO_ROOT, boot["files"]["dtb_pin"], "U-Boot's tree")

    # Linux 7.2: the Image and the device's tree.
    kernel_dir = kernel_dir or os.path.join(REPO_ROOT, pins["kernel"]["default_dir"])
    kernel = load_kernel(pins, kernel_dir)
    check_pair(dflt, pins, boot["record"]["u_boot"]["variant"])
    kernel_blob, kernel_path, kernels = kernel["blob"], kernel["path"], kernel["kernels"]
    kernel_tree = kernel["tree_blob"]
    kernel_dtb_name = kernel_tree_name(pins)
    builder_names = {KERNEL_NAME, kernel_dtb_name, SDTUNE_NAME, SDTUNE_TEMP_NAME, UIMAGE_NAME, BOOT_README_NAME,
                     EXTLINUX_DIR, release_lib.CARD_FILE}
    check_boot_text_names(boot_texts, builder_names, device_facts["source"])
    extra = None
    if boot_extra_dir:
        extra = testkit.load_boot_extra(boot_extra_dir, builder_names | set(boot_texts))
    dtb_size = len(kernel_tree)
    kernel_info = inspect_kernel(kernel_blob, dtb_size)
    if int(kernel_info["text_offset"], 16) != 0:
        raise BuildError(f"{pins['kernel']['image']}: text_offset {kernel_info['text_offset']}, not a mainline Image")
    sd_powercut = boot["record"].get(SD_POWERCUT_KEY)
    sd_powercut_report = None
    if sd_powercut:
        sd_powercut_report = check_sd_powercut(sd_powercut, kernel_tree, kernel_dtb_name, kernel_blob)
    lz4_tool = find_tool("lz4")
    uimage = make_lz4_uimage(kernel_path, kernel_blob, lz4_tool, kernel_info)

    return locals()


def kernel_words(*, boot, boot_command_report, device_facts, frontend_words, kernel_blob, kernel_dtb_name, kernel_info,
                 kernel_tree, sdtune, slot, testlog, u_boot_dtb, uimage, word, **_):
    """The kernel's command line (bootargs) checked and written into the extlinux files (extlinux_conf): the uImage,
    and the raw Image as the fallback; the system's /boot (system_boot: the kernels, the tree, the extlinux files);
    the boot command's whole memory layout with those files (check_memory)."""
    kernel_args_report = check_kernel_args(boot["kernel_args"], kernel_blob)
    screen_report = check_display_size_dtb(boot["screen"], kernel_tree, kernel_dtb_name)
    bootargs = compose_bootargs(word, boot["kernel_args"], testlog, boot["rotation"], boot["screen"], frontend_words)
    extlinux_files = {
        EXTLINUX_NAME: extlinux_conf(bootargs, UIMAGE_NAME, kernel_dtb_name, "1", sdtune),
        EXTLINUX_FALLBACK_NAME: extlinux_conf(bootargs, KERNEL_NAME, kernel_dtb_name, "fallback", sdtune),
    }
    # The system's /boot, in the order the files go on the root: the raw Image, the uImage, the tree, the extlinux
    # files (paths below /boot).
    system_boot = {KERNEL_NAME: kernel_blob, UIMAGE_NAME: uimage, kernel_dtb_name: kernel_tree, **extlinux_files}
    kernel_bytes = {"uimage": len(uimage), "image": len(kernel_blob)}
    sizes = {"scriptaddr": max(len(d) for d in extlinux_files.values()), "fdt_addr_r": len(kernel_tree),
             "kernel_addr_r": [kernel_bytes[s["kernel"]] for s in boot_command_report["sysboots"]]}
    memory = check_memory(slot, boot_command_report["command"], sizes, u_boot_dtb)
    run = int(kernel_info["booti_run_address"], 16)
    end = run + int(kernel_info["image_size"], 16)
    for f_start, f_end, what in FORBIDDEN:
        if run < f_end and f_start < end:
            raise BuildError(f"the kernel at its run address {run:#x}-{end:#x} overlaps {what}")
    memory["kernel_run"] = [hex(run), hex(end)]
    boot_command_report["memory"] = memory
    return locals()


def identify(*, boot, extra, kit_variant, name, sdtune, system_boot, testlog, **_):
    """The boot module's part of the build id (root.identify): SD tuning, the boot extras and the system's /boot files
    (the extlinux files carry the test word: a test image's root differs from the plain one's there); and the image's
    label: a test image has "-test" after the frontend's name, a --boot-extra kit its label after that, a kit's U-Boot
    variant "-uboot-<variant>" last. The U-Boot variant is not in the build id, so the images of two variants have the
    same root and differ in the U-Boot slot and BOOT's card.txt (which names the loader) only."""
    boot_identity = {"extlinux": True,
                     "system_boot": {rel: sha256_bytes(data) for rel, data in system_boot.items()}}
    if sdtune:
        boot_identity["sd_tuning_cache"] = True
    if extra:
        boot_identity["boot_extra"] = {"spec_sha256": extra["spec_sha256"],
                                       "files": [[name_, sha] for _full, name_, sha in extra["files"]]}
    image_label = name + ("-test" if testlog else "") + (f"-{extra['label']}" if extra else "") + (
        f"-uboot-{boot['variant_name'].lower()}" if kit_variant is not None else "")
    return {"boot_identity": boot_identity, "image_label": image_label}


def root_files(*, boot, dtb_size, extlinux_files, frontend_words, kernel_info, kernel_tree, lz4_support, lz4_tool,
               sd_powercut, sd_powercut_report, stage, system_boot, testlog, work_dir, **_):
    """The boot module's own files on the root (root.stage_base, then this, then root.stage_root): the system's /boot
    (the kernels, the tree and the extlinux files, which the loader reads from the system partition), checked (the
    extlinux files, test words, the LZ4 kernel with U-Boot's decoder); and the SD power cut's settings
    (SD_POWERCUT_CONF), from the boot section's reboot_sd_powercut, for every reboot."""
    extlinux_checked = check_extlinux_files(system_boot)
    test_words_in_system = testkit.check_test_words(system_boot, testlog, TEST_WORD_NAMES)
    for target_name, data in extlinux_files.items():
        if testkit.find_test_words(data.decode("ascii"), TEST_WORD_NAMES) != (
                list(frontend_words) + [TESTLOG_WORD] if testlog else []):
            raise BuildError(f"{target_name} must have {TESTLOG_WORD} (after the kit's frontend words) exactly when "
                             "it is a test image")
    run = int(kernel_info["booti_run_address"], 16)
    regions = dtb_reserved_regions(kernel_tree) + [
        (DTB_LOADADDR, DTB_LOADADDR + dtb_size, "the DTB"),
        (SDTUNE_ADDR, SDTUNE_ADDR + SDTUNE_BYTES, "the SD tuning record"),
        (run, run + int(kernel_info["image_size"], 16), "the kernel with its BSS")]
    decoder = build_lz4_host_decoder(work_dir, find_tool("cc"), REPO_ROOT)
    lz4_report = check_lz4_on_boot(system_boot, kernel_info, lz4_support, regions, decoder, work_dir)
    lz4_report["lz4_tool"] = tool_version([lz4_tool, "--version"])
    lz4_report["lz4_args"] = list(LZ4_ARGS)
    system_boot_report = common.stage_system_boot(stage, system_boot)
    extlinux_report = {name_: dict(extlinux_checked[name_], sha256=sha256_bytes(data), text=data.decode("ascii"),
                                   path=f"/{SYSTEM_BOOT_DIR}/{name_}")
                       for name_, data in extlinux_files.items()}
    if sd_powercut:
        conf = sd_powercut_conf(sd_powercut, boot["sd_powercut_origin"])
        target = os.path.join(stage, SD_POWERCUT_CONF)
        if os.path.lexists(target):
            raise BuildError(f"{SD_POWERCUT_CONF} is already on the root: only the builder writes it")
        with open(target, "w") as fh:
            fh.write(conf)
        os.chmod(target, 0o644)
        sd_powercut_report.update({
            "file": "/" + SD_POWERCUT_CONF, "sha256": sha256_bytes(conf.encode()),
            "host": sd_powercut["host"], "second_host": sd_powercut.get("second_host"), "driver": sd_powercut["driver"], "ms": sd_powercut["cut_ms"],
            "regulator": sd_powercut["regulator"],
            "status": "Host-checked against the 7.2 tree and Image; this image's every-reboot use of it is host-checked "
                      "only until the image is booted."})
    return {"sd_powercut_report": sd_powercut_report, "extlinux_report": extlinux_report, "lz4_report": lz4_report,
            "system_boot_report": system_boot_report, "test_words_in_system": test_words_in_system}


def check_root(*, frontend, frontend_words, stage, **_):
    """A test kit's frontend words against their readers in the staged frontend (testkit.check_frontend_words)."""
    return {"frontend_words_report": testkit.check_frontend_words(stage, frontend, frontend_words)}


def boot_files(*, boot_stage, boot_texts, extra, release, testlog, **_):
    """BOOT's files written to boot_stage in the order they go on the FAT: the device data's text files, README.txt,
    card.txt (release.card_text) and a kit's --boot-extra files; nothing of the kernel or extlinux (those are in the system's /boot). fat_files and
    fat_dirs for the FAT."""
    os.makedirs(boot_stage)
    files = [(text_name, text.encode("ascii")) for text_name, text in boot_texts.items()]
    files.append((BOOT_README_NAME, BOOT_README.encode()))
    files.append((release_lib.CARD_FILE, release["card_text"].encode()))
    fat_files = []
    for target_name, data in files:
        target = os.path.join(boot_stage, *target_name.split("/"))
        with open(target, "wb") as fh:
            fh.write(data)
        fat_files.append((target, target_name))
    for full, extra_name, _sha in (extra["files"] if extra else ()):
        target = os.path.join(boot_stage, *extra_name.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(full, target)
        fat_files.append((target, extra_name))
    on_boot = {}
    for source, target_name in fat_files:
        with open(source, "rb") as fh:
            on_boot[target_name] = fh.read()
    kernel_files = sorted(n for n in on_boot if n.lower().split("/")[0] in (EXTLINUX_DIR, KERNEL_NAME.lower(),
                                                                            UIMAGE_NAME.lower())
                          or n.lower().endswith(".dtb"))
    if kernel_files:
        raise BuildError(f"BOOT holds {kernel_files}: the kernel, its tree and extlinux are in the system's "
                         f"/{SYSTEM_BOOT_DIR}")
    test_words_on_boot = testkit.check_test_words(on_boot, testlog, TEST_WORD_NAMES)
    fat_dirs = tuple(extra["dirs"]) if extra else ()
    return locals()


def manifest_part(*, boot, boot_command_report, bootargs, dflt, extlinux_report, extra, frontend,
                  frontend_words_report, kernel, kernel_args_report, kernel_dir, kernel_dtb_name, kernel_format,
                  kernel_info, kernel_tree, kit, loader, lz4_report, notices, on_boot, pins, screen_report,
                  sd_powercut_report, sdtune, system_boot_report, test_words_in_system, test_words_on_boot, testlog,
                  testlog_chosen_by, u_boot_report, **_):
    """The boot module's part of the manifest (pipeline.build: after build_id, image, image_sha256 and image_bytes;
    the layout and the root's part, root.manifest_part, follow)."""
    kp = pins["kernel"]
    return {
        "status": (frontend.get("image_status", "Host-checked only: this exact build has not been booted.") if frontend else
                   "Host-checked only. Text menu and frontend slot, with no game frontend and no "
                   "libraries. This exact build has not been booted."),
        "device_default": dict({"file": dflt["where"], "sha256": dflt["sha256"], "default": dflt["default"],
                                "candidate": dflt["candidate"], "summary": default_summary(dflt), "notices": notices,
                                "built_from_default": kit is None},
                               **({"pair": "candidate"} if dflt["on_candidate"] else {})),
        "kernel": {
            "release": kernel["release"],
            "image": kernel_info,
            "image_sha256": kp["pins"][kp["image"]],
            "file": kp["image"],
            "dir": os.path.relpath(kernel_dir, REPO_ROOT) if os.path.realpath(kernel_dir).startswith(
                os.path.realpath(REPO_ROOT) + os.sep) else kernel_dir,
            "built_by": kp["built_by"],
            "config": kp["config"],
            "config_sha256": kp["config_sha256"],
            "device_tree": {"file": kernel_dtb_name, "from": kp["tree"], "sha256": kp["pins"][kp["tree"]],
                            "bytes": len(kernel_tree)},
        },
        "loader": {"sectors": [LOADER_FIRST_SECTOR, LOADER_END_SECTOR - 1], "sha256": sha256_bytes(loader)},
        "testlog": {
            "test_image": testlog,
            "chosen_by": testlog_chosen_by,
            "word": TESTLOG_WORD if testlog else None,
            "frontend_words": frontend_words_report,
            "test_words_on_boot": test_words_on_boot,
            "test_words_in_system": test_words_in_system,
            "what": "A test boot (the last pp_testlog= word is exactly pp_testlog=1) writes the boot record "
                    "to GAMES's PaperPlane/logs (BOOT/logs only when GAMES cannot be written); a plain boot "
                    "writes no record, csv or counter "
                    "(system/lib/paperplane/logger.sh, shutdown.sh). Built, not booted.",
        },
        "boot_readme_sha256": sha256_bytes(BOOT_README.encode()),
        "boot_files": {name: {"sha256": sha256_bytes(data), "bytes": len(data)} for name, data in on_boot.items()},
        "bootargs": bootargs,
        "dtb": {"kernel": kernel_dtb_name, "kernel_sha256": sha256_bytes(kernel_tree), "bytes": len(kernel_tree)},
        "u_boot_sha256": u_boot_report["slot_sha256"],
        "u_boot": dict(u_boot_report, pins_file=boot["files"]["pins_file"], loader=boot["files"]["loader"],
                       boot_command=boot_command_report),
        "extlinux": {
            "files": extlinux_report,
            "read_by": "U-Boot's built-in boot command (chips/rk3326/loader-mainline/paperplane.env), from /boot in "
                       "the system partition the boot control record names (APPEND: root=/dev/mmcblk0p${pp_slot} "
                       "${pp_bc})",
        },
        "system_boot": system_boot_report,
        "boot_record": {
            "file": f"{boot['source']} {BOOT_RECORD_KEY}",
            "sha256": boot["sha256"],
            "soak": boot["record"].get("soak"),
            "kernel_args": kernel_args_report,
            **({"display_size": screen_report} if screen_report else {}),
        },
        "kernel_format": kernel_format,
        "reboot_sd_powercut": sd_powercut_report,
        "lz4_kernel": dict(lz4_report, status=(
            "Host-checked only: the boot guards passed. "
            "On the device: see boot_record.soak.")),
        "sd_tuning_cache": sdtune and {
            "file": SDTUNE_NAME,
            "written_by": "/lib/paperplane/logger.sh after the first frame, only when the kernel's "
                          "record changed",
            "read_by": "U-Boot's boot command (pp_sdtune), passed by the extlinux files' APPEND "
                       f"({EXTLINUX_SDTUNE})",
            "off": f"an image built without it (build(sdtune=False)): the extlinux files have no {EXTLINUX_SDTUNE}, "
                   "a full scan on every boot",
        },
        "boot_extra": extra and {
            "label": extra["label"],
            "spec_sha256": extra["spec_sha256"],
            "comment": extra["spec"].get("comment"),
            "files_sha256": {name_: sha for _full, name_, sha in extra["files"]},
        },
    }


def loader_bytes(*, loader, **_):
    """The bytes written at LOADER_FIRST_SECTOR."""
    return loader


def check_written(*, image_sha, **_):
    """Nothing to check after the write."""
    return {}


def build(out_dir: str, work_dir: str, frontend_dir: str = None, boot_extra_dir: str = None, sdtune: bool = True,
          testlog: str = None, kernel_dir: str = None, libs_dir: str = None, mesa_dir: str = None,
          kit_dir: str = None, dev_version: int = None, update_url: str = None, built_from: dict = None,
          candidate: bool = False, default_path: str = None) -> dict:
    """frontend_dir: an external frontend; without one the image has the text menu only, and no libraries.
    boot_extra_dir: a folder with a boot-extra.json, test files for BOOT (testkit.load_boot_extra).
    sdtune: the extlinux files pass the SD tuning cache's word (BOOT's sdtune.bin, read by the boot command) to the
    kernel. False leaves it out.
    testlog: "on" (a test image: TESTLOG_WORD in the extlinux files) or "off"; None takes choose_testlog's default. The
    root is the same either way.
    kernel_dir: the kernel folder (default the pins' kernel.default_dir); libs_dir, mesa_dir: the library set and
    Mesa's install tree when not at the pins' default_dir (a frontend image only). kit_dir: a test kit
    (testkit.load_kit), in place of testlog and boot_extra_dir. dev_version: a test kit image's development version
    0.0.<dev_version> (release.load_version; default 1); update_url: its update server's address
    (release.load_update_urls; default release.json's URLs). built_from: the commits the build came from
    (tools/build_image.py), recorded in the manifest only. candidate: the plain image of a device with no default yet,
    on its candidate pair. default_path: the default file (default: the device's own)."""
    # One sequence for every device (image/pipeline.py) with this module's steps (above) and its LAYOUT.
    return pipeline.build(sys.modules[__name__], locals())


DEFAULT_WORK = os.path.join("work", "diag-build")


def default_out(device: str) -> str:
    """tools/build_image.py --out for an RK3326 device: dist/ (where the tests look for the text menu's image)."""
    return "dist"


def cli_build(out_dir: str, work_dir: str, frontend_dir: str = None, kit_dir: str = None,
              dev_version: int = None, update_url: str = None, built_from: dict = None,
              candidate: bool = False) -> dict:
    """tools/build_image.py's build (the one CLI for every device): the device's image with a frontend or the text
    menu's, and with a test kit its test image (dev_version: its development version's N; update_url: its update
    server's address; candidate: a device with no default yet, its plain image on the candidate). Everything else
    from the device's data and pins."""
    return build(out_dir, work_dir, frontend_dir, kit_dir=kit_dir, dev_version=dev_version,
                 update_url=update_url, built_from=built_from, candidate=candidate)


def summary_lines(manifest: dict) -> list:
    """The boot module's lines of the build's summary (pipeline.summary): the test word, the kernel, U-Boot, the
    default and its notices."""
    dflt = manifest["device_default"]
    lines = [
        f"Testlog:  {'on, a test image' if manifest['testlog']['test_image'] else 'off, a plain image'} "
        f"({manifest['testlog']['chosen_by']})",
        f"Kernel:   Linux {manifest['kernel']['release']}, {manifest['kernel_format']}"
        f" ({UIMAGE_NAME} {manifest['lz4_kernel']['sha256'][:8]}, Image fallback); tree {manifest['dtb']['kernel']}",
        f"U-Boot:   variant {manifest['u_boot']['variant']} {manifest['u_boot']['slot_sha256'][:8]}"
        f" (malloc clear {'on' if manifest['u_boot']['malloc_clear'] else 'off'}; "
        f"trust {manifest['u_boot']['trust']['kind']} {manifest['u_boot']['trust']['sha256'][:8]})",
        f"Default:  {dflt['summary']} ({dflt['file']})",
    ]
    if dflt["built_from_default"] and dflt.get("pair") == "candidate":
        lines.append("          this image is the candidate (no default yet)")
    return lines + [f"Notice:   {line}" for line in dflt["notices"]]
