#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/dev emulate: a PaperPlane image in QEMU, as an arm64 computer with the device's screen size, chip and buttons.

  tools/dev emulate [OPTIONS]               start; the window's keyboard is the gamepad
  tools/dev emulate keys STEPS              press buttons in the running emulator
  tools/dev emulate pad STEPS               the same as a controller, through the mapping: "east dpdown*3 back+start:500"
  tools/dev emulate screenshot FILE.png     its screen
  tools/dev emulate ssh [COMMAND...]        a shell in it, or one command (as root)
  tools/dev emulate stop                    power it off as the device does
  tools/dev emulate reset                   delete the emulated card, games and settings included

Which image, first match:
  --image FILE        a .img or .img.xz; its device is read from the image
  --release VERSION   the published image of --device, such as 0.3.0, downloaded once and checked
  (neither)           the newest image in work/images-DEVICE, where tools/dev build puts it
Which device: --device NAME; else the image's; else the only device with a built image; else rg35xx-sp.

Options:
  --headless          no window; without --keys or --screenshot it runs until "stop"
  --background        no window; returns once the menu is drawn (and --keys are done), and it runs on until "stop".
                      Its messages: work/emulate/emulator.log
  --keys STEPS        once the menu is drawn, press these, then power off (without --headless: stay)
  --screenshot FILE   once the menu is drawn (and --keys are done), save the screen as a PNG, then the same; FILE is
                      inside the checkout, and a relative one starts at its top folder
  --ssh-port PORT     the port on 127.0.0.1 that leads to the emulator's SSH (default 2222)
  --card GIB          a new emulated card's size, a power of 2 (default 8)
  --timeout SECONDS   how long the menu may take to appear (default 300)

STEPS are buttons in order, separated by spaces: up down left right a b x y l1 r1 l2 r2 l3 r3 select start menu volup
voldown power. "down*3" presses three times, "a:1500" holds for 1500 ms, "wait:500" waits, "shot:FILE.png" saves the
screen.

Keyboard and controllers, both at once; F10 in the window maps them, work/emulate/input.conf keeps it. A controller's
buttons go by their place: the right one is A, the lower B. Keys: arrows D-pad, X A, Z B, S X, A Y, Q L1, W R1, 1 L2,
2 R2, 3 L3, 4 R3, Backspace Select, Enter Start, Esc Menu, - and = volume, P power, F12 power off.

The image's file is never changed: it is copied to an emulated card, work/emulate/DEVICE/card.img, which keeps its GAMES
between starts. A different image is put on that card as a flash would, and GAMES stays. Games go on it with
"tools/dev emulate ssh" (docs/emulator.md). The kernel and the graphics driver are the emulator's own
(tools/devenv/emulate/), so nothing here says anything about the device's kernel, drivers, speed, Wi-Fi, Bluetooth or
sleep."""

import argparse
import contextlib
import glob
import json
import lzma
import os
import re
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import controls  # noqa: E402
from controls import BUTTONS, QCODES, SIDE_KEYS  # noqa: E402
from image import common, devicedata  # noqa: E402

DEFAULT_DEVICE = "rg35xx-sp"
STATE = os.path.join(ROOT, "work", "emulate")
KERNEL = os.path.join(STATE, "kernel")
# In the container only, where host-emulate.sh runs every command for this emulator: a Mac's shared folders carry no
# sockets.
RUN = "/run/pp-emulate"
RELEASE_URL = "https://github.com/PaperPlaneOS/paperplane/releases/download/v{0}/paperplane-{1}-{0}.img.xz"
SECTOR = 512
GIB = 1 << 30
CHUNK = 1 << 20
# By the chip's maker, as in the tree's root compatible: Linux's name of its display driver, by which the menu finds
# the display. Without one games start too, but the menu does not hand its screen over as on a device.
DISPLAY_DRIVERS = {"allwinner": "sun4i-drm", "rockchip": "rockchip"}
# QEMU's model of each chip's CPU core: the "cpu" of the image's own device tree.
CPUS = {"arm,cortex-a35": "cortex-a35", "arm,cortex-a53": "cortex-a53", "arm,cortex-a55": "cortex-a55"}

POWER_OFF_QCODE = "f12"  # init.c POWER_OFF_KEY


class EmulateError(Exception):
    pass


# ---- the pure parts (tests/unit/test_emulate.py)

def parse_steps(text: str) -> list:
    """STEPS as [("key", qcode, hold ms) | ("wait", ms) | ("shot", file)]."""
    steps = []
    for word in text.split():
        head, _, arg = word.partition(":")
        if head == "shot" and arg:
            steps.append(("shot", picture_path(arg)))
            continue
        if head == "wait" and arg.isdigit():
            steps.append(("wait", int(arg)))
            continue
        m = re.fullmatch(r"([a-z0-9]+)(?:\*([1-9][0-9]?))?(?::([1-9][0-9]{0,4}))?", word.lower())
        if not m or m[1] not in QCODES:
            raise EmulateError(f"{word!r} is not a step: a button ({' '.join(QCODES)}), wait:MS or shot:FILE")
        steps += [("key", QCODES[m[1]], int(m[3] or 100))] * int(m[2] or 1)
    return steps


def picture_path(path: str) -> str:
    """Where a screenshot goes. The container sees only the checkout: a file elsewhere would vanish with it."""
    full = os.path.realpath(os.path.join(ROOT, path))
    if not full.startswith(os.path.realpath(ROOT) + os.sep):
        raise EmulateError(f"{path}: a screenshot goes inside the checkout, such as work/shot.png")
    return full


def screen_size(display: dict) -> tuple:
    """The screen as the player sees it. A panel mounted on its side or upside down is shown upright."""
    w, h = display["width_px"], display["height_px"]
    return (h, w) if h > w else (w, h)


def kernel_words(append: str, size: tuple, driver: str = "") -> str:
    """The image's own kernel command line, for the emulator: what the loader fills in (${...}) goes, the screen's words
    say what QEMU shows, and the first card's first system is the root."""
    ours = ("root=", "pp_screen=", "pp_rotate=", "pp_panel=", "video=", "console=", "ip=")
    words = [w for w in append.split() if "${" not in w and not w.startswith(ours)]
    words += [f"virtio_gpu.name={driver}"] if driver else []
    return " ".join(["root=/dev/mmcblk0p2", "console=ttyAMA0", "console=tty0", *words,
                     f"pp_screen={size[0]}x{size[1]}", "pp_rotate=0",
                     # QEMU's own network, given here because the image's Wi-Fi scripts have no radio to bring up.
                     "ip=10.0.2.15::10.0.2.2:255.255.255.0:emulator:eth0:off"])


def boot_entry(conf: str) -> tuple:
    """(FDT pattern, APPEND) of the first entry of an extlinux.conf; the loader's ${variables} match anything."""
    fdt = re.search(r"^\s*FDT\s+(\S+)", conf, re.M)
    append = re.search(r"^\s*APPEND\s+(.+)$", conf, re.M)
    if not fdt or not append:
        raise EmulateError("the image's extlinux.conf has no entry with FDT and APPEND")
    return re.sub(r"\$\{[^}]*\}", "*", fdt[1]), append[1].strip()


def init_conf(data: dict, ssh_key: str = "", mesa: str = "") -> str:
    """/emulate.conf (init.c read_conf): the device's gamepad and power key, and the keyboard's keys that press them."""
    pad = data["input"]["gamepad"]
    ids = " ".join(pad[k] for k in ("bus", "vendor", "product", "version"))
    lines = [f"pad 0 {ids} {data['input']['joypad']}", f"pad 1 0x19 0x1 0x2 0x100 {data['input']['power_key']}"]
    lines += [f"key 0 {key} {pad['buttons'][label]}" for _, label, _, key, _ in BUTTONS if label in pad["buttons"]]
    lines += [f"key 1 {key} {code}" for _, code, _, key, _ in SIDE_KEYS]
    if mesa:
        lines.append(f"mesa {mesa}")
    if ssh_key:
        lines.append(f"sshkey {ssh_key}")
    return "\n".join(lines) + "\n"


def cpio(entries: list) -> bytes:
    """A start-up archive (cpio newc). entries: (name, mode, data, (major, minor) or None)."""
    out = bytearray()
    for ino, (name, mode, data, dev) in enumerate(entries + [("TRAILER!!!", 0, b"", None)], 1):
        major, minor = dev or (0, 0)
        raw = name.encode() + b"\0"
        fields = (ino, mode, 0, 0, 1, 0, len(data), 0, 0, major, minor, len(raw), 0)
        out += b"070701" + b"".join(b"%08X" % f for f in fields) + raw
        out += b"\0" * (-len(out) % 4) + data
        out += b"\0" * (-len(out) % 4)
    return bytes(out)


def startup_archive(init: bytes, conf: str, mesa: bytes) -> bytes:
    return cpio([("dev", 0o40755, b"", None), ("dev/console", 0o20600, b"", (5, 1)), ("proc", 0o40755, b"", None),
                 ("root", 0o40755, b"", None), ("init", 0o100755, init, None),
                 ("emulate.conf", 0o100644, conf.encode(), None), ("gallium.so", 0o100644, mesa, None)])


def partition(sector0: bytes, number: int) -> tuple:
    """(first sector, sectors) of an MBR partition, (0, 0) when it is not there."""
    if sector0[510:512] != b"\x55\xaa":
        raise EmulateError("not a card image: no partition table")
    entry = sector0[446 + 16 * (number - 1):][:16]
    return int.from_bytes(entry[8:12], "little"), int.from_bytes(entry[12:16], "little")


def keep_games(new: bytes, old: bytes) -> bytes:
    """The new image's sector 0 with the card's GAMES entry (partition 3), which the image itself does not have: the
    first start makes it. Unchanged when the card has none, or the two do not agree on the other partitions."""
    if old[510:512] != b"\x55\xaa" or not partition(old, 3)[1] or partition(new, 3)[1]:
        return new
    if any(partition(new, n) != partition(old, n) for n in (1, 2, 4)):
        return new
    return new[:478] + old[478:494] + new[494:]


def qemu_command(folder: str, kernel: str, dtb: str, append: str, cpu: str, size: tuple, port: int, display: list,
                 sound: str = "none,id=snd") -> list:
    """QEMU's command line. dtb "" starts nothing useful: it is for the machine's own tree (dumpdtb)."""
    return ["qemu-system-aarch64", "-M", "virt,gic-version=3", "-cpu", cpu, "-accel", "tcg,thread=multi", "-smp", "4",
            "-m", "1024", "-nodefaults", "-no-reboot", "-name", "PaperPlane",
            "-kernel", kernel, "-initrd", f"{folder}/start.cpio", *(["-dtb", dtb] if dtb else []), "-append", append,
            # The card, on an SDHCI controller: /dev/mmcblk0, as on a device.
            "-device", "sdhci-pci", "-drive", f"if=none,id=card,format=raw,file={folder}/card.img,discard=unmap",
            "-device", "sd-card,drive=card",
            # The GPU draws with OpenGL on this side, for the guest's Mesa (build_mesa.sh), and shows the picture.
            "-device", f"virtio-gpu-gl-pci,xres={size[0]},yres={size[1]},edid=off,romfile=", *display,
            "-audiodev", sound, "-device", "intel-hda", "-device",
            # Without volume controls: they start muted, and the menu knows only the devices' own.
            "hda-output,audiodev=snd,mixer=off",
            "-device", "virtio-keyboard-pci", "-device", "virtio-rng-pci",
            "-netdev", f"user,id=net,hostfwd=tcp::{port}-:22", "-device", "virtio-net-pci,netdev=net",
            "-serial", f"file:{folder}/console.log", "-qmp", f"unix:{RUN}/qmp.sock,server=on,wait=off",
            "-qmp", f"unix:{RUN}/input.sock,server=on,wait=off"]


def colours(ppm: bytes) -> int:
    """How many colours a screen (binary PPM) has. The text console has a handful, the menu many."""
    m = re.match(rb"P6\s+(\d+)\s+(\d+)\s+255\s", ppm)
    if not m:
        raise EmulateError("QEMU's screen is not a PPM")
    px = ppm[m.end():]
    return len(set(zip(px[0::3], px[1::3], px[2::3])))


MENU_COLOURS = 32


# ---- images and the card

def copy_sparse(src, dst) -> int:
    """src's bytes into dst (open for update), holes where they are zero; returns the length."""
    at, zero = 0, bytes(CHUNK)
    while True:
        block = src.read(CHUNK)
        if not block:
            return at
        if block != zero[:len(block)] or at < os.fstat(dst.fileno()).st_size:
            dst.seek(at)
            dst.write(block)
        at += len(block)


def open_image(path: str):
    return lzma.open(path, "rb") if path.endswith(".xz") else open(path, "rb")


def built_images(device: str) -> list:
    """The device's images in tools/dev build's folder, oldest first."""
    found = [p for e in ("img", "img.xz") for p in glob.glob(os.path.join(ROOT, "work", f"images-{device}", f"*.{e}"))]
    return sorted(found, key=os.path.getmtime)


def device_names() -> list:
    return sorted(os.path.basename(os.path.dirname(p)) for p in glob.glob(os.path.join(ROOT, "devices/*/device.json")))


def pick_device(asked: str) -> str:
    if asked:
        if asked not in device_names():
            raise EmulateError(f"no device {asked}: {' '.join(device_names())}")
        return asked
    built = [d for d in device_names() if built_images(d)]
    return built[0] if len(built) == 1 else DEFAULT_DEVICE


def release_image(version: str, device: str) -> str:
    """The published image, from the download cache or GitHub, checked against its published SHA-256."""
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)+[0-9A-Za-z.-]*", version):
        raise EmulateError(f"--release {version}: a version is a number such as 0.3.0")
    url = RELEASE_URL.format(version, device)
    folder = os.path.join(os.environ.get("PP_DL") or os.path.expanduser("~/.cache/paperplane"), "releases")
    path = os.path.join(folder, url.rsplit("/", 1)[1])
    os.makedirs(folder, exist_ok=True)
    fetch = [sys.executable, "-I", os.path.join(ROOT, "tools/fetch.py"), "get"]
    if not os.path.exists(path + ".sha256"):
        subprocess.run([*fetch, "--url", url + ".sha256", "--out", path + ".sha256"], check=True, stdout=sys.stderr)
    with open(path + ".sha256") as f:
        m = re.match(r"[0-9a-f]{64}\b", f.read())
    if not m:
        raise EmulateError(f"{path}.sha256 holds no SHA-256: delete it to fetch it again")
    subprocess.run([*fetch, "--url", url, "--out", path, "--sha256", m[0]], check=True, stdout=sys.stderr)
    return path


def fill_card(image: str, card: str, gib: int, asked: bool = False) -> None:
    """The image on the card, as a flash writes it. A card that has GAMES keeps it (keep_games)."""
    stat = os.stat(image)
    source = {"file": os.path.abspath(image), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    if os.path.exists(card) and os.path.getsize(card) > SECTOR and os.path.getsize(card) != gib * GIB and asked:
        raise EmulateError(f"the emulated card has {os.path.getsize(card) / GIB:g} GiB already: tools/dev emulate reset "
                           "makes a new one, without its games")
    note = card + ".json"
    if os.path.exists(card) and os.path.exists(note):
        with open(note) as f:
            if json.load(f) == source:
                return
    print(f"== putting {os.path.basename(image)} on the emulated card", file=sys.stderr)
    if os.path.exists(note):
        os.remove(note)
    old = b""
    if os.path.exists(card):
        with open(card, "rb") as f:
            old = f.read(SECTOR)
    with open_image(image) as src:
        new = src.read(SECTOR)
        partition(new, 1)
        first = keep_games(new, old) if len(old) == SECTOR else new
        if first == new and old:
            if old[510:512] == b"\x55\xaa" and partition(old, 3)[1]:
                print("== this image divides the card differently: the emulated card's GAMES is not kept", file=sys.stderr)
            os.remove(card)  # nothing to keep
    with open_image(image) as src, open(card, "r+b" if os.path.exists(card) else "w+b") as dst:
        length = copy_sparse(src, dst)
        dst.seek(0)
        dst.write(first)
        if length > gib * GIB:
            raise EmulateError(f"the image is larger than a {gib} GiB card: --card")
        if os.fstat(dst.fileno()).st_size < gib * GIB:
            dst.truncate(gib * GIB)
    with open(note, "w") as f:
        json.dump(source, f)


class System:
    """The first system partition of a card, read with debugfs: nothing is mounted."""

    def __init__(self, card: str):
        with open(card, "rb") as f:
            self.where = f"{card}?offset={partition(f.read(SECTOR), 2)[0] * SECTOR}"

    def _ask(self, request: str) -> bytes:
        return subprocess.run(["debugfs", "-R", request, self.where], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout

    def read(self, path: str) -> bytes:
        data = self._ask(f"cat {path}")
        if not data:
            raise EmulateError(f"the image has no {path}")
        return data

    def match(self, pattern: str) -> str:
        """The first file, by name, that a path with * in its last part matches."""
        folder, _, last = pattern.rpartition("/")
        names = [line.split("/")[5] for line in self._ask(f"ls -p {folder}").decode().splitlines() if "/" in line]
        rule = re.compile(".*".join(re.escape(p) for p in last.split("*")))
        for name in sorted(names):
            if rule.fullmatch(name):
                return f"{folder}/{name}"
        raise EmulateError(f"the image has no {pattern}")


def image_device(system: System) -> str:
    m = re.search(r"^PP_DEVICE='([a-z0-9-]+)'$", system.read("/etc/paperplane-device").decode(), re.M)
    if not m or m[1] not in device_names():
        raise EmulateError("the image's /etc/paperplane-device names no device of devices/")
    return m[1]


def fdtget(dtb: str, node: str, prop: str) -> list:
    out = subprocess.run(["fdtget", dtb, node, prop], capture_output=True, text=True, check=True).stdout
    return out.split()


def machine_tree(command: list, real: str, out: str) -> None:
    """QEMU's own device tree for this machine, with the device's compatible names added: the menu takes the chip from
    the root's. Both lists are kept, the device's first, as a board's tree has them."""
    # Without OpenGL, which needs a screen: a PCI device is not in the tree.
    dump = [word.replace("virtio-gpu-gl-pci", "virtio-gpu-pci") for word in command]
    dump[dump.index("-M") + 1] += f",dumpdtb={out}"
    subprocess.run(dump, check=True, stdout=subprocess.DEVNULL)
    names = fdtget(real, "/", "compatible") + fdtget(out, "/", "compatible")
    subprocess.run(["fdtput", "-t", "s", out, "/", "compatible", *names], check=True)
    model = subprocess.run(["fdtget", real, "/", "model"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["fdtput", "-t", "s", out, "/", "model", model], check=True)


def display_driver_of(real: str) -> str:
    makers = [name.split(",")[0] for name in fdtget(real, "/", "compatible")]
    return next((DISPLAY_DRIVERS[m] for m in makers if m in DISPLAY_DRIVERS), "")


def cpu_of(real: str) -> str:
    for node in subprocess.run(["fdtget", "-l", real, "/cpus"], capture_output=True, text=True, check=True).stdout.split():
        if node.startswith("cpu@"):
            for name in fdtget(real, f"/cpus/{node}", "compatible"):
                if name in CPUS:
                    return CPUS[name]
    raise EmulateError("the image's device tree names no CPU core this knows (CPUS)")


# ---- the running emulator

# QEMU draws with OpenGL into an X server of its own, in this container: a hidden one, or a VNC server, whose viewer is
# the window: here on Linux and Windows, macOS's own on a Mac. So Mesa's software draws everywhere, whatever the
# computer has, and a picture of the screen is that server's. A graphics card would not help: at a handheld's few pixels
# the time goes into its emulated CPU, and an N64 game was no faster with a fast card than without.
XDISPLAY = ":9"
VNC_SOCKET = f"{RUN}/vnc.sock"
PAD_SOCKET = f"{RUN}/pad.sock"


def x_command(size: tuple, title: str, headless: bool, env: dict) -> list:
    wh = f"{size[0]}x{size[1]}"
    if headless:
        return ["Xvfb", XDISPLAY, "-screen", "0", f"{wh}x24", "-nolisten", "tcp"]
    vnc = ["Xtigervnc", XDISPLAY, "-geometry", wh, "-depth", "24", "-desktop", title, "-AcceptSetDesktopSize=0",
           "-AcceptPointerEvents=0",  # a click would give the keyboard to QEMU's window
           "-nolisten", "tcp"]
    if env.get("PP_VNC_PASSWORD"):  # the Mac's Screen Sharing (host-emulate.sh)
        return [*vnc, "-rfbport", "5900", "-SecurityTypes", "VncAuth", "-PasswordFile", f"{RUN}/vnc"]
    if env.get("DISPLAY"):
        return [*vnc, "-rfbport", "-1", "-rfbunixpath", VNC_SOCKET, "-rfbunixmode", "0600", "-SecurityTypes", "None"]
    raise EmulateError("no X display (DISPLAY): use --headless")


def start_viewer(log, size: tuple, title: str) -> subprocess.Popen:
    """The window, as the computer's user: a desktop's X server may refuse root. On a desktop without room for the
    device's screen, a title bar and a panel, it fills the desktop, so the whole picture is seen."""
    uid, gid = int(os.environ.get("PP_DEV_UID", 0)), int(os.environ.get("PP_DEV_GID", 0))
    home = f"{RUN}/home"
    os.makedirs(home, exist_ok=True)
    for path in (home, VNC_SOCKET):
        os.chown(path, uid, gid)
    user = {"stdin": subprocess.DEVNULL, "env": {**os.environ, "HOME": home}, "user": uid, "group": gid,
            "extra_groups": [], "start_new_session": True}
    asked = subprocess.run(["timeout", "5", "xdotool", "getdisplaygeometry"], stdout=subprocess.PIPE, stderr=log,
                           text=True, check=False, **user)
    desktop = [int(n) for n in asked.stdout.split()]
    small = len(desktop) == 2 and (desktop[0] < size[0] or desktop[1] < size[1] + 100)
    viewer = subprocess.Popen(["xtigervncviewer", "-RemoteResize=0", "-AutoSelect=0", "-PreferredEncoding=Raw",
                               "-FullColor=1", "-ReconnectOnError=0", "-AlertOnFatalError=0",
                               *(["-FullScreen=1"] if small else []), VNC_SOCKET], stdout=log, stderr=log, **user)
    if not small:  # COSMIC cuts a new window to two thirds of the desktop, but takes a size that is asked for later
        subprocess.Popen(["timeout", "20", "xdotool", "search", "--sync", "--onlyvisible", "--name",
                          f"^{re.escape(title)} - TigerVNC$", "windowsize", str(size[0]), str(size[1])],
                         stdout=log, stderr=log, **user)
    return viewer


def screen_log() -> str:
    with open(f"{RUN}/x.log") as log:
        return log.read().strip()[-400:]


def start_screen(size: tuple, title: str, headless: bool) -> list:
    """The screen's programs: the X server, and the window on a computer that shows this container's."""
    if os.environ.get("PP_VNC_PASSWORD"):
        with open(f"{RUN}/vnc", "wb") as f:
            subprocess.run(["vncpasswd", "-f"], input=os.environ["PP_VNC_PASSWORD"].encode(), stdout=f, check=True)
    with open(f"{RUN}/size", "w") as f:
        f.write(f"{size[0]}x{size[1]}")
    command = x_command(size, title, headless, dict(os.environ))
    with open(f"{RUN}/x.log", "w") as log:
        server = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        window = "-rfbunixpath" in command
        for _ in range(200):
            if os.path.exists(VNC_SOCKET if window else f"/tmp/.X11-unix/X{XDISPLAY[1:]}"):
                return [server, start_viewer(log, size, title)] if window else [server]
            if server.poll() is not None:
                break
            time.sleep(0.05)
    raise EmulateError(f"{command[0]} did not start: {screen_log()}")


def settle_window(env: dict) -> None:
    """QEMU's window in the corner: this X server has no window manager to do it, and SDL puts the window in the middle
    before it knows the screen's size."""
    subprocess.run(["xdotool", "search", "--sync", "--onlyvisible", "--class", "qemu", "windowmove", "0", "0"],
                   env=env, capture_output=True, timeout=20, check=False)


def start_inputs(labels, env: dict, headless: bool) -> subprocess.Popen:
    """The keyboard and the controllers (inputs.py). Without a window only the virtual controller, so a script's run does
    not depend on what lies on the desk."""
    return subprocess.Popen(["/usr/bin/python3", "-I", os.path.join(ROOT, "tools/devenv/emulate/inputs.py"), RUN,
                             os.path.join(STATE, "input.conf"), ",".join(labels)],
                            stdin=subprocess.DEVNULL, env=env | ({} if headless else {"PP_CONTROLLERS": "1"}),
                            start_new_session=True)


def pad(words: list) -> None:
    """The virtual controller's steps, or with "-" a controller's lines from standard input (xinput.ps1)."""
    try:
        steps = None if words == ["-"] else controls.pad_steps(" ".join(words))
    except ValueError as exc:
        raise EmulateError(str(exc)) from None
    if steps is not None:
        with pad_socket() as sock:
            for line, ms in steps:
                sock.sendall(line.encode() + b"\n")
                time.sleep(ms / 1000)
        return
    sock = pad_socket()
    for line in sys.stdin:
        try:
            sock.sendall(line.encode())
        except OSError:  # inputs.py starts again; the next line comes within two seconds
            sock.close()
            time.sleep(1.5)
            sock = pad_socket()


def pad_socket() -> socket.socket:
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.connect(PAD_SOCKET)
    except OSError:
        sock.close()
        raise EmulateError("the emulator has not started yet, or has ended") from None
    return sock


def grab_screen(path: str) -> None:
    with open(f"{RUN}/size") as f:
        size = f.read()
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "x11grab", "-draw_mouse", "0", "-video_size",
                    size, "-i", XDISPLAY, "-frames:v", "1", "-update", "1", path], check=True)

class Qmp:
    def __init__(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(60)
        try:
            self.sock.connect(f"{RUN}/qmp.sock")
        except OSError:
            raise EmulateError("the emulator has not started yet, or has ended")
        self.file = self.sock.makefile("r")
        self.file.readline()
        self.do("qmp_capabilities")

    def do(self, command: str, **arguments):
        # Not through the file: it would keep what an ended QEMU did not take, and complain about it later.
        self.sock.sendall(json.dumps({"execute": command, "arguments": arguments}).encode() + b"\n")
        for line in self.file:
            answer = json.loads(line)
            if "error" in answer:
                raise EmulateError(f"QEMU: {answer['error']['desc']}")
            if "return" in answer:
                return answer["return"]
        raise EmulateError("QEMU ended")

    def close(self) -> None:
        """QEMU takes one client at a time: the next command's turn."""
        self.file.close()
        self.sock.close()

    def key(self, qcode: str, ms: int) -> None:
        for down in (True, False):
            self.do("input-send-event", events=[{"type": "key", "data": {
                "down": down, "key": {"type": "qcode", "data": qcode}}}])
            time.sleep(ms / 1000)

    def screenshot(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        grab_screen(path)
        # entry.sh gives files to the user only when the container ends.
        if os.environ.get("PP_DEV_OWNED") and os.path.exists(path):
            for made in (path, os.path.dirname(path)):
                if os.stat(made).st_uid == 0:
                    os.chown(made, int(os.environ["PP_DEV_UID"]), int(os.environ["PP_DEV_GID"]))


REDRAW = 0.5  # seconds a press gets to reach the screen before a picture of it


def play(qmp: Qmp, steps: list) -> None:
    pressed = False
    for what, *args in steps:
        if pressed and what == "shot":
            time.sleep(REDRAW)
        pressed = what == "key"
        if pressed:
            qmp.key(*args)
        elif what == "wait":
            time.sleep(args[0] / 1000)
        else:
            qmp.screenshot(args[0])


def wait_for_menu(qmp: Qmp, folder: str, alive, timeout: float) -> None:
    ppm = os.path.join(folder, "screen.ppm")
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not alive():
            raise EmulateError(f"QEMU ended before the menu was drawn: {folder}/console.log")
        grab_screen(ppm)
        with open(ppm, "rb") as f:
            if colours(f.read()) >= MENU_COLOURS:
                return
        time.sleep(0.25)
    qmp.screenshot(os.path.join(folder, "failed.png"))
    raise EmulateError(f"no menu after {timeout:.0f} s: {folder}/failed.png and {folder}/console.log")


def power_off(qmp: Qmp, ended) -> None:
    """The image's own power-off (init.c), which unmounts GAMES; after 40 s, the plug."""
    end = time.monotonic() + 40
    while time.monotonic() < end:
        with contextlib.suppress(OSError, EmulateError):  # QEMU may end meanwhile
            qmp.key(POWER_OFF_QCODE, 100)  # again and again: early in the start nothing listens yet
        for _ in range(10):
            if ended():
                return
            time.sleep(0.2)
    print("tools/dev emulate: it did not power off in 40 s, stopping QEMU", file=sys.stderr)
    try:
        qmp.do("quit")
    except (OSError, EmulateError):
        pass


# ---- the commands

def start(args) -> int:
    if args.card not in (0, 4, 8, 16, 32, 64, 128):
        raise EmulateError("--card: 4, 8, 16, 32, 64 or 128")
    steps = parse_steps(args.keys)
    picture = picture_path(args.screenshot) if args.screenshot else ""
    if args.image and args.release:
        raise EmulateError("--image or --release, not both")
    device = pick_device(args.device)
    if args.image:
        image = args.image
        if not os.path.isfile(image):
            raise EmulateError(f"{image}: no such file")
        if not args.device:
            device = name_from_file(image) or device
    elif args.release:
        image = release_image(args.release, device)
    else:
        built = built_images(device)
        if not built:
            raise EmulateError(f"no image of {device} in work/images-{device}: tools/dev build {device}, or "
                               "--release VERSION for a published one")
        image = built[-1]
    for script in ("build_kernel.sh", "build_mesa.sh"):
        subprocess.run([os.path.join(ROOT, "tools/devenv/emulate", script), KERNEL], check=True, stdout=sys.stderr)

    folder = os.path.join(STATE, device)
    os.makedirs(folder, exist_ok=True)
    card = os.path.join(folder, "card.img")
    fill_card(image, card, args.card or 8, bool(args.card))
    system = System(card)
    if image_device(system) != device:
        found = image_device(system)
        os.remove(card)
        raise EmulateError(f"{image} is an image of {found}: --device {found}")
    data = common.device_data(ROOT, device)["data"]
    size = screen_size(data["display"])
    tree, append = boot_entry(system.read("/boot/extlinux/extlinux.conf").decode())
    real = os.path.join(folder, "device.dtb")
    with open(real, "wb") as f:
        f.write(system.read(system.match(tree)))
    key = os.path.join(STATE, "ssh_key")
    if not os.path.exists(key):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "emulator", "-f", key], check=True)
    mesa = glob.glob(os.path.join(KERNEL, "libgallium-*.so"))[0]
    with open(key + ".pub") as f, open(os.path.join(KERNEL, "init"), "rb") as init, open(mesa, "rb") as driver:
        archive = startup_archive(init.read(), init_conf(data, f.read().strip(), os.path.basename(mesa)), driver.read())
    with open(os.path.join(folder, "start.cpio"), "wb") as f:
        f.write(archive)
    os.makedirs(RUN, exist_ok=True)
    display = ["-display", "sdl,gl=on,show-cursor=off"]
    where = (folder, os.path.join(KERNEL, "Image"))
    rest = (kernel_words(append, size, display_driver_of(real)), cpu_of(real), size, args.ssh_port)
    dtb = os.path.join(folder, "machine.dtb")
    machine_tree(qemu_command(*where, "", *rest, ["-display", "none"]), real, dtb)
    with open(f"{RUN}/ssh_port", "w") as f:
        f.write(f"{args.ssh_port}\n")
    print(f"== {data['name']}: {size[0]}x{size[1]}, {rest[1]}; ssh on 127.0.0.1:{args.ssh_port}; "
          f"console log {folder}/console.log", file=sys.stderr)
    began = time.monotonic()
    screen = start_screen(size, f"PaperPlane: {data['name']}", args.headless)

    def shown() -> bool:
        return all(program.poll() is None for program in screen)

    def starting() -> bool:
        for program in screen:
            if program.poll():
                raise EmulateError(f"{program.args[0]} ended: {screen_log()}")
        return qemu.poll() is None and shown()

    env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "XAUTHORITY")}
    sound = "none,id=snd"
    if not args.headless and env.get("PULSE_SERVER"):
        sound = f"pa,id=snd,server={env['PULSE_SERVER']}"
    env |= {"DISPLAY": XDISPLAY, "SDL_VIDEODRIVER": "x11", "XDG_RUNTIME_DIR": RUN}
    def boot(sound: str) -> subprocess.Popen:
        # In sessions of their own, so Ctrl-C reaches only this program, which powers the emulator off.
        return subprocess.Popen(qemu_command(*where, dtb, *rest, display, sound), stdin=subprocess.DEVNULL, env=env,
                                start_new_session=True)

    qemu, inputs, qmp = boot(sound), None, None
    try:
        while not qmp:
            if qemu.poll() is not None:
                if sound.startswith("none"):
                    raise EmulateError("QEMU did not start")
                print("== without sound: the computer's sound server does not let the emulator in", file=sys.stderr)
                sound = "none,id=snd"
                qemu = boot(sound)
            time.sleep(0.05)
            try:
                qmp = Qmp()
            except EmulateError:
                pass  # not listening yet
        settle_window(env)
        inputs = start_inputs(data["input"]["gamepad"]["buttons"], env, args.headless)
        wait_for_menu(qmp, folder, starting, args.timeout)
        settle_window(env)
        print(f"== the menu is drawn after {time.monotonic() - began:.1f} s", file=sys.stderr)
        steps += [("shot", picture)] if picture else []
        play(qmp, steps)
        if not args.headless:  # not earlier: wait_for_menu would take its text for the menu
            with contextlib.suppress(EmulateError, OSError), pad_socket() as sock:
                sock.sendall(b"hint\n")
        if args.background:  # host-emulate.sh waits for this line
            print('== ready: "tools/dev emulate stop" powers it off', file=sys.stderr, flush=True)
        scripted = bool(steps) and not args.background
        if args.headless and scripted:
            power_off(qmp, lambda: qemu.poll() is not None)
        else:
            qmp.close()
            qmp = None
        while qemu.poll() is None and shown():
            time.sleep(0.2)
            if inputs.poll():
                print("== the keyboard and the controllers start again", file=sys.stderr)
                time.sleep(1)
                inputs = start_inputs(data["input"]["gamepad"]["buttons"], env, args.headless)
        if qemu.poll() is None:  # its window was closed
            power_off(Qmp(), lambda: qemu.poll() is not None)
        return qemu.wait()
    except KeyboardInterrupt:
        print("== powering off", file=sys.stderr)
        power_off(qmp or Qmp(), lambda: qemu.poll() is not None)
        raise
    finally:
        if qemu.poll() is None:
            qemu.terminate()
            qemu.wait()
        for program in [*([inputs] if inputs else []), *reversed(screen)]:
            program.terminate()


def name_from_file(image: str) -> str:
    """The device an image file says it is for: read from its system partition, so an unpacked copy is needed only
    for a compressed one, whose name says it (paperplane-DEVICE-VERSION.img.xz)."""
    if not image.endswith(".xz"):
        return image_device(System(image))
    base = os.path.basename(image)
    return max((d for d in device_names() if base.startswith(f"paperplane-{d}-")), key=len, default="")


def main(argv: list) -> int:
    command = argv[0] if argv and not argv[0].startswith("-") else "start"
    rest = argv[1:] if command != "start" or argv[:1] == ["start"] else argv
    if set(rest[:1]) & {"-h", "--help"} or command == "help":
        print(__doc__)
        return 0
    if command == "start":
        p = argparse.ArgumentParser(prog="tools/dev emulate", add_help=False, allow_abbrev=False)
        for name in ("--device", "--image", "--release", "--keys", "--screenshot"):
            p.add_argument(name, default="")
        p.add_argument("--headless", action="store_true")
        p.add_argument("--background", action="store_true")
        p.add_argument("--ssh-port", type=int, default=2222)
        p.add_argument("--card", type=int, default=0)
        p.add_argument("--timeout", type=float, default=300)
        args = p.parse_args(rest)
        args.headless |= args.background
        return start(args)
    if command == "keys" and rest:
        steps = parse_steps(" ".join(rest))
        play(Qmp(), steps)
    elif command == "pad" and rest:
        pad(rest)
    elif command == "screenshot" and len(rest) == 1:
        Qmp().screenshot(picture_path(rest[0]))
    elif command == "ssh":
        try:
            with open(f"{RUN}/ssh_port") as f:
                port = f.read().strip()
        except FileNotFoundError:
            raise EmulateError("the emulator has not started yet, or has ended") from None
        ssh = ["ssh", "-i", os.path.join(STATE, "ssh_key"), "-p", port, "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
               "root@127.0.0.1"]
        for _ in range(40):  # the server starts beside the menu, and is there a little before it knows the key
            if subprocess.run([*ssh, "true"], stdin=subprocess.DEVNULL, capture_output=True).returncode == 0:
                break
            time.sleep(0.25)
        return subprocess.run([*ssh, *rest]).returncode
    elif command == "stop" and not rest:
        # The container ends with QEMU, and this command with it (host-emulate.sh).
        power_off(Qmp(), lambda: False)
    elif command == "reset" and not rest:
        for card in glob.glob(os.path.join(STATE, "*", "card.img*")):
            os.remove(card)
            print(f"removed {os.path.relpath(card, ROOT)}")
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (EmulateError, common.BuildError, devicedata.DeviceDataError) as exc:
        sys.exit(f"tools/dev emulate: {exc}")
    except subprocess.CalledProcessError as exc:
        sys.exit(f"tools/dev emulate: {os.path.basename(exc.cmd[0])} failed ({exc.returncode})")
    except KeyboardInterrupt:
        sys.exit(130)
