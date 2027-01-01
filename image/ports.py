"""The Ports userland on a games root (PortMaster), shared by every family whose frontend asks for Ports.

The H700 and the RK3326 stage the same trees, links and checks, and the menu loads loop and squashfs before the
first port.

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import os
import re

from image import common
from image.games import GAMES_LIB_DIR, PINS, read_json, read_tree, check_tree_against, resolve_on_stage

BuildError = common.BuildError
sha256_bytes = common.sha256_bytes
_inside = common.inside


# ----------------------------------------------------------------- Ports ---
# PortMaster's needs: when the frontend asks for Ports (frontend.json "ports": true) and games are on, the root gets
# the Ports userland. PortMaster itself and every port live on GAMES (Roms/ports), never in the image.
#   - Debian's bash, Python 3.13, pgrep, pkill, taskset, curl, openssl and dbus-run-session with their libraries, and
#     the session bus configuration (--ports-libs DIR);
#   - SDL2, SDL2_image, SDL2_ttf and SDL2_mixer built against PaperPlane's Mesa, and Python's .pyc files
#     (--ports-build DIR);
#   - libraries ports need that no Debian package has in that form (--ports-extra DIR, the manifest's ports.extra);
#   - loop.ko and squashfs.ko in each kernel's module tree, loaded by the menu before the first port, never at boot;
#   - links: /bin/bash, /usr/bin/python3, the SDL libraries in /usr/lib (PortMaster's GUI loads them from there),
#     /roms -> /mnt/games/Roms (ports look in /roms/ports; FAT ignores case), the TLS roots, the BusyBox applets
#     ports call (PORTS_APPLETS), the unversioned names ports open and /usr/lib/libc.so.6 for PortMaster's glibc
#     check (PORTS_LIB_LINKS); /etc/os-release names PaperPlane, which PortMaster shows as the CFW;
#   - /etc/fonts/fonts.conf, which gives fontconfig RetroArch's fonts (PORTS_FONTS_XML).
# Nothing here is opened before the menu's first frame: files on the read-only root cost no boot time.
PORTS_PYTHON = "usr/bin/python3.13"
# pgrep and pkill (Debian's procps; pkill is its link to pgrep): PortMaster's GUI runs pgrep -f and pkill -f at
# start, and its funcs.txt pkill -f; the root's BusyBox has neither. taskset (Debian's util-linux): PortMaster's
# tasksetter, which some ports source, looks for it first. curl (Debian's, with the set's libcurl and OpenSSL):
# ppupdate's downloader for the online update check, run only when the user asks for it. openssl (Debian's):
# BusyBox wget runs its s_client for https, and PICO-8's Splore downloads with wget; wget's own TLS reads no P-384
# certificate. dbus-run-session (Debian's dbus-daemon package): PortMaster's Weston runtime runs some ports under it; it
# starts a session bus of the port's own with the root's dbus-daemon (Bluetooth's), which reads PORTS_DATA_FILES'
# session.conf.
PORTS_PROGRAMS = ("usr/bin/bash", PORTS_PYTHON, "usr/bin/pgrep", "usr/bin/pkill", "usr/bin/taskset", "usr/bin/curl",
                  "usr/bin/openssl", "usr/bin/dbus-run-session")
# The session bus configuration, at dbus-daemon's built-in path for --session. The root has no D-Bus service files, so
# the session bus activates nothing; Bluetooth's system bus has its own configuration (/etc/ppbt/dbus.conf).
PORTS_DATA_FILES = ("usr/share/dbus-1/session.conf",)
PORTS_PYTHON_DIR = "usr/lib/python3.13/"
PORTS_PYTHON_DYNLOAD = PORTS_PYTHON_DIR + "lib-dynload/"
# What the games root's load check (games.check_games_root, its ports) takes from the Ports userland: the programs and
# Python's compiled modules may be dynamic and must load; a compiled module loads into Python.
LOAD_RULES = {"programs": PORTS_PROGRAMS, "dynload": PORTS_PYTHON_DYNLOAD, "python": PORTS_PYTHON}
# Where the Ports trees may put files: the programs, the data files, Python's folder and the library folder.
PORTS_TREE_PREFIXES = (PORTS_PYTHON_DIR, GAMES_LIB_DIR + "/")
PORTS_SDL_LIBS = ("libSDL2-2.0.so.0", "libSDL2_image-2.0.so.0", "libSDL2_ttf-2.0.so.0", "libSDL2_mixer-2.0.so.0")
# The Ports-only library folder (the build tree's; tools/build_ports.sh): the menu puts it first on every port's
# LD_LIBRARY_PATH, and it is not on the loader's default path, so programs started outside a port never load from it.
# It holds libudev-zero's libudev.so.1: libinput (PortMaster's Weston runtime) takes only input devices udev has
# initialized and tagged, and with no udev daemon on the device systemd's libudev.so.1, which bluetoothd uses from the
# library folder, reports none.
PORTS_ONLY_LIB_DIR = GAMES_LIB_DIR + "/ports"
PORTS_ONLY_LIBS = ("libudev.so.1",)
PORTS_ROMS_LINK = ("roms", "/mnt/games/Roms")
PORTS_CERT_LINK = ("usr/lib/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt")
# BusyBox applets PortMaster's scripts and ports call by name (from control.txt, funcs.txt,
# device_info.txt, PortMasterDialog.txt, pm_launch.txt and three port scripts of release 2026.11.17-0700),
# with the usual text and archive tools beside them. Not: init, reboot, poweroff, halt, mkfs and other
# system tools.
PORTS_APPLETS = ("awk", "base64", "bunzip2", "bzcat", "cmp", "cut", "df", "diff", "du", "echo", "env", "expr",
                 "false", "free", "getopt", "gunzip", "gzip", "hexdump", "id", "install", "ln", "losetup", "lsmod",
                 "md5sum", "mktemp", "nproc", "paste", "printf", "ps", "pwd", "readlink", "realpath", "rev", "sed",
                 "seq", "sha1sum", "sha256sum", "sort", "stat", "strings", "tac", "tar", "tee", "test", "time",
                 "true", "uniq", "unxz", "unzip", "usleep", "wc", "which", "whoami", "xargs", "xz", "xzcat", "yes",
                 "zcat")
# libSDL2.so: SoLoud's SDL2 back-end (Apotris's sound) opens SDL with dlopen("libSDL2.so"); without it SoLoud has no
# audio device, and Apotris crashes in SoLoud's stopVoice_internal when it stops its menu music to start a
# game.
PORTS_LIB_LINKS = {GAMES_LIB_DIR + "/libopenal.so": "libopenal.so.1", GAMES_LIB_DIR + "/libEGL.so": "libEGL.so.1",
                   GAMES_LIB_DIR + "/libGLESv2.so": "libGLESv2.so.2",
                   GAMES_LIB_DIR + "/libGLESv1_CM.so": "libGLESv1_CM.so.1",
                   GAMES_LIB_DIR + "/libSDL2.so": "libSDL2-2.0.so.0",
                   "usr/lib/libc.so.6": "aarch64-linux-gnu/libc.so.6"}
PORTS_OS_RELEASE = "NAME=\"PaperPlane\"\nID=paperplane\nPRETTY_NAME=\"PaperPlane\"\n"
# fontconfig's configuration, at Debian's built-in path: without one, libfontconfig.so.1 finds no font at all and a port
# that asks it for one shows no text. RetroArch's own fonts are on every root with games, so none is added; the cache
# goes to /tmp, as the root is read-only.
PORTS_FONTS_CONF = "etc/fonts/fonts.conf"
PORTS_FONTS_DIR = "/frontend/paperplane/assets/pkg"
PORTS_FONTS_XML = ("<?xml version=\"1.0\"?>\n<!DOCTYPE fontconfig SYSTEM \"urn:fontconfig:fonts.dtd\">\n<fontconfig>\n"
                   f"  <dir>{PORTS_FONTS_DIR}</dir>\n  <cachedir>/tmp/fontconfig</cachedir>\n</fontconfig>\n")
# The device's gamepad for SDL: its mapping, one line in SDL's gamecontrollerdb form, made from the device data
# (input.joypad and input.gamepad: gamepad_line). PaperPlane's boot.sh exports SDL_GAMECONTROLLERCONFIG_FILE with this
# path for the frontend (system/lib/paperplane/boot.sh), so every SDL program of a port has it; the custom menu reads
# the line from it for PortMaster's database (its ports.c).
GAMEPAD_DB = "usr/share/paperplane/gamecontrollerdb.txt"
BTN_JOYSTICK = 0x120
SDL_BUTTONS = ("a", "b", "back", "dpdown", "dpleft", "dpright", "dpup", "guide", "leftshoulder", "leftstick",
               "lefttrigger", "rightshoulder", "rightstick", "righttrigger", "start", "x", "y")
SDL_AXES = ("leftx", "lefty", "rightx", "righty")


def sdl_crc16(name: str) -> int:
    """SDL 2.32's SDL_crc16 (CRC-16/ARC) of a device's name, which its evdev GUID carries."""
    crc = 0
    for byte in name.encode():
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def gamepad_line(inp: dict, where: str) -> str:
    """SDL's mapping of the device's gamepad (the device data's input), as SDL 2.32 numbers its evdev buttons (the
    key codes from BTN_JOYSTICK up, ascending, then those below it: src/joystick/linux/SDL_sysjoystick.c ConfigJoystick)
    and axes (the ABS codes ascending), by the buttons' printed labels: the GUID with the name's CRC in it, the crc
    field, platform:Linux (a file's line without it is skipped by SDL). The select, start, X and Y codes must be
    input's select_code, start_code, x_code and y_code."""
    pad = inp.get("gamepad")
    if not isinstance(pad, dict):
        raise BuildError(f"{where}: input.gamepad is missing (the gamepad as SDL sees it)")
    buttons, axes = pad.get("buttons") or {}, pad.get("axes") or {}
    for label, key in (("back", "select_code"), ("start", "start_code"), ("x", "x_code"), ("y", "y_code")):
        if buttons.get(label) != inp.get(key):
            raise BuildError(f"{where}: input.gamepad.buttons.{label} is not input.{key}")
    if set(buttons) - set(SDL_BUTTONS) or set(axes) - set(SDL_AXES) or len(set(buttons.values())) != len(buttons):
        raise BuildError(f"{where}: input.gamepad names a button or axis SDL has no name for, or one code twice")
    codes = sorted(c for c in buttons.values() if c >= BTN_JOYSTICK) + sorted(c for c in buttons.values()
                                                                              if c < BTN_JOYSTICK)
    abs_codes = sorted(axes.values())
    name = inp["joypad"]
    crc = sdl_crc16(name)
    words = [int(pad["bus"], 16), crc, int(pad["vendor"], 16), 0, int(pad["product"], 16), 0, int(pad["version"], 16), 0]
    guid = "".join(f"{w & 0xff:02x}{w >> 8:02x}" for w in words)
    fields = {label: f"b{codes.index(code)}" for label, code in buttons.items()}
    fields.update({label: f"a{abs_codes.index(code)}" for label, code in axes.items()})
    return (f"{guid},{name},crc:{crc:04x}," + "".join(f"{k}:{fields[k]}," for k in sorted(fields)) + "platform:Linux,\n")


def load_ports_pins(pins: dict, where: str = PINS) -> dict:
    """The manifest's ports section: libs and build {manifest, default_dir}, modules {<kernel build>: {path.ko:
    sha256}} (the build's names as games.modules has them)."""
    ports = pins.get("ports")
    if not isinstance(ports, dict) or not all(isinstance(ports.get(k), dict) for k in ("libs", "build", "modules")):
        raise BuildError(f"{where}: ports needs libs, build and modules")
    for key in ("libs", "build") + (("extra",) if "extra" in ports else ()):
        item = ports[key]
        if not (isinstance(item, dict) and _inside(item.get("manifest")) and _inside(item.get("default_dir"))):
            raise BuildError(f"{where}: ports.{key} needs manifest and default_dir inside the repository")
    for build, files in ports["modules"].items():
        if not isinstance(files, dict) or not files or not all(
                _inside(p) and p.endswith(".ko") and re.fullmatch(r"[0-9a-f]{64}", str(s)) for p, s in files.items()):
            raise BuildError(f"{where}: ports.modules.{build}: {{path.ko: sha256}}")
    return ports


def load_ports_tree(tree_dir: str, rel: str, what: str) -> dict:
    """One Ports tree checked whole against its manifest: the libs manifest's packages' files (as
    load_games_libs reads them) or the build manifest's install.files and install.links. Every path must be
    a Ports program, a Ports data file or inside PORTS_TREE_PREFIXES; modes at most 0755. Returns {files, manifest,
    manifest_sha256, dir}."""
    record, digest = read_json(rel, what)
    files, links, modes = {}, {}, {}
    if "packages" in record:
        for package in record.get("packages") or []:
            for item in package.get("files") or []:
                path = item.get("path")
                if not _inside(path):
                    raise BuildError(f"{what}: {rel}: {package.get('name')}: a file without a usable path")
                if "link" in item:
                    links[path] = item["link"]
                else:
                    files[path] = (item["size"], item["sha256"])
                    modes[path] = int(item.get("mode", "0o644"), 8)
        for item in record.get("added_links") or []:
            links[item["path"]] = item["target"]
    else:
        install = record.get("install") or {}
        for item in install.get("files") or []:
            files[item["path"]] = (item["size"], item["sha256"])
            modes[item["path"]] = int(item.get("mode", "0o644"), 8)
        links = {i["path"]: i["target"] for i in install.get("links") or []}
    if not files:
        raise BuildError(f"{what}: {rel} pins no files")
    tree = read_tree(tree_dir, what)
    check_tree_against(tree, files, links, what, rel)
    for path, mode in modes.items():
        if mode & ~0o755:
            raise BuildError(f"{what}: {rel}: {path} has mode {oct(mode)}")
    out = {p: ({"link": t["link"]} if "link" in t else {"data": t["data"], "mode": modes[p]}) for p, t in tree.items()}
    for path in out:
        if not (path in PORTS_PROGRAMS or path in PORTS_DATA_FILES or path.startswith(PORTS_TREE_PREFIXES)):
            raise BuildError(f"{what}: {path} is outside the Ports paths "
                             f"{PORTS_PROGRAMS + PORTS_DATA_FILES + PORTS_TREE_PREFIXES}")
    return {"files": out, "manifest": rel, "manifest_sha256": digest, "dir": tree_dir}


def load_ports(libs_dir, build_dir, ports_pins: dict, extra_dir=None, where: str = PINS, repo_root: str = None) -> dict:
    """The Ports trees (default: the pins' default_dir), each checked against its manifest; no path in two. The third,
    extra (the libraries built by tools/build_portlibs.sh), when the pins name it."""
    libs = load_ports_tree(libs_dir or os.path.join(repo_root or common.REPO_ROOT, ports_pins["libs"]["default_dir"]),
                           ports_pins["libs"]["manifest"], "ports libs")
    built = load_ports_tree(build_dir or os.path.join(repo_root or common.REPO_ROOT, ports_pins["build"]["default_dir"]),
                            ports_pins["build"]["manifest"], "ports build")
    out = {"libs": libs, "build": built}
    if "extra" in ports_pins:
        out["extra"] = load_ports_tree(extra_dir or os.path.join(repo_root or common.REPO_ROOT, ports_pins["extra"]["default_dir"]),
                                       ports_pins["extra"]["manifest"], "ports extra")
    elif extra_dir:
        raise BuildError(f"--ports-extra: {where} names no ports.extra")
    names = sorted(out)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            both = sorted(set(out[a]["files"]) & set(out[b]["files"]))
            if both:
                raise BuildError(f"ports: {', '.join(both[:5])} come from both the {a} and the {b} tree")
    for lib in PORTS_SDL_LIBS:
        if f"{GAMES_LIB_DIR}/{lib}" not in built["files"]:
            raise BuildError(f"ports build: {GAMES_LIB_DIR}/{lib} is missing ({ports_pins['build']['manifest']})")
    for lib in PORTS_ONLY_LIBS:
        if f"{PORTS_ONLY_LIB_DIR}/{lib}" not in built["files"]:
            raise BuildError(f"ports build: {PORTS_ONLY_LIB_DIR}/{lib} is missing ({ports_pins['build']['manifest']})")
    for prog in PORTS_PROGRAMS:
        if prog not in libs["files"]:
            raise BuildError(f"ports libs: {prog} is missing ({ports_pins['libs']['manifest']})")
    return out


def ports_links(applets: list, stage: str, wireless_on: bool) -> dict:
    """{root path: link target} the Ports stage adds (see the section's comment)."""
    links = {"bin/bash": "/usr/bin/bash", "usr/bin/python3": "python3.13", PORTS_ROMS_LINK[0]: PORTS_ROMS_LINK[1]}
    for lib in PORTS_SDL_LIBS:
        links[f"usr/lib/{lib}"] = f"aarch64-linux-gnu/{lib}"
    if wireless_on:
        links[PORTS_CERT_LINK[0]] = PORTS_CERT_LINK[1]
    links.update(PORTS_LIB_LINKS)
    for name in PORTS_APPLETS:
        if name in applets and not os.path.lexists(os.path.join(stage, "bin", name)):
            links[f"usr/bin/{name}"] = "/bin/busybox"
    return links


def stage_ports(stage: str, ports: dict, applets: list, wireless_on: bool, shared=(), gamepad: str = None) -> dict:
    """Writes both Ports trees, the links, /etc/os-release, fontconfig's configuration and the device's gamepad mapping
    (gamepad: gamepad_line's, at GAMEPAD_DB) onto the staged root (after the games files and
    Bluetooth). Refused: anything already at one of these paths, but the libs' paths in shared (load_inputs: the same
    files in Bluetooth's set, staged by it), which must hold the same bytes or link. Returns the report."""
    wanted, report = {}, {"files": {}, "links": {}, "shared_with_bluetooth": []}
    for source in [k for k in ("libs", "build", "extra") if k in ports]:
        for rel, item in ports[source]["files"].items():
            if source == "libs" and rel in shared:
                target = os.path.join(stage, *rel.split("/"))
                if "link" in item:
                    same = os.path.islink(target) and os.readlink(target) == item["link"]
                elif os.path.isfile(target) and not os.path.islink(target):
                    with open(target, "rb") as fh:
                        same = fh.read() == item["data"] and (os.stat(target).st_mode & 0o7777) == item["mode"]
                else:
                    same = False
                if not same:
                    raise BuildError(f"/{rel}: Bluetooth's copy on the root is not the Ports libs' file")
                report["shared_with_bluetooth"].append("/" + rel)
                continue
            wanted[rel] = (source, item)
    for rel, target in ports_links(applets, stage, wireless_on).items():
        wanted[rel] = ("links", {"link": target})
    wanted["etc/os-release"] = ("os-release", {"data": PORTS_OS_RELEASE.encode(), "mode": 0o644})
    wanted[PORTS_FONTS_CONF] = ("fonts", {"data": PORTS_FONTS_XML.encode(), "mode": 0o644})
    if gamepad:
        wanted[GAMEPAD_DB] = ("gamepad", {"data": gamepad.encode(), "mode": 0o644})
    for rel, (source, item) in sorted(wanted.items()):
        target = os.path.join(stage, *rel.split("/"))
        if os.path.lexists(target):
            raise BuildError(f"/{rel} is on the root before the Ports files: only the builder writes it")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if "link" in item:
            os.symlink(item["link"], target)
            report["links"]["/" + rel] = {"target": item["link"], "from": source}
            continue
        with open(target, "wb") as fh:
            fh.write(item["data"])
        os.chmod(target, item["mode"])
        report["files"]["/" + rel] = {"sha256": sha256_bytes(item["data"]), "bytes": len(item["data"]),
                                      "mode": oct(item["mode"]), "from": source}
    if resolve_on_stage(stage, "/bin/bash") != "usr/bin/bash" or \
            resolve_on_stage(stage, "/usr/bin/python3") != PORTS_PYTHON:
        raise BuildError("ports: /bin/bash or /usr/bin/python3 does not lead to its program")
    for rel in PORTS_LIB_LINKS:
        final = resolve_on_stage(stage, "/" + rel)
        if final is None or not os.path.isfile(os.path.join(stage, *final.split("/"))):
            raise BuildError(f"ports: /{rel} leads to no file on the root")
    report["bytes"] = sum(f["bytes"] for f in report["files"].values())
    return report
