#!/usr/bin/env python3
"""The H700 boot module (family h700-extlinux: the RG SP, the RG34XX): the loader range and BOOT of the device's
image, Linux 7.2 started by U-Boot's extlinux.conf. Run through tools/build_image.py --device rg-sp|rg34xx.

These are the chip's own steps of image/pipeline.py; the root is image/root.py's. devices/<name>/default.json names
the device's default loader, kernel and tree, and an optional candidate that --default never builds. A --default
image has one entry, /boot/extlinux/extlinux.conf in the system partition with the kernel and trees beside it, and no
pp_ word on its command line but the loader's; a test kit's entries each end with pp_entry=<entry>, so a boot record
names the entry that ran. A kit with a boot sequence keeps its entries, kernels and trees on BOOT; one without
("sequence": false) has them in the system's /boot as the plain image does. Where a kernel goes in memory depends on the loader (the boot section's u_boot_memory.by_loader),
and each kernel is checked against the default loader's map. Every loader, kernel, tree and boot word is checked
(the check_* functions) before anything is written.
"""

from __future__ import annotations

import json
import os
import re
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.dont_write_bytecode = True
from image import common  # noqa: E402  (the code both builders share)
from image import pipeline  # noqa: E402  (the build's one sequence)
from image import release as release_lib  # noqa: E402  (BOOT's card.txt)
from image import testkit  # noqa: E402  (the test kits: entries, sequences, test words, the card's README)
from image import bluetooth as bt_lib  # noqa: E402  (the default's Bluetooth: the pins' module sets)
from image import games as games_lib  # noqa: E402  (the default's Bluetooth: the kernel's module build)
from image import wireless as wireless_lib  # noqa: E402  (the default's Wi-Fi: the record's host)
import make_panel_h700  # noqa: E402  (tools/, on the path through image.common: a panel table's values)
# Repository code this module imports beyond image/pipeline.py CODE: in the build id (pipeline.code_paths).
CODE_EXTRA = ("tools/make_panel_h700.py",)

# This module's family, as devices/<name>/device.json names it.
FAMILY = "h700-extlinux"

BuildError = common.BuildError
sha256_bytes = common.sha256_bytes
REPO_ROOT = common.REPO_ROOT
SECTOR = common.SECTOR
# The pins of the device being built: the file its devices/<name>/device.json names ("pins"), set by
# tools/build_image.py. This default is the RG SP's, for code that imports the module. It is the device's own part,
# which names the chip-wide part as "chip" (load_pins).
MANIFEST = os.path.join("manifest", "rg-sp-image-inputs.json")
CHIP_KEY = common.CHIP_KEY
CHIP_FILE = common.CHIP_FILE
inside = common.inside
DEVICE_PART_KEYS = {"comment", "format", CHIP_KEY, "image_prefix", "device", "loader", "entry_args", "kernel", "games",
                    "wireless", "bluetooth"}
MEMORY_TYPES = ("lpddr3", "lpddr4")
# Every H700 loader detects the memory type at boot from the board's strap (memory_type "detect" in its pin), trains
# it and sets that type's rail (its pin's vdd_dram_mv_<type>), and U-Boot proper sets $memory_type from the type it
# trained. So every card carries each device tree once per type, <tree>-<type>.dtb: the tree as built for the type
# whose rail it states, and for the other type the same blob with only vdd-dram's minimum and maximum set to that
# type's value (memory_trees); each is checked against its type's value (check_dtb). extlinux's FDT path names the
# variable, so U-Boot loads only the tree of the type it trained, and with no such file it boots none.
MEMORY_DETECT = "detect"
FDT_MEMORY_TYPE = "${memory_type}"
# The device's panel versions (its data's display.panels): one tree each, built from devices/<device>/dts/<TREE_PREFIX>
# <tree>.dts (tools/build_kernel.sh), its panel table a file of the device's firmware/panels/ (check_panels).
PANEL_KEYS = {"name", "table", "tree"}
PANEL_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")
# The panel revision read at boot (the loader's patch 2014, chips/h700/loader/patches): a device whose two panels each
# give pe6, the level the panel drives on PE6 once powered (one "high", one "low"). Every image of it carries both
# panels' trees, each on BOOT once per memory type under its level, <device>-pe6-<level>-<type>.dtb (panel_boot_stem).
# An entry on one of them names PANEL_VAR[its own panel's level] in its FDT path: U-Boot puts the level it reads there,
# the entry's own level when the read is unclear (so that panel is the fallback), the other level when the swap is on
# (Volume Down held at power-on, or the swap file BOOT/extlinux/panel-swap, which Linux keeps as PANEL_WORD reports).
# A device with one panel names no variable, so its boot never powers the panel early.
PANEL_LEVELS = ("high", "low")
PANEL_VAR = {"high": "${panel_pe6_or_high}", "low": "${panel_pe6_or_low}"}
PANEL_WORD = "pp_panel=${panel_boot}"
PANEL_TABLE_DIR = "firmware/panels/"
# The panel's size is required device data (display.width_px and height_px, common.check_display_size_record): every
# panel table's preferred timing must be that size (check_panels: the tree names the table, the driver takes the
# timing from it), and every entry's APPEND carries common.SCREEN_WORD after frontend=, which the menu reads before
# its first frame. No size is assumed for any device.
TREE_PREFIX = "sun50i-h700-pp-"
BOOT_RECORD_KEY = "boot"
# The extlinux.conf template, chip-wide (the same for the RG SP and the RG34XX).
TEMPLATE_PATH = "chips/h700/extlinux.conf.template"
TEMPLATE_NAME = os.path.basename(TEMPLATE_PATH)

# The partition layout (common.LAYOUT, data passed by pipeline.build): gamessetup.sh, ppgrow and
# /etc/paperplane-games work only if p1 starts where the loader range ends and GAMES at a 4 MiB boundary after
# SYSTEM-B (common.Layout.check, at every build). The H700 layout is every device's. ppgrow takes the layout as
# arguments (/etc/paperplane-games).
LAYOUT = common.LAYOUT
LOADER_FIRST_SECTOR = 16    # manifest loader.first_sector; the boot ROM's first place
LOADER_END_SECTOR = 32768   # exclusive: p1 starts here
LOADER_RANGE_BYTES = (LOADER_END_SECTOR - LOADER_FIRST_SECTOR) * SECTOR
BOOT0_MAGIC = b"eGON.BT0"   # U-Boot v2026.01 include/sunxi_image.h:19, at byte 4 of the loader
# The eGON header as U-Boot v2026.01 writes and checks it (tools/sunxi_egon.c:55-83, 145-166;
# include/sunxi_image.h:20, 35-39): an ARM branch first, the magic, a checksum, the SPL length (a
# multiple of 512, at most the file); the checksum is the sum of the SPL's little-endian words with
# the checksum field set to the stamp value.
BROM_STAMP_VALUE = 0x5F0A6C39
EGON_HEADER = struct.Struct("<I8sII")
LOADER_BIN_NAME = "u-boot-sunxi-with-spl.bin"
# The loader's pins file keeps its builds in sets, same format each: every top-level key that starts with "outputs"
# is one, read by name. A variant is looked up in all.
LOADER_PIN_SET_PREFIX = "outputs"
LOADER_CONF = "etc/paperplane-loader"  # read by lib/paperplane/boot-record.sh (the logger)
# Room kept free below the top of U-Boot's boot area for the relocated device tree (the boot section's
# u_boot_memory.bootm_top): the RG SP's tree is about 33 KB, libfdt grows it by a few KB. Proposed.
RELOCATED_DTB_ROOM = 1 << 20

EXTLINUX_DIR = "extlinux"
EXTLINUX_NAME = "extlinux/extlinux.conf"
# The plain image and a kit without a boot sequence: the kernels, the trees and the entry files in the system's /boot
# (common.SYSTEM_BOOT_DIR), which the loader reads from the system partition the card's boot control record names,
# with the root and the start's words from the loader (common.SYSTEM_ROOT_WORDS); BOOT keeps only an empty extlinux/
# folder for the panel swap file (Linux writes it, U-Boot reads it from BOOT) and a kit's README. A kit with a boot
# sequence keeps them all on BOOT, with root=/dev/mmcblk0p2: sequence.sh rewrites BOOT's extlinux.conf between boots,
# and the loader reaches it when the system has no /boot/extlinux/extlinux.conf and no trial is due.
SYSTEM_BOOT_DIR = common.SYSTEM_BOOT_DIR
# The loader's boot command (CONFIG_BOOTCOMMAND in its pinned .config) that this layout needs: the system partition the
# boot control record names (ppslot, patch 2015), the good slot's after a trial start that returned, BOOT's
# extlinux.conf, then the distro boot.
LOADER_BOOT_COMMAND = (
    "ppslot select mmc 0; "
    "sysboot mmc 0:${pp_slot} any ${scriptaddr} /boot/extlinux/extlinux.conf; "
    "ppslot other && sysboot mmc 0:${pp_slot} any ${scriptaddr} /boot/extlinux/extlinux.conf; "
    "sysboot mmc 0:1 any ${scriptaddr} /extlinux/extlinux.conf; "
    "run distro_bootcmd")
LOADER_CONFIG_NEEDS = {"CONFIG_CMD_PPSLOT": "y", "CONFIG_FS_EXT4": "y", "CONFIG_FS_FAT": "y", "CONFIG_CMD_SYSBOOT": "y"}
LOADER_CONFIG_NAME = ".config"
# sequence.sh copies an entry file over extlinux.conf only if it is at most one sector: U-Boot
# then reads it from its first cluster alone, without the FAT (fs/fat/fat.c get_contents at
# v2026.01, lines 332-447: no get_fatent while the file fits one cluster). Builder notes,
# "Power cuts".
EXTLINUX_MAX_BYTES = 512
BOOT_README_NAME = "README.txt"
# The device's default (default.json, format 2): the loader and kernel that made the cut, and a candidate.
DEFAULT_NAME = "default.json"
DEFAULT_KEYS = {"format", "default", "candidate"}
DEFAULT_PARTS = ("loader", "kernel", "device_tree")
EVIDENCE_LABELS = ("Hardware verified", "Author reported", "Source verified", "Proposed", "Unknown")
BOOT_SUFFIX = {"raw": "", "gzip": ".gz", "lz4": ".lz4"}       # Image-<variant><suffix> on BOOT
ENTRY_SUFFIX = {"raw": "", "gzip": "-gz", "lz4": "-lz4"}      # entry <variant><suffix>
VARIANT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")
ENTRY_NAME = testkit.ENTRY_NAME
BOOT_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,40}")
KERNEL_FORMATS = ("raw", "gzip", "lz4")
# The HDMI driver (a trimmed kernel may have it off). Built in only counts: these images ship no modules.
HDMI_DRIVER_SYMBOL = "CONFIG_DRM_SUN8I_DW_HDMI"
GZIP_MAGIC = b"\x1f\x8b"
LZ4_FRAME_MAGIC = b"\x04\x22\x4d\x18"

# Kernel words. One word each, plain characters: APPEND goes through U-Boot's macro expansion
# (boot/pxe_utils.c:636-657, cli_simple_process_macros), so no "$", quote or space comes from a record.
ARG_WORD = testkit.ARG_WORD
# U-Boot copies APPEND into a CONFIG_SYS_CBSIZE buffer with its NUL (pxe_utils.c:636-646); the
# default is 1024 (common/Kconfig SYS_CBSIZE), not set by ROCKNIX's defconfig.
APPEND_MAX = 1023
# Set by the builder only. pp_entry is read by no kernel: Linux hands an unknown word with "=" and
# no "." to init as an environment variable (init/main.c:503-548 at 7.2, unknown_bootoption), as
# it does frontend=; system/init and boot.sh read neither from the environment.
ARG_RESERVED = ("frontend", "pp_entry", "pp_screen", "pp_panel")
# Rockchip-only words, and the RK3326's own boot words: never for this device. The RK3326's BOOTARGS
# and its boot words (KERNEL_ARG_RESERVED), both in image/boot/rockchip.py. fbcon only
# with a rotate option (the V4's fbcon=rotate:2; the RG SP's panel is not mounted rotated): the boot
# words have fbcon=logo-pos:center,logo-count:1 for the boot logo (kernel logo1).
NOT_FOR_H700 = ("fiq_debugger.console_enable", "swiotlb", "max_cpufreq", "boot_cpufreq", "max_gpufreq",
                "max_ddrfreq", "net.ifnames", "pp_sdtune", "pp_lz", "pp_dev")
NOT_FOR_H700_PREFIXES = ("rockchip", "rk_", "rk8", "fiq_debugger")
FBCON_ROTATE = re.compile(r"(?:^|,)rotate")
REQUIRED_KERNEL_STRING = b"pp_boot:"
ARM64_IMAGE_MAGIC = b"ARM\x64"
SZ_2M = 0x200000


# ---------------------------------------------------------------- inputs ---

def check_device_part(part: dict, where: str) -> None:
    """The device part's own keys: chip (the chip-wide pins file), image_prefix, device, loader.built (the device's
    loader pins file). Anything else it holds merges into the chip part's sections (kernel, games, wireless,
    bluetooth). The memory rails and the panels are the device's data (device.json memory and display.panels)."""
    extra = sorted(set(part) - DEVICE_PART_KEYS)
    if extra:
        raise BuildError(f"{where}: {', '.join(extra)}: not a key of a device part "
                         f"({', '.join(sorted(DEVICE_PART_KEYS))})")
    chip = part.get(CHIP_KEY)
    if not (isinstance(chip, str) and CHIP_FILE.fullmatch(chip)) or chip == MANIFEST:
        raise BuildError(f"{where}: chip must name the chip-wide pins file, chips/<chip>/chip.json")
    for key in ("image_prefix", "device"):
        if key not in part:
            raise BuildError(f"{where}: a device part has its own {key}")
    loader = part.get("loader")
    if not isinstance(loader, dict) or set(loader) != {"built"} or not isinstance(loader["built"], dict) or \
            not isinstance(loader["built"].get("pins_file"), str):
        raise BuildError(f"{where}: loader holds built, with the device's loader pins_file")


def load_pins() -> dict:
    """The device's pins: its own part (MANIFEST, the file its device.json names) merged with the chip-wide part that
    part names as "chip" (common.load_pins_parts, under REPO_ROOT: tests point it at a copy), in the one shape the rest
    of the builder reads. The build id covers them."""
    pins = common.load_pins_parts(REPO_ROOT, MANIFEST, check_device_part)
    loader = pins["loader"]
    if (loader["first_sector"], loader["end_sector"]) != (LOADER_FIRST_SECTOR, LOADER_END_SECTOR):
        raise BuildError(f"{MANIFEST}: loader range {loader['first_sector']}-{loader['end_sector']} is not "
                         f"{LOADER_FIRST_SECTOR}-{LOADER_END_SECTOR}")
    # PaperPlane's test words (manifest/test-words.json, one list for every device).
    pins["test_words"] = common.load_test_words()
    return pins


def check_word_list(field, where: str) -> list:
    """The boot section's kernel_args or entry_args: a non-empty list of words (device.schema.json kernel_word); the
    words in order."""
    if not isinstance(field, list) or not field or not all(isinstance(w, str) and ARG_WORD.fullmatch(w) for w in field):
        raise BuildError(f"{where} must be a non-empty list of kernel words")
    return list(field)


def device_data(pins: dict) -> dict:
    """The device's data (common.device_data: chips/h700/chip.json device_defaults with its device.json)."""
    _root, device = common.device_folder(os.path.join(REPO_ROOT, pins["device"]["path"]), pins)
    return common.device_data(REPO_ROOT, device)


def load_device_record(pins: dict) -> dict:
    """The device's boot section, memory and panels (device_data), with the manifest's word lists, checked: the
    shape every later step reads (kernel words, memory maps, the memory rail the trees must set)."""
    data = device_data(pins)
    record = data["data"][BOOT_RECORD_KEY]
    where = f"{data['where']} {BOOT_RECORD_KEY}"
    formats = record.get("kernel_formats") or []
    if not isinstance(formats, list) or not set(formats) <= set(KERNEL_FORMATS) or "raw" not in formats:
        raise BuildError(f"{where}: kernel_formats must name raw and only {KERNEL_FORMATS}")
    rails = (data["data"].get("memory") or {}).get("vdd_dram_mv")
    if not (isinstance(rails, dict) and sorted(rails) == sorted(MEMORY_TYPES)
            and all(isinstance(v, int) and v > 0 for v in rails.values()) and len(set(rails.values())) == len(rails)):
        raise BuildError(f"{data['where']}: memory.vdd_dram_mv must give each memory type ({', '.join(MEMORY_TYPES)}) "
                         "its own rail value in mV: the loader detects the type at boot")
    bl31 = record.get("bl31_reserved")
    if not (isinstance(bl31, list) and len(bl31) == 2):
        raise BuildError(f"{where}: bl31_reserved must be [start, end]")
    mem = record.get("u_boot_memory") or {}
    manifest_words, ranges = (testkit.check_entry_args(pins["entry_args"], f"{MANIFEST}: entry_args")
                              if pins.get("entry_args") is not None else ([], {}))
    # Frontend words may have a range (pp_sleeploop=<1..200>) and may need other words on the same entry
    # (testkit.check_word_needs); testkit.check_entry_args reads the items as for entry_args.
    frontend_items, needs = testkit.check_word_needs(pins.get("frontend_args"), f"{MANIFEST}: frontend_args")
    frontend_words, frontend_ranges = (testkit.check_entry_args(frontend_items, f"{MANIFEST}: frontend_args")
                                       if frontend_items is not None else ([], {}))
    device = {
        "record": record, "where": where, "kernel_formats": sorted(formats),
        "kernel_args": check_word_list(record.get("kernel_args"), f"{where}: kernel_args"),
        # Words for one entry only: the boot section's, and the manifest's entry_args (pm_async=off,
        # video=HDMI-A-1:d), each with why and evidence.
        "entry_args": check_word_list(record.get("entry_args"), f"{where}: entry_args") + manifest_words,
        # Entry words with a range of values (the manifest's entry_args items with "values"), {name: (min, max)};
        # none at present. Kernel words: check_kernel_words wants "<name>=" in the entry's kernel Image.
        "entry_ranges": ranges,
        # Words for user space on an entry (the menu's test mode), not for the kernel: the manifest's
        # frontend_args, each with why and evidence. build() checks that a frontend file reads it.
        "frontend_args": frontend_words,
        # Frontend words with a range of values, {name: (min, max)} (pp_sleeploop=<1..200>): read by the
        # menu, never looked for in a kernel Image; build() checks a frontend file for "<name>=" or the name.
        "frontend_ranges": frontend_ranges,
        # {word, or a ranged word's name: [words that must be on the same entry]} (testkit.check_word_needs).
        "word_needs": needs,
        # Words for the image's own scripts on an entry (pp_testlog=1), each with why, evidence and the kernel
        # config symbols it needs. build() checks a script reads it.
        "overlay_args": testkit.check_overlay_args(pins.get("overlay_args"), f"{MANIFEST}: overlay_args"),
        # The memory rail of each memory type, in microvolts (device.json memory.vdd_dram_mv): what the loader's pin
        # and each type's tree must state (check_loader_memory, memory_trees; a check, never a setting).
        "vdd_dram_by_type": {kind: rails[kind] * 1000 for kind in MEMORY_TYPES},
        "data_where": data["where"],
        "name": data["data"]["name"],
        # The device's folder name (devices/<id>): the panel trees' BOOT names (panel_boot_stem).
        "id": os.path.basename(pins["device"]["path"].rstrip("/")),
        "panels": data["data"].get("display", {}).get("panels"),
        # display.width_px and height_px, (width, height): the panel's size, required.
        "screen": common.check_display_size_record(data["data"].get("display", {}), f"{data['where']} display"),
        "bl31": tuple(common.parse_address(a, f"{where}: bl31_reserved") for a in bl31),
        # PaperPlane's test words (load_pins; testkit.test_word_names), and for the kit's messages and checks the pins
        # file and the family.
        "test_words": pins["test_words"],
        "pins_file": MANIFEST,
        "family": FAMILY,
    }
    clash = sorted(n for n in frontend_ranges if n in ranges or any(
        w.split("=", 1)[0] == n for w in device["kernel_args"] + device["entry_args"] + list(device["overlay_args"])))
    if clash:
        raise BuildError(f"{MANIFEST}: frontend_args: {', '.join(clash)} is also another list's word")
    # A needed word is a plain word, or (pp_sleeploop_gap needs pp_sleeploop) a ranged word's bare name.
    plain = set(device["entry_args"]) | set(frontend_words) | set(device["overlay_args"]) | set(frontend_ranges)
    for key, need in needs.items():
        unknown = [w for w in need if w not in plain]
        if unknown:
            raise BuildError(f"{MANIFEST}: frontend_args: {key} needs {', '.join(unknown)}, which no entry may carry "
                             "(not a word of entry_args, frontend_args or overlay_args)")
    # Every test word of this family's own lists is in PaperPlane's one list (after the lists' own checks).
    missing = sorted(testkit.own_test_word_names(device) - testkit.test_word_names(device))
    if missing:
        raise BuildError(f"{', '.join(missing)}: a test word of {MANIFEST} or {where} that {common.TEST_WORDS} "
                         "does not list")
    for key in ("kernel_addr_r", "fdt_addr_r", "kernel_comp_addr_r", "kernel_comp_size", "bootm_top"):
        device[key] = common.parse_address(mem.get(key), f"{where}: u_boot_memory.{key}")
    # Loaders whose memory map differs from the one above (kernel_addr_r, and compressed kernels run where
    # they are unpacked). Keyed by the variant name in the loader's pins file.
    maps = {"default": memory_map(device, "default")}
    by_loader = mem.get("by_loader", {})
    if not isinstance(by_loader, dict):
        raise BuildError(f"{where}: u_boot_memory.by_loader must be an object")
    for variant, item in by_loader.items():
        if variant == "default" or not isinstance(item, dict) or \
                set(item) - {"kernel_addr_r", "compressed_runs_unpacked"} or \
                not testkit._is_bool(item.get("compressed_runs_unpacked", False)):
            raise BuildError(f"{where}: u_boot_memory.by_loader.{variant}: kernel_addr_r and "
                             "compressed_runs_unpacked (true/false)")
        changed = dict(device)
        if "kernel_addr_r" in item:
            changed["kernel_addr_r"] = common.parse_address(item["kernel_addr_r"],
                                                        f"{where}: u_boot_memory.by_loader.{variant}.kernel_addr_r")
        maps[variant] = memory_map(changed, variant, item.get("compressed_runs_unpacked", False))
    device["memory_maps"] = maps
    return device


def memory_map(device: dict, name: str, compressed_runs_unpacked: bool = False) -> dict:
    """Where one loader puts the kernel: the addresses booti uses (the boot section's u_boot_memory)."""
    return {"name": name, "kernel_addr_r": device["kernel_addr_r"], "fdt_addr_r": device["fdt_addr_r"],
            "kernel_comp_addr_r": device["kernel_comp_addr_r"], "kernel_comp_size": device["kernel_comp_size"],
            "bootm_top": device.get("bootm_top"), "compressed_runs_unpacked": compressed_runs_unpacked}


def loader_memory_maps(device: dict, loader: dict) -> list:
    """The memory maps a loader's kernels are checked against: the pinned variant's own map (default_loader
    refuses a default loader without one)."""
    return [device["memory_maps"][loader["variant"]]]


def check_kernel_words(words: list, kernels: dict, where: str, user_words: tuple = (),
                       overlay_words: tuple = ()) -> list:
    """Each word plain; no name twice; none reserved, Rockchip-only or the V4's; a pp_ word only if
    every kernel Image has its "name=" (the V4's rule, check_kernel_args), except a word in
    user_words (the manifest's frontend_args), which user space reads and the kernel passes on:
    build() checks a frontend file for its "name=" instead; and a word in overlay_words (the
    manifest's overlay_args), which the image's own scripts read: build() checks a file of
    /lib/paperplane for it. Returns the report."""
    names, report = set(), []
    for word in words:
        match = ARG_WORD.fullmatch(word) if isinstance(word, str) else None
        if not match:
            raise BuildError(f"{where}: {word!r} is not one plain word (letters, digits, _ . , : - / and one =)")
        name = match.group(1)
        if name in ARG_RESERVED:
            raise BuildError(f"{where}: {name} is set by the builder")
        if name in NOT_FOR_H700 or name.startswith(NOT_FOR_H700_PREFIXES) or \
                (name == "fbcon" and FBCON_ROTATE.search(word.partition("=")[2])):
            raise BuildError(f"{where}: {word} is a Rockchip or V4 word, not for the RG SP")
        if name in names:
            raise BuildError(f"{where}: {name} is given twice")
        names.add(name)
        known = None
        if word in user_words:
            report.append({"arg": word, "in_kernel_image": None, "read_by": "frontend"})
            continue
        if word in overlay_words:
            report.append({"arg": word, "in_kernel_image": None, "read_by": "overlay"})
            continue
        if name.startswith("pp_"):
            missing = [label for label, blob in kernels.items() if f"{name}=".encode() not in blob]
            if missing:
                raise BuildError(f"{where}: {word}: the {' and '.join(missing)} Image has no \"{name}=\" "
                                 "(the patch that reads it is not in that kernel)")
            known = True
        report.append({"arg": word, "in_kernel_image": known})
    return report


# --------------------------------------------------------------- default ---

def _tree_file(tree) -> bool:
    """A default.json device tree: a .dtb file name in the kernel folder (rg-sp-hdmi-wifi-gpu.dtb), or one in a
    kernel's own folder (sd2/rg-sp-hdmi-wifi-gpu.dtb: a tree that kernel's build makes, pinned by that path),
    which goes on BOOT under its file name (default_entries)."""
    folder, sep, name = tree.rpartition("/") if isinstance(tree, str) else ("", "", None)
    return isinstance(name, str) and bool(BOOT_FILE_NAME.fullmatch(name)) and name.endswith(".dtb") and \
        (not sep or bool(VARIANT_NAME.fullmatch(folder)))


def _default_part(part: str, item, device: dict, bad, slot: str, tested: bool) -> dict:
    """One part of a slot of default.json: loader {variant}, kernel {name, file, format,
    unpacks_to}, device_tree {file}; each with evidence (its label). In the default slot the evidence is "Hardware
    verified"; a candidate may be untested (any label)."""
    where = f"{slot}.{part}"
    keys = {"loader": {"variant"}, "kernel": {"name", "file", "format", "unpacks_to"},
            "device_tree": {"file"}}[part] | {"evidence"}
    if not isinstance(item, dict) or set(item) - keys:
        bad(f"{where} has only {sorted(keys)}")
    evidence = item.get("evidence")
    if tested:
        if not (isinstance(evidence, str) and evidence.startswith("Hardware verified")):
            bad(f"{where}.evidence must start with \"Hardware verified\": the default is only a build that "
                "has booted on the device")
    else:
        if not (isinstance(evidence, str) and evidence.startswith(EVIDENCE_LABELS)):
            bad(f"{where}.evidence must start with an evidence label: {', '.join(EVIDENCE_LABELS)}")
    if part == "loader":
        variant = item.get("variant")
        if not (isinstance(variant, str) and VARIANT_NAME.fullmatch(variant) and variant != "default"):
            bad(f"{where}.variant must be a build in the loader's pins file")
    elif part == "device_tree":
        if not _tree_file(item.get("file")):
            bad(f"{where}.file must be a .dtb file name in the kernel folder")
    else:
        name, fmt = item.get("name"), item.get("format")
        if not (isinstance(name, str) and VARIANT_NAME.fullmatch(name)):
            bad(f"{where}.name must be the kernel's short name (lower-case letters, digits and -)")
        if fmt not in device["kernel_formats"]:
            bad(f"{where}.format {fmt!r} is not one of {device['kernel_formats']} ({device['where']} kernel_formats)")
        if (fmt == "raw") == ("unpacks_to" in item):
            bad(f"{where}: a compressed kernel names its raw Image in unpacks_to, a raw one does not")
        files = [item.get("file")] + ([item["unpacks_to"]] if fmt != "raw" else [])
        if not all(inside(f) and "/" in f for f in files) or len({f.split("/")[0] for f in files}) != 1:
            bad(f"{where}.file{' and unpacks_to' if fmt != 'raw' else ''} must be paths in one kernel folder")
    return item


def load_default(path: str, device: dict) -> dict:
    """devices/rg-sp/default.json: the device's default, the loader, kernel and device tree that
    have booted on the device, and an optional candidate (a
    build picked that has not booted yet). No hashes: their pins are where they were
    pinned. Read at every build; --default builds the default slot (never the candidate)."""
    where = os.path.relpath(path, REPO_ROOT) if os.path.isabs(path) else path
    if not os.path.isfile(path):
        raise BuildError(f"default: {where} is missing: this device has no default")
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        spec = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise BuildError(f"default: cannot read {where}: {exc}")

    def bad(why: str):
        raise BuildError(f"default: {where}: {why}")

    if not isinstance(spec, dict) or spec.get("format") != 2:
        bad(f"format {spec.get('format') if isinstance(spec, dict) else None} is not one this builder knows")
    if not {"format", "default"} <= set(spec) <= DEFAULT_KEYS:
        bad(f"has format, default and an optional candidate; found {sorted(spec)}")
    slot = spec["default"]
    # A device with no boot record yet has default null and the picked pair as its candidate: nothing is the default
    # until a pair has booted and is agreed.
    if slot is None:
        if spec.get("candidate") is None:
            bad("default is null: then the pick is the candidate, which is missing")
    elif not isinstance(slot, dict) or set(slot) != set(DEFAULT_PARTS):
        bad(f"default has exactly {list(DEFAULT_PARTS)}")
    for part in DEFAULT_PARTS if slot is not None else ():
        _default_part(part, slot[part], device, bad, "default", tested=True)
    candidate = spec.get("candidate")
    if candidate is not None:
        # A candidate kernel may come with several device trees (device_trees, a list of device_tree items), each
        # picked, none booted. More than one kernel may be picked (kernels, a list of kernel items, in place of
        # kernel), each with its own evidence.
        lists = {"device_trees": "device_tree", "kernels": "kernel"}
        parts = [p for p in DEFAULT_PARTS + tuple(lists) if p in candidate] if isinstance(candidate, dict) else []
        if not parts or set(candidate) - set(DEFAULT_PARTS) - {"picked"} - set(lists) or \
                not (isinstance(candidate.get("picked"), str) and candidate["picked"].strip()) or \
                any(one in candidate and many in candidate for many, one in lists.items()):
            bad(f"candidate is null, or has picked and one or more of {list(DEFAULT_PARTS)} (or device_trees or "
                "kernels, a list, in place of device_tree or kernel)")
        for part in parts:
            if part in lists:
                items, one = candidate[part], lists[part]
                if not isinstance(items, list) or not items:
                    bad(f"candidate.{part} must be a non-empty list of {one} items")
                for item in items:
                    _default_part(one, item, device, bad, "candidate", tested=False)
                key = "file" if one == "device_tree" else "name"
                if len({item.get(key) for item in items}) != len(items):
                    bad(f"candidate.{part} names a {key} twice")
            else:
                _default_part(part, candidate[part], device, bad, "candidate", tested=False)
    return {"spec": spec, "default": slot, "candidate": candidate, "where": where, "sha256": sha256_bytes(raw)}


def default_summary(record: dict) -> str:
    """One line: the default pair and the candidate (build-tool output)."""
    slot, cand = record["default"], record["candidate"]
    text = (f"loader {slot['loader']['variant']}, kernel {slot['kernel']['name']} ({slot['kernel']['file']}), "
            f"device tree {slot['device_tree']['file']}") if slot else "none yet (no boot record)"
    if not cand:
        return text + "; candidate: none"
    parts = []
    for part in ("loader", "kernel", "kernels", "device_tree", "device_trees"):
        if part in cand:
            item = cand[part]
            parts.append({"loader": lambda: f"loader {item['variant']}",
                          "kernel": lambda: f"kernel {item['name']} ({item['file']})",
                          "kernels": lambda: "kernels " + ", ".join(f"{k['name']} ({k['file']})" for k in item),
                          "device_tree": lambda: f"device tree {item['file']}",
                          "device_trees": lambda: "device trees " + ", ".join(t["file"] for t in item)}[part]())
    return text + "; candidate: " + ", ".join(parts)


def candidate_pair(record: dict, where: str) -> dict:
    """The pair a device whose default.json has no default yet boots, on a test image or a plain image asked for with
    --candidate (load_boot): the candidate's loader, kernel and device tree, one of each (a list of one counts)."""
    cand = record["candidate"] or {}
    pair = {}
    for part, many in (("loader", None), ("kernel", "kernels"), ("device_tree", "device_trees")):
        if part in cand:
            pair[part] = cand[part]
        elif many in cand and len(cand[many]) == 1:
            pair[part] = cand[many][0]
        else:
            raise BuildError(f"{where}: {record['where']} names no default yet, and its candidate has no single "
                             f"{part} to boot")
    return pair


def default_entries(record: dict, device: dict = None) -> dict:
    """The default slot as an entries record: no sequence, no README, no pp_entry (the plain image carries no pp_
    word, and pp_entry= is how the scripts tell a test image). The one entry, extlinux.conf, is named after the
    kernel (<name>-lz4 for an LZ4 file), its file Image-<name><.gz|.lz4>. With the device record (the plain image), a
    device that reads its panel at boot (panel_levels) adds the other panel's tree, which the entry's FDT path reaches
    by the panel read."""
    slot = record["default"]
    kernel, source = slot["kernel"], slot["device_tree"]["file"]
    tree = source.rpartition("/")[2]    # a tree in a kernel's own folder goes on BOOT under its file name
    fmt = kernel["format"]
    boot_kernel = f"Image-{kernel['name']}{BOOT_SUFFIX[fmt]}"
    entry = f"{kernel['name']}{ENTRY_SUFFIX[fmt]}"
    if not (BOOT_FILE_NAME.fullmatch(boot_kernel) and ENTRY_NAME.fullmatch(entry)):
        raise BuildError(f"default: {record['where']}: kernel name {kernel['name']!r} gives no usable BOOT file "
                         "or entry name")
    item = {"source": kernel["file"], "format": fmt}
    if fmt != "raw":
        item["unpacks_to"] = kernel["unpacks_to"]
    options = {"first_entry_own_file": False, "pp_entry_word": False, "sequence": False}
    entries = [{"name": entry, "kernel": boot_kernel, "dtb": tree, "args": []}]
    trees = {tree: {"source": source}}
    if device is not None and panel_levels(device):
        # The panel read at boot (PANEL_LEVELS): both panels' trees. Volume Down at power-on and BOOT's
        # extlinux/panel-swap choose the other panel.
        panel_trees_on_boot(trees, device, source, record["where"])
    spec = {"format": 1, "name": "default", "default": record["spec"], **options,
            "kernels": {boot_kernel: item}, "device_trees": trees, "entries": entries}
    return {"spec": spec, "where": record["where"], "sha256": record["sha256"], "options": options,
            "kernels": spec["kernels"], "device_trees": spec["device_trees"], "entries": entries,
            "wireless": False, "bluetooth": False}   # load_inputs sets both: default_wireless, default_bluetooth


def panel_levels(device: dict) -> dict:
    """{tree: level} of a device that reads its panel at boot (PANEL_LEVELS: two panels, each with pe6, check_panels),
    else {}."""
    panels = device.get("panels") or []
    if len(panels) == 2 and sorted(str(p.get("pe6")) for p in panels) == sorted(PANEL_LEVELS):
        return {p["tree"]: p["pe6"] for p in panels}
    return {}


def panel_trees_on_boot(trees: dict, device: dict, source: str, where: str) -> str:
    """Both panels' trees in an entries' device_trees (a device that reads its panel at boot): the other panel's from
    the given tree's kernel folder. The given tree must be one panel's; its name is returned."""
    tree = source.rpartition("/")[2]
    levels = panel_levels(device)
    if tree not in levels:
        raise BuildError(f"{where}: the tree {tree} is no panel's of {device['data_where']} display.panels, whose "
                         "panels are read at boot (pe6)")
    folder = source.rpartition("/")[0]
    for other in levels:
        trees.setdefault(other, {"source": f"{folder}/{other}" if folder else other})
    return tree


def panel_boot_stem(device: dict, tree: str) -> str:
    """The stem of a tree's files on BOOT (memory_trees): <device>-pe6-<level> for a panel tree of a device that reads
    its panel at boot, else the tree's own name without .dtb."""
    level = panel_levels(device).get(tree)
    return f"{device['id']}-pe6-{level}" if level else tree[:-len(".dtb")]


def check_panel_read(device: dict, pin: dict, variant: str) -> bool:
    """True for a device that reads its panel at boot (PANEL_LEVELS). Its loader's pin must say the loader does it
    (panel_read pe6, patch 2014): the FDT path names variables only that loader sets."""
    if not panel_levels(device):
        return False
    if pin.get("panel_read") != "pe6":
        raise BuildError(f"loader {variant} does not read the panel (no panel_read pe6 in its pin), which "
                         f"{device['data_where']} display.panels pe6 needs")
    return True


def wireless_record(pins: dict) -> dict:
    """The device's wireless section (wireless.load_record with the chip's firmware manifest), which must be there."""
    return wireless_lib.load_record(os.path.join(REPO_ROOT, pins["device"]["path"]), pins,
                                    wireless_lib.firmware_manifest(pins), required=True)


def default_bluetooth(record: dict, pins: dict, wifi_on: bool, libs: bool) -> dict:
    """--default: Bluetooth on whenever the default kernel supports it, that is when its build (the games.modules
    item whose kernel_raw is the default kernel's raw Image) has a Bluetooth module set in the manifest's
    bluetooth.modules; and, as for any image with "bluetooth": true, Wi-Fi is on (the chip's Wi-Fi host powers its
    Bluetooth side), the image has the games libraries (--libs: bluetoothd and dbus-daemon are glibc programs) and the
    device's wireless section has its Bluetooth block. Off otherwise, with the reason (a default kernel with no
    Bluetooth set). Returns {on, build, why}."""
    kernel = record["default"]["kernel"]
    raw = kernel.get("unpacks_to", kernel["file"])
    out = {"on": False, "build": None}
    if not wifi_on:
        return dict(out, why="Wi-Fi is off in the default tree: the chip's Bluetooth side needs its Wi-Fi host")
    if not libs:
        return dict(out, why="no --libs: bluetoothd and dbus-daemon are glibc programs")
    builds = sorted(b for b, item in games_lib.load_games_pins(pins, MANIFEST)["modules"].items()
                    if item.get("kernel_raw") == raw)
    out["build"] = builds[0] if builds else None
    try:
        bt_sets = bt_lib.load_pins(pins, MANIFEST)["modules"]
    except BuildError:
        bt_sets = {}
    if not builds or builds[0] not in bt_sets:
        return dict(out, why=f"kernel {kernel['name']} has no Bluetooth module set ({MANIFEST} bluetooth.modules)")
    if not isinstance(wireless_record(pins)["record"].get("bluetooth"), dict):
        return dict(out, why="the device's wireless section has no Bluetooth block")
    return dict(out, on=True, why=f"kernel {kernel['name']} ({builds[0]}) has a Bluetooth module set: Bluetooth on")


def default_wireless(record: dict, kernel_dir: str, pins: dict) -> dict:
    """--default: Wi-Fi on when the default
    device tree has the device's Wi-Fi host on: the node named after the wireless section's host (4021000.mmc:
    mmc@4021000) with status okay or no status (enabled by device tree rule). Off when the device's data has
    no wireless section, the host's node is disabled or missing, or the tree cannot be read (then
    load_tree refuses it with its own reason). Returns {on, host, node, status, why}."""
    tree = record["default"]["device_tree"]["file"]
    out = {"on": False, "host": None, "node": None, "status": None, "tree": tree}
    if wireless_lib.WIRELESS_KEY not in device_data(pins)["data"]:
        return dict(out, why="the device's data has no wireless section")
    host = wireless_record(pins)["record"]["host"]
    unit = host[:-len(".mmc")]
    out["host"] = host
    try:
        with open(os.path.join(kernel_dir, tree), "rb") as fh:
            blob = fh.read()
        nodes = common.fdt_nodes(blob)
    except (OSError, BuildError, struct.error, ValueError, IndexError):
        return dict(out, why=f"{tree} could not be read here")
    for path, props in nodes:
        if path.rsplit("/", 1)[-1] == f"mmc@{unit}":
            status = fdt_string(blob, props, "status") or "okay"
            on = status in ("okay", "ok")
            return dict(out, on=on, node=path, status=status,
                        why=f"{tree}: {path} status {status}: Wi-Fi {'on' if on else 'off'}")
    return dict(out, why=f"{tree} has no mmc@{unit} node")


def default_loader(record: dict, pins: dict, device: dict, loader_dir: str = None) -> tuple:
    """The default loader's file and pin: (path, {sha256, size, set}). Refused: the variant not
    pinned in the loader's pins file, no memory map for it in the boot section, the file missing."""
    variant = record["default"]["loader"]["variant"]
    built_conf = pins["loader"].get("built") or {}
    pins_file = built_conf.get("pins_file") or "no pins file"
    built = load_built_loader_pins(pins)
    if variant not in built:
        raise BuildError(f"default: loader {variant} is not a build pinned in {pins_file}")
    if variant not in (device.get("memory_maps") or {}):
        raise BuildError(f"default: loader {variant} has no memory map in {device['where']} "
                         "u_boot_memory.by_loader, so where it puts the kernel is not known")
    loader_dir = loader_dir or os.path.join(REPO_ROOT, built_conf.get("default_dir", "work/loader-build/h700"))
    path = os.path.join(loader_dir, variant, built_conf.get("file_name", LOADER_BIN_NAME))
    if not os.path.isfile(path):
        raise BuildError(f"default: loader {variant}: {path} is missing (tools/build_loader_h700.sh)")
    return path, built[variant]


def check_default_loader(loader: dict, variant: str, pin: dict, path: str) -> None:
    """The loader file read is the pinned build of the default variant, hash and size."""
    if loader["file_sha256"] != pin["sha256"] or pin.get("size") not in (None, loader["length"]):
        raise BuildError(f"default: {path} ({loader['file_sha256'][:12]}, {loader['length']} bytes) is not the "
                         f"pinned {variant} build ({pin['sha256'][:12]}, {pin.get('size')} bytes)")
    loader["variant"], loader["pinned_in"] = variant, pin.get("set")
    loader["warnings"] = [w for w in loader["warnings"] if "is not a loader build pinned" not in w]


def check_loader_boot_command(path: str, variant: str, pin: dict) -> dict:
    """The default loader's boot command is the one this layout needs (LOADER_BOOT_COMMAND), with the options it uses
    (LOADER_CONFIG_NEEDS): read from the build's .config beside the loader file, which must be the pinned one."""
    config_path = os.path.join(os.path.dirname(path), LOADER_CONFIG_NAME)
    if not pin.get("config_sha256"):
        raise BuildError(f"default: loader {variant}: its pins name no {LOADER_CONFIG_NAME}, so its boot command is "
                         "not known")
    try:
        with open(config_path, "rb") as fh:
            raw = fh.read()
    except OSError:
        raise BuildError(f"default: loader {variant}: {config_path} is missing (tools/build_loader_h700.sh)")
    if sha256_bytes(raw) != pin["config_sha256"]:
        raise BuildError(f"default: loader {variant}: {config_path} is not the pinned build's {LOADER_CONFIG_NAME}")
    values = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if line.startswith("CONFIG_") and "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    command = values.get("CONFIG_BOOTCOMMAND", "")
    if command != f'"{LOADER_BOOT_COMMAND}"':
        raise BuildError(f"default: loader {variant}: its boot command {command} is not the one this layout needs "
                         f"({LOADER_BOOT_COMMAND!r})")
    missing = [f"{k}={v}" for k, v in LOADER_CONFIG_NEEDS.items() if values.get(k) != v]
    if missing:
        raise BuildError(f"default: loader {variant}: its .config lacks {', '.join(missing)}")
    return {"boot_command": LOADER_BOOT_COMMAND, "config_sha256": pin["config_sha256"],
            "options": dict(LOADER_CONFIG_NEEDS)}


def check_default_pins(record: dict, kernels: dict, trees: dict, pins: dict) -> dict:
    """The default kernel file, its raw Image and the device tree each match their pin in the
    manifest, and the kernel's banner names the uname_r recorded there. Returns what was checked."""
    pinned = pins["kernel"].get("pins") or {}
    uname = pins["kernel"].get("uname_r") or {}
    report = next(iter(kernels.values()))["report"]
    tree = next(iter(trees.values()))["report"]
    item = record["default"]["kernel"]
    checks = [(item["file"], report["sha256"])]
    if "unpacks_to" in item:
        checks.append((item["unpacks_to"], report["unpacked_sha256"]))
    checks.append((tree["source"], tree["sha256"]))
    for rel, sha in checks:
        if rel not in pinned:
            raise BuildError(f"default: {rel} has no pin in {MANIFEST} kernel.pins")
        if pinned[rel] != sha:
            raise BuildError(f"default: {rel} is {sha[:12]}, not the pinned build {pinned[rel][:12]} ({MANIFEST})")
    raw_rel = item.get("unpacks_to", item["file"])
    if raw_rel not in uname:
        raise BuildError(f"default: {raw_rel} has no uname_r in {MANIFEST}")
    words = report["banner"].split()
    found = words[2] if len(words) > 2 else None
    if found != uname[raw_rel]:
        raise BuildError(f"default: {raw_rel}'s banner names {found}, {MANIFEST} uname_r says {uname[raw_rel]}")
    return {"pins_matched": [rel for rel, _sha in checks], "uname_r": uname[raw_rel]}


def default_notices(record: dict, loader: dict, kernels: dict, pins: dict) -> list:
    """Build-tool notices (not errors): the card's loader is not the default loader; none of the
    card's kernels is the default kernel (the same raw Image, in any format)."""
    slot = record["default"]
    notices = []
    if slot is None:
        return [f"the device has no default yet ({record['where']}: a candidate only)"]
    want = slot["loader"]["variant"]
    if loader.get("variant") != want:
        have = loader.get("variant") or "not a pinned build"
        notices.append(f"this card's loader ({have}) is not the default loader ({want})")
    kernel = slot["kernel"]
    raw_rel = kernel.get("unpacks_to", kernel["file"])
    raw_pin = (pins["kernel"].get("pins") or {}).get(raw_rel)
    if raw_pin:
        has = any(k["report"].get("unpacked_sha256", k["report"]["sha256"]) == raw_pin for k in kernels.values())
    else:
        has = any(raw_rel in (k["report"]["source"], k["report"].get("unpacks_to")) for k in kernels.values())
    if not has:
        notices.append(f"none of this card's kernels is the default kernel ({kernel['name']}, {raw_rel})")
    return notices


# ---------------------------------------------------------------- loader ---

def check_egon(data: bytes, label: str) -> dict:
    """The boot ROM's header at the loader's first byte, checked as U-Boot's mkimage checks it
    (tools/sunxi_egon.c egon_verify_header) and with its checksum (egon_set_header)."""
    if len(data) < 512:
        raise BuildError(f"{label}: {len(data)} bytes, too short for a loader")
    branch, magic, checksum, length = EGON_HEADER.unpack_from(data, 0)
    if magic != BOOT0_MAGIC:
        raise BuildError(f"{label}: no {BOOT0_MAGIC.decode()} header at byte 4: not a sunxi loader")
    if branch & 0xFF000000 != 0xEA000000:
        raise BuildError(f"{label}: the first word {branch:#010x} is not an ARM branch")
    if not length or length % 512 or length > len(data):
        raise BuildError(f"{label}: eGON length {length} is not a multiple of 512 within the file ({len(data)} bytes)")
    words = list(struct.unpack_from(f"<{length // 4}I", data, 0))
    words[3] = BROM_STAMP_VALUE
    total = sum(words) & 0xFFFFFFFF
    if total != checksum:
        raise BuildError(f"{label}: eGON checksum {checksum:#010x}, the SPL sums to {total:#010x}: "
                         "the boot ROM would not start it")
    return {"spl_length": length, "checksum": f"{checksum:#010x}", "checksum_valid": True}


def load_built_loader_pins(pins: dict) -> dict:
    """{variant: {sha256, size, set}} for the loaders tools/build_loader_h700.sh built, from its
    pins file (chips/h700/loader/pins.json, read only): every key that starts with "outputs", by name. Entries
    that are not a build (a set's "note") are skipped. {} when the file is missing."""
    built = pins["loader"].get("built") or {}
    path = built.get("pins_file")
    if not path or not os.path.isfile(os.path.join(REPO_ROOT, path)):
        return {}
    record = common.read_locked(REPO_ROOT, path)
    found = {}
    for pin_set in sorted(k for k in record if k.startswith(LOADER_PIN_SET_PREFIX)):
        outputs = record.get(pin_set) or {}
        if not isinstance(outputs, dict):
            continue
        for variant, files in outputs.items():
            item = files.get(LOADER_BIN_NAME) if isinstance(files, dict) else None
            if not (isinstance(item, dict) and isinstance(item.get("sha256"), str)):
                continue
            if variant in found and found[variant]["sha256"] != item["sha256"]:
                raise BuildError(f"{path}: loader variant {variant} is pinned twice, with different hashes "
                                 f"({found[variant]['set']} and {pin_set})")
            config = files.get(LOADER_CONFIG_NAME)
            found.setdefault(variant, dict({"sha256": item["sha256"], "size": item.get("size"), "set": pin_set},
                                           **{k: files[k] for k in ("memory_type", "panel_read") + tuple(
                                               f"vdd_dram_mv_{t}" for t in MEMORY_TYPES) if k in files},
                                           **({"config_sha256": config["sha256"]} if isinstance(config, dict)
                                              and isinstance(config.get("sha256"), str) else {})))
    return found


def read_bare_loader(path: str, pins: dict) -> dict:
    """A bare u-boot-sunxi-with-spl.bin: at sector 16, zeros after it up to sector 32767. Refused:
    missing, larger than the gap before p1, no valid eGON header. A file that is not one of the
    loader builds pinned in the loader's pins file builds with a warning, as a kernel does."""
    if not os.path.isfile(path):
        raise BuildError(f"loader: {path} is missing. tools/build_loader_h700.sh builds it")
    with open(path, "rb") as fh:
        data = fh.read()
    if len(data) > LOADER_RANGE_BYTES:
        raise BuildError(f"loader: {path} is {len(data)} bytes; sectors {LOADER_FIRST_SECTOR}-"
                         f"{LOADER_END_SECTOR - 1} hold {LOADER_RANGE_BYTES}")
    egon = check_egon(data, f"loader: {path}")
    found = sha256_bytes(data)
    built = load_built_loader_pins(pins)
    variant = next((v for v, item in sorted(built.items()) if item["sha256"] == found), None)
    pinned_in = built[variant].get("set") if variant else None
    warnings = []
    pins_file = (pins["loader"].get("built") or {}).get("pins_file")
    if variant is None:
        warnings.append(f"loader {found[:12]} is not a loader build pinned in {pins_file or 'no pins file'}")
    elif built[variant]["size"] not in (None, len(data)):
        raise BuildError(f"loader: {path} has the {variant} build's hash but not its size")
    sectors = (len(data) + SECTOR - 1) // SECTOR
    padded = data + bytes(LOADER_RANGE_BYTES - len(data))
    return {"data": padded, "record": {}, "range_sha256": sha256_bytes(padded), "length": len(data),
            "sectors": sectors, "logger_sha256": sha256_bytes(padded[:sectors * SECTOR]), "warnings": warnings,
            "is_owner_rocknix": False, "kind": "bare", "file_sha256": found, "variant": variant,
            "pinned_in": pinned_in, "pins_file": pins_file, "egon": egon}


def check_loader_memory(loader: dict, device: dict, pins: dict) -> dict:
    """The loader's rail value for each memory type, {type: uV}. Every H700 loader detects the memory type
    (MEMORY_DETECT): the card takes only a bare loader pinned with memory_type detect and, for each type, a
    vdd_dram_mv_<type> equal to the device's memory.vdd_dram_mv, so no tree on the card states another rail than the
    one SPL sets for its type."""
    variant = loader.get("variant") if loader["kind"] == "bare" else None
    item = load_built_loader_pins(pins).get(variant) if variant else None
    if item is None:
        raise BuildError(f"loader: only a loader build pinned in {loader.get('pins_file') or 'the loader pins file'} "
                         f"goes on the card (its pin states each memory type's rail), not "
                         f"{(loader.get('file_sha256') or loader.get('range_sha256') or '?')[:12]}")
    if item.get("memory_type") != MEMORY_DETECT:
        raise BuildError(f"loader: {variant} is pinned with memory_type {item.get('memory_type')}, not "
                         f"{MEMORY_DETECT}: every H700 loader detects the memory type at boot")
    rails = {}
    for kind in MEMORY_TYPES:
        mv = item.get(f"vdd_dram_mv_{kind}")
        if not isinstance(mv, int) or mv <= 0:
            raise BuildError(f"loader: {variant} detects the memory type, and its pin has no vdd_dram_mv_{kind}")
        if mv * 1000 != device["vdd_dram_by_type"][kind]:
            raise BuildError(f"loader: {variant} sets {mv} mV for {kind}, and {device['data_where']} "
                             f"memory.vdd_dram_mv.{kind} says {device['vdd_dram_by_type'][kind] // 1000} mV")
        rails[kind] = mv * 1000
    return rails


def loader_conf(loader: dict) -> str:
    return ("# Written by tools/build_image.py: the loader on this card, for logger.sh.\n"
            f"LOADER_FIRST_SECTOR={LOADER_FIRST_SECTOR}\nLOADER_SECTORS={loader['sectors']}\n"
            f"LOADER_SHA256={loader['logger_sha256']}\n")


# ---------------------------------------------------------------- kernel ---

def booti_run_address(base: int, text_offset: int) -> int:
    """Where booti runs an Image found at base whose header allows any 2 MiB-aligned place
    (flags bit 3): ALIGN(base - text_offset, 2 MiB) + text_offset (U-Boot v2026.01
    arch/arm/lib/image.c:69-74). Equal to base: booti does not move it."""
    return (base - text_offset + SZ_2M - 1) // SZ_2M * SZ_2M + text_offset


def place_kernel(label: str, header: dict, mem: dict, device: dict, compressed_bytes: int = None) -> dict:
    """Where one loader's booti puts the kernel (mem: a memory map of the boot section), checked: the
    file and the running Image above BL31, below the DTB file at fdt_addr_r, and below the top of
    U-Boot's boot area less room for the relocated DTB. A raw Image is loaded at kernel_addr_r. A
    compressed one is loaded there and unpacked to kernel_comp_addr_r; then either moved back to
    kernel_addr_r (U-Boot as released: cmd/booti.c:50-73) or run where it was unpacked
    (chips/h700/loader/patches/2004-no-kernel-move.patch)."""
    load, fdt, bl31 = mem["kernel_addr_r"], mem["fdt_addr_r"], device["bl31"]
    text_offset, image_size = header["text_offset"], header["image_size"]
    file_bytes = header["bytes"] if compressed_bytes is None else compressed_bytes
    where = f"{label} kernel ({mem['name']} loader map)"
    if load < bl31[1]:
        raise BuildError(f"{where}: loaded at {load:#x}, inside BL31's {bl31[0]:#x}-{bl31[1]:#x}")
    if load + file_bytes > fdt:
        raise BuildError(f"{where}: {file_bytes} bytes at {load:#x} reach the DTB at {fdt:#x}")
    if compressed_bytes is None or not mem["compressed_runs_unpacked"]:
        found_at = load
    else:
        found_at = mem["kernel_comp_addr_r"]
    run = booti_run_address(found_at, text_offset)
    end = run + image_size
    if run < bl31[1]:
        raise BuildError(f"{where}: runs at {run:#x}, inside BL31's {bl31[0]:#x}-{bl31[1]:#x}")
    if end > fdt:
        raise BuildError(f"{where}: runs at {run:#x} to {end:#x}, past the DTB at {fdt:#x}")
    top = mem.get("bootm_top")
    if top is not None and end > top - RELOCATED_DTB_ROOM:
        raise BuildError(f"{where}: runs at {run:#x} to {end:#x}, leaving under {RELOCATED_DTB_ROOM:#x} "
                         f"below {top:#x} (bootm_top) for the relocated DTB")
    moves = []
    if compressed_bytes is not None and not mem["compressed_runs_unpacked"]:
        moves.append(f"unpacked Image {mem['kernel_comp_addr_r']:#x} -> {load:#x}")
    if run != found_at:
        moves.append(f"Image {found_at:#x} -> {run:#x}")
    return {"loader_map": mem["name"], "loaded_at": hex(load), "runs_at": hex(run), "runs_end": hex(end),
            "moves_in_memory": moves}


def inspect_h700_kernel(blob: bytes, label: str, device: dict, required: tuple = ()) -> dict:
    """An arm64 Image that U-Boot's booti can place (arch/arm/lib/image.c:69-74 at v2026.01) below
    fdt_addr_r and above BL31, with the pp_boot stamps. Its place is checked by place_kernel."""
    if blob[:2] == GZIP_MAGIC or blob[:4] == LZ4_FRAME_MAGIC:
        raise BuildError(f"{label} kernel is compressed: name it with its format and unpacks_to")
    if len(blob) < 64 or blob[56:60] != ARM64_IMAGE_MAGIC:
        raise BuildError(f"{label} kernel has no arm64 Image magic")
    text_offset, image_size, flags = struct.unpack("<QQQ", blob[8:32])
    if not image_size or image_size < len(blob):
        raise BuildError(f"{label} kernel: image_size {image_size} is below the file size {len(blob)}")
    if not flags & 8:
        raise BuildError(f"{label} kernel lacks the placement-anywhere flag")
    for want in (REQUIRED_KERNEL_STRING,) + tuple(w.encode() for w in required):
        if want not in blob:
            raise BuildError(f"{label} kernel has no \"{want.decode()}\": not built with PaperPlane's "
                             "stamp patch, so the image would measure nothing")
    banner = re.search(rb"Linux version [^\0\n]*", blob)
    if not banner:
        raise BuildError(f"{label} kernel has no version banner")
    return {"sha256": sha256_bytes(blob), "bytes": len(blob), "text_offset": hex(text_offset),
            "image_size": hex(image_size), "banner": banner.group(0).decode("ascii", "replace"),
            "pp_boot_strings": sorted({m.decode("ascii", "replace") for m in
                                       re.findall(rb"pp_boot: [ -~]{0,40}", blob)})[:8]}


def gunzip_one_member(blob: bytes, label: str, limit: int) -> bytes:
    """One gzip member and nothing after it, as U-Boot's gunzip() reads one (lib/gunzip.c)."""
    unpack = zlib.decompressobj(wbits=31)
    try:
        data = unpack.decompress(blob, limit + 1)
    except zlib.error as exc:
        raise BuildError(f"{label}: not a gzip stream U-Boot can unpack: {exc}")
    if len(data) > limit or unpack.unconsumed_tail:
        raise BuildError(f"{label}: unpacks to more than the {limit:#x} bytes before the device tree")
    if not unpack.eof or unpack.unused_data:
        raise BuildError(f"{label}: truncated gzip stream, or bytes after it")
    return data


def unlz4_with_uboot(blob: bytes, label: str, limit: int, work_dir: str) -> tuple:
    """The LZ4 frame checked with the RK3326's checker (common.check_lz4_frame: magic, version 1,
    independent blocks, the flags its tests used) and unpacked with U-Boot's ulz4fn built for the
    host (lib/lz4_wrapper.c of U-Boot v2026.01, tools/uboot-lz4-host). Returns (data, frame)."""
    try:
        frame = common.check_lz4_frame(blob)
    except BuildError as exc:
        raise BuildError(f"{label}: {str(exc).replace(common.UIMAGE_NAME + ': ', '')} (the V4 builder's LZ4 check)")
    os.makedirs(work_dir, exist_ok=True)
    decoder = common.build_lz4_host_decoder(work_dir, common.find_tool("cc"), REPO_ROOT)
    try:
        data = common.host_decode_lz4(decoder, blob, limit, work_dir)
    except BuildError as exc:
        raise BuildError(f"{label}: {str(exc).replace(common.UIMAGE_NAME + ': ', '')}")
    return data, frame


def read_kernel_config(source: str) -> dict:
    """The .config beside a kernel file: {symbol: value}, or None when there is none."""
    path = os.path.join(os.path.dirname(source), ".config")
    if not os.path.isfile(path):
        return None
    values = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = re.match(r"(CONFIG_[A-Za-z0-9_]+)=(.*)", line.strip())
            if m:
                values[m.group(1)] = m.group(2)
    return {"path": path, "sha256": common.sha256_file(path), "values": values}


def load_kernel(name: str, item: dict, kdir: str, device: dict, required: tuple, work_dir: str,
                maps: list = None) -> dict:
    """One kernel file of an entries file: the blob for BOOT, its report, its HDMI driver. Its place
    in memory is checked for each loader memory map in maps (default: the device's own map)."""
    maps = maps or [memory_map(device, "default")]
    source = os.path.join(kdir, item["source"])
    if not os.path.isfile(source):
        raise BuildError(f"{name}: {source} is missing (tools/build_kernel.sh)")
    with open(source, "rb") as fh:
        blob = fh.read()
    fmt = item["format"]
    if fmt == "raw":
        raw = blob
        report = inspect_h700_kernel(blob, name, device, required)
        compressed = None
    else:
        twin_path = os.path.join(kdir, item["unpacks_to"])
        if not os.path.isfile(twin_path):
            raise BuildError(f"{name}: its raw Image {twin_path} is missing: the stamps are checked there")
        with open(twin_path, "rb") as fh:
            raw = fh.read()
        report = inspect_h700_kernel(raw, f"{name} (unpacked)", device, required)
        compressed = len(blob)
        # cmd/booti.c:50-73 at v2026.01: the file is loaded at
        # kernel_addr_r and unpacked to kernel_comp_addr_r (place_kernel: where it runs).
        comp, fdt = device["kernel_comp_addr_r"], device["fdt_addr_r"]
        for mem in maps:
            load = mem["kernel_addr_r"]
            if load + len(blob) > mem["kernel_comp_addr_r"]:
                raise BuildError(f"{name}: {len(blob)} bytes at {load:#x} reach the unpack area at "
                                 f"{mem['kernel_comp_addr_r']:#x}")
            if (mem["kernel_comp_addr_r"], mem["fdt_addr_r"]) != (comp, fdt):
                raise BuildError(f"{name}: loader map {mem['name']} moves the unpack area or the DTB")
        if len(blob) > device["kernel_comp_size"]:
            raise BuildError(f"{name}: larger than kernel_comp_size {device['kernel_comp_size']:#x}")
        room = fdt - comp
        label = f"{name} ({fmt})"
        if fmt == "gzip":
            if blob[:2] != GZIP_MAGIC:
                raise BuildError(f"{label}: no gzip magic, so booti would not unpack it")
            unpacked = gunzip_one_member(blob, label, room)
            how = {"checked_with": "Python zlib, one gzip member and nothing after it"}
        else:
            if blob[:4] != LZ4_FRAME_MAGIC:
                raise BuildError(f"{label}: not an LZ4 frame (magic 04 22 4d 18); booti would take it "
                                 "for a raw Image")
            unpacked, frame = unlz4_with_uboot(blob, label, room, work_dir)
            how = {"checked_with": "the V4 builder's check_lz4_frame and U-Boot's ulz4fn on the host",
                   "frame": frame}
        if unpacked != raw:
            raise BuildError(f"{label}: unpacks to {sha256_bytes(unpacked)[:12]}, not {item['unpacks_to']} "
                             f"({sha256_bytes(raw)[:12]})")
        report = dict(report, unpacked_sha256=report["sha256"], unpacked_bytes=report["bytes"],
                      sha256=sha256_bytes(blob), bytes=len(blob), unpacks_to=item["unpacks_to"],
                      unpack_area=[hex(comp), hex(comp + len(raw))], **how)
    header = {"text_offset": int(report["text_offset"], 16), "image_size": int(report["image_size"], 16),
              "bytes": len(raw)}
    places = [place_kernel(name, header, mem, device, compressed) for mem in maps]
    report.update(booti_run_address=places[0]["runs_at"], booti_run_end=places[0]["runs_end"], placement=places)
    config = read_kernel_config(source)
    hdmi = None if config is None else config["values"].get(HDMI_DRIVER_SYMBOL) == "y"
    pages = [] if config is None else [s for y, s in wireless_lib.PAGE_SIZE_SYMBOLS.items() if config["values"].get(y) == "y"]
    report.update(format=fmt, source=item["source"], config_sha256=config and config["sha256"],
                  hdmi_driver=hdmi)
    return {"name": name, "blob": blob, "raw": raw, "report": report, "hdmi_driver": hdmi,
            "page_size": pages[0] if len(pages) == 1 else None,
            "config_values": None if config is None else config["values"]}


# ------------------------------------------------------------------- DTB ---

def fdt_string(blob: bytes, props: dict, name: str):
    if name not in props:
        return None
    offset, length = props[name]
    return blob[offset:offset + length].rstrip(b"\0").decode("ascii", "replace")


def dtb_vdd_dram(blob: bytes, nodes: list = None) -> tuple:
    """(node path, (minimum, maximum) in uV) of the one regulator named vdd-dram, each one cell."""
    nodes = common.fdt_nodes(blob) if nodes is None else nodes
    dram = [(path, props) for path, props in nodes if fdt_string(blob, props, "regulator-name") == "vdd-dram"]
    if len(dram) != 1:
        raise BuildError(f"DTB: {len(dram)} regulators named vdd-dram, expected one")
    path, props = dram[0]
    values = []
    for name in ("regulator-min-microvolt", "regulator-max-microvolt"):
        cells = common.fdt_cells(blob, props, name, path)
        if len(cells) != 1:
            raise BuildError(f"DTB: {path} {name} is not one cell")
        values.append(cells[0])
    return path, tuple(values)


def check_dtb(blob: bytes, device: dict) -> dict:
    """vdd-dram fixed at device["vdd_dram"] (one memory type's rail) and the BL31 range reserved with no-map, read
    from the blob with the V4's FDT walker (common.py, no dtc)."""
    if len(blob) < 40 or struct.unpack(">I", blob[:4])[0] != 0xD00DFEED:
        raise BuildError("DTB: not a device tree blob")
    if struct.unpack(">I", blob[4:8])[0] != len(blob):
        raise BuildError("DTB: totalsize is not the file's size")
    nodes = common.fdt_nodes(blob)
    by_path = dict(nodes)
    path, values = dtb_vdd_dram(blob, nodes)
    want = device["vdd_dram"]
    if values != (want, want):
        raise BuildError(f"DTB: vdd-dram ({path}) is {values[0]}-{values[1]} uV, not {want}-{want}: the memory rail "
                         f"of its type is {want} uV ({device.get('data_where', device['where'])} memory.vdd_dram_mv)")
    start, end = device["bl31"]
    rsv = by_path.get("/reserved-memory")
    if rsv is None:
        raise BuildError("DTB: no /reserved-memory node, so nothing keeps Linux off BL31")
    acells = common.fdt_cells(blob, rsv, "#address-cells", "/reserved-memory")
    scells = common.fdt_cells(blob, rsv, "#size-cells", "/reserved-memory")
    if len(acells) != 1 or len(scells) != 1 or not 1 <= acells[0] <= 2 or not 1 <= scells[0] <= 2:
        raise BuildError("DTB: /reserved-memory has odd #address-cells or #size-cells")
    na, ns = acells[0], scells[0]
    covering = []
    for child, cprops in nodes:
        if not child.startswith("/reserved-memory/") or child.count("/") != 2 or "reg" not in cprops:
            continue
        cells = common.fdt_cells(blob, cprops, "reg", child)
        step = na + ns
        for i in range(0, len(cells) - step + 1, step):
            base = int.from_bytes(b"".join(c.to_bytes(4, "big") for c in cells[i:i + na]), "big")
            size = int.from_bytes(b"".join(c.to_bytes(4, "big") for c in cells[i + na:i + step]), "big")
            if base <= start and base + size >= end:
                covering.append((child, "no-map" in cprops, base, size))
    if not covering:
        raise BuildError(f"DTB: no /reserved-memory entry covers BL31 at {start:#x}-{end:#x}")
    if not any(nomap for _c, nomap, _b, _s in covering):
        raise BuildError(f"DTB: {covering[0][0]} covers BL31 but has no no-map")
    model = fdt_string(blob, by_path.get("/", {}), "model")
    return {"sha256": sha256_bytes(blob), "bytes": len(blob), "model": model,
            "vdd_dram": {"node": path, "microvolt": want},
            "bl31_reserved": [{"node": c, "no_map": n, "start": hex(b), "end": hex(b + s)} for c, n, b, s in covering]}


def tree_memory_type(blob: bytes, device: dict) -> str:
    """The memory type whose rail the tree states: vdd-dram's minimum and maximum both that type's value."""
    if len(blob) < 40 or struct.unpack(">I", blob[:4])[0] != 0xD00DFEED:
        raise BuildError("DTB: not a device tree blob")
    path, values = dtb_vdd_dram(blob)
    found = [kind for kind, uv in device["vdd_dram_by_type"].items() if values == (uv, uv)]
    if not found:
        rails = ", ".join(f"{kind} {uv}" for kind, uv in device["vdd_dram_by_type"].items())
        raise BuildError(f"DTB: vdd-dram ({path}) is {values[0]}-{values[1]} uV, no memory type's rail "
                         f"({device['data_where']} memory.vdd_dram_mv: {rails} uV)")
    return found[0]


def vdd_dram_twin(blob: bytes, microvolt: int) -> bytes:
    """The same device tree with vdd-dram's minimum and maximum (one cell each) set to microvolt, in place: no other
    byte changes (checked)."""
    nodes = common.fdt_nodes(blob)
    dram = [props for _path, props in nodes if fdt_string(blob, props, "regulator-name") == "vdd-dram"]
    if len(dram) != 1:
        raise BuildError(f"DTB: {len(dram)} regulators named vdd-dram, expected one")
    out = bytearray(blob)
    places = []
    for name in ("regulator-min-microvolt", "regulator-max-microvolt"):
        offset, length = dram[0].get(name, (None, None))
        if length != 4:
            raise BuildError(f"DTB: vdd-dram {name} is not one cell")
        out[offset:offset + 4] = struct.pack(">I", microvolt)
        places.append(offset)
    if any(a != b for i, (a, b) in enumerate(zip(blob, out)) if not any(p <= i < p + 4 for p in places)):
        raise BuildError("DTB: the vdd-dram twin differs outside the two values")
    return bytes(out)


def memory_trees(name: str, tree: dict, device: dict, pins: dict) -> dict:
    """One device tree's files on BOOT (MEMORY_DETECT above): {file: {memory_type, blob, report}}, the type whose rail
    the tree states with the tree's own bytes, the other with vdd_dram_twin; each checked with check_dtb at its type's
    rail. The extlinux FDT path for them goes in tree["fdt"]; for a panel tree read at boot (PANEL_LEVELS) the files are
    named by the panel's level, and the path that reads the panel goes in tree["fdt_read"]."""
    stem = panel_boot_stem(device, name)
    out = {}
    for kind in MEMORY_TYPES:
        file = f"{stem}-{kind}.dtb"
        if not BOOT_FILE_NAME.fullmatch(file):
            raise BuildError(f"{name}: {file} is not a usable BOOT file name (too long?)")
        uv = device["vdd_dram_by_type"][kind]
        own = kind == tree["memory_type"]
        blob = tree["blob"] if own else vdd_dram_twin(tree["blob"], uv)
        try:
            report = check_dtb(blob, dict(device, vdd_dram=uv))
        except BuildError as exc:
            raise BuildError(f"{file} ({kind}): {exc}")
        report.update(memory_type=kind, made="the tree as built" if own else
                      f"{name} with only vdd-dram's minimum and maximum set to {uv} uV",
                      pinned_as=pinned_names(pins, report["sha256"]))
        out[file] = {"memory_type": kind, "blob": blob, "report": report}
    tree["fdt"] = f"{stem}-{FDT_MEMORY_TYPE}.dtb"
    level = panel_levels(device).get(name)
    tree["panel_level"] = level
    tree["fdt_read"] = f"{device['id']}-pe6-{PANEL_VAR[level]}-{FDT_MEMORY_TYPE}.dtb" if level else None
    return out


def hdmi_status(blob: bytes) -> dict:
    """status of the HDMI controller and connector nodes, for the manifest."""
    found = {}
    for path, props in common.fdt_nodes(blob):
        if re.fullmatch(r"/soc/hdmi@[0-9a-f]+|/connector", path):
            found[path] = fdt_string(blob, props, "status") or "okay"
    return found


def load_tree(name: str, item: dict, kdir: str, device: dict) -> dict:
    source = os.path.join(kdir, item["source"])
    if not os.path.isfile(source):
        raise BuildError(f"{name}: {source} is missing (tools/build_kernel.sh)")
    with open(source, "rb") as fh:
        blob = fh.read()
    try:
        kind = tree_memory_type(blob, device)
        report = check_dtb(blob, dict(device, vdd_dram=device["vdd_dram_by_type"][kind]))
    except BuildError as exc:
        raise BuildError(f"{name}: {exc}")
    nodes = hdmi_status(blob)
    hdmi_on = bool(nodes) and all(v == "okay" for v in nodes.values())
    if "hdmi" in item and item["hdmi"] != hdmi_on:
        raise BuildError(f"{name}: its device_trees item says hdmi {item['hdmi']}, the blob has {nodes}")
    report.update(source=item["source"], hdmi_nodes=nodes, hdmi_on=hdmi_on, memory_type=kind)
    return {"name": name, "blob": blob, "report": report, "hdmi_on": hdmi_on, "memory_type": kind}


# ---------------------------------------------------------------- extlinux ---

def extlinux_text(template: str, label: str, kernel: str, append: str, dtb: str) -> bytes:
    if len(append) > APPEND_MAX:
        raise BuildError(f"extlinux APPEND is {len(append)} characters, over U-Boot's {APPEND_MAX}")
    # The words U-Boot expands on purpose: the panel read's outcome (PANEL_WORD) and the loader's root words
    # (common.SYSTEM_ROOT_WORDS), the builder's own.
    expanded = (PANEL_WORD,) + common.SYSTEM_ROOT_WORDS
    if re.search(r"[$\"'\\\n\r\t]", " ".join(w for w in append.split(" ") if w not in expanded)):
        raise BuildError("extlinux APPEND has a character U-Boot would expand or split")
    text = template
    for key, value in (("@LABEL@", label), ("@KERNEL@", kernel), ("@DTB@", dtb), ("@APPEND@", append)):
        if text.count(key) != 1:
            raise BuildError(f"{TEMPLATE_NAME}: expected one {key}, found {text.count(key)}")
        text = text.replace(key, value)
    if "@" in text:
        raise BuildError(f"{TEMPLATE_NAME}: a placeholder is left: {text!r}")
    data = text.encode("ascii")
    if len(data) > EXTLINUX_MAX_BYTES:
        raise BuildError(f"extlinux entry {label} is {len(data)} bytes, over {EXTLINUX_MAX_BYTES} (one sector)")
    return data


def check_pairing(entry: dict, kernel: dict, tree: dict) -> None:
    """A kernel without the HDMI driver never gets a tree with HDMI on: its display pipeline would
    wait for an HDMI component that never binds. The reverse is allowed."""
    if not tree["hdmi_on"]:
        return
    if kernel["hdmi_driver"] is None:
        raise BuildError(f"{entry['name']}: {tree['name']} has HDMI on, and {kernel['name']} has no .config "
                         f"beside it to show {HDMI_DRIVER_SYMBOL}=y")
    if not kernel["hdmi_driver"]:
        raise BuildError(f"{entry['name']}: {kernel['name']} has no HDMI driver ({HDMI_DRIVER_SYMBOL} is not y "
                         f"in its .config), so it never starts with {tree['name']}")


def pinned_names(pins: dict, sha: str) -> list:
    """The paths under the kernel folder whose pin (manifest kernel.pins) is sha."""
    return sorted(rel for rel, value in (pins["kernel"].get("pins") or {}).items() if value == sha)


def check_listed_pairing(entry: dict, kernel: dict, tree: dict, pins: dict) -> dict:
    """The kernel build's pairings (manifest kernel.pairings, from the kernel notes): a kernel listed under
    kernels (by its raw Image's pin) runs only with the device trees listed for it, and a device
    tree listed under device_trees only with the kernels listed for it. Files are matched by their
    pinned hashes, so a renamed copy on BOOT is still the same build. Pairs that involve neither
    are not restricted (as before). Returns what was matched."""
    rules = pins["kernel"].get("pairings") or {}
    raw_sha = kernel["report"].get("unpacked_sha256", kernel["report"]["sha256"])
    k_rels, t_rels = pinned_names(pins, raw_sha), pinned_names(pins, tree["report"]["sha256"])
    for rel in k_rels:
        rule = (rules.get("kernels") or {}).get(rel)
        if rule is not None and not set(rule["device_trees"]) & set(t_rels):
            raise BuildError(f"{entry['name']}: {kernel['name']} ({rel}) runs only with {', '.join(rule['device_trees'])} "
                             f"({MANIFEST} kernel.pairings), not {tree['name']} ({', '.join(t_rels) or 'not pinned'})")
    for rel in t_rels:
        rule = (rules.get("device_trees") or {}).get(rel)
        if rule is not None and not set(rule["kernels"]) & set(k_rels):
            raise BuildError(f"{entry['name']}: {tree['name']} ({rel}) is only for {', '.join(rule['kernels'])} "
                             f"({MANIFEST} kernel.pairings), not {kernel['name']} ({', '.join(k_rels) or 'not pinned'})")
    return {"kernel_pins": k_rels, "device_tree_pins": t_rels}


def check_pairings_record(pins: dict) -> None:
    """kernel.pairings, if there: kernels {raw Image: {device_trees, evidence}} and device_trees
    {tree: {kernels, evidence}}, every path pinned in kernel.pins."""
    rules = pins["kernel"].get("pairings")
    if rules is None:
        return
    kpins = pins["kernel"].get("pins") or {}
    where = f"{MANIFEST}: kernel.pairings"
    if not isinstance(rules, dict) or set(rules) - {"comment", "kernels", "device_trees"}:
        raise BuildError(f"{where}: comment, kernels and device_trees")
    for side, other in (("kernels", "device_trees"), ("device_trees", "kernels")):
        for rel, rule in (rules.get(side) or {}).items():
            if rel not in kpins or not isinstance(rule, dict) or set(rule) != {other, "evidence"} or \
                    not isinstance(rule[other], list) or not rule[other] or \
                    not all(r in kpins for r in rule[other]) or not str(rule["evidence"]).startswith(EVIDENCE_LABELS):
                raise BuildError(f"{where}.{side}.{rel}: a pinned path with {other} (pinned paths) and evidence")


FALLBACK_NAME = "extlinux/extlinux.conf.default"
FALLBACK_LABEL = "default"


def fallback_extlinux(dflt: dict, kernels: dict, trees: dict, pins: dict, template: str, device: dict,
                      word: str) -> tuple:
    """extlinux/extlinux.conf.default: the device's default pair (default.json's default slot), as
    this card holds it on BOOT (the kernel file and device tree whose bytes are the default's pins),
    with the device's kernel words and frontend=, and no sequence word (no pp_entry=: sequence.sh
    leaves a boot without one alone). Copy it over extlinux.conf when a test entry does
    not boot. Returns (bytes, report), or (None, why) when the card does not hold the default pair."""
    slot = dflt["default"]
    if slot is None or dflt.get("on_candidate"):
        return None, "the device has no default yet"
    kpins = pins["kernel"].get("pins") or {}
    want_k, want_t = kpins.get(slot["kernel"]["file"]), kpins.get(slot["device_tree"]["file"])
    kname = next((n for n, k in sorted(kernels.items()) if want_k and k["report"]["sha256"] == want_k), None)
    tname = next((n for n, t in sorted(trees.items()) if want_t and t["report"]["sha256"] == want_t), None)
    if kname is None or tname is None:
        return None, (f"this card does not hold the default pair ({slot['kernel']['file']}, "
                      f"{slot['device_tree']['file']}) on BOOT")
    entry = {"name": FALLBACK_LABEL}
    check_pairing(entry, kernels[kname], trees[tname])
    check_listed_pairing(entry, kernels[kname], trees[tname], pins)
    words = list(device["kernel_args"])
    check_kernel_words(words, {kname: kernels[kname]["raw"]}, f"{FALLBACK_NAME}")
    append = " ".join(words + [f"frontend={word}"] + screen_words(device))
    data = extlinux_text(template, FALLBACK_LABEL, kname, append, trees[tname]["fdt"])
    return data, {"file": FALLBACK_NAME, "kernel": kname, "dtb": tname, "kernel_pin": slot["kernel"]["file"],
                  "device_tree_pin": slot["device_tree"]["file"], "sha256": sha256_bytes(data), "text": data.decode(),
                  "why": "the device's default pair, outside the sequence: copy it over extlinux.conf to recover"}


def screen_words(device: dict) -> list:
    """The menu's panel size word (common.SCREEN_WORD, from display.width_px and height_px), on every entry."""
    return [common.SCREEN_WORD.format(*device["screen"])]


def entry_file(entries: dict, index: int, name: str) -> str:
    if index == 0 and not entries["options"]["first_entry_own_file"]:
        return EXTLINUX_NAME
    return f"{EXTLINUX_NAME}.{name}"


def check_panels(pins: dict, device: dict) -> dict:
    """The device's panels (its data's display.panels; device.schema.json has their form), against the device's folder
    and pins: each panel's table is a file of the device's firmware/panels/, its tree's source
    devices/<device>/dts/<TREE_PREFIX><tree>.dts names that table (the panel's compatible), every tree source of dts/
    is one panel's, and each tree is pinned under a kernel folder (kernel.pins <kernel>/<tree>). {name: tree}."""
    rel_dir = pins["device"]["path"]
    device_dir = os.path.join(REPO_ROOT, rel_dir)
    where = f"{device['data_where']}: display.panels"
    panels = device.get("panels")
    if not isinstance(panels, list) or not panels:
        raise BuildError(f"{where} must list the device's panel versions: name, table, tree")
    for key in sorted(PANEL_KEYS):
        if len({p[key] for p in panels}) != len(panels):
            raise BuildError(f"{where}: a {key} given twice (each panel version has its own tree)")
    kpins = pins["kernel"].get("pins") or {}
    found = {}
    for panel in panels:
        table = os.path.join(device_dir, panel["table"])
        if not os.path.isfile(table):
            raise BuildError(f"{where}: {panel['name']}: {rel_dir}/{panel['table']} is missing")
        source = f"dts/{TREE_PREFIX}{panel['tree'][:-len('.dtb')]}.dts"
        if not os.path.isfile(os.path.join(device_dir, source)):
            raise BuildError(f"{where}: {panel['name']}: its tree's source {rel_dir}/{source} is missing")
        with open(os.path.join(device_dir, source), encoding="utf-8") as fh:
            text = fh.read()
        # The table's preferred timing is the panel's size (the tree names no timing: the driver takes the table's):
        # display.width_px x height_px.
        with open(table, "rb") as fh:
            try:
                values = make_panel_h700.show(fh.read())
                timing = values["timings"][values["preferred_timing"]]
            except (make_panel_h700.PanelError, IndexError, KeyError) as exc:
                raise BuildError(f"{where}: {panel['name']}: {rel_dir}/{panel['table']}: {exc}")
        size, want = (timing["hactive"], timing["vactive"]), tuple(device["screen"])
        if size != want:
            raise BuildError(f"{where}: {panel['name']}: its table's timing is {size[0]}x{size[1]}, but the device's "
                             f"display.width_px and height_px are {want[0]}x{want[1]}")
        compatible = os.path.basename(panel["table"])[:-len(".panel")]
        if f'compatible = "{compatible}"' not in text:
            raise BuildError(f"{where}: {panel['name']}: {rel_dir}/{source} does not name the panel {compatible}")
        if not [rel for rel in kpins if rel.count("/") == 1 and rel.endswith("/" + panel["tree"])]:
            raise BuildError(f"{where}: {panel['name']}: {panel['tree']} is pinned under no kernel (kernel.pins)")
        found[panel["name"]] = panel["tree"]
    # pe6 (the panel read at boot, PANEL_LEVELS): on both panels of a two-panel model, one high and one low, or on none.
    levels = [p.get("pe6") for p in panels]
    if any(level is not None for level in levels) and \
            not (len(panels) == 2 and sorted(map(str, levels)) == sorted(PANEL_LEVELS)):
        raise BuildError(f"{where}: pe6 is on both panels of a model with two, one {' and one '.join(PANEL_LEVELS)} "
                         "(the panel read at boot), or on none")
    dts_dir = os.path.join(device_dir, "dts")
    sources = sorted(n[len(TREE_PREFIX):-len(".dts")] + ".dtb" for n in os.listdir(dts_dir)
                     if n.startswith(TREE_PREFIX) and n.endswith(".dts")) if os.path.isdir(dts_dir) else []
    if sources != sorted(found.values()):
        raise BuildError(f"{where}: the trees {', '.join(sorted(found.values()))}, but {rel_dir}/dts/ builds "
                         f"{', '.join(sources) or 'none'}: one panel per tree")
    return found


# ------------------------------------------------------------------ build ---

# ------------------------------------------------- the family's steps ---
# image/pipeline.py runs them in its order: each takes the build's
# names as keyword arguments and returns its own (locals()); the code is build()'s as it was.

def load_boot(*, candidate, default_path, device_dir, device_facts, from_default, frontend, games_on, kernel_dir, kit,
              loader_dir, pins, warnings, work_dir, **_):
    """BOOT's and the loader range's inputs, all checked before anything is written: device.json's boot section, memory
    and panels, default.json, the entries (the default's entry or the test kit's), the default loader, the
    kernels and device trees with their pins and pairings, the kernels' banners. For the root (image/root.py): the
    kernels and their folder, and Wi-Fi and Bluetooth as the entries have them (the default's: as its tree and kernel
    have them, default_wireless and default_bluetooth). candidate: the plain image of a device with no default yet,
    on its candidate pair."""
    device = load_device_record(pins)
    if frontend and frontend.get("logo") == "on":
        warnings.append("frontend.json asks for the U-Boot logo: there is none on the RG SP; ignored")
    dflt = load_default(default_path or os.path.join(device_dir, DEFAULT_NAME), device)
    # The device's panels (device.json display.panels): against the device's folder.
    panel_trees = check_panels(pins, device)
    if candidate and (not from_default or dflt["default"] is not None):
        raise BuildError(f"--candidate: only a plain image of a device with no default yet is built on its candidate "
                         f"({dflt['where']} {'has a default' if dflt['default'] is not None else 'with a test kit'})")
    if from_default and dflt["default"] is None:
        if not candidate:
            raise BuildError(f"default: {dflt['where']} names no default yet (a candidate only): its plain image is "
                             "built on the candidate only when asked (--candidate)")
        dflt = dict(dflt, default=candidate_pair(dflt, "default"), on_candidate=True)
    if kit is not None:
        if from_default:
            raise BuildError("a test kit is built on the device's default: no --default")
        if dflt["default"] is None:
            # A device with no default yet: its test images boot the candidate pair, so the first test image can be built.
            dflt = dict(dflt, default=candidate_pair(dflt, kit["where"]), on_candidate=True)
    elif not from_default:
        raise BuildError("an H700 image is the device's default (from_default) or a test kit on it (kit_dir)")
    entries = default_entries(dflt, device) if from_default else testkit.kit_entries(kit, device, sys.modules[__name__],
                                                                            dflt["default"])
    if not from_default and panel_levels(device):
        # A test image reads the panel as the plain image does: both panels' trees on BOOT.
        panel_trees_on_boot(entries["device_trees"], device, dflt["default"]["device_tree"]["file"], entries["where"])
    default_wifi = default_wireless(dflt, kernel_dir, pins)
    if not (kit and entries["kit"]["wireless"]):
        entries["wireless"] = default_wifi["on"]
    default_bt = default_bluetooth(dflt, pins, entries["wireless"], games_on)
    if not (kit and entries["kit"]["bluetooth"]):
        entries["bluetooth"] = default_bt["on"]
    loader_path, default_pin = default_loader(dflt, pins, device, loader_dir)
    options = entries["options"]
    # The root's Wi-Fi and Bluetooth (image/root.py), as the entries have them.
    wireless_on = bool(entries.get("wireless"))
    bluetooth_on = bool(entries.get("bluetooth"))
    bluetooth_where = entries["where"]
    if bluetooth_on and not games_on:
        raise BuildError(f"{entries['where']}: bluetooth needs --libs: bluetoothd and dbus-daemon are glibc programs")
    # The GAMES README's device name (root.games_readme_text): the device's title, "RG SP" or "RG34XX" (no brand).
    # The RK3326 devices' is their name (root.py).
    games_readme_name = device_facts["facts"]["PP_TITLE"]

    # Inputs, all checked before anything is written to the output folder.
    loader = read_bare_loader(loader_path, pins)
    check_default_loader(loader, dflt["default"]["loader"]["variant"], default_pin, loader_path)
    # The loader's name on BOOT's card.txt (release.card_text).
    loader_name = dflt["default"]["loader"]["variant"]
    loader_boot = check_loader_boot_command(loader_path, dflt["default"]["loader"]["variant"], default_pin)
    memory_rails = check_loader_memory(loader, device, pins)
    panel_read = check_panel_read(device, default_pin, dflt["default"]["loader"]["variant"])
    warnings += loader["warnings"]
    required = tuple(pins["kernel"]["required_strings"])
    maps = loader_memory_maps(device, loader)
    kernels = {name: load_kernel(name, item, kernel_dir, device, required, os.path.join(work_dir, "lz4"), maps)
               for name, item in entries["kernels"].items()}
    trees = {name: load_tree(name, item, kernel_dir, device) for name, item in entries["device_trees"].items()}
    for name, tree in trees.items():
        tree["by_type"] = memory_trees(name, tree, device, pins)
        tree["report"]["memory_detect"] = {"fdt": tree["fdt"], "files": {
            file: item["report"] for file, item in tree["by_type"].items()}}
    default_report = check_default_pins(dflt, kernels, trees, pins) if from_default else None
    if from_default:
        default_report["wireless"] = default_wifi
        default_report["bluetooth"] = default_bt
    notices = default_notices(dflt, loader, kernels, pins)
    if dflt.get("on_candidate"):
        notices = [f"the device has no default yet ({dflt['where']}): this card boots the candidate pair"]
    pinned = pins["kernel"].get("pins") or {}
    pin_report = {}
    for what in list(kernels.values()) + list(trees.values()):
        source, sha = what["report"]["source"], what["report"]["sha256"]
        pin_report[source] = pinned.get(source) == sha if source in pinned else None
        if pin_report[source] is False:
            warnings.append(f"{source} {sha[:12]} is not the pinned build {pinned[source][:12]} ({MANIFEST})")
        elif pin_report[source] is None:
            warnings.append(f"{source} has no pin in {MANIFEST}")
    check_pairings_record(pins)
    banners = {}
    for k in kernels.values():
        banners.setdefault(k["report"]["banner"], set()).add(k["report"].get("unpacked_sha256", k["report"]["sha256"]))
    for banner, shas in banners.items():
        if len(shas) > 1:
            warnings.append(f"different kernels share the banner {banner!r}: a boot record tells them apart "
                            "by pp_entry only")
    return locals()


def kernel_words(*, device, device_dir, device_facts, dflt, entries, from_default, kernels, notices, options,
                 overlay_hashes, panel_read, pins, release, system, trees, word, kit=None, **_):
    """The entry files: each entry's kernel words checked and written into its extlinux text; the sequence files, the
    fallback entry, the card's README, a kit's test files for BOOT (its boot-extra.json: testkit.load_boot_extra) and
    card.txt (release.card_text); the system's /boot files (the plain image and a kit without a sequence:
    in_root) or BOOT's (a kit with a sequence), with their hashes (in the build id), and the entries' frontend and
    overlay words (check_root looks for their readers on the root)."""
    in_root = not options["sequence"]
    boot_path = f"{SYSTEM_BOOT_DIR}/" if in_root else ""
    # sequence.sh is system/'s; a device overlay may still carry one.
    if options["sequence"] and testkit.SEQUENCE_SCRIPT not in overlay_hashes \
            and not os.path.isfile(os.path.join(system, testkit.SEQUENCE_SCRIPT)):
        raise BuildError(f"a sequence needs {testkit.SEQUENCE_SCRIPT} on the root: in system/ or the device overlay")
    with open(os.path.join(REPO_ROOT, *TEMPLATE_PATH.split("/"))) as fh:
        template = fh.read()
    testkit.check_sequence_facts(device_facts["facts"], template, options["sequence"], sys.modules[__name__])
    extlinux, entry_report = {}, []
    for index, entry in enumerate(entries["entries"]):
        kernel, tree = kernels[entry["kernel"]], trees[entry["dtb"]]
        check_pairing(entry, kernel, tree)
        pairing = check_listed_pairing(entry, kernel, tree, pins)
        words = device["kernel_args"] + entry["args"]
        # A panel tree read at boot (PANEL_LEVELS): the path that reads it, and the outcome for Linux.
        reads_panel = panel_read and bool(tree.get("fdt_read"))
        tail = [f"frontend={word}"] + screen_words(device) + ([PANEL_WORD] if reads_panel else []) + \
            ([f"pp_entry={entry['name']}"] if options["pp_entry_word"] else [])
        if from_default:
            testkit.check_plain_command_line(words + tail, device, f"default: {entry['name']}")
        # A ranged frontend word (pp_sleeploop=<n>) is read by the menu like the plain ones.
        user = tuple(device["frontend_args"]) + tuple(a for a in entry["args"]
                                                      if testkit.range_word(a, device.get("frontend_ranges", {})))
        report = check_kernel_words(words, {entry["kernel"]: kernel["raw"]},
                                    f"{entries['where']}: {entry['name']}", user,
                                    tuple(device.get("overlay_args", {})))
        testkit.check_overlay_word_kernel(entry, kernel, device, f"{entries['where']}: {entry['name']}")
        # In the system's /boot, the root and the start's words come from the loader (common.system_root_words).
        append = " ".join((common.system_root_words(words) if in_root else words) + tail)
        name = entry_file(entries, index, entry["name"])
        extlinux[name] = extlinux_text(template, entry["name"], boot_path + entry["kernel"], append,
                                       boot_path + (tree["fdt_read"] if reads_panel else tree["fdt"]))
        entry_report.append({"name": entry["name"], "file": name, "kernel": entry["kernel"],
                             "kernel_format": kernel["report"]["format"], "dtb": entry["dtb"],
                             "panel": {"read": reads_panel, "unclear": tree.get("panel_level") if reads_panel else None},
                             "dtb_hdmi_on": tree["hdmi_on"], "kernel_hdmi_driver": kernel["hdmi_driver"],
                             "args": entry["args"], "words": report + [{"arg": t, "in_kernel_image": None}
                                                                       for t in tail],
                             "boots": entry.get("boots"), "sha256": sha256_bytes(extlinux[name]),
                             "pinned_as": pairing, "text": extlinux[name].decode()})
    if options["first_entry_own_file"]:
        first = extlinux[entry_file(entries, 0, entries["entries"][0]["name"])]
        extlinux = {EXTLINUX_NAME: first, **extlinux}
    sequence = testkit.sequence_files(entries) if options["sequence"] else {}
    # The fallback: the default pair outside the sequence, on every test image with a sequence that holds it; not on the
    # default image (its extlinux.conf is the default) nor on a kit without a sequence (its files are the system's,
    # which no one copies by hand).
    fallback, fallback_report = None, None
    if not from_default and not in_root:
        fallback, fallback_report = fallback_extlinux(dflt, kernels, trees, pins, template, device, word)
        if fallback is None:
            fallback_report = {"file": None, "why": fallback_report}
            notices.append(f"no {FALLBACK_NAME}: {fallback_report['why']}")
    for kname, item in entries["kernels"].items():
        if item.get("fallback") and (fallback is None or fallback_report["kernel"] != kname):
            raise BuildError(f"{entries['where']}: {kname} is on no entry and carried for the fallback, but "
                             f"{FALLBACK_NAME} does not boot it (the default kernel is "
                             f"{dflt['default']['kernel']['file'] if dflt['default'] else 'none yet'})")
    # The default image has no README.txt: the README is for test images only.
    readme = None if from_default else testkit.readme_text(entries)
    if readme is not None and os.path.basename(FALLBACK_NAME) in readme and fallback is None:
        raise BuildError(f"{entries['where']}: the README names {os.path.basename(FALLBACK_NAME)}, and this card has none "
                         f"({fallback_report['why']})")
    frontend_words = sorted({a for e in entries["entries"] for a in e["args"] if a in device["frontend_args"]
                             or testkit.range_word(a, device.get("frontend_ranges", {}))})
    overlay_words = sorted({a for e in entries["entries"] for a in e["args"] if a in device.get("overlay_args", {})})
    # The kernels, the trees and the entry files, in the order they go on the FAT or the root: in the system's /boot
    # (in_root) or on BOOT with the fallback and the sequence files; then BOOT's README.txt.
    kernel_files = {name: k["blob"] for name, k in kernels.items()}
    for t in trees.values():
        # The tree once per memory type, never under its own name (MEMORY_DETECT).
        kernel_files.update({file: x["blob"] for file, x in t["by_type"].items()})
    kernel_files.update(extlinux)
    system_boot = kernel_files if in_root else {}
    on_boot = {} if in_root else dict(kernel_files)
    if fallback is not None:
        on_boot[FALLBACK_NAME] = fallback
    on_boot.update(sequence)
    if readme is not None:
        on_boot[BOOT_README_NAME] = readme.encode()
    # A kit's test files for BOOT, beside the image's own and never in place of one (testkit.load_boot_extra).
    boot_extra, boot_extra_dirs = None, ()
    if kit is not None and os.path.isfile(os.path.join(kit["dir"], testkit.BOOT_EXTRA_SPEC)):
        boot_extra = testkit.load_boot_extra(kit["dir"], set(on_boot) | {EXTLINUX_DIR, release_lib.CARD_FILE})
        for full, name, _sha in boot_extra["files"]:
            with open(full, "rb") as fh:
                on_boot[name] = fh.read()
        boot_extra_dirs = tuple(boot_extra["dirs"])
    if any(name.lower() == release_lib.CARD_FILE for name in on_boot):
        raise BuildError(f"BOOT already holds {release_lib.CARD_FILE}: only the builder writes it")
    on_boot[release_lib.CARD_FILE] = release["card_text"].encode()
    boot_hashes = {name: sha256_bytes(data) for name, data in on_boot.items()}
    system_boot_hashes = {name: sha256_bytes(data) for name, data in system_boot.items()}
    return locals()


def identify(*, boot_hashes, entries, loader, name, system_boot_hashes, **_):
    """The boot module's part of the build id (root.identify): the entries, BOOT's files, the system's /boot files and
    the loader range; the image's label is the frontend's name (or the text menu's)."""
    return {"boot_identity": {"entries": entries["spec"], "entries_sha256": entries["sha256"], "boot_files": boot_hashes,
                              "system_boot": system_boot_hashes, "loader": loader["range_sha256"]},
            "image_label": name}


def root_files(*, in_root, loader, stage, system_boot, **_):
    """The boot module's own files on the root (root.stage_base, then this, then root.stage_root): the system's /boot
    (in_root: the kernels, the trees and the entry files, which the loader reads from the system partition), and the
    loader's record (LOADER_CONF), which the logger checks the card's loader range against."""
    system_boot_report = common.stage_system_boot(stage, system_boot) if in_root else None
    conf = loader_conf(loader)
    target = os.path.join(stage, LOADER_CONF)
    if os.path.lexists(target):
        raise BuildError(f"{LOADER_CONF} is already on the root: only the builder writes it")
    with open(target, "w") as fh:
        fh.write(conf)
    os.chmod(target, 0o644)
    return {"conf": conf, "system_boot_report": system_boot_report}


def check_root(*, frontend, frontend_words, overlay_words, stage, **_):
    """The entries' frontend words and overlay words against their readers on the staged root (testkit)."""
    return {"frontend_words_report": testkit.check_frontend_words(stage, frontend, frontend_words),
            "overlay_words_report": testkit.check_overlay_words(stage, overlay_words)}


def boot_files(*, boot_stage, boot_extra_dirs, on_boot, **_):
    """BOOT's files (root_inputs' on_boot) written to boot_stage in the order they go on the FAT; fat_files and
    fat_dirs for the FAT (extlinux/ and a kit's test folders)."""
    os.makedirs(os.path.join(boot_stage, EXTLINUX_DIR))
    fat_files = []
    for target_name, data in on_boot.items():
        target = os.path.join(boot_stage, *target_name.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(data)
        fat_files.append((target, target_name))
    fat_dirs = (EXTLINUX_DIR,) + boot_extra_dirs
    return locals()


def check_written(*, image_sha, **_):
    """Nothing to check after the write."""
    return {}


def manifest_part(*, boot_hashes, conf, default_report, device, dflt, entries, entry_report, fallback_report,
                  from_default, frontend_words_report, in_root, kernels, loader, loader_boot, loader_path, maps,
                  memory_rails, notices, on_boot, options, overlay_words_report, pin_report, readme, sequence,
                  system_boot_report, trees, wireless_on, **_):
    """The boot module's part of the manifest (pipeline.build: after build_id, image, image_sha256 and image_bytes;
    the layout and the root's part, root.manifest_part, follow)."""
    return {
        "device": f"{device['name']} (Allwinner H700)",
        "memory_detect": {
            "loader": loader["variant"], "rails_uv": memory_rails,
            "why": "the loader picks the memory type at boot; U-Boot proper loads the tree whose name ends with the "
                   "type it trained ($memory_type), and boots none if that file is missing"},
        "status": ("Built and checked on the host only: the "
                   f"{'candidate (no default yet)' if dflt.get('on_candidate') else 'default slot'} of the device's "
                   f"default ({entries['where']}), its loader, kernel and device tree each matching their pins"
                   f"{', with Wi-Fi' if wireless_on else ''}. No README.txt on BOOT." if from_default else
                   "Built and checked on the host only. Private test image, never released: the loader is "
                   "built here (tools/build_loader_h700.sh) and has not run on a device until this image boots."),
        "device_default": dict({"file": dflt["where"], "sha256": dflt["sha256"],
                                "default": None if dflt.get("on_candidate") else dflt["default"],
                                "candidate": dflt["candidate"],
                                "summary": default_summary(dict(dflt, default=None) if dflt.get("on_candidate")
                                                           else dflt),
                                "notices": notices, "built_from_default": from_default},
                               **({"pair": "candidate"} if dflt.get("on_candidate") else {}),
                               **(default_report or {})),
        "entries_file": {"path": entries["where"], "sha256": entries["sha256"], "name": entries["spec"]["name"],
                         "options": options},
        "loader": dict({
            "file": os.path.basename(loader_path),
            "kind": loader["kind"],
            "range_sha256": loader["range_sha256"],
            "is_owner_rocknix_range": loader["is_owner_rocknix"],
            "loader_length_bytes": loader["length"],
            "logger_check": {"file": "/" + LOADER_CONF, "sectors": [LOADER_FIRST_SECTOR, loader["sectors"]],
                             "sha256": loader["logger_sha256"], "conf_sha256": sha256_bytes(conf.encode())},
            "source": {k: loader["record"].get(k) for k in ("source_image", "source_image_sha256", "made_by")},
            "memory_maps_checked": [m["name"] for m in maps],
            "boot_command": loader_boot,
        }, file_sha256=loader["file_sha256"], file_bytes=loader["length"], pinned_build=loader["variant"],
            pinned_in=loader.get("pinned_in"), pins_file=loader["pins_file"], egon=loader["egon"],
            after_the_file=f"zeros up to sector {LOADER_END_SECTOR - 1}"),
        "kernels": {name: k["report"] for name, k in kernels.items()},
        "device_trees": {name: t["report"] for name, t in trees.items()},
        "matches_pins": pin_report,
        "entries": entry_report,
        "extlinux_conf_is": entry_report[0]["name"],
        "fallback": fallback_report,
        "sequence": {name: data.decode() for name, data in sequence.items()} or None,
        "boot_readme_sha256": None if readme is None else sha256_bytes(readme.encode()),
        "boot_files": {name: {"sha256": boot_hashes[name], "bytes": len(data)} for name, data in on_boot.items()},
        "system_boot": system_boot_report if in_root else {
            "files": None, "why": "a boot sequence: the kernels, trees and entry files are on BOOT (sequence.sh rewrites "
                                  "BOOT's extlinux.conf between boots; the loader reaches it because the system has no "
                                  "/boot/extlinux/extlinux.conf), with root=/dev/mmcblk0p2"},
        "frontend_words": frontend_words_report,
        "overlay_words": overlay_words_report,
    }


def loader_bytes(*, loader, **_):
    """The bytes written at LOADER_FIRST_SECTOR."""
    return loader["data"]


def build(out_dir: str, work_dir: str, kernel_dir: str, frontend_dir: str = None, device_overlay: str = None,
          from_default: bool = False, candidate: bool = False, default_path: str = None, loader_dir: str = None,
          busybox_boot: str = None, libs_dir: str = None, mesa_dir: str = None, ports_libs_dir: str = None,
          ports_build_dir: str = None, ports_extra_dir: str = None, kit_dir: str = None, with_games: bool = None,
          dev_version: int = None, update_url: str = None, built_from: dict = None) -> dict:
    """With from_default, the plain image of the device's default slot (with candidate, of the candidate of a device
    with no default yet); with kit_dir, a test kit's image on the
    device's default loader and pair. The default loader comes from loader_dir (default: the loader pins'
    default_dir). default_path: the default file (default: the device's own).
    busybox_boot: the small start-up BusyBox (default: the manifest's busybox_boot, from the build cache).
    libs_dir: games on (the pinned library set); mesa_dir: Mesa's install tree (default: the
    manifest's games.mesa.default_dir), only with libs_dir. The kernel's GPU modules come with them. with_games: games
    on or off whatever libs_dir says (None: on with libs_dir), the libraries and Mesa at the pins' default_dir.
    ports_libs_dir, ports_build_dir, ports_extra_dir: the Ports trees (default: the manifest's ports.*.default_dir),
    used when the frontend asks for Ports. kit_dir: a test kit (image/testkit.py load_kit): a test image on the
    device's default loader and pair, with the kit's entries, sequence and README. dev_version: a test image's
    development version 0.0.<dev_version> (release.load_version; default 1). update_url: a test image's update
    server, its Stable and Beta indexes and files under it (release.load_update_urls; default release.json's URLs). built_from: the commits the build came from
    (tools/build_image.py), recorded in the manifest only."""
    if with_games is None:
        with_games = libs_dir is not None
    # One sequence for every device (image/pipeline.py) with this module's steps (above) and its LAYOUT.
    return pipeline.build(sys.modules[__name__], dict(locals()))


DEFAULT_WORK = os.path.join("work", "h700-build")


def default_out(device: str) -> str:
    """tools/build_image.py --out for an H700 device: work/images-<device> (H700 images stay out of dist/)."""
    return os.path.join("work", f"images-{device}")


def cli_build(out_dir: str, work_dir: str, frontend_dir: str = None, kit_dir: str = None,
              dev_version: int = None, update_url: str = None, built_from: dict = None,
              candidate: bool = False) -> dict:
    """tools/build_image.py's build (the one CLI for every device): the device's default (default.json: its loader,
    kernel and tree; Wi-Fi and Bluetooth as its tree and kernel have them), with games when a frontend is given (the
    pins' library set and Mesa), and with a test kit its test image (dev_version: its development version's N;
    update_url: its update server's address; candidate: a device with no default yet, its plain image on the
    candidate). Everything else from the device's data and pins."""
    kernel_dir = os.path.join(REPO_ROOT, load_pins()["kernel"]["default_dir"])
    return build(out_dir, work_dir, kernel_dir, frontend_dir, from_default=kit_dir is None, candidate=candidate,
                 kit_dir=kit_dir, with_games=frontend_dir is not None, dev_version=dev_version,
                 update_url=update_url, built_from=built_from)


def summary_lines(manifest: dict) -> list:
    """The boot module's lines of the build's summary (pipeline.summary): the loader, the fallback entry, the default
    and its notices."""
    lines = []
    ldr = manifest["loader"]
    lines.append(f"Loader:   {ldr['file_sha256'][:12]} ({ldr['pinned_build'] or 'not pinned'}, "
                 f"{ldr['file_bytes']} bytes at sector {LOADER_FIRST_SECTOR})")
    fb = manifest.get("fallback")
    if fb and fb.get("file"):
        lines.append(f"Fallback: {fb['file']} = {fb['kernel']} + {fb['dtb']} (no pp_entry)")
    dflt = manifest["device_default"]
    lines.append(f"Default:  {dflt['summary']} ({dflt['file']})")
    if dflt["built_from_default"]:
        slot = "the candidate (no default yet)" if dflt.get("pair") == "candidate" else "the default slot"
        lines.append(f"          this image is {slot}; no README.txt on BOOT")
    lines += [f"Notice:   {line}" for line in dflt["notices"]]
    return lines
