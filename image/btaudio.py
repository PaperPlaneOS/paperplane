"""Bluetooth audio on a PaperPlane root: BlueALSA, the relay ppbt-audio, their libraries and snd-aloop.

Staged by image/root.py in every image with Bluetooth and the games set (on the H700: every model with the RTL8821CS;
chip-wide): bluealsad and BlueALSA's ALSA PCM plugin with its licence (packages/bluez-alsa), the relay ppbt-audio
(packages/ppbt-audio), the libraries they need beyond the Bluetooth and games sets (the pins' bt_audio.libs) and the
kernel's loopback sound card module (bt_audio.modules, staged with the module trees). Nothing loads or runs at boot:
ppbt starts BlueALSA's service while Bluetooth is on and an audio device is paired, and loads snd-aloop and starts the
relay when an audio device's stream appears.

A test kit with "bt_audio_test": true adds its measurement (system/'s lib/paperplane/btaudiolog, which runs only on a
test boot, with its hooks in ppbt and the boot record) and bluealsactl, which that script reads the stream with.

Not a script. Host only; standard library and this package.
"""

from __future__ import annotations

import os
import re

from image import common
from image.games import GAMES_LIB_DIR, check_tree_against, read_json, read_tree

BuildError = common.BuildError
inside = common.inside
sha256_bytes = common.sha256_bytes

KIT_KEY = "bt_audio_test"
PINS_KEY = "bt_audio"
# The programs and their places on the root (the pins' bt_audio.binaries name these, and only these).
BINARIES = {
    "bluealsad": "usr/bin/bluealsad",
    "bluealsactl": "usr/bin/bluealsactl",
    "pcm_plugin": GAMES_LIB_DIR + "/alsa-lib/libasound_module_pcm_bluealsa.so",
    "ppbt-audio": "usr/sbin/ppbt-audio",
    "licence": "usr/share/doc/bluez-alsa/LICENSE",
}
# Only in a test kit's image that asks for the measurement.
KIT_BINARIES = ("bluealsactl",)
# Data, not programs (mode 0644): the plugin and the licence.
DATA = ("pcm_plugin", "licence")
PROGRAMS = ("usr/bin/bluealsad", "usr/sbin/ppbt-audio")
KIT_PROGRAMS = ("usr/bin/bluealsactl",)
TEST_FILES = ("lib/paperplane/btaudiolog",)

# The measurement's hooks, inserted only into a test kit's image (common.add_hooks), each still gated by a test boot:
#  - ppbt: the measurement starts after each "on", stops first in each off and copies its last lines once the off has
#    stopped the processes; BlueALSA's service's mappings are logged at each of its starts; bluetoothd runs with its
#    debug lines for links and audio (btaudiolog in its place, which runs it); the relay writes a counters line every
#    10 s while it streams;
#  - the boot record: the measurement's log, ppbt's errors and ppbt's lines of bt.log, the last 200;
#  - ppbt's on and off and ppwifi's off: their step times (STEP_HOOKS).
STOP_LINE = "    testlog_on && \"$LIB/btaudiolog\" stop src=${MY_SRC:-?} </dev/null >/dev/null 2>>\"$RUN_DIR/btaudio.err\"\n"
HOOKS = (
    ("lib/paperplane/ppbt", "after",
     "    blog \"on done ms=$(( NOW_MS - t0 )) src=$MY_SRC host=$HOST_STEP radio=${RADIO:-loaded} "
     "enable=${ENABLE:-skipped} hci0_ms=${HCI_MS:--} restored=$RESTORED insmod_ms=${INSMOD_MS#,}\"\n",
     "    testlog_on && setsid \"$LIB/btaudiolog\" run src=$MY_SRC </dev/null >/dev/null 2>>\"$RUN_DIR/btaudio.err\" &\n"),
    ("lib/paperplane/ppbt", "before",
     "    # The relay and BlueALSA's service first: no stream outlives the link (the audio lock: a running __audio ends\n",
     STOP_LINE),
    ("lib/paperplane/ppbt", "before",
     "    PPBT_AUDIO_RUN=$AR \"$RELAY\" relay \"$PLUGIN\" </dev/null >>\"$AUDIO_LOG\" 2>>\"$ERR\" &\n",
     "    testlog_on && export PPBT_AUDIO_STATS_MS=10000\n"),
    ("lib/paperplane/ppbt", "after",
     "    rm -f \"$R/agent.fifo\" \"$R/agent.pid\" \"$R/adapter\" \"$DBUS_SOCKET\"\n",
     "    testlog_on && \"$LIB/btaudiolog\" flush </dev/null >/dev/null 2>>\"$RUN_DIR/btaudio.err\"\n"),
    ("lib/paperplane/ppbt", "after",
     "    printf '%s\\n' \"$!\" >\"$AR/bluealsad.pid\"\n",
     "    testlog_on && setsid \"$LIB/btaudiolog\" maps </dev/null >/dev/null 2>>\"$RUN_DIR/btaudio.err\" &\n"),
    ("lib/paperplane/ppbt", "before",
     "        \"$BLUETOOTHD\" -n -f \"$BT_CONF\" --noplugin=\"$NOPLUGIN\" </dev/null >>\"$R/bluetoothd.log\" 2>&1 &\n",
     "        testlog_on && [ -z \"${BTAUDIO_BLUETOOTHD:-}\" ] && { BTAUDIO_BLUETOOTHD=$BLUETOOTHD; "
     "export BTAUDIO_BLUETOOTHD; BLUETOOTHD=$LIB/btaudiolog; }\n"),
)
# The step times of Bluetooth's on and off and Wi-Fi's off, on a test boot: kit_step NAME adds NAME:<ms since the step
# before> to KIT_STEPS, and the on's or off's own line is followed by "on steps ..." or "off steps ..." (bt.log,
# wifi.log). Each mark's anchor is the line the step ends at (or the next step's first line).
KIT_STEP = ("# kit_step NAME: the time since the last mark, as NAME:<ms>, onto KIT_STEPS (the kit's step times).\n"
            "kit_step() { now_ms; KIT_STEPS=\"${KIT_STEPS:-} $1:$(( NOW_MS - ${KIT_T:-$NOW_MS} ))\"; KIT_T=$NOW_MS; }\n\n")
KIT_START = "    testlog_on && { now_ms; KIT_T=$NOW_MS; KIT_STEPS=; }\n"


def _mark(name):
    return f"    testlog_on && kit_step {name}\n"


STEP_HOOKS = (
    ("lib/paperplane/ppbt", "before", "load_device() {\n", KIT_STEP),
    # The off: the measurement's own stop, the relay and BlueALSA, the agent (its quit, up to 0.2 s for its exit,
    # TERM), bluetoothd, D-Bus, the measurement's own flush, the saves, the modules, the host.
    ("lib/paperplane/ppbt", "after", "    set_state stopping\n", KIT_START),
    ("lib/paperplane/ppbt", "after", STOP_LINE, _mark("measure")),
    ("lib/paperplane/ppbt", "after", "    killed=$STOP_KILLED\n", _mark("audio")),
    ("lib/paperplane/ppbt", "after", "    stop_named \"$T_STOP\" ppbt-agent\n", _mark("agent")),
    ("lib/paperplane/ppbt", "after", "    stop_named \"$T_STOP\" bluetoothd\n", _mark("bluetoothd")),
    ("lib/paperplane/ppbt", "after", "    stop_named 5 dbus-daemon\n", _mark("dbus")),
    ("lib/paperplane/ppbt", "before", "    wait_save\n", _mark("flush")),
    ("lib/paperplane/ppbt", "after", "    wait_save\n", _mark("save")),
    ("lib/paperplane/ppbt", "before", "    pids_named $DAEMONS\n", _mark("modules")),
    ("lib/paperplane/ppbt", "after", "        [ -n \"$kept\" ] || host_release\n", "    " + _mark("host")),
    ("lib/paperplane/ppbt", "after", "        blog \"off done ms=",
     "        testlog_on && blog \"off steps$KIT_STEPS\"\n"),
    ("lib/paperplane/ppbt", "after", "        blog \"off STUCK ms=",
     "        testlog_on && blog \"off steps$KIT_STEPS\"\n"),
    # The on: the host, the modules (BT_EN's hold and hci0 in it), D-Bus's socket, the pairings' restore, bluetoothd
    # and the agent until the adapter is powered, BlueALSA's start.
    ("lib/paperplane/ppbt", "after", "    blog \"on start src=$MY_SRC\"\n", KIT_START),
    ("lib/paperplane/ppbt", "after", "    host_need || step=\"host $HOST_STEP\"\n", _mark("host")),
    ("lib/paperplane/ppbt", "before", "        step=dbus\n", "    " + _mark("modules")),
    ("lib/paperplane/ppbt", "before", "        restore_pairings\n", "    " + _mark("dbus")),
    ("lib/paperplane/ppbt", "after", "        restore_pairings\n", "    " + _mark("restore")),
    ("lib/paperplane/ppbt", "before", "    set_state on\n", _mark("powered")),
    ("lib/paperplane/ppbt", "after", "    audio_paired && service_start\n", _mark("service")),
    ("lib/paperplane/ppbt", "after",
     "    blog \"on done ms=$(( NOW_MS - t0 )) src=$MY_SRC host=$HOST_STEP radio=${RADIO:-loaded} ",
     "    testlog_on && blog \"on steps$KIT_STEPS\"\n"),
    # Wi-Fi's off: the file transfer, SSH and the network services, the wait for an insmod or rmmod, wpa_cli and
    # udhcpc (with the lease's keep), the disconnect, wpa_supplicant, the run files, the interface, the modules, the
    # last looks.
    ("lib/paperplane/ppwifi", "before", "load_device() {\n", KIT_STEP),
    ("lib/paperplane/ppwifi", "before", "    stop_xfer wifi_off\n", KIT_START),
    ("lib/paperplane/ppwifi", "after", "    stop_netapps wifi_off\n", _mark("services")),
    ("lib/paperplane/ppwifi", "before", "    sw_keep_lease && dhcp_keep\n", _mark("wait")),
    ("lib/paperplane/ppwifi", "after", "    stop_named \"$T_STOP_HELPERS\" wpa_cli udhcpc\n", _mark("helpers")),
    ("lib/paperplane/ppwifi", "before", "    stop_named \"$T_STOP\" wpa_supplicant\n", _mark("disc")),
    ("lib/paperplane/ppwifi", "after", "    stop_named \"$T_STOP\" wpa_supplicant\n", _mark("wpa")),
    ("lib/paperplane/ppwifi", "before", "    ip_ms=0\n", _mark("files")),
    ("lib/paperplane/ppwifi", "before", "    RMMOD_MS=\n", _mark("ip")),
    ("lib/paperplane/ppwifi", "before", "    put \"$R/link\" \"wpa_state=DOWN\"\n", _mark("modules")),
    ("lib/paperplane/ppwifi", "before", "    rmmod_ms=${rmmod_ms#,}\n", _mark("last")),
    ("lib/paperplane/ppwifi", "after", "        wlog \"off done ms=",
     "        testlog_on && wlog \"off steps$KIT_STEPS\"\n"),
    ("lib/paperplane/ppwifi", "after", "        wlog \"off STUCK ms=",
     "        testlog_on && wlog \"off steps$KIT_STEPS\"\n"),
)
# The boot record's section for the measurement's log (lib/paperplane/boot-record.sh), beside the soak test's.
RECORD_HOOK = (
    ("lib/paperplane/boot-record.sh", "before", "    section 'wifi status' wifi_status\n",
     "    [ -e \"$RUN_DIR/btaudio.log\" ] && section 'bluetooth audio measurement, last 256 KiB' tail -c 262144 "
     "\"$RUN_DIR/btaudio.log\"\n"
     "    [ -s \"$RUN_DIR/btaudio.err\" ] && section 'bluetooth audio measurement errors, last 8 KiB' tail -c 8192 "
     "\"$RUN_DIR/btaudio.err\"\n"
     "    [ -s \"$RUN_DIR/ppbt.err\" ] && section 'bluetooth errors (ppbt.err), last 8 KiB' tail -c 8192 "
     "\"$RUN_DIR/ppbt.err\"\n"
     "    bt_lines_200() { grep -E '^[0-9]+ (on|off|suspend|resume|host_bind|host_unbind|radio|restore|save|choice|lock|"
     "job|audio) ' \"$RUN_DIR/bt.log\" | tail -n 200; }\n"
     "    [ -e \"$RUN_DIR/bt.log\" ] && section 'bluetooth log (ppbt lines), last 200' bt_lines_200\n"),
)


def wanted(kit) -> bool:
    """True when the test kit asks for the Bluetooth audio measurement (kit.json "bt_audio_test": true)."""
    return bool(kit) and kit["spec"].get(KIT_KEY) is True


def load_pins(pins: dict, pins_file: str) -> dict:
    """The pins' bt_audio section: libs {manifest, default_dir}, binaries {name: {package, output, sha256, bytes}} for
    exactly BINARIES, modules {<games.modules build>: {path.ko: sha256}}."""
    item = pins.get(PINS_KEY)
    if not isinstance(item, dict):
        raise BuildError(f"{pins_file}: no {PINS_KEY} section: this chip has no Bluetooth audio")
    libs, binaries, modules = item.get("libs"), item.get("binaries"), item.get("modules")
    if not (isinstance(libs, dict) and inside(libs.get("manifest")) and inside(libs.get("default_dir"))):
        raise BuildError(f"{pins_file}: {PINS_KEY}.libs needs manifest and default_dir inside the repository")
    if not isinstance(binaries, dict) or set(binaries) - {"comment"} != set(BINARIES):
        raise BuildError(f"{pins_file}: {PINS_KEY}.binaries must name {', '.join(sorted(BINARIES))}")
    for name in BINARIES:
        b = binaries[name]
        if not (isinstance(b, dict) and isinstance(b.get("package"), str) and isinstance(b.get("output"), str)
                and re.fullmatch(r"[0-9a-f]{64}", str(b.get("sha256"))) and isinstance(b.get("bytes"), int)):
            raise BuildError(f"{pins_file}: {PINS_KEY}.binaries.{name} needs package, output, sha256 and bytes")
    if not isinstance(modules, dict):
        raise BuildError(f"{pins_file}: {PINS_KEY}.modules must be {{build: {{path.ko: sha256}}}}")
    for build, files in modules.items():
        if build == "comment":
            continue
        if not isinstance(files, dict) or not files or not all(
                inside(p) and p.endswith(".ko") and re.fullmatch(r"[0-9a-f]{64}", str(s)) for p, s in files.items()):
            raise BuildError(f"{pins_file}: {PINS_KEY}.modules.{build} must be {{path.ko: sha256}}")
    return {"libs": libs, "binaries": {n: binaries[n] for n in BINARIES},
            "modules": {b: f for b, f in modules.items() if b != "comment"}}


def load_libs(pins: dict, repo_root: str) -> dict:
    """The libraries (bt_audio.libs.default_dir) checked whole against their manifest, as bluetooth.load_libs: every
    file's size, hash and mode, every link, nothing missing or extra, all in the library folder."""
    rel = pins["libs"]["manifest"]
    record, digest = read_json(rel, "bluetooth audio libs")
    files, links, modes = {}, {}, {}
    for package in record.get("packages") or []:
        for item in package.get("files") or []:
            path = item.get("path")
            if not inside(path):
                raise BuildError(f"bluetooth audio libs: {rel}: {package.get('name')}: a file without a usable path")
            if "link" in item:
                links[path] = item["link"]
            else:
                files[path] = (item["size"], item["sha256"])
                modes[path] = int(item.get("mode", "0o644"), 8)
    if not files:
        raise BuildError(f"bluetooth audio libs: {rel} pins no files")
    tree_dir = os.path.join(repo_root, pins["libs"]["default_dir"])
    tree = read_tree(tree_dir, "bluetooth audio libs")
    check_tree_against(tree, files, links, "bluetooth audio libs", rel)
    out = {p: ({"link": t["link"]} if "link" in t else {"data": t["data"], "mode": modes[p]}) for p, t in tree.items()}
    for path, item in out.items():
        if not path.startswith(GAMES_LIB_DIR + "/"):
            raise BuildError(f"bluetooth audio libs: {path} is outside {GAMES_LIB_DIR}")
        if "mode" in item and item["mode"] & ~0o755:
            raise BuildError(f"bluetooth audio libs: {rel}: {path} has mode {oct(item['mode'])}")
    return {"files": out, "manifest": rel, "manifest_sha256": digest, "dir": tree_dir}


def read_binaries(pins: dict, repo_root: str) -> dict:
    """Each program from the build cache (tools/pkg.py), checked against its pin."""
    out = {}
    for name, pin in pins["binaries"].items():
        data = common.read_pinned(repo_root, pin, f"{PINS_KEY} {name}")
        if len(data) != pin["bytes"]:
            raise BuildError(f"{PINS_KEY}: {pin['package']} {pin['output']} is {len(data)} bytes, pinned {pin['bytes']}")
        out[name] = {"data": data, "sha256": pin["sha256"], "bytes": len(data), "path": BINARIES[name],
                     "from": f"{pin['package']} {pin['output']}"}
    return out


def load(kit, pins: dict, pins_file: str, repo_root: str, bt_in, games_in, ports) -> dict:
    """Bluetooth audio's inputs for an image with Bluetooth (bt_in) and the games set, else None (a kit's test is
    refused then). Refused: a library path that the games or Bluetooth set also has; one the Ports set has with other
    bytes (the same Debian package at the same snapshot: staged once, by the Ports stage)."""
    if bt_in is None or games_in is None:
        if wanted(kit):
            raise BuildError(f"{kit['where']}: {KIT_KEY} needs \"bluetooth\": true and the games set (a frontend)")
        return None
    bta_pins = load_pins(pins, pins_file)
    libs = load_libs(bta_pins, repo_root)
    for other, files in (("games", games_in["libs"]["files"]), ("Bluetooth", bt_in["libs"]["files"])):
        both = sorted(set(libs["files"]) & set(files))
        if both:
            raise BuildError(f"bluetooth audio libs: {both[:4]} are in the {other} set too ({libs['manifest']})")
    shared = set()
    if ports:
        for rel in sorted(set(libs["files"]) & set(ports["libs"]["files"])):
            if ports["libs"]["files"][rel] != libs["files"][rel]:
                raise BuildError(f"bluetooth audio libs: /{rel} is not the same as the Ports set's "
                                 f"({libs['manifest']}, {ports['libs']['manifest']})")
            shared.add(rel)
    kit_test = wanted(kit)
    binaries = {n: b for n, b in read_binaries(bta_pins, repo_root).items() if kit_test or n not in KIT_BINARIES}
    return {"pins": bta_pins, "libs": libs, "binaries": binaries, "ports_shared": shared, "kit_test": kit_test}


def programs(bta: dict) -> tuple:
    """The programs this root's Bluetooth audio stages (the libraries check reads their needs)."""
    return PROGRAMS + (KIT_PROGRAMS if bta["kit_test"] else ())


def stage(stage_dir: str, bta: dict, trees: dict) -> dict:
    """Writes the programs (0755; the plugin and the licence 0644) and the libraries the Ports set does not have; the module
    trees, with snd-aloop, are staged with the games files. Refused: a program's path already on the root. Returns
    the report."""
    report = {"binaries": {}, "libs": {}, "links": {},
              "modules": {u: t["sets"].get(PINS_KEY) for u, t in sorted(trees.items())},
              "load": "ppbt loads snd-aloop when an audio device's stream appears; nothing at boot",
              "measurement": bta["kit_test"]}
    for name, item in sorted(bta["binaries"].items()):
        target = os.path.join(stage_dir, *item["path"].split("/"))
        if os.path.lexists(target):
            raise BuildError(f"/{item['path']} is on the root before Bluetooth audio's files")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(item["data"])
        mode = 0o644 if name in DATA else 0o755
        os.chmod(target, mode)
        report["binaries"]["/" + item["path"]] = {"sha256": item["sha256"], "bytes": item["bytes"], "mode": oct(mode),
                                                  "from": item["from"]}
    for rel, item in sorted(bta["libs"]["files"].items()):
        target = os.path.join(stage_dir, *rel.split("/"))
        if rel in bta["ports_shared"]:
            continue
        if os.path.lexists(target):
            raise BuildError(f"/{rel} is on the root before Bluetooth audio's libraries")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if "link" in item:
            os.symlink(item["link"], target)
            report["links"]["/" + rel] = item["link"]
        else:
            with open(target, "wb") as fh:
                fh.write(item["data"])
            os.chmod(target, item["mode"])
            report["libs"]["/" + rel] = {"sha256": sha256_bytes(item["data"]), "bytes": len(item["data"]),
                                         "from": bta["libs"]["manifest"]}
    report["shared_with_ports"] = sorted("/" + r for r in bta["ports_shared"])
    return report


def add_hooks(stage_dir: str) -> list:
    """The measurement's hooks (HOOKS, RECORD_HOOK) in the staged root's scripts; its script must be on the root.
    Returns the files changed, for the manifest."""
    for rel in TEST_FILES:
        if not os.path.isfile(os.path.join(stage_dir, *rel.split("/"))):
            raise BuildError(f"the Bluetooth audio measurement needs /{rel} on the root (system/)")
    return common.add_hooks(stage_dir, HOOKS + STEP_HOOKS + RECORD_HOOK, "the Bluetooth audio measurement")
