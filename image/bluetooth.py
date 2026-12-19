"""Bluetooth on a PaperPlane root: BlueZ, D-Bus, ppbt-agent, the firmware and /etc/ppbt/device.conf.

Staged by image/root.py when the boot module turns Bluetooth on (bluetooth_on), from the bluetooth block of the
device data's wireless section (load_record). Without /etc/ppbt/device.conf, system/'s ppbt says unavailable and
does nothing. Nothing loads at boot.

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import os
import re

from image import common
from image.games import GAMES_LIB_DIR, MODULES_ROOT, check_tree_against, read_json, read_tree
from image.wireless import RELEASE_NAME

BuildError = common.BuildError
inside = common.inside
sha256_bytes = common.sha256_bytes

BT_KEYS = {"chip", "uart", "host_shared", "enable", "device_wake", "radio_module", "modules", "firmware_files"}
BT_PROGRAMS = ("usr/libexec/bluetooth/bluetoothd", "usr/bin/dbus-daemon")
BT_AGENT_PATH = "usr/sbin/ppbt-agent"
BT_DEVICE_CONF = "etc/ppbt/device.conf"
BT_STORE_LINK = "var/lib/bluetooth"
BT_STORE_TARGET = "/run/ppbt/lib"
GPIO_CHIP = re.compile(r"[0-9a-f]{1,8}\.pinctrl")


def load_record(wireless: dict, firmware_manifest: str) -> dict:
    """The wireless section's bluetooth block, checked: every value that reaches /etc/ppbt/device.conf (a shell file ppbt
    sources) matches a strict pattern. Returns {record, modules, firmware_files, where}."""
    where = wireless["where"]
    bt = wireless["record"].get("bluetooth")

    def bad(why):
        raise BuildError(f"{where}: bluetooth: {why}")

    if not isinstance(bt, dict):
        bad("this device's record has no Bluetooth block (bluetooth is false)")
    if set(bt) - BT_KEYS:
        bad(f"unknown keys {sorted(set(bt) - BT_KEYS)}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", str(bt.get("chip", ""))):
        bad("chip must be a plain name")
    if not re.fullmatch(r"[0-9a-f]{1,8}\.serial", str(bt.get("uart", ""))):
        bad("uart must be the UART's platform device, like 5000400.serial")
    if bt.get("host_shared") is not True:
        bad("host_shared must be true: this builder knows only a chip whose Wi-Fi host powers it")
    enable = bt.get("enable")
    if not (isinstance(enable, dict) and set(enable) == {"chip", "offset", "pin", "low_ms"} and
            GPIO_CHIP.fullmatch(str(enable["chip"])) and isinstance(enable["offset"], int) and
            0 <= enable["offset"] < 1024 and re.fullmatch(r"P[A-Z][0-9]{1,2}", str(enable["pin"])) and
            isinstance(enable["low_ms"], int) and 0 < enable["low_ms"] <= 5000):
        bad("enable: {chip (like 300b000.pinctrl), offset (its line), pin (like PG19), low_ms (1-5000)}")
    wake = bt.get("device_wake")
    if not (isinstance(wake, dict) and set(wake) == {"chip", "offset", "pin"} and GPIO_CHIP.fullmatch(str(wake["chip"])) and
            isinstance(wake["offset"], int) and 0 <= wake["offset"] < 1024 and
            re.fullmatch(r"P[A-Z][0-9]{1,2}", str(wake["pin"]))):
        bad("device_wake: {chip (like 300b000.pinctrl), offset (its line), pin (like PG17)}")
    for key, pin in (("enable", enable), ("device_wake", wake)):
        bank, line = ord(pin["pin"][1]) - ord("A"), int(pin["pin"][2:])
        if bank * 32 + line != pin["offset"]:
            bad(f"{key}: {pin['pin']} is line {bank * 32 + line} of the pin controller, not {pin['offset']}")
    modules = bt.get("modules")
    if not isinstance(modules, list) or not modules:
        bad("modules must list the modules in load order")
    names = [m.get("name", "") if isinstance(m, dict) else "" for m in modules]
    if len(set(names)) != len(names):
        bad("modules must list each module once")
    for m in modules:
        if not isinstance(m, dict) or set(m) != {"name", "path"} or \
                not common.MODULE_NAME.fullmatch(m.get("name", "")) or not common.MODULE_PATH.fullmatch(m.get("path", "")) \
                or ".." in m["path"] or os.path.basename(m["path"])[:-3].replace("-", "_") != m["name"]:
            bad(f"bad module entry {m!r}: name and path (kernel/...ko)")
    if bt.get("radio_module") not in names:
        bad("radio_module must be one of its modules (the one whose load starts the chip)")
    wifi_names = {m["name"] for m in wireless["record"]["modules"]}
    if wifi_names & set(names):
        bad(f"{sorted(wifi_names & set(names))} are Wi-Fi's modules too")
    files = bt.get("firmware_files")
    if not isinstance(files, list) or not files or not all(isinstance(f, str) and f for f in files) or \
            len(set(files)) != len(files):
        bad(f"firmware_files must list names from {firmware_manifest}, once each")
    return {"record": bt, "modules": modules, "firmware_files": files, "where": where,
            "origin": wireless["bt_origin"]}


def load_pins(pins: dict, pins_file: str) -> dict:
    """The manifest's bluetooth section: libs {manifest, default_dir}, agent {path, sha256, bytes, source, build},
    modules {<games.modules build>: {path: sha256}}."""
    item = pins.get("bluetooth")
    if not isinstance(item, dict):
        raise BuildError(f"{pins_file}: no bluetooth section: this device's images have no Bluetooth yet")
    libs, agent, modules = item.get("libs"), item.get("agent"), item.get("modules")
    if not (isinstance(libs, dict) and inside(libs.get("manifest")) and inside(libs.get("default_dir"))):
        raise BuildError(f"{pins_file}: bluetooth.libs needs manifest and default_dir inside the repository")
    if not (isinstance(agent, dict) and inside(agent.get("path")) and re.fullmatch(r"[0-9a-f]{64}", str(agent.get("sha256")))
            and isinstance(agent.get("bytes"), int)):
        raise BuildError(f"{pins_file}: bluetooth.agent needs path, sha256 and bytes")
    if not isinstance(modules, dict):
        raise BuildError(f"{pins_file}: bluetooth.modules must be {{build: {{path.ko: sha256}}}}")
    for build, files in modules.items():
        if build == "comment":
            continue
        if not isinstance(files, dict) or not files or not all(
                inside(p) and p.endswith(".ko") and re.fullmatch(r"[0-9a-f]{64}", str(s)) for p, s in files.items()):
            raise BuildError(f"{pins_file}: bluetooth.modules.{build} must be {{path.ko: sha256}}")
    return {"libs": libs, "agent": agent, "modules": {b: f for b, f in modules.items() if b != "comment"}}


def load_libs(bt_pins: dict, repo_root: str) -> dict:
    """BlueZ and D-Bus (bluetooth.libs.default_dir) checked whole against their manifest, as load_games_libs checks
    the games set: every file's size, hash and mode, every link, nothing missing or extra; libraries only in the
    library folder, programs only at BT_PROGRAMS."""
    rel = bt_pins["libs"]["manifest"]
    record, digest = read_json(rel, "bluetooth libs")
    files, links, modes = {}, {}, {}
    for package in record.get("packages") or []:
        for item in package.get("files") or []:
            path = item.get("path")
            if not inside(path):
                raise BuildError(f"bluetooth libs: {rel}: {package.get('name')}: a file without a usable path")
            if "link" in item:
                links[path] = item["link"]
            else:
                files[path] = (item["size"], item["sha256"])
                modes[path] = int(item.get("mode", "0o644"), 8)
    for item in record.get("added_links") or []:
        links[item["path"]] = item["target"]
    if not files:
        raise BuildError(f"bluetooth libs: {rel} pins no files")
    tree_dir = os.path.join(repo_root, bt_pins["libs"]["default_dir"])
    tree = read_tree(tree_dir, "bluetooth libs")
    check_tree_against(tree, files, links, "bluetooth libs", rel)
    for path, mode in modes.items():
        if mode & ~0o755:
            raise BuildError(f"bluetooth libs: {rel}: {path} has mode {oct(mode)}")
    out = {p: ({"link": t["link"]} if "link" in t else {"data": t["data"], "mode": modes[p]}) for p, t in tree.items()}
    for path in out:
        if not (path.startswith(GAMES_LIB_DIR + "/") or path in BT_PROGRAMS):
            raise BuildError(f"bluetooth libs: {path} is outside {GAMES_LIB_DIR} and {', '.join(BT_PROGRAMS)}")
    for path in BT_PROGRAMS:
        if path not in out or "link" in out[path]:
            raise BuildError(f"bluetooth libs: {rel} has no program {path}")
    return {"files": out, "manifest": rel, "manifest_sha256": digest, "dir": tree_dir}


def read_agent(bt_pins: dict, repo_root: str, pins_file: str) -> dict:
    """ppbt-agent as built (tools/build_ppbt_agent.sh), read as data: its hash and size are the pin."""
    pin = bt_pins["agent"]
    path = os.path.join(repo_root, pin["path"])
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise BuildError(f"bluetooth: cannot read {pin['path']} ({pin.get('build', 'tools/build_ppbt_agent.sh')}): {exc}")
    if sha256_bytes(data) != pin["sha256"] or len(data) != pin["bytes"]:
        raise BuildError(f"bluetooth: {pin['path']} is {sha256_bytes(data)[:12]} ({len(data)} bytes), pinned "
                         f"{pin['sha256'][:12]} ({pin['bytes']} bytes, {pins_file} bluetooth.agent)")
    return {"data": data, "path": pin["path"], "sha256": pin["sha256"], "bytes": len(data)}


def device_conf(wifi_record: dict, bt: dict, trees: dict) -> str:
    """The shell file ppbt sources (system/lib/paperplane/ppbt load_device): the module list chosen by the
    running kernel's release (read from /proc without a fork), as ppwifi's device.conf does; a release without a
    Bluetooth set leaves PPBT_MODULES empty (ppbt: unavailable). Only values load_record checked reach it."""
    rec, mods = bt["record"], bt["modules"]
    lines = [
        f"# Written by tools/build_image.py from {bt['origin']}. ppbt sources it.",
        f"PPBT_CHIP={rec['chip']}",
        f"PPBT_UART={rec['uart']}",
        "# The Wi-Fi host (the wireless section's host): it powers the chip, Bluetooth too. ppbt binds it while Bluetooth is on.",
        f"PPBT_HOST={wifi_record['host']}",
        "PPBT_HOST_MATCH=v{}d{}".format(*wifi_record["sdio_id"].upper().split(":")),
        "# BT_EN: held low before the radio module's load.",
        f"PPBT_ENABLE_CHIP={rec['enable']['chip']}",
        f"PPBT_ENABLE_OFFSET={rec['enable']['offset']}",
        f"PPBT_ENABLE_LOW_MS={rec['enable']['low_ms']}",
        "# Device-wake: with BT_EN, left undriven after the radio module's unload.",
        f"PPBT_WAKE_CHIP={rec['device_wake']['chip']}",
        f"PPBT_WAKE_OFFSET={rec['device_wake']['offset']}",
        f"PPBT_RADIO_MODULE={rec['radio_module']}",
        "PPBT_RELEASE=",
        'read -r PPBT_RELEASE _ 2>/dev/null <"${PROC:-/proc}/sys/kernel/osrelease" || :',
        "case $PPBT_RELEASE in",
    ]
    for uname in sorted(trees):
        if "bt" not in trees[uname]["sets"]:
            continue
        if not RELEASE_NAME.fullmatch(uname):
            raise BuildError(f"device.conf: kernel release {uname!r} is not plain characters")
        order = trees[uname]["sets"]["bt"]["order"]
        lines += [f"    {uname})",
                  "        PPBT_MODULES=\"" + " ".join(m["name"] for m in mods) + "\"",
                  "        PPBT_MODULE_FILES=\"" + " ".join(f"/{MODULES_ROOT}/{uname}/{p}" for p in order) + "\"",
                  "        ;;"]
    lines += ["    *)", "        PPBT_RELEASE=", "        PPBT_MODULES=", "        PPBT_MODULE_FILES=", "        ;;", "esac",
              "# insmod's parameters for each module: none (every module has its line, so nothing from the environment",
              "# can stand in for one)."]
    lines += [f"PPBT_PARAMS_{m['name']}=\"\"" for m in mods]
    return "\n".join(lines) + "\n"


def owned_paths(bt_in: dict) -> tuple:
    return (tuple(sorted(bt_in["libs"]["files"])) + (BT_AGENT_PATH, BT_DEVICE_CONF, BT_STORE_LINK)
            + tuple(sorted(bt_in["firmware"]["files"])))


def stage_bluetooth(stage: str, bt_in: dict, wifi_record: dict, trees: dict) -> dict:
    """Writes Bluetooth's files (its modules are staged with stage_games): BlueZ and D-Bus with their pinned modes,
    ppbt-agent (0755), the firmware and licence (0644), device.conf and the storage link. Refused:
    any of these paths already on the root. Returns the report."""
    for rel in owned_paths(bt_in):
        if os.path.lexists(os.path.join(stage, *rel.split("/"))):
            raise BuildError(f"/{rel} is on the root before the Bluetooth files: only the builder writes it")
    report = {"record": bt_in["bt"]["where"] + " bluetooth", "chip": bt_in["bt"]["record"]["chip"], "files": {},
              "links": {}, "firmware": {}, "modules": {u: t["sets"]["bt"]["order"] for u, t in sorted(trees.items())
                                                        if "bt" in t["sets"]},
              "kernels_without_bluetooth": sorted(u for u, t in trees.items() if "bt" not in t["sets"])}

    def write(rel, data, mode, source):
        target = os.path.join(stage, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(data)
        os.chmod(target, mode)
        report["files"]["/" + rel] = {"sha256": sha256_bytes(data), "bytes": len(data), "mode": oct(mode), "from": source}

    for rel, item in sorted(bt_in["libs"]["files"].items()):
        if "link" in item:
            target = os.path.join(stage, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.symlink(item["link"], target)
            report["links"]["/" + rel] = item["link"]
        else:
            write(rel, item["data"], item["mode"], bt_in["libs"]["manifest"])
    write(BT_AGENT_PATH, bt_in["agent"]["data"], 0o755, bt_in["agent"]["path"])
    for rel, item in sorted(bt_in["firmware"]["files"].items()):
        write(rel, item["data"], 0o644, item["source"])
        report["firmware"]["/" + rel] = {"name": item["name"], "why": item["why"]}
    conf = device_conf(wifi_record, bt_in["bt"], trees).encode()
    write(BT_DEVICE_CONF, conf, 0o644, "builder (bluetooth.device_conf)")
    link = os.path.join(stage, *BT_STORE_LINK.split("/"))
    os.makedirs(os.path.dirname(link), exist_ok=True)
    os.symlink(BT_STORE_TARGET, link)
    report["links"]["/" + BT_STORE_LINK] = BT_STORE_TARGET
    report["load_at_boot"] = False
    report["status"] = ("Host-checked only. Nothing loads or runs at boot; ppbt loads the running kernel's set and "
                        "starts dbus-daemon, bluetoothd and ppbt-agent when asked.")
    return report

