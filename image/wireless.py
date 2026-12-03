"""Wi-Fi files on a Linux 7.2 root, for every family with a Wi-Fi chip: the firmware and its licence, the pinned static
tools (wpa_supplicant, wpa_cli, ppsntp, ppxferd, dropbear, sftp-server), ppwifi's /etc/ppwifi/device.conf, the
resolv.conf link and the TLS roots. The modules are staged with the module trees (games.stage_games).

load_record reads the data's wireless section by its bus (SDIO on the H700, USB on the RK3326).

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import os
import re
import struct

from image import common
from image import devicedata
from image.common import MODULE_NAME, MODULE_PATH, IFACE_NAME, WPA_DRIVERS, check_module_parameters
from image.games import MODULES_ROOT, PINS, EM_AARCH64, elf_dynamic, read_json

BuildError = common.BuildError
sha256_bytes = common.sha256_bytes
_inside = common.inside
EVIDENCE_LABELS = ("Hardware verified", "Author reported", "Source verified", "Proposed", "Unknown")

# With Wi-Fi on, the root gets the shared Wi-Fi base's files: the Wi-Fi modules in each kernel's own
# /lib/modules/<uname_r>/ tree (games.load_module_trees), the firmware and its licence from the family's firmware
# manifest, the pinned static tools (wpa_supplicant, wpa_cli, ppsntp, ppxferd; the SSH server's dropbear and
# sftp-server, with the links dropbearkey and scp), /etc/ppwifi/device.conf (whose module list follows the running
# kernel's release), /etc/resolv.conf -> /run/ppwifi/resolv.conf and the TLS roots. Nothing loads at boot.

FIRMWARE_ROOT = "/lib/firmware/"
WIFI_TOOLS_DIR = common.WIFI_TOOLS_DIR
WIFI_TOOL_NAMES = common.WIFI_TOOLS + common.TIME_TOOLS + common.XFER_TOOLS + common.SSH_TOOLS
PPWIFI_DEVICE_CONF = common.PPWIFI_DEVICE_CONF
RESOLV_CONF = "etc/resolv.conf"
RELEASE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
FACT_LABELS = EVIDENCE_LABELS + ("Reported",)
# The kernel's page size, from its .config: every PT_LOAD of a program must be aligned to it.
PAGE_SIZE_SYMBOLS = {"CONFIG_ARM64_4K_PAGES": 4096, "CONFIG_ARM64_16K_PAGES": 16384, "CONFIG_ARM64_64K_PAGES": 65536}

def load_wireless_pins(pins: dict, where: str = PINS) -> dict:
    """The manifest's wireless section: modules {<games.modules build>: {path: sha256}}, tools
    {binaries: {name: {package and output, or path; sha256, bytes}}} and ca_bundle (copies of the RK3326 chip's
    pins)."""
    item = pins.get("wireless")
    if not isinstance(item, dict) or not isinstance(item.get("modules"), dict) or \
            not isinstance((item.get("tools") or {}).get("binaries"), dict) or not isinstance(item.get("ca_bundle"), dict):
        raise BuildError(f"{where}: wireless needs modules, tools.binaries and ca_bundle")
    for build, files in item["modules"].items():
        if build == "comment":
            continue
        if not isinstance(files, dict) or not files or not all(
                _inside(p) and p.endswith(".ko") and re.fullmatch(r"[0-9a-f]{64}", str(s)) for p, s in files.items()):
            raise BuildError(f"{where}: wireless.modules.{build} must be {{path.ko: sha256}}")
    for name in WIFI_TOOL_NAMES:
        tool = item["tools"]["binaries"].get(name)
        if not (isinstance(tool, dict) and (_inside(tool.get("path")) or (isinstance(tool.get("package"), str)
                                                                          and isinstance(tool.get("output"), str)))
                and re.fullmatch(r"[0-9a-f]{64}", str(tool.get("sha256"))) and isinstance(tool.get("bytes"), int)):
            raise BuildError(f"{where}: wireless.tools.binaries.{name} needs package and output (or path), sha256 and "
                             f"bytes")
    return {"modules": {b: f for b, f in item["modules"].items() if b != "comment"},
            "tools": item["tools"]["binaries"], "ca_bundle": item["ca_bundle"]}


def load_firmware(names: list, where: str, manifest: str, repo_root: str = None) -> dict:
    """The firmware files a wireless record names, from the family's firmware manifest (manifest; the H700's
    manifest/h700-firmware.json, the RK3326's manifest/rk3326-firmware.json): each file's
    bytes (a file of a package, packages/linux-firmware, from the download cache: package and file) must be its
    sha256 and bytes, and go unchanged to its image_path
    under /lib/firmware/. Each one's licence (another entry of the manifest, by file name) goes too:
    its terms ask that the notice travels with every copy, so a licence without an image_path is
    refused. Returns {files: {root rel: {data, sha256, bytes, name}}, manifest_sha256}."""
    record, digest = read_json(manifest, "firmware", repo_root)
    entries = record.get("files") if isinstance(record, dict) else None
    if not isinstance(entries, list):
        raise BuildError(f"firmware: {manifest} has no files list")
    by_name = {e.get("name"): e for e in entries if isinstance(e, dict)}
    by_file = {}
    for e in entries:
        if isinstance(e, dict):
            by_file.setdefault(os.path.basename(str(e.get("name"))), e)
    out = {}

    def take(entry, why):
        name, image_path = entry.get("name"), entry.get("image_path")
        if not (isinstance(image_path, str) and image_path.startswith(FIRMWARE_ROOT) and _inside(image_path[1:])
                and not image_path.endswith("/")):
            raise BuildError(f"firmware: {name} ({why}) has image_path {image_path!r} in {manifest}, not a "
                             f"file under {FIRMWARE_ROOT}")
        if not (isinstance(entry.get("package"), str) and isinstance(entry.get("file"), str)) and \
                not _inside(entry.get("path")):
            raise BuildError(f"firmware: {name}: needs package and file, or a path inside the repository")
        label = common.pin_label(entry)
        try:
            with open(common.pinned_file(repo_root or common.REPO_ROOT, entry), "rb") as fh:
                data = fh.read()
        except OSError as exc:
            raise BuildError(f"firmware: {name}: cannot read {label}: {exc}")
        if sha256_bytes(data) != entry.get("sha256") or len(data) != entry.get("bytes"):
            raise BuildError(f"firmware: {label} is {sha256_bytes(data)[:12]} ({len(data)} bytes), "
                             f"{manifest} pins {str(entry.get('sha256'))[:12]} ({entry.get('bytes')} bytes)")
        rel = image_path[1:]
        if rel in out and out[rel]["name"] != name:
            raise BuildError(f"firmware: {image_path} is the image_path of both {out[rel]['name']} and {name}")
        out[rel] = {"data": data, "sha256": entry["sha256"], "bytes": len(data), "name": name, "source": label,
                    "why": why}

    for name in names:
        entry = by_name.get(name)
        if entry is None:
            raise BuildError(f"firmware: {where} names {name}, which {manifest} does not pin")
        take(entry, "firmware")
        licence = by_name.get(str(entry.get("licence"))) or by_file.get(str(entry.get("licence")))
        if licence is None:
            raise BuildError(f"firmware: {name}'s licence {entry.get('licence')!r} is not a file of {manifest}")
        take(licence, f"licence of {name}")
    return {"files": out, "manifest_sha256": digest}


def read_static_tool(name: str, tool: dict, where: str = PINS, repo_root: str = None) -> dict:
    """One of the pinned Wi-Fi, time, transfer or SSH programs (a package's output in the build cache, built when
    missing; or a file in the repository), read as data: its hash and size are the pin."""
    label = common.pin_label(tool)
    try:
        with open(common.pinned_file(repo_root or common.REPO_ROOT, tool), "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise BuildError(f"wifi tools: cannot read {label}: {exc}")
    if sha256_bytes(data) != tool["sha256"] or len(data) != tool["bytes"]:
        raise BuildError(f"wifi tools: {label} is {sha256_bytes(data)[:12]} ({len(data)} bytes), pinned "
                         f"{tool['sha256'][:12]} ({tool['bytes']} bytes, {where} wireless.tools)")
    return {"name": name, "data": data, "path": label, "sha256": tool["sha256"], "bytes": len(data)}


def kernel_page_size(kernel: dict):
    """The page size of a kernel, from the .config beside it (load_kernel); None when it has no
    .config or names none."""
    return kernel.get("page_size")


def kernel_version(kernel: dict) -> tuple:
    """(major, minor, patch) from the kernel's banner (Linux version X.Y.Z-...)."""
    words = kernel["report"]["banner"].split()
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", words[2] if len(words) > 2 else "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def check_static_program(blob: bytes, label: str, kernels: dict) -> dict:
    """What the kernel itself needs to run a program with no libraries (fs/binfmt_elf.c), checked as
    data for every kernel of the image: an ELF64 little-endian AArch64 executable (ET_EXEC, or ET_DYN
    without an interpreter: static PIE), no PT_INTERP and no DT_NEEDED, every PT_LOAD aligned to a
    multiple of the kernel's page size (its .config), and a GNU ABI note, if any, asking for no newer
    kernel than the image's (the banner). Returns the report; refuses with every problem."""
    problems = []
    if len(blob) < 64 or blob[:4] != b"\x7fELF" or blob[4] != 2 or blob[5] != 1:
        raise BuildError(f"{label}: not an ELF64 little-endian file")
    e_type, e_machine = struct.unpack_from("<HH", blob, 16)
    info = elf_dynamic(blob, label)
    if e_machine != EM_AARCH64:
        problems.append(f"e_machine {e_machine}, not AArch64")
    if e_type not in (2, 3):
        problems.append(f"e_type {e_type} is not an executable")
    if info.get("interp") or info.get("needed"):
        problems.append(f"needs {info.get('interp') or ''} {' '.join(info.get('needed') or [])}".rstrip())
    e_phoff = struct.unpack_from("<Q", blob, 32)[0]
    e_phentsize, e_phnum = struct.unpack_from("<HH", blob, 54)
    aligns, min_kernel = [], None
    for i in range(e_phnum):
        at = e_phoff + i * e_phentsize
        p_type = struct.unpack_from("<I", blob, at)[0]
        p_offset, _vaddr, _paddr, p_filesz, _memsz, p_align = struct.unpack_from("<QQQQQQ", blob, at + 8)
        if p_type == 1:
            aligns.append(p_align)
        elif p_type == 4:
            note, pos = blob[p_offset:p_offset + p_filesz], 0
            while pos + 12 <= len(note):
                namesz, descsz, ntype = struct.unpack_from("<III", note, pos)
                desc_at = pos + 12 + ((namesz + 3) & ~3)
                if note[pos + 12:pos + 12 + namesz] == b"GNU\0" and ntype == 1 and descsz >= 16:
                    min_kernel = struct.unpack_from("<IIII", note, desc_at)[1:]
                pos = desc_at + ((descsz + 3) & ~3)
    if not aligns:
        problems.append("no PT_LOAD")
    report = {"sha256": sha256_bytes(blob), "bytes": len(blob), "static": not (info.get("interp") or info.get("needed")),
              "load_align": sorted(set(aligns)), "min_kernel": ".".join(map(str, min_kernel)) if min_kernel else None,
              "kernels": {}}
    for name, k in sorted(kernels.items()):
        page = kernel_page_size(k)
        version = kernel_version(k)
        if page is None:
            problems.append(f"{name}'s page size is not known (no CONFIG_ARM64_*K_PAGES=y in the .config beside it)")
        elif any(a % page for a in aligns):
            problems.append(f"a PT_LOAD aligned to {min(a for a in aligns if a % page):#x}, under {name}'s {page}-byte pages")
        if min_kernel and (version is None or tuple(min_kernel) > version):
            problems.append(f"needs kernel {'.'.join(map(str, min_kernel))}, {name} is {version}")
        report["kernels"][name] = {"page_size": page, "version": ".".join(map(str, version)) if version else None}
    if problems:
        raise BuildError(f"{label} would not run on this image's kernels: " + "; ".join(dict.fromkeys(problems)))
    return report


def device_conf(record: dict, trees: dict, sleep_hook: bool,
                origin: str = "chips/h700/chip.json device_defaults.wireless") -> str:
    """The shell file ppwifi sources (system/lib/paperplane/ppwifi load_device): the chip, its bus's lines (a USB chip:
    PPWIFI_USB_ID; an SDIO chip: its ID, the probe retry's match and driver, the host ppwifi unbinds while Wi-Fi is
    off), the interface and wpa_supplicant's driver, with the module list chosen by the running kernel's release, read
    from /proc without a fork. A release with no tree on this card leaves PPWIFI_MODULES empty: ppwifi then says the
    Wi-Fi files are missing (available=0) instead of loading another kernel's modules. Only values that the family's
    record check and the module trees checked reach it. origin: where the section comes from (devicedata.source_of)."""
    mods = record["modules"]
    lines = [
        f"# Written by tools/build_image.py from {origin}. ppwifi sources it.",
        f"PPWIFI_CHIP={record['chip']}",
    ]
    if record["bus"] == "sdio":
        lines += [
            "PPWIFI_USB_ID=",
            f"PPWIFI_SDIO_ID={record['sdio_id']}",
            "# The shared ppwifi's probe retry: the function's modalias holds this (sdio:c<class>v<VVVV>d<DDDD>,",
            "# Linux 7.2 drivers/mmc/core/sdio_bus.c), and this driver (the last module) binds it.",
            "PPWIFI_SDIO_MATCH=v{}d{}".format(*record["sdio_id"].upper().split(":")),
            f"PPWIFI_SDIO_DRIVER={record['modules'][-1]['name']}",
            "# The Wi-Fi host's platform device (the wireless section's host), which the shared ppwifi unbinds",
            "# while Wi-Fi is off and binds again at on (/sys/bus/platform/devices/<host>).",
            f"PPWIFI_SDIO_HOST={record['host']}",
        ]
    elif record["bus"] == "usb":
        lines += [
            "# The chip's USB ID (vendor:product): ppwifi's log times its appearance (usb_ms) by it.",
            f"PPWIFI_USB_ID={record['usb_id']}",
        ]
    else:
        raise BuildError(f"device.conf: bus {record['bus']!r} is not usb or sdio")
    lines += [
        f"PPWIFI_IFACE={record['interface']}",
        f"PPWIFI_DRIVER={record['wpa_driver']}",
        "# One module tree per kernel on this card (/lib/modules/<release>/): the running kernel's",
        "# release picks its files. Another release: no modules, and ppwifi reports available=0.",
        "PPWIFI_RELEASE=",
        'read -r PPWIFI_RELEASE _ 2>/dev/null <"${PROC:-/proc}/sys/kernel/osrelease" || :',
        "case $PPWIFI_RELEASE in",
    ]
    for uname in sorted(trees):
        if not RELEASE_NAME.fullmatch(uname):
            raise BuildError(f"device.conf: kernel release {uname!r} is not plain characters")
        order = trees[uname]["sets"]["wifi"]["order"]
        lines += [f"    {uname})",
                  "        PPWIFI_MODULES=\"" + " ".join(m["name"] for m in mods) + "\"",
                  "        PPWIFI_MODULE_FILES=\"" + " ".join(f"/{MODULES_ROOT}/{uname}/{p}" for p in order) + "\"",
                  "        ;;"]
    lines += ["    *)", "        PPWIFI_RELEASE=", "        PPWIFI_MODULES=", "        PPWIFI_MODULE_FILES=",
              "        ;;", "esac",
              "# insmod's parameters for each module (the wireless section's module_parameters); every module has",
              "# its line, so nothing from the environment can stand in for one."]
    lines += [f"PPWIFI_PARAMS_{m['name']}=\"" + " ".join(common.module_param_words(record, m["name"])) + "\""
              for m in mods]
    lines += ["# 1: every program in this image that suspends calls ppwifi suspend and resume.",
              f"PPWIFI_SLEEP_HOOK={1 if sleep_hook else 0}"]
    return "\n".join(lines) + "\n"


def wifi_owned_paths(firmware: dict) -> tuple:
    """The root paths only the builder writes when Wi-Fi is on."""
    return ((PPWIFI_DEVICE_CONF, RESOLV_CONF, common.CA_BUNDLE)
            + tuple(f"{WIFI_TOOLS_DIR}/{n}" for n in WIFI_TOOL_NAMES + common.SSH_LINKS)
            + tuple(sorted(firmware["files"])))


def stage_wireless(stage: str, wireless: dict, trees: dict, tools: dict, firmware: dict, ca_pin: dict,
                   sleep_hook: bool, status: str, repo_root: str = None) -> dict:
    """Writes the Wi-Fi files (the module trees are staged with stage_games): the tools at
    /usr/sbin (0755), device.conf, the resolv.conf link, the TLS roots, the firmware and licence
    (0644). Refused: any of these paths already on the root. Returns the report."""
    for rel in wifi_owned_paths(firmware):
        if os.path.lexists(os.path.join(stage, *rel.split("/"))):
            raise BuildError(f"/{rel} is on the root before the Wi-Fi files: only the builder writes it")
    record = wireless["record"]
    report = {"record": wireless["where"], "record_sha256": wireless["sha256"], "chip": record["chip"],
              "bus": record["bus"],
              **({"sdio_id": record["sdio_id"], "host": record["host"], "host_alias": record["host_alias"]}
                 if record["bus"] == "sdio" else {"usb_id": record["usb_id"], "host": record["host"]}),
              "tools": {}, "firmware": {},
              "modules": {u: t["sets"]["wifi"]["order"] for u, t in sorted(trees.items())}}
    os.makedirs(os.path.join(stage, WIFI_TOOLS_DIR), exist_ok=True)
    for name in WIFI_TOOL_NAMES:
        target = os.path.join(stage, WIFI_TOOLS_DIR, name)
        with open(target, "wb") as fh:
            fh.write(tools[name]["data"])
        os.chmod(target, 0o755)
        report["tools"][f"/{WIFI_TOOLS_DIR}/{name}"] = {"sha256": tools[name]["sha256"], "from": tools[name]["path"],
                                                        "mode": "0755"}
    report["tool_links"] = common.stage_ssh_links(stage)
    for rel, item in sorted(firmware["files"].items()):
        target = os.path.join(stage, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(item["data"])
        os.chmod(target, 0o644)
        report["firmware"]["/" + rel] = {"sha256": item["sha256"], "bytes": item["bytes"], "name": item["name"],
                                         "from": item["source"], "why": item["why"], "mode": "0644"}
    conf = device_conf(record, trees, sleep_hook, wireless["origin"])
    target = os.path.join(stage, PPWIFI_DEVICE_CONF)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w") as fh:
        fh.write(conf)
    os.chmod(target, 0o644)
    report["device_conf_sha256"] = sha256_bytes(conf.encode())
    os.symlink(common.RESOLV_CONF_TARGET, os.path.join(stage, RESOLV_CONF))
    report["resolv_conf"] = common.RESOLV_CONF_TARGET
    report["ca_bundle"] = common.stage_ca_bundle(stage, {"tls": {"ca_bundle": ca_pin}}, repo_root or common.REPO_ROOT)
    report["sleep_hook"] = sleep_hook
    report["load_at_boot"] = False
    report["status"] = status
    return report


# ---------------------------------------------------------- the device's record ---
# The device's wireless section (its data: the chip's defaults with device.json; image/devicedata.py) for Linux 7.2: a
# USB chip (the RK3326 devices': on dwc2, mainline's driver) or an SDIO chip (the H700 devices'): the modules ppwifi
# loads in order (each pinned in the chip part's wireless.modules.<build>) and the firmware files of the chip's firmware
# manifest. Every value that reaches device.conf, a shell file ppwifi sources, is checked against a strict pattern here
# (device_conf writes it).

USB_ID = re.compile(r"[0-9a-f]{4}:[0-9a-f]{4}")
USB_PATH = re.compile(r"[0-9]{1,2}-[0-9]{1,2}(\.[0-9]{1,2}){0,3}")
USB_HOST = re.compile(r"[0-9a-f]{1,16}\.usb")
CHIP_NAME = re.compile(r"[A-Za-z0-9_.-]{1,32}")
PARAM_INT_TYPES = {"int", "uint", "short", "ushort", "long", "ulong", "byte"}
SDIO_ID = re.compile(r"[0-9a-f]{4}:[0-9a-f]{4}")
SDIO_HOST = re.compile(r"[0-9a-f]{1,8}\.mmc")
MMC_ALIAS = re.compile(r"mmc[0-9]")
WIRELESS_KEY = "wireless"
# The wireless section's keys, by its bus.
BUS_KEYS = {"usb": {"chip", "bus", "usb_id", "usb_path", "host", "driver", "bluetooth", "interface", "wpa_driver",
                    "modules", "module_parameters", "firmware_files"},
            "sdio": {"chip", "bus", "sdio_id", "host", "host_alias", "bluetooth", "interface", "wpa_driver", "modules",
                     "module_parameters", "firmware_files"}}


def firmware_manifest(pins: dict) -> str:
    """The chip's firmware manifest: manifest/<chip>-firmware.json, the chip the device's pins name (chips/<chip>/
    chip.json): manifest/rk3326-firmware.json, manifest/h700-firmware.json."""
    return f"manifest/{pins[common.CHIP_KEY].split('/')[1]}-firmware.json"


def load_record(device_dir: str, pins: dict, firmware_manifest: str, required: bool = False):
    """The device's wireless section (its data: the chip's device_defaults with device.json), or None when its data
    has none (then the image has no Wi-Fi files and ppwifi reports available=0), checked by its bus: a USB chip
    (check_usb_record) or an SDIO chip (check_sdio_record). Every value that reaches device.conf, a shell file ppwifi
    sources, matches a strict pattern. The record's bus must be the chip's (chips/<chip>/chip.json wireless.bus: usb on
    the RK3326, sdio on the H700). Returns {record, where, sha256, origin, bt_origin} (sha256: the section's
    canonical JSON). firmware_manifest: the chip's firmware manifest, named in a refusal of firmware_files. required: an
    image with Wi-Fi (its boot module says so) refuses a device without the section."""
    repo_root, device = common.device_folder(device_dir, pins)
    data = common.device_data(repo_root, device)
    record = data["data"].get(WIRELESS_KEY)
    where = f"{data['where']} {WIRELESS_KEY}"
    if record is None:
        if required:
            raise BuildError(f"{where} is missing: Wi-Fi needs the device's wireless section")
        return None

    def bad(why):
        raise BuildError(f"{where}: {why}")

    if not isinstance(record, dict):
        bad("must be an object")
    bus = record.get("bus")
    if bus not in BUS_KEYS:
        bad(f"bus must be one of {', '.join(sorted(BUS_KEYS))}")
    chip_bus = pins.get("wireless", {}).get("bus")
    if chip_bus not in BUS_KEYS:
        raise BuildError(f"{pins[common.CHIP_KEY]}: wireless.bus must be one of {', '.join(sorted(BUS_KEYS))}")
    if bus != chip_bus:
        bad(f"bus {bus}, but this chip's Wi-Fi is on {chip_bus} ({pins[common.CHIP_KEY]} wireless.bus)")
    if set(record) - BUS_KEYS[bus]:
        bad(f"unknown keys {sorted(set(record) - BUS_KEYS[bus])}")
    (check_usb_record if bus == "usb" else check_sdio_record)(record, bad)
    if not IFACE_NAME.fullmatch(str(record.get("interface", ""))):
        bad(f"bad interface {record.get('interface')!r}")
    if not WPA_DRIVERS.fullmatch(str(record.get("wpa_driver", ""))):
        bad("wpa_driver must be nl80211, wext or both, comma separated")
    modules = record.get("modules")
    if not isinstance(modules, list) or not modules:
        bad("modules must list the modules in load order")
    names = [m.get("name", "") if isinstance(m, dict) else "" for m in modules]
    if len(set(names)) != len(names):
        bad("modules must list each module once")
    for m in modules:
        if not isinstance(m, dict) or set(m) != {"name", "path"} or \
                not MODULE_NAME.fullmatch(m.get("name", "")) or not MODULE_PATH.fullmatch(m.get("path", "")) \
                or ".." in m["path"] or os.path.basename(m["path"])[:-3].replace("-", "_") != m["name"]:
            bad(f"bad module entry {m!r}: name and path (kernel/...ko)")
    if bus == "usb" and names[-1] != record["driver"]:
        bad(f"the last module is the chip's driver ({record['driver']}), loaded once everything it needs is in")
    check_module_parameters(record.get("module_parameters", {}), names, where)
    files = record.get("firmware_files")
    if not isinstance(files, list) or not all(isinstance(f, str) and f for f in files) or len(set(files)) != len(files):
        bad(f"firmware_files must list names from {firmware_manifest}, once each")
    return {"record": record, "where": where, "sha256": devicedata.canonical_sha256(record),
            "origin": devicedata.source_of(data, WIRELESS_KEY),
            "bt_origin": devicedata.source_of(data, f"{WIRELESS_KEY}.bluetooth")}


def check_usb_record(record: dict, bad) -> None:
    """A USB chip's own keys (the RK3326 devices' rtl8xxxu chip): usb_id, usb_path, host (the controller), chip and
    driver; no Bluetooth."""
    if not USB_ID.fullmatch(str(record.get("usb_id", ""))):
        bad("this builder takes a USB chip with a usb_id like 0bda:f179 (vendor:product, lower-case hex)")
    if not USB_PATH.fullmatch(str(record.get("usb_path", ""))) or not USB_HOST.fullmatch(str(record.get("host", ""))):
        bad("usb_path (like 1-1) and host (the controller's platform device, like ff300000.usb) are needed")
    if not CHIP_NAME.fullmatch(str(record.get("chip", ""))) or not MODULE_NAME.fullmatch(str(record.get("driver", ""))):
        bad("chip and driver must be plain names")
    if record.get("bluetooth") is not False:
        bad("bluetooth must be false: the RK3326 devices have no Bluetooth")


def check_sdio_record(record: dict, bad) -> None:
    """An SDIO chip's own keys (the H700 devices' RTL8821CS): sdio_id, host (like 4021000.mmc) and host_alias, chip,
    and bluetooth (false or the Bluetooth block, image/bluetooth.py load_record)."""
    if not SDIO_ID.fullmatch(str(record.get("sdio_id", ""))):
        bad("this builder takes an SDIO chip with an sdio_id like 024c:c821 (vendor:device, lower-case hex)")
    if not SDIO_HOST.fullmatch(str(record.get("host", ""))) or not MMC_ALIAS.fullmatch(str(record.get("host_alias", ""))):
        bad("host (like 4021000.mmc) and host_alias (like mmc2) are needed")
    if record.get("bluetooth") is not False and not isinstance(record.get("bluetooth"), dict):
        bad("bluetooth must be false or the Bluetooth block (bluetooth.load_record)")
    if not CHIP_NAME.fullmatch(str(record.get("chip", ""))):
        bad("chip must be a plain name")


def check_params_against_module(module: str, values: dict, blob: bytes) -> None:
    """Each parameter must be one the module declares (parmtype=NAME:TYPE), with a value of its
    type: an integer for the integer types, non-negative for the unsigned ones."""
    for name, value in values.items():
        found = re.search(rb"(?:^|\0)parmtype=" + re.escape(name.encode()) + rb":([^\0]*)", blob)
        if not found:
            raise BuildError(f"{module}.ko has no parameter {name!r}")
        kind = found.group(1).decode()
        if kind in PARAM_INT_TYPES:
            if not isinstance(value, int):
                raise BuildError(f"{module} {name} is {kind}: the value must be an integer")
            if (kind.startswith("u") or kind == "byte") and value < 0:
                raise BuildError(f"{module} {name} is {kind}: the value must not be negative")


def wifi_device_conf(wireless: dict, pins: dict, sleep_hook: bool) -> str:
    """The /etc/ppwifi/device.conf an image of these pins gets (device_conf), from the record alone: the Wi-Fi
    set's order in the module tree is the record's (load_module_tree checks it), so tools and tests that stage the
    scripts' files without a build (tests/behaviour/test_wifi.py and test_h700_wifi.py, tools/trace_startup.py)
    write the same file."""
    release = pins["kernel"]["uname_r"][pins["kernel"]["image"]]
    trees = {release: {"sets": {"wifi": {"order": [m["path"] for m in wireless["record"]["modules"]]}}}}
    return device_conf(wireless["record"], trees, sleep_hook, wireless["origin"])


def check_wifi_module_parameters(record: dict, trees: dict) -> dict:
    """Each module parameter of the record against the staged module's own parmtype= strings
    (check_params_against_module), for every module tree. Returns {module: [words]}."""
    out = {}
    for m in record["modules"]:
        values = record.get("module_parameters", {}).get(m["name"], {})
        for tree in trees.values():
            check_params_against_module(m["name"], values, tree["files"][m["path"]])
        out[m["name"]] = common.module_param_words(record, m["name"])
    return out
