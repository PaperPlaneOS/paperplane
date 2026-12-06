#!/usr/bin/env python3
"""The RK3326 boot module (family rk3326-bootini: the A10 Mini V4, the R36S V30): the loader range and BOOT of the
device's image, Linux 7.2 started by U-Boot's boot.ini. Run through tools/build_image.py --device a10mini-v4|r36s.

These are the chip's own steps of image/pipeline.py; the root is image/root.py's. U-Boot takes the file of boot.ini's
first 'load ... .dtb' line as its own device tree (board.c load_dtb_from_boot_ini): that line loads
the vendor tree with the data's u_boot_dtb edits, and the 7.2 tree is loaded over it for the kernel.

With --kernel lz4, boot.ini runs bootm on Image-lz4.uimg only when the file is the size written here, and otherwise
boots the raw Image with booti. bootm resets the board, with no fallback, on a payload that fails to decode or is too
large, so the builder refuses an LZ4 image unless the U-Boot variant supports it (check_lz4_support), the uImage
decodes to the kernel with room below kernel_addr_c (check_lz4_uimage), the script has one guarded bootm and a booti
fallback (check_bootm_rules) and the slot holds the recorded U-Boot (check_uboot_slot).
"""

from __future__ import annotations

import ast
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
    SECTOR, LOGO_CHOICES, UIMAGE_NAME, BuildError, sha256_bytes, sha256_file, find_tool, parse_address,
    check_lz4_frame, build_lz4_host_decoder, host_decode_lz4, fdt_nodes, fdt_cells, tool_version,
    DISPLAY_SIZE_KEYS, SCREEN_WORD, check_display_size_record,
)
from image import pipeline  # noqa: E402  (the build's one sequence)
from image import testkit  # noqa: E402  (the test kits: test words, test files on BOOT)
from image import wireless as wireless_lib  # noqa: E402  (WIRELESS_KEY, PAGE_SIZE_SYMBOLS)
import rk_trustimage  # noqa: E402  (tools/rk_trustimage.py on the path common.py sets: the trust image, as data)

# tools/rk_trustimage.py: the BL31-only trust image is made from the pinned one at build time.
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
# U-Boot's own device tree on BOOT is the device's dtb_name (the pins' dtb.path, a file of its folder) with the edits
# of its data's DTB_SPEC_KEY (device.json u_boot_dtb: output file name, edits, both hashes). For the V4 that is 59.98 Hz
# at 30 MHz with the Lexar SD fix (SD IO rail may start at
# 3.0 V; only the boot slot sets that rail); for the R36S its 59.94 Hz tree. U-Boot reads it (its panel and charging
# screen, the SD rail); no kernel does.
DTB_SPEC_KEY = "u_boot_dtb"
# Linux 7.2's device tree on BOOT: rk3326-pp-<the build's file stem>.dtb (the name the first 7.2 test images used).
KERNEL_TREE_NAME = "rk3326-pp-{stem}.dtb"
# U-Boot (chips/rk3326/loader/patches/1001, in variant D) powers the panel up and shows the logo
# only if BOOT has a file named exactly logo.bmp. With the logo off the same bytes ship under
# LOGO_OFF_NAME, which U-Boot's FAT lookup doesn't match, so renaming it turns it back on.
LOGO_NAME = "logo.bmp"
LOGO_OFF_NAME = "logo.bmp.off"
# Off unless the frontend's frontend.json or --logo says on (choose_logo).
DEFAULT_LOGO = "off"
BOOT_INI_SIZE = 1024
# With the SD tuning cache lines boot.ini does not fit in 1024 bytes. U-Boot's source
# command runs it by filesize, and board.c load_dtb_from_boot_ini reads 4095 bytes.
BOOT_INI_SIZE_MAX = 2048
# board.c load_dtb_from_boot_ini reads 4095 bytes and takes the first line that starts
# "load" and names a .dtb; the source command runs the whole file by filesize. Only the
# LZ4 boot.ini (--kernel lz4) may grow past BOOT_INI_SIZE_MAX, up to this.
BOOT_INI_FILE_MAX = 4095
BOOT_INI_MAGIC = "odroidgoa-uboot-config"
# SD tuning cache (kernel patch 0012). The device writes the
# kernel's 24-byte record to BOOT as SDTUNE_NAME after the first frame. boot.ini loads it
# to SDTUNE_ADDR (where ArkOS4Clone's boot.ini loads uInitrd; PaperPlane's loads nothing there),
# after zeroing 24 bytes, and reads it with setexpr as three 64-bit words: env_set_hex
# gives only hex digits, so no file content can add other words to bootargs. A missing
# file leaves bootargs as they were. U-Boot B's setexpr reads a ulong (8 bytes on arm64)
# for .l (cmd/setexpr.c get_arg).
SDTUNE_NAME = "sdtune.bin"
SDTUNE_TEMP_NAME = "sdtune.tmp"
SDTUNE_ADDR = 0x01100000
SDTUNE_BYTES = 24
NOSDTUNE_BOOT_INI_NAME = "boot.ini.nosdtune"
SDTUNE_BOOT_INI_LINES = (
    "# SD tuning cache, kernel patch 0012: the device writes sdtune.bin. "
    "boot.ini.nosdtune is this file without these lines.",
    f"mw.l 0x{SDTUNE_ADDR:08x} 0 {SDTUNE_BYTES // 4:x}",
    f"if load mmc 1:1 0x{SDTUNE_ADDR:08x} {SDTUNE_NAME} 0x{SDTUNE_BYTES:x}; then "
    f"setexpr.l pp_sdt0 *0x{SDTUNE_ADDR:08x}; setexpr.l pp_sdt1 *0x{SDTUNE_ADDR + 8:08x}; "
    f"setexpr.l pp_sdt2 *0x{SDTUNE_ADDR + 16:08x}; "
    'setenv bootargs "${bootargs} pp_sdtune=${pp_sdt0},${pp_sdt1},${pp_sdt2}"; fi',
)
# Boot-speed options (load_boot_record): the boot section of the device's data (chips/rk3326/chip.json
# device_defaults with devices/<name>/device.json; image/devicedata.py).
BOOT_RECORD_KEY = "boot"
KERNEL_FORMATS = ("raw", "lz4")
SOAK_STATES = ("pending", "passed")
# A U-Boot variant names the trust image it goes with (TRUST_KINDS; "optee" when it names none): "optee" is the
# pinned trust.img (rkbin BL31 and OP-TEE), "bl31" the same image repacked without its BL32 component
# (tools/rk_trustimage.py: the same BL31 bytes, at the same place), so a variant's loader range (its
# loader_range_sha256) covers the U-Boot slot and the trust image together.
TRUST_KINDS = ("optee", "bl31")
TRUST_SECTOR = 24576
# The U-Boot variant in the pinned loader range's slot piece (manifest loader.pieces): D. The chip's data names it
# (boot.u_boot); a test kit may name another of the chip's u_boot.variants (testkit.kit_u_boot_variant).
DEFAULT_UBOOT_VARIANT = "D"
# A variant built by tools/build_loader_rk3326.sh (mainline U-Boot proper) is named by its build's pins file
# (pins_file, its loader's outputs) and default_dir (work/loader-build/rk3326/<loader>/): uboot.img goes in the slot,
# .config is read for the facts the boot needs. Its built-in boot command (MAINLINE_BOOT_VAR, from
# chips/rk3326/loader-mainline/paperplane.env) reads the SD tuning cache, then boots EXTLINUX_NAME on BOOT, then
# EXTLINUX_FALLBACK_NAME; the builder writes both on every image whose kit names a U-Boot variant, beside boot.ini,
# so the images of two variants differ in the U-Boot slot only.
MAINLINE_BOOT_VAR = b"pp_boot="
# The slot holds four identical copies of 1 MiB (tools/rk_loaderimage.py); the environment is read from the first.
UBOOT_SLOT_COPY_BYTES = 1024 * 1024
MAINLINE_SLOT_FILE = "uboot.img"
MAINLINE_CONFIG_FILE = ".config"
MAINLINE_DTB_FILE = "u-boot.dtb"
EXTLINUX_DIR = "extlinux"
EXTLINUX_NAME = "extlinux/extlinux.conf"
EXTLINUX_FALLBACK_NAME = "extlinux/fallback.conf"
EXTLINUX_LABEL = "paperplane"
# The SD tuning cache's word as the boot command leaves it (pp_sdtune=<three hex words>, or nothing without
# sdtune.bin); U-Boot expands it in APPEND (boot/pxe_utils.c, cli_simple_process_macros). The only "$" an APPEND has.
EXTLINUX_SDTUNE = "${pp_sdtune}"
# U-Boot copies APPEND into a CONFIG_SYS_CBSIZE buffer (1024) with its NUL, before and after the expansion.
EXTLINUX_APPEND_MAX = 1023 - 64
# Memory no load address of the mainline boot may touch: BL31 (the first 2 MiB) and OP-TEE, which the trust image
# keeps at 0x08400000-0x08bfffff (the holes U-Boot D's memory map gives Linux). The mainline U-Boot's own tree must
# reserve OP-TEE's window as no-map (its u-boot.dtb, checked).
MAINLINE_FORBIDDEN = ((0x00000000, 0x00200000, "BL31"), (0x08400000, 0x08C00000, "OP-TEE"))
# Its DRAM: 1 GiB on both devices (U-Boot D's memory map).
MAINLINE_DRAM_END = 0x40000000
# The load addresses in the mainline environment, each with the room it is given: a file's own size where the
# builder knows it (the kernel tree, extlinux.conf, the uImage, the raw Image), else the room listed here (for what
# this boot never loads: the PXE file, overlays, a ramdisk), and kernel_comp_size for kernel_comp_addr_r.
MAINLINE_ADDRESS_VARS = ("scriptaddr", "pxefile_addr_r", "fdt_addr_r", "fdtoverlay_addr_r", "kernel_addr_r",
                         "ramdisk_addr_r", "kernel_comp_addr_r", "kernel_comp_size")
MAINLINE_UNUSED_ROOM = {"pxefile_addr_r": 0x10000, "fdtoverlay_addr_r": 0x10000, "ramdisk_addr_r": 0x2000000}
# The SD power cut before a warm reboot (boot.reboot_sd_powercut; check_sd_powercut_record).
# A device without the field gets no SD_POWERCUT_CONF, and shutdown.sh reboots as before.
SD_POWERCUT_KEY = "reboot_sd_powercut"
SD_POWERCUT_FIELDS = {"host", "driver", "cut_ms", "regulator"}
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
# The header's time field: the stamp of the U-Boot build (packages/u-boot-rockchip-bsp, SOURCE_DATE_EPOCH). With it,
# the builder's uImage of kernel 0245fa61 is byte for byte c4a916ee.
UIMAGE_TIME = 1791157934
# The LZ4 frame U-Boot's ulz4fn takes (lib/lz4_wrapper.c): magic, version 1, independent
# blocks. The builder asks for exactly the tested one: FLG 0x64 (version 1, independent
# blocks, content checksum, no block checksums, no content size), BD 0x70 (4 MiB blocks).
# ulz4fn reads neither checksum.
LZ4_ARGS = ("-12", "-B7", "-BI", "-c", "-q")
# The decompressed kernel may use at most this share of each limit (check_lz4_uimage).
LZ4_MARGIN = 0.5
# U-Boot's slot on the card, and its environment (include/configs/odroidgoa.h with
# CONFIG_SD_BOOT: 32 KiB at 1 MiB; env/mmc.c; no DT override in either DTB). The env there
# must stay invalid (bad CRC), so U-Boot always runs on its default environment.
UBOOT_SLOT_SECTOR = 16384
# Kernel command-line words a device turns on for itself (boot.kernel_args;
# check_kernel_args_record). They follow frontend= in bootargs, in the record's order. A device
# without the field gets none. Each is one name=value of plain characters: boot.ini is a hush
# script, so no space, quote, "$" or ";" can come from the record.
KERNEL_ARGS_KEY = "kernel_args"
KERNEL_ARG = re.compile(r"([a-z][a-z0-9_.]{0,31})=[A-Za-z0-9_.,:-]{1,32}")
# Names boot.ini or the builder sets itself: never from a record.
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
# shared with the H700's builder; checked here against the loaded DTB's native timing (check_display_size_dtb).
# A test boot: the last pp_testlog= word of the
# kernel command line is exactly pp_testlog=1, read at run time (system/lib/paperplane/common.sh
# testlog_on); only then is the boot record written to BOOT. A test image and a plain one have the
# same root and differ only in boot.ini (and boot.ini.nosdtune). The builder adds the word, last in
# bootargs, to a test image (testkit.choose_testlog: the text-menu image and --boot-extra kits by default)
# and never to a plain one (a frontend image by default).
TESTLOG_WORD = testkit.TESTLOG_WORD
TESTLOG_CHOICES = testkit.TESTLOG_CHOICES
UBOOT_SLOT_SECTORS = 8192
UBOOT_ENV_OFFSET = 0x100000
UBOOT_ENV_SIZE = 0x8000
# Linux 7.2's command line: the bootargs of the first 7.2 images less pp_ml= (the boot
# selector is gone), firmware_class.path= (the firmware is in /lib/firmware) and the 4.4-only words (the BSP's
# fiq_debugger.console_enable, its swiotlb size, its cpufreq and devfreq limits max_cpufreq, boot_cpufreq,
# max_gpufreq, max_ddrfreq: the 7.2 trees' OPP tables set those). In order: the root, read-only, init=/init;
# fbcon=rotate:2 (rotate:0 with display_rotation 0, the R36S); console on tty0; loglevel=3: error lines stay off the
# screen under the logo; the logo once in the middle (fbcon=logo-pos:center,logo-count:1, kernel patch pp-0010, as
# the H700's boot words); log_buf_len=256K, so a test boot's record holds the whole kernel log. Then frontend=, the
# device record's words and the test word (compose_bootargs); the SD tuning cache lines add pp_sdtune= only when
# sdtune.bin loads, and the LZ4 lines pp_lz=.
BOOTARGS = (
    "root=/dev/mmcblk0p2 rootfstype=ext4 rootwait ro init=/init net.ifnames=0 fbcon=rotate:2 "
    "console=tty0 quiet loglevel=3 print-fatal-signals=1 consoleblank=0 vt.global_cursor_default=0 "
    "fbcon=logo-pos:center,logo-count:1 log_buf_len=256K"
)
LOADADDR = 0x02080000
DTB_LOADADDR = 0x01F00000
ARM64_IMAGE_MAGIC = b"ARM\x64"
SZ_2M = 0x200000
# The repository: three folders above this file (image/boot/); tests point it at a copy of the inputs.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# This module's family, as chips/rk3326/chip.json names it.
FAMILY = "rk3326-bootini"
# The pins of the device being built: the device part its devices/<name>/device.json names ("pins"), set by
# tools/build_image.py; it names the chip part as "chip" (load_pins). This default is the A10 Mini V4's.
MANIFEST = os.path.join("manifest", "a10mini-v4-image-inputs.json")
DEVICE_PART_KEYS = {"comment", "format", common.CHIP_KEY, "image_prefix", "device", "dtb", "kernel"}
# Test words: never in a plain image's boot scripts (testkit.check_test_words), never in a device record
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


def assemble_loader(repo_root: str, spec: dict, variant: dict = None) -> bytes:
    """Builds sectors 64-32767 from the pieces: files in prebuilt/ (path) or a package's output in the build cache
    (package and output: U-Boot, built when missing). Everything between them is zero.
    variant: an entry of the manifest's u_boot.variants, put in the U-Boot slot in place of
    the default piece, with its trust image (variant_trust) at TRUST_SECTOR; the range is then checked against that
    variant's hash."""
    trust = variant_trust(variant) if variant else "optee"
    first, last = spec["range_sectors"]
    loader = bytearray((last + 1 - first) * SECTOR)
    end = 0
    for piece in sorted(spec["pieces"], key=lambda item: item["sector"]):
        pin = piece
        if variant and piece["sector"] == UBOOT_SLOT_SECTOR:
            pin = variant
        with open(common.pinned_file(repo_root, pin), "rb") as fh:
            data = fh.read()
        if piece["sector"] == TRUST_SECTOR and trust == "bl31":
            try:
                data = rk_trustimage.repack(data, ("BL32",))
            except rk_trustimage.TrustImageError as exc:
                raise BuildError(f"{common.pin_label(pin)}: {exc}")
        at = (piece["sector"] - first) * SECTOR
        if at < end or at + len(data) > len(loader):
            raise BuildError(f"{common.pin_label(pin)} does not fit at sector {piece['sector']}")
        loader[at:at + len(data)] = data
        end = at + len(data)
    if sha256_bytes(bytes(loader)) != (variant["loader_range_sha256"] if variant else spec["range_sha256"]):
        raise BuildError("bootloader sectors do not match the pinned hash")
    return bytes(loader)


def variant_trust(variant: dict) -> str:
    """The trust image a U-Boot variant goes with (TRUST_KINDS)."""
    trust = variant.get("trust", "optee")
    if trust not in TRUST_KINDS:
        raise BuildError(f"a U-Boot variant's trust is {trust!r}: only {', '.join(TRUST_KINDS)}")
    return trust


def trust_report(loader: bytes) -> dict:
    """The trust image in a loader range (sectors 64-32767): its components, read as data."""
    at = (TRUST_SECTOR - LOADER_FIRST_SECTOR) * SECTOR
    data = loader[at:at + rk_trustimage.COPIES * rk_trustimage.COPY_BYTES]
    try:
        parsed = rk_trustimage.read(data)
    except rk_trustimage.TrustImageError as exc:
        raise BuildError(f"the trust image at sector {TRUST_SECTOR}: {exc}")
    return {"sha256": sha256_bytes(data), "sector": TRUST_SECTOR,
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


# -------------------------------------------------------------- boot.ini ---

def boot_ini_padded_size(length: int) -> int:
    """The size a boot.ini of length bytes is padded to: 1024, 2048, or a 1 KiB multiple up
    to BOOT_INI_FILE_MAX, which U-Boot's own scan for the DTB line reads at most."""
    for size in (BOOT_INI_SIZE, BOOT_INI_SIZE_MAX, 3072):
        if length <= size:
            return size
    if length <= BOOT_INI_FILE_MAX:
        return BOOT_INI_FILE_MAX
    raise BuildError(f"boot.ini is {length} bytes, over {BOOT_INI_FILE_MAX}")


def boot_ini_text(bootargs: str, uboot_dtb: str, kernel_dtb: str, sdtune: bool = False, kernel: str = "raw",
                  uimage_size: int = None, kernel_addr_c: int = None, device_name: str = "") -> bytes:
    """boot.ini: Linux 7.2 from BOOT, in one script with no choice.

    U-Boot's own tree is the first 'load ... .dtb' line (board.c load_dtb_from_boot_ini takes that file for U-Boot
    itself). kernel "lz4": the uImage is read with a byte limit one more than its size, and bootm runs only if
    ${filesize} is exactly the size written here (both hex: cmd/itest.c compares hex numbers, fs.c sets filesize with
    env_set_hex), with the 7.2 tree over U-Boot's; a missing file, another size or a bootm that returns falls back to
    Image, the 7.2 tree and booti. pp_lz= on the command line says which path ran: 1, size or fallback. kernel "raw":
    the 7.2 tree, Image, booti. sdtune adds the SD tuning cache lines. Padded with newlines to boot_ini_padded_size."""
    lines = [BOOT_INI_MAGIC, "",
             f"# PaperPlane{' (' + device_name + ')' if device_name else ''}: Linux 7.2. Written by tools/build_image.py.",
             f'setenv bootargs "{bootargs}"']
    if sdtune:
        lines += SDTUNE_BOOT_INI_LINES
    lines += ['setenv loadaddr "0x%08x"' % LOADADDR, 'setenv dtb_loadaddr "0x%08x"' % DTB_LOADADDR,
              "# U-Boot's own device tree (U-Boot reads the first line that loads a .dtb); Linux's is loaded over it.",
              f"load mmc 1:1 ${{dtb_loadaddr}} {uboot_dtb}"]
    if kernel == "lz4":
        if not uimage_size or kernel_addr_c is None:
            raise BuildError("an LZ4 boot.ini needs the uImage size and kernel_addr_c")
        addr = f"0x{kernel_addr_c:08x}"
        lines += [
            f"# LZ4 kernel: bootm only if {UIMAGE_NAME} is this size. Off: rename it.",
            LZ4_INIT_LINE,
            f"if load mmc 1:1 {addr} {UIMAGE_NAME} 0x{uimage_size + 1:x}; then "
            "setenv pp_lzsz ${filesize}; setenv pp_lz size; fi",
            f"if itest ${{pp_lzsz}} == 0x{uimage_size:x}; then setenv pp_lz 1; fi",
            f"load mmc 1:1 ${{dtb_loadaddr}} {kernel_dtb}",
            'setenv pp_ba "${bootargs}"; setenv bootargs "${bootargs} pp_lz=${pp_lz}"',
            f"if itest.s ${{pp_lz}} == 1; then bootm {addr} - ${{dtb_loadaddr}}; setenv pp_lz fallback; fi",
            "# Fallback. pp_lz=fallback: no file, or bootm returned. pp_lz=size: wrong size.",
            FALLBACK_TAIL[0],
            f"load mmc 1:1 ${{loadaddr}} {KERNEL_NAME}",
            f"load mmc 1:1 ${{dtb_loadaddr}} {kernel_dtb}",
            FALLBACK_TAIL[1],
        ]
    elif kernel == "raw":
        lines += [f"load mmc 1:1 ${{dtb_loadaddr}} {kernel_dtb}",
                  f"load mmc 1:1 ${{loadaddr}} {KERNEL_NAME}",
                  "booti ${loadaddr} - ${dtb_loadaddr}"]
    else:
        raise BuildError(f"kernel format {kernel!r}: only {', '.join(KERNEL_FORMATS)}")
    data = ("\n".join(lines) + "\n").encode("ascii")
    size = boot_ini_padded_size(len(data))
    if kernel == "raw" and size > BOOT_INI_SIZE_MAX:
        raise BuildError(f"boot.ini is {len(data)} bytes, over {BOOT_INI_SIZE_MAX}")
    return data + b"\n" * (size - len(data))


# ------------------------------------------------- boot-speed options ---
#
# Each guard is described where it is checked: check_lz4_support, check_lz4_uimage and
# check_bootm_rules. In short: bootm of a legacy LZ4 uImage resets the board, with no
# fallback, when the payload fails to decode or is too large (common/bootm.c
# handle_decomp_error -> do_reset), and it jumps to the header's entry with no check of the
# arm64 header. U-Boot without the malloc clear leaves its 192 MiB arena as RAM held it.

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


def eval_c_int(expr: str) -> int:
    """An integer C expression of literals, << , *, + and parentheses, such as (64 << 20)."""
    tree = ast.parse(re.sub(r"\b(0x[0-9a-fA-F]+|\d+)[uUlL]*\b", r"\1", expr.strip()), mode="eval")

    def value(node):
        if isinstance(node, ast.Expression):
            return value(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.LShift, ast.Mult, ast.Add)):
            left, right = value(node.left), value(node.right)
            return left << right if isinstance(node.op, ast.LShift) else \
                left * right if isinstance(node.op, ast.Mult) else left + right
        raise BuildError(f"not a plain integer expression: {expr!r}")
    return value(tree)


def read_c_define(path: str, name: str) -> int:
    """The value of #define name in a header. Every definition there must agree, and the
    header must not #undef it."""
    with open(path) as fh:
        text = fh.read()
    if re.search(rf"^\s*#\s*undef\s+{name}\b", text, re.M):
        raise BuildError(f"{path}: #undef {name}: read the board header instead")
    values = {eval_c_int(m) for m in re.findall(rf"^\s*#\s*define\s+{name}\s+(.+?)\s*(?:/\*.*)?$", text, re.M)}
    if len(values) != 1:
        raise BuildError(f"{path}: {name} is defined {len(values)} different ways")
    return values.pop()


def mainline_variant_files(name: str, variant: dict) -> dict:
    """A variant built by tools/build_loader_rk3326.sh: its slot image and .config in its build folder
    (default_dir/<loader>/), each pinned by its pins file's outputs (with that file's lock); the variant's own sha256
    (chip lock) must be the slot image's pin. Returns {"slot_pin", "config_path", "config_sha256", "pins_file",
    "loader"}."""
    pins_file, loader = variant.get("pins_file"), variant.get("loader")
    if not (isinstance(pins_file, str) and isinstance(loader, str) and isinstance(variant.get("default_dir"), str)):
        raise BuildError(f"u_boot.variants.{name}: a mainline variant names pins_file, loader and default_dir")
    record = common.read_locked(REPO_ROOT, pins_file)
    outputs = (record.get("outputs") or {}).get(loader) or {}
    pinned = {}
    for file_name in (MAINLINE_SLOT_FILE, MAINLINE_CONFIG_FILE, MAINLINE_DTB_FILE):
        item = outputs.get(file_name)
        if not (isinstance(item, dict) and isinstance(item.get("sha256"), str)):
            raise BuildError(f"{pins_file}: outputs.{loader}.{file_name} has no sha256")
        pinned[file_name] = item
    if outputs.get("trust") != variant_trust(variant):
        raise BuildError(f"u_boot.variants.{name}: trust {variant_trust(variant)}, but {pins_file} built {loader} for "
                         f"{outputs.get('trust')}")
    if pinned[MAINLINE_CONFIG_FILE]["sha256"] != variant.get("config_sha256"):
        raise BuildError(f"u_boot.variants.{name}: config_sha256 {variant.get('config_sha256')} is not {pins_file}'s "
                         f"{MAINLINE_CONFIG_FILE} {pinned[MAINLINE_CONFIG_FILE]['sha256']}")
    if pinned[MAINLINE_SLOT_FILE]["sha256"] != variant.get("sha256"):
        raise BuildError(f"u_boot.variants.{name}: sha256 {variant.get('sha256')} is not {pins_file}'s "
                         f"{MAINLINE_SLOT_FILE} {pinned[MAINLINE_SLOT_FILE]['sha256']}")
    folder = f"{variant['default_dir']}/{loader}"
    slot = pinned[MAINLINE_SLOT_FILE]
    return {"slot_pin": {"path": f"{folder}/{MAINLINE_SLOT_FILE}", "sha256": slot["sha256"], "bytes": slot.get("size")},
            "config_path": os.path.join(REPO_ROOT, folder, MAINLINE_CONFIG_FILE),
            "config_rel": f"{folder}/{MAINLINE_CONFIG_FILE}",
            "config_sha256": pinned[MAINLINE_CONFIG_FILE]["sha256"], "pins_file": pins_file, "loader": loader,
            "dtb_pin": {"path": f"{folder}/{MAINLINE_DTB_FILE}", "sha256": pinned[MAINLINE_DTB_FILE]["sha256"]}}


def load_boot_record(device_dir: str, pins: dict, kit_variant: str = None) -> dict:
    """The device's boot section (its data's boot, image/devicedata.py: the chip's defaults with its device.json),
    checked against the U-Boot variants in the manifest and the variant's committed .config; with the display's
    rotation and size. Every RK3326 device has one, and every variant a soak status.
    Returns a dict with the record, the variant entry, its .config, and the warnings to print. kit_variant: the
    variant a test kit names (testkit.kit_u_boot_variant) in place of the record's; the record is still checked.

        {"kernel_format": "raw" | "lz4", "kernel_addr_c": "0x03e80000",
         "u_boot": {"variant": "D", "slot_sha256": "...", "malloc_clear": false,
                    "sys_bootm_len": 67108864, "sys_bootm_len_header": "u-boot/include/...",
                    "lz4": true, "cmd_bootm": true, "legacy_image": true},
         "soak": {"status": "pending" | "passed"}, "reboot_sd_powercut": {...}, "kernel_args": [...]}
    """
    variants = pins["u_boot"]["variants"]
    if pins["loader"]["range_sha256"] != variants[DEFAULT_UBOOT_VARIANT]["loader_range_sha256"]:
        raise BuildError("bootloader sectors: loader.range_sha256 is not variant "
                         f"{DEFAULT_UBOOT_VARIANT}'s loader_range_sha256")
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
    config_path = os.path.join(REPO_ROOT, variant["config"])
    if sha256_file(config_path) != variant["config_sha256"]:
        raise BuildError(f"{variant['config']}: hash does not match u_boot.variants.{name}")
    slot_sha256, slot_pin, mainline = ub["slot_sha256"], None, None
    chosen_by = where
    if kit_variant is not None and kit_variant != name:
        if kit_variant not in variants:
            raise BuildError(f"the test kit's U-Boot variant {kit_variant!r} is not in the chip's u_boot.variants "
                             f"({', '.join(sorted(variants))})")
        name, variant = kit_variant, variants[kit_variant]
        chosen_by = "the test kit"
        if "pins_file" in variant:
            mainline = mainline_variant_files(name, variant)
            config_path, slot_pin = mainline["config_path"], mainline["slot_pin"]
            if not os.path.isfile(config_path) or sha256_file(config_path) != mainline["config_sha256"]:
                raise BuildError(f"{mainline['config_rel']}: missing or not the build {mainline['pins_file']} pins "
                                 f"(tools/build_loader_rk3326.sh {mainline['loader']})")
        else:
            config_path = os.path.join(REPO_ROOT, variant["config"])
            if sha256_file(config_path) != variant["config_sha256"]:
                raise BuildError(f"{variant['config']}: hash does not match u_boot.variants.{name}")
        slot_sha256 = variant["sha256"]
    config = read_kconfig(config_path)
    if (config.get("CONFIG_SYS_MALLOC_CLEAR_ON_INIT") == "y") is not variant["malloc_clear"]:
        raise BuildError(f"{variant['config']}: CONFIG_SYS_MALLOC_CLEAR_ON_INIT does not match "
                         f"malloc_clear {variant['malloc_clear']}")
    options = []
    if not variant["malloc_clear"]:
        options.append(f"U-Boot {name} without the malloc clear")
    if record["kernel_format"] == "lz4":
        options.append("the LZ4 kernel")
    check_sd_powercut_record(record.get(SD_POWERCUT_KEY), where)
    kernel_args = check_kernel_args_record(record.get(KERNEL_ARGS_KEY), where)
    display = data["data"]["display"]
    rotation = check_display_rotation_record(display.get(DISPLAY_ROTATION_KEY), f"{source} display")
    screen = check_display_size_record(display, f"{source} display")
    soak = (record.get("soak") or {}).get("status")
    warnings = []
    if options and soak not in SOAK_STATES:
        raise BuildError(f"{where}: {' and '.join(options)} need soak.status "
                         f"{' or '.join(SOAK_STATES)}, not {soak!r}")
    if options and soak == "pending":
        warnings.append(f"{where}: soak pending for {' and '.join(options)}. Not for release until "
                        "the device passes it.")
    return {"record": record, "source": source, "variant_name": name, "variant": variant,
            "slot_sha256": slot_sha256, "slot_pin": slot_pin, "mainline": mainline, "variant_chosen_by": chosen_by,
            "config": config, "warnings": warnings, "kernel_args": kernel_args, "rotation": rotation,
            "screen": screen, "sha256": devicedata.canonical_sha256(record),
            "sd_powercut_origin": devicedata.source_of(data, f"{BOOT_RECORD_KEY}.{SD_POWERCUT_KEY}")}


def check_display_size_dtb(screen, blob: bytes, name: str) -> dict:
    """The size the display's width_px and height_px give the menu must be the loaded DTB's native timing (hactive x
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
    Every word reaches a setenv line of boot.ini, so only KERNEL_ARG's characters pass."""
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
            raise BuildError(f"{what}: {name} is set by the builder or boot.ini, not by a device record")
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
    """The record's host against the DTB the kernel boots, and its driver against the kernel:
    the host is a node <name>@<address> that is not disabled, and the driver's name is in the
    Image (built in: it serves the card the root is on). Returns the facts checked."""
    address, name = field["host"].split(".", 1)
    wanted = f"{name}@{address}"
    found = [(path, props) for path, props in fdt_nodes(dtb) if path.rsplit("/", 1)[-1] == wanted]
    if len(found) != 1:
        raise BuildError(f"{SD_POWERCUT_KEY}: host {field['host']}: {len(found)} nodes named {wanted} "
                         f"in {dtb_name}, expected one")
    path, props = found[0]
    if "status" in props:
        offset, length = props["status"]
        status = dtb[offset:offset + length].rstrip(b"\0").decode("ascii", "replace")
        if status not in ("okay", "ok"):
            raise BuildError(f"{SD_POWERCUT_KEY}: host {field['host']}: {path} has status {status!r}")
    if field["driver"].encode() + b"\0" not in kernel_blob:
        raise BuildError(f"{SD_POWERCUT_KEY}: driver {field['driver']!r} is not in the kernel Image "
                         "(it must be built in)")
    wanted_reg = field["regulator"].encode() + b"\0"
    regs = [p for p, props in fdt_nodes(dtb) if "regulator-name" in props
            and dtb[props["regulator-name"][0]:props["regulator-name"][0] + props["regulator-name"][1]] == wanted_reg]
    if len(regs) != 1:
        raise BuildError(f"{SD_POWERCUT_KEY}: regulator {field['regulator']!r}: {len(regs)} nodes with that "
                         f"regulator-name in {dtb_name}, expected one")
    return {"dtb_node": path, "dtb": dtb_name, "driver_in_image": True, "regulator_node": regs[0]}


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
    ]) + "\n"


def check_lz4_support(boot: dict) -> dict:
    """LZ4 only where the device's U-Boot record lists LZ4, bootm, the legacy
    image format and SYS_BOOTM_LEN, and the variant's .config and header agree. Also the
    commands the LZ4 boot.ini lines use. Returns the facts used."""
    where = boot["source"] or "the default boot record"
    record, ub, config = boot["record"], boot["record"]["u_boot"], boot["config"]
    if boot.get("mainline"):
        return check_lz4_support_mainline(boot)
    for key in ("lz4", "cmd_bootm", "legacy_image"):
        if ub.get(key) is not True:
            raise BuildError(f"{where}: u_boot.{key} is not true: this U-Boot is not known to boot an "
                             "LZ4 uImage. Use --kernel raw")
    if not isinstance(ub.get("sys_bootm_len"), int) or ub["sys_bootm_len"] <= 0:
        raise BuildError(f"{where}: u_boot.sys_bootm_len is missing (common/bootm.c falls back to 8 MiB)")
    if "kernel_addr_c" not in record:
        raise BuildError(f"{where}: kernel_addr_c is missing: where boot.ini loads the uImage")
    wanted = {"CONFIG_LZ4": "y", "CONFIG_CMD_BOOTM": "y", "CONFIG_CMD_BOOTI": "y",
              "CONFIG_CMD_ITEST": "y", "CONFIG_HUSH_PARSER": "y", "CONFIG_CMD_FS_GENERIC": "y"}
    for key, value in wanted.items():
        if boot["config"].get(key) != value:
            raise BuildError(f"{boot['variant']['config']}: {key} is not {value}: needed by the LZ4 boot.ini")
    # include/config_fallbacks.h: the legacy format is on unless FIT_SIGNATURE is, or
    # DISABLE_IMAGE_LEGACY.
    for key in ("CONFIG_FIT_SIGNATURE", "CONFIG_DISABLE_IMAGE_LEGACY"):
        if config.get(key, "n") != "n":
            raise BuildError(f"{boot['variant']['config']}: {key} is set, so no legacy uImage support")
    header = ub.get("sys_bootm_len_header")
    if not header:
        raise BuildError(f"{where}: u_boot.sys_bootm_len_header names no header to check it against")
    found = read_c_define(os.path.join(REPO_ROOT, common.UBOOT_FILES, header), "CONFIG_SYS_BOOTM_LEN")
    if found != ub["sys_bootm_len"]:
        raise BuildError(f"{header}: CONFIG_SYS_BOOTM_LEN is {found}, the record says {ub['sys_bootm_len']}")
    return {"kernel_addr_c": parse_address(record["kernel_addr_c"], f"{where}: kernel_addr_c"),
            "sys_bootm_len": found}


def check_lz4_support_mainline(boot: dict) -> dict:
    """check_lz4_support for a mainline variant: its .config has what its boot command and extlinux.conf use (the LZ4
    legacy uImage through bootm, the raw Image through booti, sysboot, setexpr's 64-bit reads), and its
    SYS_BOOTM_LEN. Where the uImage is read is the device record's kernel_addr_c, which the built boot command
    must use too (check_mainline_boot_command)."""
    config, where = boot["config"], boot["mainline"]["config_rel"]
    wanted = {"CONFIG_LZ4": "y", "CONFIG_CMD_BOOTM": "y", "CONFIG_CMD_BOOTI": "y", "CONFIG_LEGACY_IMAGE_FORMAT": "y",
              "CONFIG_CMD_SYSBOOT": "y", "CONFIG_CMD_SETEXPR": "y", "CONFIG_ARM64": "y",
              "CONFIG_CMD_FS_GENERIC": "y", "CONFIG_FS_FAT": "y", "CONFIG_HUSH_PARSER": "y"}
    for key, value in wanted.items():
        if config.get(key) != value:
            raise BuildError(f"{where}: {key} is not {value}: the mainline boot needs it")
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


def mainline_boot_command(slot: bytes) -> str:
    """The built-in boot command of a mainline variant's slot image: MAINLINE_BOOT_VAR's value in the default
    environment (a NUL-terminated string in u-boot-dtb.bin), read as data from the slot's first copy."""
    slot = slot[:UBOOT_SLOT_COPY_BYTES]
    at = slot.find(b"\0" + MAINLINE_BOOT_VAR)
    if at < 0 or slot.find(b"\0" + MAINLINE_BOOT_VAR, at + 1) >= 0:
        raise BuildError(f"the U-Boot slot has no single {MAINLINE_BOOT_VAR.decode()} in its environment")
    start = at + 1 + len(MAINLINE_BOOT_VAR)
    return slot[start:slot.index(b"\0", start)].decode("ascii")


def check_mainline_boot_command(slot: bytes, support: dict, sdtune: bool) -> dict:
    """The boot command built into the slot reads the files this builder writes, at the addresses it checked: the
    SD tuning record at SDTUNE_ADDR (SDTUNE_BYTES, three 64-bit words), the uImage at kernel_addr_c (its room below,
    check_lz4_uimage), the kernel tree at DTB_LOADADDR, then EXTLINUX_NAME and EXTLINUX_FALLBACK_NAME, the raw
    Image at LOADADDR for the fallback. Returns the command and what was checked."""
    text = mainline_boot_command(slot)
    want = [
        f"setenv kernel_addr_r 0x{support['kernel_addr_c']:08x};",
        f"setenv fdt_addr_r 0x{DTB_LOADADDR:08x};",
        f"mw.l 0x{SDTUNE_ADDR:08x} 0 {SDTUNE_BYTES // 4:x};",
        f"if load mmc 0:1 0x{SDTUNE_ADDR:08x} {SDTUNE_NAME} 0x{SDTUNE_BYTES:x}; then",
        f"setexpr.q pp_sdt0 *0x{SDTUNE_ADDR:08x};",
        f"setexpr.q pp_sdt1 *0x{SDTUNE_ADDR + 8:08x};",
        f"setexpr.q pp_sdt2 *0x{SDTUNE_ADDR + 16:08x};",
        "setenv pp_sdtune pp_sdtune=${pp_sdt0},${pp_sdt1},${pp_sdt2};",
        f"sysboot mmc 0:1 any ${{scriptaddr}} /{EXTLINUX_NAME};",
        f"setenv kernel_addr_r 0x{LOADADDR:08x};",
        f"sysboot mmc 0:1 any ${{scriptaddr}} /{EXTLINUX_FALLBACK_NAME}",
    ]
    at = 0
    for part in want:
        found = text.find(part, at)
        if found < 0:
            raise BuildError(f"the U-Boot slot's boot command lacks {part!r} (in this order): {text!r}")
        at = found + len(part)
    return {"command": text, "checked_in_order": want,
            "sd_tuning_cache": "read by the boot command; the extlinux APPEND passes it" if sdtune else
                               "read by the boot command; the extlinux APPEND does not pass it"}


def mainline_environment(slot: bytes) -> dict:
    """The default environment's address variables (MAINLINE_ADDRESS_VARS) in a mainline slot image, read as data:
    each must be there once, as NUL-terminated name=value, in the slot's first copy."""
    slot = slot[:UBOOT_SLOT_COPY_BYTES]
    env = {}
    for name in MAINLINE_ADDRESS_VARS:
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


def check_mainline_memory(slot: bytes, command: str, sizes: dict, u_boot_dtb: bytes, optee: bool = True) -> dict:
    """The whole load-address layout of the mainline boot: the default environment (mainline_environment) as the boot
    command's setenv lines change it, before each sysboot. Every range (address, room: sizes by variable, else
    MAINLINE_UNUSED_ROOM, kernel_comp_size for kernel_comp_addr_r) lies inside DRAM, above BL31 and clear of OP-TEE
    (MAINLINE_FORBIDDEN), and the U-Boot tree reserves OP-TEE's window as no-map. optee False (a BL31-only trust
    image): OP-TEE's window is free memory, and the tree must reserve nothing. sizes: {variable: bytes} of the
    files this builder puts there; for kernel_addr_r a list, one per sysboot. Returns the layout checked."""
    env = mainline_environment(slot)
    reserved = [(a, b) for a, b, what in dtb_reserved_regions(u_boot_dtb)]
    forbidden = tuple(f for f in MAINLINE_FORBIDDEN if optee or f[2] != "OP-TEE")
    for start, end, what in MAINLINE_FORBIDDEN:
        if what != "OP-TEE":
            continue
        if optee and (start, end) not in reserved:
            raise BuildError(f"the mainline U-Boot's tree does not reserve {what} {start:#x}-{end:#x}: {reserved}")
        if not optee and reserved:
            raise BuildError(f"a BL31-only trust image has no OP-TEE, but the mainline U-Boot's tree reserves "
                             f"{[(hex(a), hex(b)) for a, b in reserved]}")
    layouts = []
    sysboots = command.split("sysboot ")[1:]
    if not sysboots:
        raise BuildError("the mainline boot command runs no sysboot")
    current = dict(env)
    head = command.split("sysboot ")[0]
    for n, rest in enumerate(sysboots):
        for name, value in re.findall(r"setenv (\w+) (0x[0-9a-f]+);", head):
            if name in MAINLINE_ADDRESS_VARS:
                current[name] = int(value, 16)
        ranges = []
        for name in MAINLINE_ADDRESS_VARS:
            if name == "kernel_comp_size":
                continue
            size = sizes.get(name)
            if isinstance(size, list):
                size = size[n]
            if name == "kernel_comp_addr_r":
                size = current["kernel_comp_size"]
            if size is None:
                size = MAINLINE_UNUSED_ROOM[name]
            start = current[name]
            ranges.append((start, start + size, name))
            if start + size > MAINLINE_DRAM_END:
                raise BuildError(f"{name} {start:#x}+{size:#x} runs past DRAM ({MAINLINE_DRAM_END:#x})")
            for f_start, f_end, what in forbidden:
                if start < f_end and f_start < start + size:
                    raise BuildError(f"{name} {start:#x}-{start + size:#x} overlaps {what} {f_start:#x}-{f_end:#x}")
        layouts.append({"sysboot": n + 1, "ranges": [[hex(a), hex(b), w] for a, b, w in ranges]})
        head = rest
    return {"environment": {k: hex(v) for k, v in env.items()}, "layouts": layouts,
            "forbidden": [[hex(a), hex(b), w] for a, b, w in forbidden]}


def extlinux_conf(bootargs: str, kernel: str, dtb: str, lz: str, sdtune: bool) -> bytes:
    """One extlinux file for the mainline boot command: one label, the kernel file, the kernel tree, APPEND = bootargs,
    the SD tuning cache's word (sdtune) and pp_lz=<lz>, in boot.ini's order. Only EXTLINUX_SDTUNE may be
    expanded by U-Boot: bootargs has no "$", quote or backslash."""
    if re.search(r"[$\"'\\\n\r\t]", bootargs):
        raise BuildError("bootargs has a character U-Boot's extlinux APPEND would expand or split")
    append = " ".join([bootargs] + ([EXTLINUX_SDTUNE] if sdtune else []) + [f"pp_lz={lz}"])
    if len(append) > EXTLINUX_APPEND_MAX:
        raise BuildError(f"extlinux APPEND is {len(append)} characters, over {EXTLINUX_APPEND_MAX}")
    for name in (kernel, dtb):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            raise BuildError(f"{name}: not a plain file name for extlinux")
    text = f"LABEL {EXTLINUX_LABEL}\n  LINUX /{kernel}\n  FDT /{dtb}\n  APPEND {append}\n"
    return text.encode("ascii")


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
    (2 address and 2 size cells, as on the V4)."""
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
                "not_checked": "BL31 and OP-TEE regions: addresses Unknown in this repository",
            }}


def check_uboot_slot(loader: bytes, boot: dict) -> dict:
    """Guard on the malloc clear: the slot must hold the chosen variant (the device record's, or a test kit's).
    Also: no valid saved environment, so U-Boot runs on its default environment."""
    first = (UBOOT_SLOT_SECTOR - LOADER_FIRST_SECTOR) * SECTOR
    slot = loader[first:first + UBOOT_SLOT_SECTORS * SECTOR]
    found = sha256_bytes(slot)
    if found != boot["slot_sha256"]:
        raise BuildError(f"U-Boot slot holds {found}, but {boot['variant_chosen_by']} says "
                         f"variant {boot['variant_name']} {boot['slot_sha256']}")
    env_at = UBOOT_ENV_OFFSET - LOADER_FIRST_SECTOR * SECTOR
    env = loader[env_at:env_at + UBOOT_ENV_SIZE]
    if struct.unpack("<I", env[:4])[0] == zlib.crc32(env[4:]):
        raise BuildError("the U-Boot environment area at 1 MiB holds a valid saved environment")
    if slot[:8] != b"LOADER  ":
        raise BuildError("the U-Boot slot does not start with a Rockchip LOADER header")
    return {"variant": boot["variant_name"], "chosen_by": boot["variant_chosen_by"], "slot_sha256": found,
            "malloc_clear": boot["variant"]["malloc_clear"],
            "config": boot["mainline"]["config_rel"] if boot["mainline"] else boot["variant"]["config"],
            # What logger.sh prints as u_boot_slot=: the first copy's header CRC field.
            "slot_header_crc32": f"{struct.unpack('<I', slot[0x18:0x1c])[0]:08x}",
            "environment_at_1_MiB": "not valid (CRC does not match): U-Boot uses its default environment"}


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


DTB_EDIT_TYPES = ("u32", "delete", "bytes")


def dtb_hex_bytes(value, what: str) -> bytes:
    """A "bytes" edit's old or new value: hex byte pairs, spaces allowed, as dtc prints a
    [..] property such as panel-init-sequence."""
    if not isinstance(value, str) or not re.fullmatch(r"\s*([0-9a-fA-F]{2}\s*)+", value):
        raise BuildError(f"{what} is not a string of hex byte pairs")
    return bytes.fromhex("".join(value.split()))


def fdt_packed_layout(blob: bytes) -> tuple:
    """(off_struct, size_struct) of a blob laid out as dtc and fdt_pack leave it: header,
    reserve map, structure block, strings block, nothing after. Deleting a property is only
    done on that layout, where the result equals fdtput -d (fdt_delprop, then fdt_pack)."""
    (_magic, total, off_struct, off_strings, off_rsvmap, version, _last_comp, _boot_cpu,
     size_strings, size_struct) = struct.unpack(">10I", blob[:40])
    if version < 17 or total != len(blob):
        raise BuildError(f"DTB version {version}, totalsize {total} for {len(blob)} bytes: not a packed v17 blob")
    if not (40 <= off_rsvmap < off_struct and off_struct + size_struct == off_strings
            and off_strings + size_strings == total):
        raise BuildError("DTB blocks are not packed (reserve map, structure, strings, nothing after)")
    return off_struct, size_struct


def fdt_delete_props(blob: bytes, spans: list) -> bytes:
    """Removes whole FDT_PROP records [(start, length)] from a packed blob and updates the
    header, as fdt_delprop and fdt_pack do. The strings block is left as it is (libfdt keeps
    the names too)."""
    off_struct, size_struct = fdt_packed_layout(blob)
    out = bytearray(blob)
    removed = 0
    for start, length in sorted(spans, reverse=True):
        if not off_struct <= start < start + length <= off_struct + size_struct:
            raise BuildError("DTB property record outside the structure block")
        if struct.unpack(">I", blob[start:start + 4])[0] != 3:  # FDT_PROP
            raise BuildError("DTB property record does not start with FDT_PROP")
        del out[start:start + length]
        removed += length
    total, off_strings = struct.unpack(">II", blob[4:8] + blob[12:16])
    struct.pack_into(">I", out, 4, total - removed)
    struct.pack_into(">I", out, 12, off_strings - removed)
    struct.pack_into(">I", out, 36, size_struct - removed)
    return bytes(out)


def apply_dtb_edits(blob: bytes, spec: dict) -> bytes:
    """The device's DTB edits (its data's DTB_SPEC_KEY), each naming the value it expects to
    find, and each "unchanged" entry a value that must be there.

    type "u32": a one-cell write ("old" -> "new"), in place; the same bytes as fdtput -t u.
    type "delete": removes the property; "old" is its value as a list of u32 cells ([] for
    an empty property such as sd-uhs-sdr104), and an optional "old_phandle_of" names the
    node whose phandle that one cell must be. The same bytes as fdtput -d on a packed blob.
    type "bytes": rewrites a whole value in place; "old" and "new" are hex byte strings of
    the same length, and "old" must be the whole value as it is. Nothing moves, so it is
    the same bytes as fdtput -t bx. For byte arrays such as panel-init-sequence.
    Each property may be edited once."""
    nodes = dict(fdt_nodes(blob))
    out = bytearray(blob)
    for entry in spec.get("unchanged", []):
        props = nodes.get(entry["node"])
        if props is None:
            raise BuildError(f"DTB has no node {entry['node']}")
        found = fdt_u32(blob, props, entry["property"], entry["node"])
        if found != entry["value"]:
            raise BuildError(f"{entry['node']} {entry['property']} is {found}, expected {entry['value']}")
    seen, deletions = set(), []
    for edit in spec["edits"]:
        kind = edit.get("type")
        if kind not in DTB_EDIT_TYPES:
            raise BuildError(f"DTB edit type {kind!r} is not supported, only {', '.join(DTB_EDIT_TYPES)}")
        key = (edit["node"], edit["property"])
        if key in seen:
            raise BuildError(f"{edit['node']} {edit['property']} is edited twice")
        seen.add(key)
        props = nodes.get(edit["node"])
        if props is None:
            raise BuildError(f"DTB has no node {edit['node']}")
        if kind == "u32":
            found = fdt_u32(blob, props, edit["property"], edit["node"])
            if found != edit["old"]:
                raise BuildError(f"{edit['node']} {edit['property']} is {found}, expected {edit['old']}")
            struct.pack_into(">I", out, props[edit["property"]][0], edit["new"])
            continue
        if kind == "bytes":
            where = f"{edit['node']} {edit['property']}"
            old = dtb_hex_bytes(edit.get("old"), f"{where}: old")
            new = dtb_hex_bytes(edit.get("new"), f"{where}: new")
            if len(new) != len(old):
                raise BuildError(f"{where}: new is {len(new)} bytes, old {len(old)}: a bytes edit keeps the length")
            if edit["property"] not in props:
                raise BuildError(f"{edit['node']}: no {edit['property']}")
            offset, length = props[edit["property"]]
            if blob[offset:offset + length] != old:
                raise BuildError(f"{where} is not the expected {len(old)} bytes (found {length})")
            out[offset:offset + length] = new
            continue
        if "new" in edit:
            raise BuildError(f"{edit['node']} {edit['property']}: a delete has no new value")
        old = edit.get("old")
        if not isinstance(old, list) or not all(isinstance(c, int) and not isinstance(c, bool) for c in old):
            raise BuildError(f"{edit['node']} {edit['property']}: a delete's old value is a list of u32 cells")
        found = fdt_cells(blob, props, edit["property"], edit["node"])
        if found != old:
            raise BuildError(f"{edit['node']} {edit['property']} is {found}, expected {old}")
        if "old_phandle_of" in edit:
            target = nodes.get(edit["old_phandle_of"])
            if target is None:
                raise BuildError(f"DTB has no node {edit['old_phandle_of']}")
            phandle = fdt_u32(blob, target, "phandle", edit["old_phandle_of"])
            if old != [phandle]:
                raise BuildError(f"{edit['node']} {edit['property']} is {old}, not the phandle of "
                                 f"{edit['old_phandle_of']} ({phandle})")
        offset, length = props[edit["property"]]
        deletions.append((offset - 12, 12 + ((length + 3) & ~3)))  # FDT_PROP, len, nameoff, value
    return fdt_delete_props(bytes(out), deletions) if deletions else bytes(out)


def timing_refresh_mhz(blob: bytes, props: dict, path: str = "") -> int:
    """Refresh rate of one display timing node, in mHz, rounded down."""
    get = lambda k: fdt_u32(blob, props, k, path)
    h = get("hactive") + get("hfront-porch") + get("hsync-len") + get("hback-porch")
    v = get("vactive") + get("vfront-porch") + get("vsync-len") + get("vback-porch")
    return get("clock-frequency") * 1000 // (h * v)


def dtb_name(pins: dict) -> str:
    """U-Boot's input tree: the file name of the pins' dtb.path, a file of the device's folder, the input of its
    DTB_SPEC_KEY edits."""
    folder, _, name = pins["dtb"]["path"].rpartition("/")
    if folder != pins["device"]["path"] or not DTB_FILE_NAME.fullmatch(name):
        raise BuildError(f"pins dtb.path {pins['dtb']['path']!r} is not a .dtb file of {pins['device']['path']}")
    return name


def make_boot_dtb(device_dir: str, pins: dict, dtb_blob: bytes) -> tuple:
    """The DTB boot.ini loads: the device's dtb_name with the edits of its data's u_boot_dtb. Both hashes are
    checked against the spec, so the bytes are the ones tested on the device."""
    repo_root, device = common.device_folder(device_dir, pins)
    data = common.device_data(repo_root, device)
    spec = data["data"].get(DTB_SPEC_KEY)
    what = f"{data['where']} {DTB_SPEC_KEY}"
    if not spec:
        raise BuildError(f"{what} is missing: an RK3326 device names U-Boot's tree and its edits there")
    input_name = dtb_name(pins)
    if spec["input"]["file"] != input_name:
        raise BuildError(f"{what}: input is {spec['input']['file']}, expected {input_name}")
    if sha256_bytes(dtb_blob) != spec["input"]["sha256"]:
        raise BuildError(f"{what}: input hash {sha256_bytes(dtb_blob)}, expected {spec['input']['sha256']}")
    name = spec["output"]["file"]
    if name == input_name or not DTB_FILE_NAME.fullmatch(name):
        raise BuildError(f"{what}: bad output file name {name!r}")
    out = apply_dtb_edits(dtb_blob, spec)
    path, props = native_timing(out)
    if timing_refresh_mhz(out, props, path) != spec["output"]["refresh_millihertz"]:
        raise BuildError(f"{what}: {path} gives {timing_refresh_mhz(out, props, path)} mHz, "
                         f"expected {spec['output']['refresh_millihertz']}")
    if sha256_bytes(out) != spec["output"]["sha256"]:
        raise BuildError(f"{what}: edited DTB hash {sha256_bytes(out)}, expected {spec['output']['sha256']}")
    return out, spec


def kernel_tree_name(pins: dict) -> str:
    """The 7.2 tree's name on BOOT: KERNEL_TREE_NAME with the stem of the pins' kernel.tree (g6/a10mini-v4-g6.dtb:
    rk3326-pp-a10mini-v4-g6.dtb)."""
    stem = os.path.basename(pins["kernel"]["tree"])[:-len(".dtb")]
    name = KERNEL_TREE_NAME.format(stem=stem)
    if not DTB_FILE_NAME.fullmatch(name):
        raise BuildError(f"pins kernel.tree {pins['kernel']['tree']!r}: not a .dtb of plain characters")
    return name


# ---------------------------------------------------- BOOT's texts and logo ---

BOOT_TEXT_NAME = re.compile(r"\.?[A-Za-z0-9][A-Za-z0-9._-]{0,31}")


def check_boot_texts(texts: dict, where: str) -> dict:
    """The data's boot_files: {name: text}, small printable ASCII files written on BOOT as they are."""
    for name, text in texts.items():
        if not BOOT_TEXT_NAME.fullmatch(name) or name.lower() in (KERNEL_NAME.lower(), "boot.ini", BOOT_README_NAME.lower()):
            raise BuildError(f"{where}: boot_files: {name!r} is not a plain file name of its own")
        if not isinstance(text, str) or len(text) > 256 or not re.fullmatch(r"[ -~\n]*", text):
            raise BuildError(f"{where}: boot_files: {name} is not short printable ASCII text")
    return dict(texts)


def check_boot_text_names(texts: dict, reserved: set, where: str) -> None:
    """No boot_files name is one the builder writes on BOOT itself (reserved: the kernel, U-Boot's and Linux's trees,
    the uImage, boot.ini and its no-SD-tune copy, the logo, the SD tuning files, the README), compared without case
    as FAT does: a data file never replaces a file of the image's own."""
    names = {name.lower() for name in reserved}
    for name in texts:
        if name.lower() in names:
            raise BuildError(f"{where}: boot_files: {name} is a file the builder writes on BOOT")


def boot_logo_name(has_logo: bool, logo: bool):
    """The logo's name on BOOT: LOGO_NAME when shown, LOGO_OFF_NAME when not (U-Boot's lookup matches neither its
    long nor its 8.3 name), None for a device that pins no logo.bmp."""
    return (LOGO_NAME if logo else LOGO_OFF_NAME) if has_logo else None


def choose_logo(asked, frontend) -> tuple:
    """Whether U-Boot shows its logo, and who decided: (bool, "--logo" | "frontend.json" |
    "default"). asked is --logo's value or None; a frontend's "logo" field comes next; with
    neither the logo is off (DEFAULT_LOGO), the faster boot."""
    if asked is not None:
        if asked not in LOGO_CHOICES:
            raise BuildError(f"--logo must be on or off, not {asked!r}")
        return asked == "on", "--logo"
    if frontend and "logo" in frontend:
        return frontend["logo"] == "on", "frontend.json"
    return DEFAULT_LOGO == "on", "default"


# ------------------------------------------------------------ BOOT extras ---

BOOT_INI_LINE_MAX = 1023  # CONFIG_SYS_CBSIZE 1024 in include/configs/px30_common.h, less the NUL


BOOTM_LINE = re.compile(r"if itest\.s \$\{pp_lz\} == 1; then bootm (0x[0-9a-f]{8}) - \$\{dtb_loadaddr\}; "
                        r"setenv pp_lz fallback; fi")
UIMAGE_LOAD_LINE = re.compile(r"if load mmc 1:1 (0x[0-9a-f]{8}) (\S+) 0x([0-9a-f]+); then "
                              r"setenv pp_lzsz \$\{filesize\}; setenv pp_lz size; fi")
SIZE_GUARD_LINE = re.compile(r"if itest \$\{pp_lzsz\} == 0x([0-9a-f]+); then setenv pp_lz 1; fi")
LZ4_INIT_LINE = "setenv pp_lz fallback; setenv pp_lzsz 0; setenv verify n"
FALLBACK_TAIL = ('setenv bootargs "${pp_ba} pp_lz=${pp_lz}"', "booti ${loadaddr} - ${dtb_loadaddr}")


def check_bootm_rules(name: str, lines: list, on_boot: dict, uboot_dtb: str = None) -> dict:
    """The guards for a script that runs bootm: one bootm, run only when
    ${filesize} of the uImage just loaded is the size of the file on BOOT (so a truncated or
    replaced file falls back instead of resetting the board), then a fallback that loads a
    raw arm64 Image from BOOT, loads a DTB and ends in booti. The tree bootm starts the kernel with (the last DTB
    loaded before it) is the fallback's. uboot_dtb: U-Boot's own tree, which the first line that starts 'load' and
    names a .dtb must load (board.c load_dtb_from_boot_ini); None: that line loads the fallback's tree."""
    def where(text):
        return f"{name}: {text}"
    code = [(i, line) for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith("#")]
    bootm = [(i, line) for i, line in code if re.search(r"\bbootm\b", line)]
    if len(bootm) != 1 or not BOOTM_LINE.fullmatch(bootm[0][1]):
        raise BuildError(where("bootm must appear once, as 'if itest.s ${pp_lz} == 1; then bootm ADDR - "
                               "${dtb_loadaddr}; setenv pp_lz fallback; fi'"))
    at, addr = bootm[0][0], BOOTM_LINE.fullmatch(bootm[0][1]).group(1)
    loads = [(i, UIMAGE_LOAD_LINE.fullmatch(line)) for i, line in code if UIMAGE_LOAD_LINE.fullmatch(line)]
    guards = [(i, SIZE_GUARD_LINE.fullmatch(line)) for i, line in code if SIZE_GUARD_LINE.fullmatch(line)]
    inits = [i for i, line in code if line == LZ4_INIT_LINE]
    if len(loads) != 1 or len(guards) != 1 or len(inits) != 1 or not inits[0] < loads[0][0] < guards[0][0] < at:
        raise BuildError(where("bootm needs, in this order: the pp_lz/pp_lzsz init line, one uImage load "
                               "that saves ${filesize}, and one size check that alone sets pp_lz 1"))
    load = loads[0][1]
    target, cap, size = load.group(2), int(load.group(3), 16), int(guards[0][1].group(1), 16)
    if load.group(1) != addr:
        raise BuildError(where(f"the uImage is loaded at {load.group(1)} but bootm starts {addr}"))
    if target not in on_boot:
        raise BuildError(where(f"loads {target} for bootm, which is not on BOOT"))
    if size != len(on_boot[target]) or cap != size + 1:
        raise BuildError(where(f"the size check says 0x{size:x} and reads up to 0x{cap:x} bytes, but "
                               f"{target} on BOOT is 0x{len(on_boot[target]):x}: bootm of a wrong-sized file "
                               "resets the board"))
    for i, line in code:
        if "setenv pp_lz 1" in line and i != guards[0][0]:
            raise BuildError(where("only the size check may set pp_lz 1"))
        if addr in line and i not in (loads[0][0], at):
            raise BuildError(where(f"{addr} is used by another line: the uImage must stay as loaded"))
    after = [line for i, line in code if i > at]
    if tuple(after[:1]) != FALLBACK_TAIL[:1] or after[-1:] != [FALLBACK_TAIL[1]]:
        raise BuildError(where("after bootm: set bootargs with pp_lz=${pp_lz}, then load the raw Image and "
                               "a DTB, and end in booti"))
    kernels = [m.group(1) for m in (re.fullmatch(r"load mmc 1:1 \$\{loadaddr\} (\S+)", l) for l in after) if m]
    dtbs = [m.group(1) for m in (re.fullmatch(r"load mmc 1:1 \$\{dtb_loadaddr\} (\S+\.dtb)", l) for l in after) if m]
    if len(kernels) != 1 or len(dtbs) != 1 or len(after) != 4:
        raise BuildError(where("the fallback must be exactly: bootargs, load Image, load DTB, booti"))
    blob = on_boot.get(kernels[0])
    if blob is None or blob[56:60] != ARM64_IMAGE_MAGIC:
        raise BuildError(where(f"the fallback kernel {kernels[0]} is not a raw arm64 Image on BOOT"))
    before = [m.group(1) for m in (re.fullmatch(r"load mmc 1:1 \$\{dtb_loadaddr\} (\S+\.dtb)", l)
                                   for _i, l in code if _i < at) if m]
    if not before or before[-1] != dtbs[0]:
        raise BuildError(where(f"bootm must start the kernel with the fallback's tree {dtbs[0]}, loaded last before it"))
    # board.c load_dtb_from_boot_ini: U-Boot's own DTB is the last word of the first line that
    # starts "load" and names a .dtb. The LZ4 lines must not change which one that is.
    first_dtb = next((l for l in lines if l.startswith("load") and ".dtb" in l), None)
    own = uboot_dtb or dtbs[0]
    if first_dtb is None or not re.fullmatch(r"load mmc 1:1 \$\{dtb_loadaddr\} \S+\.dtb", first_dtb) \
            or first_dtb.split()[-1] != own:
        raise BuildError(where(f"the first line starting 'load' that names a .dtb must load U-Boot's tree {own}"))
    return {"uimage": target, "address": addr, "size_check": f"0x{size:x}", "fallback_kernel": kernels[0],
            "kernel_dtb": dtbs[0], "u_boot_dtb": own}


def check_boot_scripts(on_boot: dict, uboot_dtb: str = None) -> list:
    """on_boot maps each BOOT name to its bytes. Every boot.ini there, and every boot.ini.*
    ready to be copied over it, must start with the magic line, keep each line within
    U-Boot's command buffer and the whole file within what U-Boot scans for the DTB, load
    only files that are on BOOT, never save U-Boot's environment, and pass check_bootm_rules
    if it runs bootm (uboot_dtb: U-Boot's own tree, check_bootm_rules); a script that runs no bootm loads U-Boot's
    tree first too. Returns the names checked."""
    lower = {name.lower() for name in on_boot}
    checked = []
    for name in sorted(on_boot):
        if name != "boot.ini" and not name.startswith("boot.ini."):
            continue
        text = on_boot[name].decode("ascii")
        if not text.startswith(BOOT_INI_MAGIC + "\n"):
            raise BuildError(f"{name} does not start with {BOOT_INI_MAGIC}")
        lines = text.split("\n")
        if max(len(line) for line in lines) > BOOT_INI_LINE_MAX:
            raise BuildError(f"{name} has a line longer than U-Boot's command buffer")
        if len(on_boot[name]) > BOOT_INI_FILE_MAX:
            raise BuildError(f"{name} is {len(on_boot[name])} bytes, over the {BOOT_INI_FILE_MAX} U-Boot scans")
        for target in re.findall(r"^load mmc 1:1 \S+ (\S+)$", text, re.M):
            if target.lower() not in lower:
                raise BuildError(f"{name} loads {target}, which is not on BOOT")
        code = "\n".join(l for l in lines if not l.lstrip().startswith("#"))
        if re.search(r"\bsaveenv\b|\benv\s+save\b", code):
            raise BuildError(f"{name} saves U-Boot's environment: the image keeps it invalid on purpose")
        if re.search(r"\bbootm\b", code):
            check_bootm_rules(name, lines, on_boot, uboot_dtb)
        elif uboot_dtb:
            first_dtb = next((l for l in lines if l.startswith("load") and ".dtb" in l), None)
            if first_dtb is None or first_dtb.split()[-1] != uboot_dtb:
                raise BuildError(f"{name}: the first line starting 'load' that names a .dtb must load U-Boot's tree "
                                 f"{uboot_dtb}")
        checked.append(name)
    return checked


def compose_bootargs(word: str, kernel_args: list, testlog: bool, rotation: int = DEFAULT_ROTATION,
                     screen=None) -> str:
    """The bootargs line: BOOTARGS, frontend=<word>, the device record's kernel_args, and
    TESTLOG_WORD last in a test image. rotation (display.rotation_degrees) 0: fbcon=rotate:0 in place of
    BOOTARGS's rotate:2, and ROTATE_WORD after frontend=. screen (display.width_px and height_px), (width, height):
    SCREEN_WORD after those; None, no word."""
    base = BOOTARGS
    if rotation != DEFAULT_ROTATION:
        if BOOTARGS.split().count(FBCON_ROTATE[DEFAULT_ROTATION]) != 1:
            raise BuildError(f"BOOTARGS must have {FBCON_ROTATE[DEFAULT_ROTATION]} once")
        base = " ".join(FBCON_ROTATE[rotation] if w == FBCON_ROTATE[DEFAULT_ROTATION] else w for w in BOOTARGS.split())
    return " ".join([base, f"frontend={word}", *([ROTATE_WORD] if rotation == 0 else []),
                     *([SCREEN_WORD.format(*screen)] if screen else []), *kernel_args,
                     *([TESTLOG_WORD] if testlog else [])])


def check_lz4_on_boot(on_boot: dict, kernel_info: dict, support: dict, regions: list,
                      decoder: str, work_dir: str) -> dict:
    """Every uImage on BOOT: only the builder's own name, and it must be the kernel on BOOT
    (check_lz4_uimage, with BOOT's Image)."""
    names = [n for n in on_boot if n.lower().endswith(".uimg")]
    if names != [UIMAGE_NAME] or KERNEL_NAME not in on_boot:
        raise BuildError(f"BOOT has uImages {names}; only {UIMAGE_NAME}, beside {KERNEL_NAME}")
    return check_lz4_uimage(on_boot[UIMAGE_NAME], on_boot[KERNEL_NAME], kernel_info, support, regions,
                            decoder, work_dir)


# ------------------------------------------------- the family's steps ---
# image/pipeline.py runs them in its order: each takes the build's names as keyword arguments and returns its
# own (locals()).

def check_device_part(part: dict, where: str) -> None:
    """The device part's own keys: chip (the chip-wide pins file), image_prefix, device (its folder and pinned files),
    dtb (U-Boot's input tree), kernel (the device's 7.2 tree: tree, pins {tree: sha256}). Nothing else: what every
    RK3326 device takes is in the chip part."""
    extra = sorted(set(part) - DEVICE_PART_KEYS)
    if extra:
        raise BuildError(f"{where}: {', '.join(extra)}: not a key of a device part "
                         f"({', '.join(sorted(DEVICE_PART_KEYS))})")
    chip = part.get(common.CHIP_KEY)
    if not (isinstance(chip, str) and common.CHIP_FILE.fullmatch(chip)) or chip == where:
        raise BuildError(f"{where}: chip must name the chip-wide pins file, chips/<chip>/chip.json")
    for key in ("image_prefix", "device", "dtb", "kernel"):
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


def load_boot(*, boot_extra_dir, device_dir, device_facts, device_hashes, frontend, kernel_dir, kernel_format, kit,
              logo, pins, sdtune, testlog, warnings, **_):
    """BOOT's and the loader range's inputs, all checked before anything is written: the logo and test word (or the
    test kit's), prebuilt/, the device's boot section, BOOT's text files, the kernel format, the loader range and its
    U-Boot slot, U-Boot's tree, the 7.2 kernel and tree, --boot-extra, the SD power cut and the LZ4
    uImage. For the root (image/root.py): the kernel (kernels, kernel_dir) and Wi-Fi on whenever the device's data has a
    wireless section (its USB chip); no Bluetooth."""
    logo, logo_chosen_by = choose_logo(logo, frontend)
    kit_variant = testkit.kit_u_boot_variant(kit)
    if kit is not None:
        if testlog is not None or boot_extra_dir is not None:
            raise BuildError("a test kit says the test words and the test files: no --testlog or --boot-extra with it")
        kit_testlog, boot_extra_dir = testkit.kit_test_words(kit, TESTLOG_WORD)
        testlog = "on" if kit_testlog else "off"
    testlog, testlog_chosen_by = testkit.choose_testlog(testlog, frontend, bool(boot_extra_dir))
    if kit:
        testlog_chosen_by = f"the test kit {kit['name']} ({kit['where']})"

    # logo.bmp goes on BOOT only for a device that pins it (no device pins a logo); the data's
    # boot_files (the A10 Mini V4's .console) always.
    has_logo = LOGO_NAME in pins["device"]["files"]
    if logo and not has_logo:
        raise BuildError(f"the logo is on ({logo_chosen_by}), but {pins['device']['path']} has no {LOGO_NAME}")
    input_dtb = dtb_name(pins)

    verify_prebuilt(REPO_ROOT, pins["prebuilt"])
    boot = load_boot_record(device_dir, pins, kit_variant)
    # The root's Wi-Fi: the device's USB chip, whenever its data has a wireless section; no Bluetooth on the RK3326.
    wireless_on = wireless_lib.WIRELESS_KEY in device_facts["data"]["data"]
    bluetooth_on = False
    boot_texts = check_boot_texts(device_facts["data"]["data"].get("boot_files") or {}, device_facts["source"])
    warnings += boot["warnings"]
    recorded_format = boot["record"]["kernel_format"]
    kernel_format = kernel_format or recorded_format
    if kernel_format not in KERNEL_FORMATS:
        raise BuildError(f"kernel format {kernel_format!r}: only {', '.join(KERNEL_FORMATS)}")
    if kernel_format != recorded_format:
        warnings.append(f"--kernel {kernel_format}, but the device record says {recorded_format}")
    lz4_support = check_lz4_support(boot) if kernel_format == "lz4" else None
    if lz4_support and recorded_format != "lz4" and (boot["record"].get("soak") or {}).get("status") not in SOAK_STATES:
        raise BuildError("--kernel lz4 on a device whose record has no soak status: add one to its boot section")
    for line in warnings:
        print(f"WARNING: {line}", file=sys.stderr)
    slot_variant = dict(boot["variant"], **boot["slot_pin"]) if boot["slot_pin"] else boot["variant"]
    loader = assemble_loader(REPO_ROOT, pins["loader"], slot_variant)
    u_boot_report = check_uboot_slot(loader, boot)
    trust = dict(trust_report(loader), kind=variant_trust(boot["variant"]))
    has_bl32 = any(c["id"] == "BL32" for c in trust["components"])
    if has_bl32 != (trust["kind"] == "optee"):
        raise BuildError(f"U-Boot {boot['variant_name']} goes with trust {trust['kind']}, but the trust image has "
                         f"{'a' if has_bl32 else 'no'} BL32")
    u_boot_report["trust"] = trust
    mainline_report = mainline_slot = mainline_dtb = None
    if boot["mainline"]:
        if kernel_format != "lz4":
            raise BuildError(f"U-Boot {boot['variant_name']} boots the LZ4 uImage: --kernel raw is not for it")
        first = (UBOOT_SLOT_SECTOR - LOADER_FIRST_SECTOR) * SECTOR
        mainline_slot = loader[first:first + UBOOT_SLOT_SECTORS * SECTOR]
        mainline_report = check_mainline_boot_command(mainline_slot, lz4_support, sdtune)
        mainline_dtb = common.read_pinned(REPO_ROOT, boot["mainline"]["dtb_pin"], "the mainline U-Boot's tree")

    # U-Boot's tree: the pinned input with the device folder's edits.
    dtb_path = os.path.join(REPO_ROOT, pins["dtb"]["path"])
    if not os.path.isfile(dtb_path):
        raise BuildError(f"{pins['dtb']['path']}: no such file ({MANIFEST} dtb)")
    with open(dtb_path, "rb") as fh:
        dtb_blob = fh.read()
    boot_dtb, dtb_spec = make_boot_dtb(device_dir, pins, dtb_blob)
    uboot_dtb_name = dtb_spec["output"]["file"]
    # Linux 7.2: the Image and the device's tree.
    kernel_dir = kernel_dir or os.path.join(REPO_ROOT, pins["kernel"]["default_dir"])
    kernel = load_kernel(pins, kernel_dir)
    kernel_blob, kernel_path, kernels = kernel["blob"], kernel["path"], kernel["kernels"]
    kernel_tree = kernel["tree_blob"]
    kernel_dtb_name = kernel_tree_name(pins)
    # Linux never uses OP-TEE: its tree names none, so one tree serves every trust image (the memory OP-TEE keeps is
    # left out of the /memory node by U-Boot).
    if kit_variant is not None and b"optee" in kernel_tree.lower():
        raise BuildError(f"{kernel_dtb_name} names OP-TEE: a tree for every trust image must not")
    if kernel_dtb_name.lower() == uboot_dtb_name.lower():
        raise BuildError(f"{kernel_dtb_name}: U-Boot's tree and Linux's have one name")
    builder_names = {KERNEL_NAME, "boot.ini", LOGO_NAME, LOGO_OFF_NAME, uboot_dtb_name, kernel_dtb_name, SDTUNE_NAME,
                     SDTUNE_TEMP_NAME, NOSDTUNE_BOOT_INI_NAME, UIMAGE_NAME, BOOT_README_NAME, EXTLINUX_DIR}
    check_boot_text_names(boot_texts, builder_names, device_facts["source"])
    extra = None
    if boot_extra_dir:
        extra = testkit.load_boot_extra(boot_extra_dir, builder_names | set(boot_texts))
    # Both trees are loaded at DTB_LOADADDR (U-Boot's first, then Linux's over it): the larger must end below the
    # kernel.
    dtb_size = max(len(boot_dtb), len(kernel_tree))
    kernel_info = inspect_kernel(kernel_blob, dtb_size)
    if int(kernel_info["text_offset"], 16) != 0:
        raise BuildError(f"{pins['kernel']['image']}: text_offset {kernel_info['text_offset']}, not a mainline Image")
    sd_powercut = boot["record"].get(SD_POWERCUT_KEY)
    sd_powercut_report = None
    if sd_powercut:
        sd_powercut_report = check_sd_powercut(sd_powercut, kernel_tree, kernel_dtb_name, kernel_blob)
    uimage, lz4_tool = None, None
    if kernel_format == "lz4":
        lz4_tool = find_tool("lz4")
        uimage = make_lz4_uimage(kernel_path, kernel_blob, lz4_tool, kernel_info)

    return locals()


def kernel_words(*, boot, boot_dtb, device_facts, kernel_blob, kernel_dtb_name, kernel_format, kernel_info,
                 kernel_tree, kit_variant, lz4_support, mainline_dtb, mainline_report, mainline_slot, sdtune, testlog,
                 uboot_dtb_name, uimage, word, **_):
    """The kernel's command line (bootargs) checked and written into boot.ini, and boot.ini.nosdtune; with a kit that
    names a U-Boot variant, the same command line in the mainline boot's extlinux files (extlinux_conf): the uImage,
    and the raw Image as the fallback, as boot.ini has them."""
    kernel_args_report = check_kernel_args(boot["kernel_args"], kernel_blob)
    screen_report = check_display_size_dtb(boot["screen"], kernel_tree, kernel_dtb_name)
    bootargs = compose_bootargs(word, boot["kernel_args"], testlog, boot["rotation"], boot["screen"])
    kernel_lines = {"kernel": kernel_format, "uimage_size": len(uimage) if uimage else None,
                    "kernel_addr_c": lz4_support["kernel_addr_c"] if lz4_support else None,
                    "device_name": device_facts["facts"]["PP_DEVICE_NAME"]}
    boot_ini = boot_ini_text(bootargs, uboot_dtb_name, kernel_dtb_name, sdtune=sdtune, **kernel_lines)
    nosdtune_boot_ini = boot_ini_text(bootargs, uboot_dtb_name, kernel_dtb_name, **kernel_lines) if sdtune else None
    extlinux_files = None
    if kit_variant is not None:
        if kernel_format != "lz4":
            raise BuildError("the extlinux files boot the LZ4 uImage: a kit with u_boot_variant needs --kernel lz4")
        extlinux_files = {
            EXTLINUX_NAME: extlinux_conf(bootargs, UIMAGE_NAME, kernel_dtb_name, "1", sdtune),
            EXTLINUX_FALLBACK_NAME: extlinux_conf(bootargs, KERNEL_NAME, kernel_dtb_name, "fallback", sdtune),
        }
    if mainline_slot is not None:
        sizes = {"scriptaddr": max(len(d) for d in extlinux_files.values()), "fdt_addr_r": len(kernel_tree),
                 "kernel_addr_r": [len(uimage), len(kernel_blob)]}
        optee = variant_trust(boot["variant"]) == "optee"
        memory = check_mainline_memory(mainline_slot, mainline_report["command"], sizes, mainline_dtb, optee)
        run = int(kernel_info["booti_run_address"], 16)
        end = run + int(kernel_info["image_size"], 16)
        for f_start, f_end, what in MAINLINE_FORBIDDEN:
            if (optee or what != "OP-TEE") and run < f_end and f_start < end:
                raise BuildError(f"the kernel at its run address {run:#x}-{end:#x} overlaps {what}")
        memory["kernel_run"] = [hex(run), hex(end)]
        mainline_report["memory"] = memory
    return locals()


def identify(*, boot, dtb_blob, extra, kernel_format, kit_variant, logo, name, sdtune, testlog, **_):
    """The boot module's part of the build id (root.identify): the logo, U-Boot's input tree by content, SD tuning,
    the kernel format, the boot extras; and the image's label: a test image has "-test" after the frontend's name
    (the build id leaves the test word out: the root is the same), a --boot-extra kit its label after that."""
    boot_identity = {"boot_logo": logo, "u_boot_input_sha256": sha256_bytes(dtb_blob)}
    if sdtune:
        boot_identity["sd_tuning_cache"] = True
    if kernel_format != "raw":
        boot_identity["kernel_format"] = kernel_format
    if extra:
        boot_identity["boot_extra"] = {"spec_sha256": extra["spec_sha256"],
                                       "files": [[name_, sha] for _full, name_, sha in extra["files"]]}
    # The extlinux files are on BOOT; the U-Boot variant is not in the build id, so the images of two variants have
    # the same root and BOOT and differ in the U-Boot slot only (the label and manifest name the variant).
    if kit_variant is not None:
        boot_identity["extlinux"] = True
    image_label = name + ("-test" if testlog else "") + (f"-{extra['label']}" if extra else "") + (
        f"-uboot-{boot['variant_name'].lower()}" if kit_variant is not None else "")
    return {"boot_identity": boot_identity, "image_label": image_label}


def root_files(*, boot, sd_powercut, sd_powercut_report, stage, **_):
    """The boot module's own file on the root (root.stage_base, then this, then root.stage_root): the SD power cut's
    settings (SD_POWERCUT_CONF), from the boot section's reboot_sd_powercut, for every reboot."""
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
            "host": sd_powercut["host"], "driver": sd_powercut["driver"], "ms": sd_powercut["cut_ms"],
            "regulator": sd_powercut["regulator"], "evidence": boot["sd_powercut_origin"],
            "status": "Host-checked against the 7.2 tree and Image; this image's every-reboot use of it is host-checked "
                      "only until the image is booted."})
    return {"sd_powercut_report": sd_powercut_report}


def check_root(**_):
    """Nothing of BOOT to check against the staged root."""
    return {}


def boot_files(*, boot_dtb, boot_ini, boot_stage, boot_texts, device_dir, dtb_size, extlinux_files, extra, has_logo,
               kernel_dtb_name, kernel_info, kernel_path, kernel_tree, logo, lz4_support, lz4_tool, nosdtune_boot_ini,
               testlog, uboot_dtb_name, uimage, work_dir, **_):
    """BOOT's files written to boot_stage in the order they go on the FAT, checked (boot scripts, test words, the LZ4
    kernel with U-Boot's decoder); fat_files and fat_dirs for the FAT."""
    os.makedirs(boot_stage)
    files = [(KERNEL_NAME, None, kernel_path)]
    if uimage:
        files.append((UIMAGE_NAME, uimage, None))
    files += [(kernel_dtb_name, kernel_tree, None), (uboot_dtb_name, boot_dtb, None), ("boot.ini", boot_ini, None)]
    if nosdtune_boot_ini:
        files.append((NOSDTUNE_BOOT_INI_NAME, nosdtune_boot_ini, None))
    logo_file = boot_logo_name(has_logo, logo)
    if has_logo:
        files.append((logo_file, None, os.path.join(device_dir, LOGO_NAME)))
    for text_name, text in boot_texts.items():
        files.append((text_name, text.encode("ascii"), None))
    files.append((BOOT_README_NAME, BOOT_README.encode(), None))
    if extlinux_files:
        os.makedirs(os.path.join(boot_stage, EXTLINUX_DIR))
        files += [(n, data, None) for n, data in extlinux_files.items()]
    fat_files = []
    for target_name, data, source in files:
        target = os.path.join(boot_stage, *target_name.split("/"))
        if source:
            shutil.copyfile(source, target)
        else:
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
    boot_scripts = check_boot_scripts(on_boot, uboot_dtb_name)
    test_words_on_boot = testkit.check_test_words(on_boot, testlog, TEST_WORD_NAMES)
    if testkit.find_test_words(boot_ini.decode("ascii"), TEST_WORD_NAMES) != ([TESTLOG_WORD] if testlog else []):
        raise BuildError(f"the builder's boot.ini must have {TESTLOG_WORD} exactly when it is a test image")
    lz4_report = None
    if any(n.lower().endswith(".uimg") for n in on_boot):
        if not lz4_support:
            raise BuildError("a uImage is on BOOT, but this build is --kernel raw")
        run = int(kernel_info["booti_run_address"], 16)
        regions = dtb_reserved_regions(kernel_tree) + dtb_reserved_regions(boot_dtb) + [
            (DTB_LOADADDR, DTB_LOADADDR + dtb_size, "the DTB"),
            (SDTUNE_ADDR, SDTUNE_ADDR + SDTUNE_BYTES, "the SD tuning record"),
            (run, run + int(kernel_info["image_size"], 16), "the kernel with its BSS")]
        decoder = build_lz4_host_decoder(work_dir, find_tool("cc"), REPO_ROOT)
        lz4_report = check_lz4_on_boot(on_boot, kernel_info, lz4_support, regions, decoder, work_dir)
        lz4_report["lz4_tool"] = tool_version([lz4_tool, "--version"])
        lz4_report["lz4_args"] = list(LZ4_ARGS)
        lz4_report["boot_ini_lines"] = [l for l in boot_ini.decode().split("\n")
                                        if "pp_lz" in l or UIMAGE_NAME in l or "bootm" in l]
    fat_dirs = (tuple(extra["dirs"]) if extra else ()) + ((EXTLINUX_DIR,) if extlinux_files else ())
    extlinux_report = None
    if extlinux_files:
        for target_name, data in extlinux_files.items():
            for word in re.findall(r"pp_testlog=\S*", data.decode("ascii")):
                if not testlog or word != TESTLOG_WORD:
                    raise BuildError(f"{target_name}: {word} on a {'test' if testlog else 'plain'} image")
            if testlog and TESTLOG_WORD not in data.decode("ascii").split():
                raise BuildError(f"{target_name}: no {TESTLOG_WORD} on a test image")
        extlinux_report = {name_: {"sha256": sha256_bytes(data), "text": data.decode("ascii")}
                           for name_, data in extlinux_files.items()}
    return locals()


def manifest_part(*, boot, boot_dtb, boot_ini, boot_scripts, bootargs, device_hashes, dtb_blob, dtb_spec,
                  extlinux_report, extra, frontend, input_dtb, kernel, kernel_args_report, kernel_dir, kernel_dtb_name,
                  kernel_format, kernel_info, kernel_tree, loader, logo, logo_chosen_by, logo_file, lz4_report,
                  mainline_report, nosdtune_boot_ini, pins, recorded_format, screen_report, sd_powercut_report, sdtune,
                  test_words_on_boot, testlog, testlog_chosen_by, u_boot_report, uboot_dtb_name, **_):
    """The boot module's part of the manifest (pipeline.build: after build_id, image, image_sha256 and image_bytes;
    the layout and the root's part, root.manifest_part, follow)."""
    kp = pins["kernel"]
    return {
        "status": (frontend.get("image_status", "Host-checked only: this exact build has not been booted.") if frontend else
                   "Host-checked only. Text menu and frontend slot, with no game frontend and no "
                   "libraries. This exact build has not been booted."),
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
            "test_words_on_boot": test_words_on_boot,
            "what": "A test boot (the last pp_testlog= word is exactly pp_testlog=1) writes the boot record "
                    "to BOOT/logs; a plain boot writes no record, csv or counter there "
                    "(system/lib/paperplane/logger.sh, shutdown.sh). Built, not booted.",
        },
        "boot_readme_sha256": sha256_bytes(BOOT_README.encode()),
        "bootargs": bootargs,
        "dtb": {
            "kernel": kernel_dtb_name,
            "kernel_sha256": sha256_bytes(kernel_tree),
            "u_boot": uboot_dtb_name,
            "u_boot_sha256": sha256_bytes(boot_dtb),
            "u_boot_why": "U-Boot takes the first 'load ... .dtb' line of boot.ini as its own tree (board.c "
                          "load_dtb_from_boot_ini): the vendor tree every card gave it, U-Boot's input only.",
            "u_boot_refresh_millihertz": dtb_spec["output"]["refresh_millihertz"],
            "u_boot_made_by": f"{boot['source']} {DTB_SPEC_KEY}",
            "u_boot_edits": [{k: e[k] for k in ("node", "property", "type", "old", "new") if k in e}
                             for e in dtb_spec["edits"]],
            "u_boot_input": input_dtb,
            "u_boot_input_sha256": sha256_bytes(dtb_blob),
            "bytes": {kernel_dtb_name: len(kernel_tree), uboot_dtb_name: len(boot_dtb), input_dtb: len(dtb_blob)},
        },
        "boot_logo": {
            "file": logo_file,
            "sha256": device_hashes.get(LOGO_NAME),
            "shown_by_u_boot": logo,
            "chosen_by": logo_chosen_by,
            "switch": (f"none: {pins['device']['path']} has no {LOGO_NAME}, so U-Boot leaves the panel to the kernel"
                       if logo_file is None else
                       f"rename {LOGO_OFF_NAME} to {LOGO_NAME} on BOOT to show it" if not logo else
                       f"rename {LOGO_NAME} to {LOGO_OFF_NAME} on BOOT to skip the panel and logo"),
        },
        "u_boot_sha256": u_boot_report["slot_sha256"],
        "u_boot": u_boot_report,
        "u_boot_mainline": mainline_report and dict(mainline_report, pins_file=boot["mainline"]["pins_file"],
                                                    loader=boot["mainline"]["loader"]),
        "extlinux": extlinux_report and {
            "files": extlinux_report,
            "read_by": "the mainline U-Boot's built-in boot command (chips/rk3326/loader-mainline/paperplane.env); "
                       "U-Boot D reads boot.ini only",
        },
        "boot_record": {
            "file": f"{boot['source']} {BOOT_RECORD_KEY}",
            "sha256": boot["sha256"],
            "kernel_format_recorded": recorded_format,
            "soak": boot["record"].get("soak"),
            "kernel_args": kernel_args_report,
            **({"display_size": screen_report} if screen_report else {}),
        },
        "kernel_format": kernel_format,
        "reboot_sd_powercut": sd_powercut_report,
        "lz4_kernel": lz4_report and dict(lz4_report, status=(
            "Host-checked only: the boot guards passed. "
            "On the device: see boot_record.soak.")),
        "generated_boot_ini_sha256": sha256_bytes(boot_ini),
        "sd_tuning_cache": sdtune and {
            "file": SDTUNE_NAME,
            "written_by": "/lib/paperplane/logger.sh after the first frame, only when the kernel's "
                          "record changed",
            "boot_ini_lines": list(SDTUNE_BOOT_INI_LINES),
            "rollback": f"copy {NOSDTUNE_BOOT_INI_NAME} over boot.ini (full scan on every boot)",
            "nosdtune_boot_ini_sha256": sha256_bytes(nosdtune_boot_ini),
        },
        "boot_ini_sha256": sha256_bytes(boot_ini),
        "boot_scripts_checked": boot_scripts,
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


def build(out_dir: str, work_dir: str, frontend_dir: str = None, logo: str = None, boot_extra_dir: str = None,
          sdtune: bool = True, kernel_format: str = None, testlog: str = None, kernel_dir: str = None,
          libs_dir: str = None, mesa_dir: str = None, kit_dir: str = None) -> dict:
    """frontend_dir: an external frontend; without one the image has the text menu only, and no libraries.
    logo: "on" or "off"; None takes the frontend's "logo" field, else off (choose_logo). Off ships a device's logo as
    logo.bmp.off, so U-Boot leaves the panel to the kernel; on for a device with no logo.bmp is refused.
    boot_extra_dir: a folder with a boot-extra.json, test files for BOOT (testkit.load_boot_extra).
    sdtune: boot.ini passes BOOT's sdtune.bin to the kernel; boot.ini.nosdtune is the rollback. False leaves those
    lines out.
    kernel_format: "raw" or "lz4"; None takes the device record's (load_boot_record).
    testlog: "on" (a test image: TESTLOG_WORD in boot.ini) or "off"; None takes choose_testlog's default. The root is
    the same either way.
    kernel_dir: the kernel folder (default the pins' kernel.default_dir); libs_dir, mesa_dir: the library set and
    Mesa's install tree when not at the pins' default_dir (a frontend image only). kit_dir: a test kit
    (testkit.load_kit), in place of testlog and boot_extra_dir."""
    # One sequence for every device (image/pipeline.py) with this module's steps (above) and its LAYOUT.
    return pipeline.build(sys.modules[__name__], locals())


DEFAULT_WORK = os.path.join("work", "diag-build")


def default_out(device: str) -> str:
    """tools/build_image.py --out for an RK3326 device: dist/ (where the tests look for the text menu's image)."""
    return "dist"


def cli_build(out_dir: str, work_dir: str, frontend_dir: str = None, kit_dir: str = None) -> dict:
    """tools/build_image.py's build (the one CLI for every device): the device's image with a frontend or the text
    menu's, and with a test kit its test image. Everything else from the device's data and pins."""
    return build(out_dir, work_dir, frontend_dir, kit_dir=kit_dir)


def summary_lines(manifest: dict) -> list:
    """The boot module's lines of the build's summary (pipeline.summary): the logo, the test word, the kernel, U-Boot."""
    return [
        f"Logo:     {'on' if manifest['boot_logo']['shown_by_u_boot'] else 'off'} "
        f"({manifest['boot_logo']['chosen_by']}), {manifest['boot_logo']['file'] or 'no logo file'} on BOOT",
        f"Testlog:  {'on, a test image' if manifest['testlog']['test_image'] else 'off, a plain image'} "
        f"({manifest['testlog']['chosen_by']})",
        f"Kernel:   Linux {manifest['kernel']['release']}, {manifest['kernel_format']}"
        + (f" ({UIMAGE_NAME} {manifest['lz4_kernel']['sha256'][:8]}, Image fallback)" if manifest["lz4_kernel"] else "")
        + f"; tree {manifest['dtb']['kernel']}, U-Boot's {manifest['dtb']['u_boot']}",
        f"U-Boot:   variant {manifest['u_boot']['variant']} {manifest['u_boot']['slot_sha256'][:8]}"
        f" (malloc clear {'on' if manifest['u_boot']['malloc_clear'] else 'off'}"
        + (f"; trust {manifest['u_boot']['trust']['kind']} {manifest['u_boot']['trust']['sha256'][:8]}"
           if "trust" in manifest["u_boot"] else "") + ")",
    ]
