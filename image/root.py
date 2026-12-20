"""The root of every PaperPlane image: one load, one staging order, one identity and one manifest for every device.

image/pipeline.py runs these steps with the device's boot module, which writes only BOOT and the loader range and
says what the root needs from it (the kernels, their folder, wireless_on, bluetooth_on); everything else comes from
the device's data and pins, read here. Most steps refuse a path an earlier one wrote (only the overlays replace
files), so the staging order is the overlay order: system/, the device's, the frontend's.

The start-up scripts run /bin/busybox-boot, a small BusyBox pinned in packages/busybox/pins.json; /bin/busybox and
/bin/sh stay the full one. A broken start-up path is a black screen with no record, so the builder checks it without
running it (games.check_startup_scripts): each script's #! interpreter is on the root and has the applet asked for.

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

from image import bluetooth as bt_lib
from image import btaudio as btaudio_lib
from image import common
from image import games as games_lib
from image import licences as licences_lib
from image import netapps as netapps_lib
from image import ports as ports_lib
from image import release as release_lib
from image import wireless as wireless_lib

BuildError = common.BuildError
sha256_bytes = common.sha256_bytes

# Applets system/'s scripts need from the full BusyBox besides common.REQUIRED_APPLETS (checked, no links made): the
# logger hashes the loader with sha256sum (boot-record.sh read_loader); sequence.sh compares and sizes files with cmp
# and wc; the logger's sleep section reads the suspend stub's RTC registers with devmem (lib/paperplane/
# sleep-record.sh), once per boot, read only; the logger masks network details in the record with sed (boot-record.sh
# mask_net); a test boot's live log reads /proc with awk (livelog.sh).
EXTRA_APPLETS = ("sha256sum", "cmp", "wc", "devmem", "sed", "awk")
# The pins' image_prefix: the first part of the image's name.
IMAGE_PREFIX_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")

# GAMES's README.txt when the frontend has no games-readme.txt (or there is no frontend), the first line naming the
# device (games_readme_text).
GAMES_README = """A10 Mini V4 game partition. Safe to read and write from a Mac.

This image has no game frontend, so nothing on the device uses this partition yet.
It is here so that the partition layout stays the same as with a frontend.

Eject this volume before removing the card.
"""
# For a frontend that has no games-readme.txt of its own.
GAMES_README_FRONTEND = """A10 Mini V4 game partition. Safe to read and write from a Mac.

Eject this volume before removing the card.
"""
# The two texts above are the A10 Mini V4's; another device's name replaces this one.
GAMES_README_DEVICE = "A10 Mini V4"


def games_readme_text(frontend: bool, device_name: str) -> str:
    """GAMES_README or GAMES_README_FRONTEND, the first line naming the device."""
    text = GAMES_README_FRONTEND if frontend else GAMES_README
    return device_name + text[len(GAMES_README_DEVICE):]


def check_busybox(repo_root: str, pins: dict, required) -> tuple:
    """The full BusyBox from its pinned Debian package (pins["busybox"]): its binary's hash, version and the
    applets the root needs (required). Returns (bb, busybox, elf, version, applets)."""
    bb = pins["busybox"]
    busybox = common.extract_deb_member(common.busybox_deb(repo_root, bb), bb["deb_member"])
    if common.sha256_bytes(busybox) != bb["binary_sha256"]:
        raise BuildError("BusyBox binary hash mismatch")
    elf = common.inspect_elf(busybox)
    version = common.read_version(busybox)
    if version != bb["version_string"]:
        raise BuildError(f"BusyBox version is {version}")
    applets = common.read_applets(busybox)
    missing = [a for a in required if a not in applets]
    if missing:
        raise BuildError(f"applets missing from BusyBox: {missing}")
    return bb, busybox, elf, version, applets


def image_prefix(pins: dict) -> str:
    """The pins' image_prefix, the first part of the image's name: plain lower-case letters, digits and -."""
    prefix = pins.get("image_prefix")
    if not isinstance(prefix, str) or not IMAGE_PREFIX_NAME.fullmatch(prefix):
        raise BuildError(f"pins image_prefix {prefix!r} is not lower-case letters, digits and -")
    return prefix


def load_busybox_boot(pins: dict, pins_file: str, repo_root: str, path: str = None) -> dict:
    """The small start-up BusyBox: the pinned build of packages/busybox (games.load_busybox_boot_pin,
    from the build cache) or path's file (tests), read as data and checked (games.read_busybox_boot)."""
    pin = games_lib.load_busybox_boot_pin(pins, pins_file, repo_root)
    return games_lib.read_busybox_boot(path or games_lib.busybox_boot_file(pin, repo_root), pin, pins_file)


def stage_busybox_boot(stage: str, bb_boot: dict) -> dict:
    """/bin/busybox-boot (games.BUSYBOX_BOOT_PATH), mode 0755, no links: the start-up path's shell (system/init and
    lib/paperplane/boot.sh start with "#!/bin/busybox-boot sh", and so does the frontend's start.sh). Refused if
    anything is there already. Returns its report (with its applets)."""
    target = os.path.join(stage, *games_lib.BUSYBOX_BOOT_PATH.split("/"))
    if os.path.lexists(target):
        raise BuildError(f"/{games_lib.BUSYBOX_BOOT_PATH} is already on the root: only the builder writes it")
    with open(target, "wb") as fh:
        fh.write(bb_boot["blob"])
    os.chmod(target, 0o755)
    return bb_boot["report"]


def folder_sha256(root: str) -> str:
    """One SHA-256 for a folder: of the lines "<file SHA-256>  <relative path>", sorted by path."""
    lines = []
    for base, dirs, names in os.walk(root):
        dirs.sort()
        for name in sorted(names):
            if name in common.locks.HOST_FILES:
                continue
            full = os.path.join(base, name)
            lines.append(f"{common.sha256_file(full)}  {os.path.relpath(full, root)}")
    return sha256_bytes(("\n".join(lines) + "\n").encode())


def check_own_overlay(overlay_hashes: dict, system: str, where: str) -> None:
    """Checked at build time: the device's own overlay folder holds no path that system/ has, so every device runs
    system/'s one copy of a shared file. An overlay given with device_overlay (the tests) is not checked here."""
    shadows = sorted(rel for rel in overlay_hashes if os.path.lexists(os.path.join(system, rel)))
    if shadows:
        raise BuildError(f"{where}/{shadows[0]} is also in system/: a device's own overlay may not hold a copy of a "
                         f"shared file ({len(shadows)} found)")


def check_frontend_static_list(field, where: str) -> dict:
    """The pins' frontend_static: frontend programs that must be static even when games
    are on (the games root lets the frontend's programs be dynamic), a list of {path, why, evidence}, path a file
    under /frontend/ on the root (such as the menu's helper /frontend/paperplane/pp-media). Returns
    {path: why}."""
    if field is None:
        return {}
    if not isinstance(field, list) or not field:
        raise BuildError(f"{where} must be a non-empty list of objects with path, why and evidence")
    out = {}
    for entry in field:
        if not isinstance(entry, dict) or set(entry) != {"path", "why", "evidence"}:
            raise BuildError(f"{where}: each entry needs exactly path, why and evidence")
        path = entry["path"]
        parts = path.split("/") if isinstance(path, str) else []
        if len(parts) < 4 or parts[:2] != ["", "frontend"] or any(p in ("", ".", "..") for p in parts[2:]):
            raise BuildError(f"{where}: {path!r} is not a file path under /frontend/")
        for key in ("why", "evidence"):
            if not isinstance(entry[key], str) or not entry[key].strip():
                raise BuildError(f"{where}: {path} has no {key}")
        if path in out:
            raise BuildError(f"{where}: {path} is given twice")
        out[path] = entry["why"]
    return out


def check_frontend_static(stage: str, listed: dict, kernels: dict, pins_file: str) -> dict:
    """Each program of the pins' frontend_static that is on the staged root (a frontend without it,
    such as one without pp-media, builds as usual) is a regular file, executable by everyone (the
    menu starts it), and passes check_static_program as the Wi-Fi tools do. A link is refused. Returns
    {path: report, with present false for a program not on the root}."""
    found, problems = {}, []
    for path in sorted(listed):
        full = os.path.join(stage, *path.lstrip("/").split("/"))
        if not os.path.lexists(full):
            found[path] = {"present": False}
            continue
        if os.path.islink(full) or not os.path.isfile(full):
            problems.append(f"{path} is not a regular file")
            continue
        mode = os.lstat(full).st_mode & 0o7777
        if mode & 0o111 != 0o111:
            problems.append(f"{path} has mode {mode:o}, not executable by everyone")
            continue
        with open(full, "rb") as fh:
            blob = fh.read()
        try:
            report = wireless_lib.check_static_program(blob, path, kernels)
        except BuildError as exc:
            problems.append(str(exc))
            continue
        found[path] = dict(report, present=True, mode=f"{mode:o}")
    if problems:
        raise BuildError(f"{pins_file} frontend_static: these frontend programs must be static: " + "; ".join(problems))
    return found


# ---------------------------------------------------------------- the steps ---
# pipeline.build runs them in its order: each takes the build's names as keyword arguments (each its own, the rest in
# **_) and returns its names (locals()), which the build keeps for the steps after it.

def load_device(*, pins, pins_file, repo_root, **_):
    """The device's folder and system/, the device files' hashes (git versions them; the build id has them by
    content) and its facts (its data: the chip's device_defaults with device.json)."""
    device_dir = os.path.join(repo_root, pins["device"]["path"])
    system = os.path.join(repo_root, pins["system"])
    device_hashes = common.device_file_hashes(repo_root, pins, pins_file)
    device_facts = common.load_device_facts(device_dir, pins)
    return locals()


def load_frontend(*, frontend_dir, with_games=None, libs_dir=None, mesa_dir=None, **_):
    """The frontend (common.load_frontend), with a release only as its whole contract (root_path
    and files) and ports true or false; whether the image has the games root (games_on): with_games, or, when the
    build does not say, with a frontend."""
    frontend = frontend_overlay = None
    if frontend_dir:
        frontend, frontend_dir = common.load_frontend(frontend_dir)
        if "release" in frontend:
            for key in ("root_path", "files"):
                if key not in frontend:
                    raise BuildError(f"frontend.json: a release needs {key}")
        elif frontend.get("files"):
            raise BuildError("frontend.json lists files but has no release to take them from")
        if "ports" in frontend and not isinstance(frontend["ports"], bool):
            raise BuildError("frontend.json: ports must be true or false")
        frontend_overlay = os.path.join(frontend_dir, frontend["overlay"])
    if with_games is None:
        if (libs_dir or mesa_dir) and not frontend:
            raise BuildError("--libs and --mesa go with a frontend: the text menu's image has no libraries")
        games_on = frontend is not None
    else:
        if mesa_dir is not None and not with_games:
            raise BuildError("--mesa goes with --libs: Mesa needs the library set")
        games_on = bool(with_games)
    return locals()


def load_inputs(*, bluetooth_on, device_dir, device_facts, frontend, frontend_dir, frontend_overlay, games_on, kernel_dir,
                kernels, pins, pins_file, repo_root, system, warnings, wireless_on, bluetooth_where=None,
                busybox_boot=None, device_overlay=None, games_readme_name=None, kit=None, libs_dir=None, mesa_dir=None,
                ports_build_dir=None, ports_extra_dir=None, ports_libs_dir=None, **_):
    """The root's inputs, all checked before anything is written: the device overlay (its own folder, or for a test
    device_overlay's), BusyBox and busybox-boot, the games root (the pins' library set with glvnd, Mesa's run-time
    files), Ports (the frontend's "ports": true), Wi-Fi (wireless_on: the device's record, the chip's firmware, the
    tools), Bluetooth (bluetooth_on) with its audio (image/btaudio.py), the module trees (the menu's sets with games,
    Wi-Fi's, Bluetooth's and its audio's, Ports'), the frontend's static programs (the pins' frontend_static), the GAMES
    skeleton's folders and README."""
    # The device's own overlay folder (optional; pins device.overlay) or, for a test, device_overlay's.
    own_overlay = device_overlay is None
    if own_overlay and pins["device"].get("overlay"):
        device_overlay = os.path.join(device_dir, pins["device"]["overlay"])
    if device_overlay is not None and not (own_overlay and not os.path.lexists(device_overlay)) \
            and not os.path.isdir(device_overlay):
        raise BuildError(f"device overlay {device_overlay} is not a folder")
    overlay_hashes = {rel: common.sha256_file(os.path.join(device_overlay, rel))
                      for rel, _m in common.overlay_files(device_overlay)} if device_overlay else {}
    if own_overlay and device_overlay:
        check_own_overlay(overlay_hashes, system, os.path.join(pins["device"]["path"], pins["device"]["overlay"]))
    overlays = (system,) + ((device_overlay,) if device_overlay else ()) + ((frontend_overlay,) if frontend else ())
    if frontend and frontend.get("wifi_sleep_hook") and not wireless_on:
        warnings.append("frontend.json wifi_sleep_hook: this card has no Wi-Fi; ignored")

    bb, busybox, elf, version, applets = check_busybox(repo_root, pins, common.REQUIRED_APPLETS + EXTRA_APPLETS)
    bb_boot = load_busybox_boot(pins, pins_file, repo_root, busybox_boot)

    games_pins = games_lib.load_games_pins(pins, pins_file) if (games_on or wireless_on) else None
    games_in = None
    if games_on:
        games_in = {"libs": games_lib.load_games_libs(libs_dir or os.path.join(repo_root, games_pins["libs"]["default_dir"]),
                                                      games_pins, repo_root),
                    "mesa": games_lib.load_games_mesa(mesa_dir or os.path.join(repo_root, games_pins["mesa"]["default_dir"]),
                                                      games_pins)}
    # Ports (the frontend's "ports": true): the Ports userland on top of games (PortMaster, plan option A).
    ports_on = bool(frontend and frontend.get("ports"))
    ports = ports_pins = None
    if ports_on:
        if not games_on:
            raise BuildError("frontend.json asks for Ports: Ports need games on (--libs), for their libraries")
        ports_pins = ports_lib.load_ports_pins(pins, pins_file)
        ports = ports_lib.load_ports(ports_libs_dir, ports_build_dir, ports_pins, ports_extra_dir, pins_file, repo_root)
    elif ports_libs_dir or ports_build_dir or ports_extra_dir:
        raise BuildError("--ports-libs and --ports-build go with a frontend that asks for Ports (frontend.json ports)")
    # Wi-Fi: the device's record (by its bus), the chip's firmware, the tools; their modules below.
    wireless = wifi_pins = firmware = wifi_tools = None
    firmware_manifest = wireless_lib.firmware_manifest(pins)
    if wireless_on:
        wireless = wireless_lib.load_record(device_dir, pins, firmware_manifest, required=True)
        wifi_pins = wireless_lib.load_wireless_pins(pins, pins_file)
        firmware = wireless_lib.load_firmware(wireless["record"]["firmware_files"], wireless["where"], firmware_manifest,
                                              repo_root)
        wifi_tools = {name: wireless_lib.read_static_tool(name, wifi_pins["tools"][name], pins_file, repo_root)
                      for name in wireless_lib.WIFI_TOOL_NAMES}
        for name, tool in wifi_tools.items():
            tool["report"] = wireless_lib.check_static_program(tool["data"], f"wifi tools: {tool['path']}", kernels)
    # The network services (Tailscale, Syncthing) with Wi-Fi: their programs; tun.ko below.
    netapps = netapps_pins = None
    if wireless_on:
        netapps_pins = netapps_lib.load_pins(pins, pins_file)
        netapps = netapps_lib.read_binaries(netapps_pins, kernels, repo_root)
    # Bluetooth: its record, BlueZ and D-Bus, ppbt-agent, the firmware; its modules below.
    bt_in = None
    if bluetooth_on:
        bt = bt_lib.load_record(wireless, firmware_manifest)
        bt_pins = bt_lib.load_pins(pins, pins_file)
        bt_in = {"bt": bt, "pins": bt_pins, "libs": bt_lib.load_libs(bt_pins, repo_root),
                 "agent": bt_lib.read_agent(bt_pins, repo_root, pins_file),
                 "firmware": wireless_lib.load_firmware(bt["firmware_files"], f"{bt['where']} bluetooth",
                                                        firmware_manifest, repo_root)}
        both = sorted(set(bt_in["libs"]["files"]) & set(games_in["libs"]["files"]))
        if both:
            raise BuildError(f"bluetooth libs: {both[:4]} are in the games set too ({bt_in['libs']['manifest']})")
        both = sorted(set(bt_in["firmware"]["files"]) & set(firmware["files"]))
        if both:
            raise BuildError(f"bluetooth firmware: {both} are Wi-Fi's files too")
    # Ports and Bluetooth share Debian packages of the same snapshot (libbz2, libcap, libexpat, liblzma, libsystemd,
    # libzstd): a path in both sets must be the same file or link; Bluetooth stages it, the Ports stage checks it.
    ports_shared = set()
    if ports and bt_in:
        for rel in sorted(set(ports["libs"]["files"]) & set(bt_in["libs"]["files"])):
            if ports["libs"]["files"][rel] != bt_in["libs"]["files"][rel]:
                raise BuildError(f"ports libs: /{rel} is not the same as Bluetooth's ({ports['libs']['manifest']}, "
                                 f"{bt_in['libs']['manifest']})")
            ports_shared.add(rel)
    # Bluetooth audio (with Bluetooth and the games set): its programs and libraries; snd-aloop below.
    bt_audio = btaudio_lib.load(kit, pins, pins_file, repo_root, bt_in, games_in, ports)
    # Debian's copyright file of every package the root takes from the Debian sets (licences_lib).
    debian_copyrights = licences_lib.load_debian_copyrights(
        licences_lib.debian_sets(games_in, bt_in, ports, repo_root, bt_audio))
    # The module trees: the menu's sets with games, Wi-Fi's (a USB chip's whole list is its own closure: its host
    # controller is no dependency of its driver), Bluetooth's, Ports', the network services' (tun).
    mod_trees = {}
    if games_on or wireless_on:
        wifi_spec = {"order": wireless["record"]["modules"], "modules": wifi_pins["modules"],
                     "closure_of_all": wireless["record"]["bus"] == "usb"} if wireless else None
        bt_spec = {"order": bt_in["bt"]["modules"], "modules": bt_in["pins"]["modules"]} if bt_in else None
        mod_trees = games_lib.load_module_trees(kernel_dir, kernels, games_pins, pins, gpu=games_on, wifi=wifi_spec,
                                                bt=bt_spec, ports=ports_pins["modules"] if ports_on else None,
                                                where=pins_file,
                                                netapps=netapps_pins["modules"] if netapps_pins else None,
                                                bt_audio=bt_audio["pins"]["modules"] if bt_audio else None)
        if bt_in and not any("bt" in t["sets"] for t in mod_trees.values()):
            raise BuildError(f"{bluetooth_where}: bluetooth: no kernel of this card has a Bluetooth module set "
                             f"({pins_file} bluetooth.modules)")
        # No kernel of the card with the loopback card (a test image's kernels): no Bluetooth audio at all, as a kernel
        # without a Bluetooth set has no Bluetooth; refused only when a test kit asks for its measurement.
        if bt_audio and not any(btaudio_lib.PINS_KEY in t["sets"] for t in mod_trees.values()):
            if bt_audio["kit_test"]:
                raise BuildError(f"{kit['where']}: {btaudio_lib.KIT_KEY}: no kernel of this card has the loopback card "
                                 f"({pins_file} {btaudio_lib.PINS_KEY}.modules)")
            bt_audio = None
            debian_copyrights = licences_lib.load_debian_copyrights(
                licences_lib.debian_sets(games_in, bt_in, ports, repo_root))
    wifi_parameters = wireless_lib.check_wifi_module_parameters(wireless["record"], mod_trees) if wireless else None
    # Frontend programs that stay static with games on (the menu's pp-media).
    frontend_static = check_frontend_static_list(pins.get("frontend_static"), f"{pins_file}: frontend_static")
    # The GAMES skeleton: the frontend's folders, and its games-readme.txt or the builder's text with the device's name.
    game_dirs = common.check_game_dirs(frontend.get("game_partition_dirs", [])) if frontend else []
    games_readme_source = None
    if frontend and os.path.exists(os.path.join(frontend_dir, "games-readme.txt")):
        games_readme_source = os.path.join(frontend_dir, "games-readme.txt")
    if games_readme_source:
        with open(games_readme_source, "rb") as fh:
            games_readme = fh.read()
    else:
        games_readme = games_readme_text(bool(frontend),
                                         games_readme_name or device_facts["facts"]["PP_DEVICE_NAME"]).encode()
    return locals()


def identify(*, boot_identity, bt_audio, bt_in, code, debian_copyrights, device_hashes, firmware, frontend, games_in, games_readme,
             image_label, mod_trees, netapps, overlays, pins, ports, prefix, release, root_extras, wifi_tools, wireless,
             **_):
    """The build id (the identity: pins, device files, frontend, games readme, code, system/'s optional parts, the
    release facts, the games root, Ports, the module trees, Wi-Fi, Bluetooth, the Debian copyright files and the boot
    module's own (boot_identity); with system/, the device overlay and the frontend's overlay) and the image's names:
    <image_prefix>-<image_label>-<build id>."""
    identity = {"pins": pins, "device_files": device_hashes, "frontend": frontend,
                "games_readme": sha256_bytes(games_readme),
                # The code that builds the image (pipeline.code_files).
                "code": code,
                # system/'s optional parts on this root (common.root_extras: the text menu, the reboot test).
                "root_extras": root_extras,
                # The version and the files it writes on the root (release.load): /etc/paperplane-release and the
                # trusted update keys. BOOT's card.txt names the loader, which the boot module's identity has (or, for
                # an RK3326 U-Boot variant, leaves out on purpose: the images of two variants share their root).
                "release": {k: release[k] for k in ("release_text", "keys_text")},
                "boot": boot_identity}
    if games_in:
        identity["games"] = {k: {r: i.get("link") or sha256_bytes(i["data"]) for r, i in games_in[k]["files"].items()}
                             for k in ("libs", "mesa")}
    if ports:
        identity["ports"] = {s: {r: i.get("link") or sha256_bytes(i["data"]) for r, i in ports[s]["files"].items()}
                             for s in ("libs", "build", "extra") if s in ports}
    if mod_trees:
        identity["module_trees"] = {u: {"files": {r: sha256_bytes(d) for r, d in t["files"].items()},
                                        "modules_dep": t["dep_text"]} for u, t in sorted(mod_trees.items())}
    if wireless:
        identity["wireless"] = {"record": wireless["sha256"], "firmware_manifest": firmware["manifest_sha256"],
                                "firmware": {r: i["sha256"] for r, i in firmware["files"].items()},
                                "tools": {n: t["sha256"] for n, t in wifi_tools.items()},
                                "sleep_hook": frontend is None or frontend.get("wifi_sleep_hook") is True}
    if netapps:
        identity["netapps"] = {n: b["sha256"] for n, b in sorted(netapps.items())}
    if debian_copyrights:
        identity["debian_copyrights"] = {n: c["sha256"] for n, c in sorted(debian_copyrights.items())}
    if bt_in:
        identity["bluetooth"] = {
            "libs": {r: i.get("link") or sha256_bytes(i["data"]) for r, i in bt_in["libs"]["files"].items()},
            "agent": bt_in["agent"]["sha256"],
            "firmware": {r: i["sha256"] for r, i in bt_in["firmware"]["files"].items()}}
    if bt_audio:
        identity["bt_audio"] = {
            "libs": {r: i.get("link") or sha256_bytes(i["data"]) for r, i in bt_audio["libs"]["files"].items()},
            "binaries": {n: b["sha256"] for n, b in sorted(bt_audio["binaries"].items())}}
    build_id = common.compute_build_id(identity, overlays, None, prefix)
    base_name = f"{image_prefix(pins)}-{image_label}-{build_id}"
    image_name = base_name + ".img"
    manifest_name = base_name + ".manifest.json"
    return locals()


def stage_base(*, device_overlay, frontend, frontend_dir, frontend_overlay, overlay_hashes, stage, system, **_):
    """The root after BusyBox and system/ (common.stage_rootfs): the device overlay, the empty module list, the
    frontend's overlay and release."""
    replaced = sorted(rel for rel in overlay_hashes if os.path.exists(os.path.join(system, rel)))
    if device_overlay:
        common.copy_overlay(stage, device_overlay)
    # The empty module list, at this point of the order: after the device overlay, before the frontend's files
    # (stage_games refuses a list that is not empty).
    games_lib.stage_modules_list(stage)
    frontend_files = None
    if frontend:
        common.copy_overlay(stage, frontend_overlay)
        if "release" in frontend:
            frontend_files = common.stage_frontend_release(stage, frontend, frontend_dir)
    return locals()


def stage_root(*, applets, bb_boot, bt_audio, bt_in, debian_copyrights, device_facts, firmware, frontend, frontend_static,
               game_dirs, games_in, games_readme, kernels, layout, mod_trees, netapps, pins, pins_file, ports,
               ports_shared, release, repo_root, stage, warnings, wifi_parameters, wifi_pins, wifi_tools, wireless, **_):
    """The rest of the root, after the boot module's own files: the device facts, busybox-boot, the games root
    (libraries, Mesa, module trees), Wi-Fi, Bluetooth, Ports, the Debian packages' copyright files, the GAMES skeleton
    and its layout, the boot control and update tools, the release and update keys files (release.stage), the name
    lookup files;
    then the checks: the libraries (every dynamic ELF loads) or none, name lookup and TLS, the frontend's static
    programs, the start-up path."""
    device_facts_report = common.stage_device_facts(stage, device_facts)
    stage_busybox_boot(stage, bb_boot)
    games_staged = games_lib.stage_games(stage, games_in and games_in["libs"], games_in and games_in["mesa"],
                                         mod_trees) if (games_in or mod_trees) else None
    # The text menu never suspends; a frontend says it calls the sleep hook.
    sleep_hook = frontend is None or frontend.get("wifi_sleep_hook") is True
    wireless_report = None
    if wireless:
        wireless_report = wireless_lib.stage_wireless(
            stage, wireless, mod_trees, wifi_tools, firmware, wifi_pins["ca_bundle"], sleep_hook,
            "Host-checked only. Nothing loads at boot; ppwifi loads the running kernel's modules when asked.", repo_root)
        wireless_report["tool_checks"] = {f"/{wireless_lib.WIFI_TOOLS_DIR}/{n}": t["report"]
                                          for n, t in wifi_tools.items()}
        wireless_report["module_parameters"] = wifi_parameters
    bt_report = bt_lib.stage_bluetooth(stage, bt_in, wireless["record"], mod_trees) if bt_in else None
    netapps_report = netapps_lib.stage_netapps(stage, netapps, mod_trees) if netapps else None
    # Bluetooth audio's files; a library the Ports set has too (the same bytes) is the Ports stage's.
    bt_audio_report = btaudio_lib.stage(stage, bt_audio, mod_trees) if bt_audio else None
    # The device's gamepad for SDL (ports_lib.GAMEPAD_DB), where the Ports' SDL is.
    gamepad = ports_lib.gamepad_line(device_facts["data"]["data"]["input"], device_facts["source"]) if ports else None
    ports_staged = ports_lib.stage_ports(stage, ports, applets, bool(wireless), ports_shared, gamepad) if ports else None
    copyrights_report = licences_lib.stage_debian_copyrights(stage, debian_copyrights) if debian_copyrights else None
    games_report = common.stage_games_setup(stage, pins, repo_root, games_readme, game_dirs, layout)
    boot_control_report = common.stage_boot_control(stage, pins, repo_root)
    update_report = common.stage_update_tool(stage, pins, repo_root)
    release_report = release_lib.stage(stage, release, warnings)
    # glibc looks names up by its built-in modules (glibc 2.41), but reads /etc/nsswitch.conf and /etc/hosts: written
    # when a program on the root looks names up (common.stage_name_lookup).
    root = common.StageRoot(stage)
    name_lookup_report = common.stage_name_lookup(
        stage, common.name_lookup_users({p: root.read(p) for p in root.files() if root.read(p)[:4] == b"\x7fELF"}))
    if games_in:
        libraries_report = games_lib.check_games_root(
            stage, frontend, ((bt_lib.BT_PROGRAMS + (bt_lib.BT_AGENT_PATH,)) if bt_in else ())
            + (btaudio_lib.programs(bt_audio) if bt_audio else ()),
            ports=ports_lib.LOAD_RULES if ports else None)
        warnings += libraries_report["warnings"]
        root = common.StageRoot(stage)
        elf_report = {p: sha256_bytes(root.read(p)) for p in root.files() if root.read(p)[:4] == b"\x7fELF"}
    else:
        libraries_report = None
        elf_report = games_lib.check_no_libraries(stage)
    network_report, network_problems = common.check_network_root(common.StageRoot(stage))
    if network_problems:
        raise BuildError("name lookup or TLS roots: " + "; ".join(network_problems))
    network_report["files_sha256"] = name_lookup_report
    frontend_static_report = check_frontend_static(stage, frontend_static, kernels, pins_file)
    startup_report = games_lib.check_startup_scripts(stage, frontend, {games_lib.BUSYBOX_FULL_PATH: applets,
                                                                       games_lib.BUSYBOX_BOOT_PATH:
                                                                           bb_boot["report"]["applets"]})
    return locals()


def make_ext4(*, config_file, layout, mke2fs, p2_path, stage, warnings, **_):
    """The root's ext4 file system (common.build_ext4: the layout's p2_fs_sectors at the start of SYSTEM-A,
    common.ROOT_INODES, labelled common.ROOT_LABEL), with the root's room checked before and after: a root that does
    not fit is refused, one more than games.ROOT_FULL_WARN_PERCENT full is a warning."""
    room = games_lib.check_root_room(stage, layout.p2_fs_sectors, common.ROOT_INODES)
    try:
        ext4_info = common.build_ext4(p2_path, stage, config_file, mke2fs, sectors=layout.p2_fs_sectors,
                                      inodes=common.ROOT_INODES, inode_size=common.ROOT_INODE_SIZE)
    except subprocess.CalledProcessError as exc:
        raise BuildError(f"mke2fs failed ({exc.returncode}) on a root estimated at {room['blocks_needed_estimate']} "
                         f"of {room['blocks_total']} blocks and {room['inodes_needed']} inodes")
    room["after_mke2fs"] = games_lib.ext4_room(p2_path)
    full = games_lib.root_full_warning(room["after_mke2fs"])
    if full:
        warnings.append(full)
    return locals()


def manifest_part(*, applets, bb, bb_boot, boot_control_report, bt_audio_report, bt_report, code, copyrights_report, device_facts_report,
                  device_hashes, elf, elf_report,
                  ext4_info, frontend, frontend_dir, frontend_files, frontend_overlay, frontend_static_report, games_in,
                  games_pins, games_report, games_staged, libraries_report, libs_dir, mesa_dir, mformat, mke2fs,
                  mod_trees, netapps_report, network_report, overlay_hashes, pins, pins_file, ports, ports_pins, ports_staged,
                  ports_build_dir, ports_extra_dir, ports_libs_dir, release_report, replaced, room, startup_report,
                  system, update_report, version, warnings, wireless_report, built_from=None, **_):
    """The root's part of the image manifest: the frontend, the games root, Ports, the GAMES skeleton, the root's files
    and checks, BusyBox, the start-up path, name lookup and TLS, ext4, the inputs and tools, and the commits the build
    came from (built_from: tools/build_image.py's; not in the image, which stays a function of its inputs)."""
    return {
        "frontend": frontend and {
            "name": frontend["name"],
            "release": frontend.get("release"),
            "source": frontend.get("source"),
            "licence": frontend.get("licence"),
            "folder_sha256": folder_sha256(frontend_dir),
            "files_sha256": frontend_files,
            "overlay_sha256": {rel: common.sha256_file(os.path.join(frontend_overlay, rel))
                               for rel, _m in common.overlay_files(frontend_overlay)},
            "cores_left_out": frontend.get("cores_left_out"),
            "noncommercial": frontend.get("noncommercial"),
        },
        "games": games_in and {
            "libs": {"dir": libs_dir or games_pins["libs"]["default_dir"], "manifest": games_in["libs"]["manifest"],
                     "manifest_sha256": games_in["libs"]["manifest_sha256"]},
            "glvnd": games_in["libs"].get("glvnd"),
            "mesa": {"dir": mesa_dir or games_pins["mesa"]["default_dir"], "manifest": games_in["mesa"]["manifest"],
                     "manifest_sha256": games_in["mesa"]["manifest_sha256"]},
            "staged": games_staged,
        },
        "ports": ports and {
            "trees": {s: {"dir": {"libs": ports_libs_dir, "build": ports_build_dir, "extra": ports_extra_dir}[s]
                          or ports_pins[s]["default_dir"],
                          "manifest": ports[s]["manifest"], "manifest_sha256": ports[s]["manifest_sha256"]}
                      for s in ("libs", "build", "extra") if s in ports},
            "modules": {u: t["sets"].get("ports") for u, t in sorted(mod_trees.items())},
            "load_command": "/bin/busybox modprobe <loop|squashfs>, by the menu before the first port",
            "staged": ports_staged,
        },
        "games_setup": games_report,
        "boot_control": boot_control_report,
        "release": release_report,
        "update": update_report,
        "root": {
            "system_sha256": {rel: common.sha256_file(os.path.join(system, rel))
                              for rel, _m in common.overlay_files(system)},
            "device_overlay_sha256": overlay_hashes,
            "device_overlay_replaces": replaced,
            "device_facts": device_facts_report,
            "elf_files": elf_report,
            "module_files_staged": games_staged if games_in is None else None,
            "libraries": libraries_report or "none",
            "frontend_static": frontend_static_report,
            "wireless": wireless_report or "none",
            "bluetooth": bt_report or "none",
            "bt_audio": bt_audio_report or "none",
            "netapps": netapps_report or "none",
            "debian_copyrights": copyrights_report or "none",
            "module_trees": {u: {k: t[k] for k in ("build", "uname_r", "vermagic", "archive", "archive_sha256", "load",
                                                     "sets", "kernels", "report", "dep_text")}
                             for u, t in sorted(mod_trees.items())} or None,
            "modules_before_first_frame": [],
            "modules_load": ("/bin/busybox modprobe by the menu after its first frame (its GPU, sound and memory "
                             "sets), before the first port (loop, squashfs), and by ppts at Tailscale's first start "
                             "(tun); ppwifi's and ppbt's insmod; none at boot "
                             "(/etc/paperplane-modules empty)") if mod_trees else None,
            "room": room,
        },
        "busybox": {
            "url": bb["url"],
            "deb_sha256": bb["deb_sha256"],
            "binary_sha256": bb["binary_sha256"],
            "version": version,
            "elf": elf,
            "applet_count": len(applets),
            "applets_checked": list(common.REQUIRED_APPLETS + EXTRA_APPLETS),
        },
        "busybox_boot": bb_boot["report"],
        "startup_path": startup_report,
        "name_lookup_and_tls": network_report,
        "ext4": ext4_info,
        # The device's part and the chip-wide part (the boot module's load_pins).
        "inputs": {"manifest": [pins_file, pins[common.CHIP_KEY]], "device_files_sha256": device_hashes,
                   "code_sha256": code},
        "tools": {"mke2fs": common.tool_version([mke2fs, "-V"]), "mtools": common.tool_version([mformat, "--version"]),
                  "python": sys.version.split()[0]},
        "warnings": warnings,
        "built_from": built_from,
        "reproducibility": "Timestamps, UUID, hash seed, volume serial and disk signature are fixed. "
                           "tests/test_diag_image.py and tests/test_h700_image.py build twice and compare.",
    }


def summary_lines(manifest: dict) -> list:
    """The root's lines of the build's summary (tools/build_image.py prints them after the image's)."""
    lines = []
    gm = manifest.get("games")
    if gm:
        staged = gm["staged"]
        lib_bytes = sum(f["bytes"] for f in staged["files"].values() if f["from"] in ("libs", "mesa"))
        lines.append(f"Games:    {len(staged['files'])} files, {len(staged['links'])} links ({lib_bytes} bytes of "
                     "libraries and Mesa)")
    for uname, tree in (manifest["root"]["module_trees"] or {}).items():
        lines.append(f"Modules:  /lib/modules/{uname}: {', '.join(sorted(tree['sets']))}")
    pt = manifest.get("ports")
    if pt:
        lines.append(f"Ports:    {len(pt['staged']['files'])} files, {len(pt['staged']['links'])} links "
                     f"({pt['staged']['bytes']} bytes): bash, Python, SDL2; loop and squashfs loaded by the menu")
    wl = manifest["root"]["wireless"]
    if isinstance(wl, dict):
        lines.append(f"Wi-Fi:    {wl['chip']} on {wl['host']}; modules for {', '.join(wl['modules'])}; "
                     f"{len(wl['firmware'])} firmware files; sleep hook "
                     f"{'on' if wl['sleep_hook'] else 'off (ppwifi refuses on)'}")
    na = manifest["root"].get("netapps")
    if isinstance(na, dict):
        lines.append(f"Network:  {', '.join(sorted(na['binaries']))} "
                     f"({sum(b['bytes'] for b in na['binaries'].values())} bytes); tun for "
                     f"{', '.join(u for u, s in na['modules'].items() if s) or 'no kernel'}")
    rel = manifest["release"]
    lines.append(f"Version:  {rel['version']} (sequence {rel['sequence']}"
                 f"{', development' if rel['development'] else ''}); update keys: "
                 f"{', '.join(rel['update_keys']['trusted']) or 'none'}")
    bbb = manifest["busybox_boot"]
    lines.append(f"Start-up: /bin/busybox-boot {bbb['sha256'][:12]} ({bbb['variant']}, {bbb['bytes']} bytes)")
    src = manifest.get("built_from") or {}
    said = [f"{who} {c['commit'][:12]}{'' if c['clean'] else '-dirty'}{' (' + c['branch'] + ')' if c['branch'] else ''}"
            for who, c in (("PaperPlane", src.get("paperplane")), ("frontend", src.get("frontend"))) if c]
    if said:
        lines.append(f"Commits:  {', '.join(said)}")
    rm = manifest["root"]["room"]
    lines.append(f"Root:     about {rm['blocks_needed_estimate']} of {rm['blocks_total']} blocks, {rm['inodes_needed']} "
                 f"of {rm['inodes_free_for_files']} inodes; free after mke2fs {rm['after_mke2fs']['free_blocks']} "
                 f"blocks, {rm['after_mke2fs']['free_inodes']} inodes")
    return lines
