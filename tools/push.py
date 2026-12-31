#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Puts packages onto a running device over SSH, and takes them back. tools/dev push runs it in the container.

  tools/dev push TARGET... --to [USER@]HOST[:PORT]   builds what is missing, then replaces the files that differ
  tools/dev push --undo --to ...                     every replaced file back as the image had it, added ones gone
  tools/dev push --status --to ...                   what is replaced now
  tools/dev push --dry-run TARGET... --to ...        what a push would replace; changes nothing

TARGET is one of
  NAME          a package of packages/ that the device's image holds: libretro-mgba, retroarch, ppsspp-standalone,
                dropbear, ppupdate (the variant for the device's chip is chosen here)
  pp-menu       the menu's own programs, built from ../paperplane-menu (scripts/build_menu.sh)
  menu          the menu's whole folder: its programs, themes, translations and settings, with RetroArch and the cores
                (scripts/frontend.sh build; --rebuild quick, full or none, none by default)
  mesa          Mesa's run-time files, from tools/build_mesa.sh's install tree
  system        system/ with the device's own overlay; or one file or folder of it: system/lib/paperplane/ppssh

  --to          the device; PP_PUSH_HOST replaces it. The user is root and the port 22 unless given. SSH is switched on
                in the device's Settings
  --key FILE    log in with this SSH key. Without one: the SSH agent's keys, then the password in PP_PUSH_PASSWORD, or
                the image's default one

The device says what it is (/etc/paperplane-device) and gets only what its image has a place for; the places are the
image builder's (image/, chips/<chip>/chip.json) and the menu's packer's. The root is writable only while files are
swapped. GAMES and a second card are never written. The device's side is tools/device/pppush.sh."""
import argparse
import hashlib
import io
import json
import os
import re
import secrets
import subprocess
import sys
import tarfile
import tempfile

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "tools"), ROOT]
import fetch  # noqa: E402
import locks  # noqa: E402
import pkg  # noqa: E402
import sdk  # noqa: E402
from image import btaudio, common, games, netapps, wireless  # noqa: E402

DEVICE_SCRIPT = os.path.join(ROOT, "tools", "device", "pppush.sh")
DEFAULT_PASSWORD = "paperplane"  # the image's (system/etc/shadow)
HOST = re.compile(r"(?:([A-Za-z0-9_][A-Za-z0-9_.-]*)@)?([A-Za-z0-9][A-Za-z0-9.-]*|\[[0-9A-Fa-f:.]+(?:%[A-Za-z0-9.-]+)?\])"
                  r"(?::([0-9]{1,5}))?")
# What a push needs to take effect: nothing (read at each game's start), the menu again, or the device again.
NONE, MENU, DEVICE = "none", "menu", "device"


class PushError(Exception):
    pass


class File:
    """One file for the root: rel (its path without the first /), its bytes, its mode; optional: replaced where the
    image has it, never added (a part that only some images carry)."""

    def __init__(self, rel, data, mode=0o644, optional=False):
        self.rel, self.data, self.mode, self.optional = rel, data, mode, optional
        self.sha256 = hashlib.sha256(data).hexdigest()


def read(path):
    with open(path, "rb") as fh:
        return fh.read()


# ------------------------------------------------------------- the places ---

def chip_places(pins):
    """{package: [(pin, root path, mode, optional)]}: the chip's pins of packages (chips/<chip>/chip.json), each with
    the place the image builder's own constants give it. A pin this does not know is left out, so its package is
    refused rather than put in a guessed place."""
    places = {("busybox_boot", None): games.BUSYBOX_BOOT_PATH,
              ("games_setup", "ppgrow"): common.GAMES_TOOL,
              ("fat_repair", "fsck_fat"): common.FAT_REPAIR_TOOL,
              ("fat_repair", "fsck_exfat"): common.EXFAT_REPAIR_TOOL,
              ("fat_repair", "e2fsck"): common.EXT4_REPAIR_TOOL,
              ("boot_control", "ppbootctl"): common.BOOT_CONTROL_TOOL,
              ("update", "ppupdate"): common.UPDATE_TOOL,
              ("loader_upgrade", "pploader"): common.LOADER_UPGRADE_TOOL,
              ("power_hold", "pphold"): common.POWER_HOLD_TOOL}
    for name in wireless.WIFI_TOOL_NAMES:
        places["wireless", name] = f"{wireless.WIFI_TOOLS_DIR}/{name}"
    places.update({(btaudio.PINS_KEY, n): p for n, p in btaudio.BINARIES.items()})
    places.update({(netapps.NETAPPS_KEY, n): p for n, p in netapps.BINARIES.items()})
    out = {}
    for (section, name), rel in places.items():
        node = pins.get(section) or {}
        if section == "wireless":
            node = node.get("tools") or {}
        pin = node if name is None else (node.get("binaries") or {}).get(name)
        if not isinstance(pin, dict) or not isinstance(pin.get("package"), str):
            continue
        data = section == btaudio.PINS_KEY and name in btaudio.DATA
        # pphold is only on devices with a power-on hold time, a kit's program only on a kit's image.
        optional = section == "power_hold" or (section == btaudio.PINS_KEY and name in btaudio.KIT_BINARIES)
        out.setdefault(pin["package"], []).append((pin, rel, 0o644 if data else 0o755, optional))
    return out


class Menu:
    """The menu's checkout: its packer's tables (scripts/stage_packages.py, scripts/make_frontend.py)."""

    def __init__(self, path):
        self.path = path
        if not os.path.isfile(os.path.join(path, "scripts", "stage_packages.py")):
            raise PushError(f"no paperplane-menu checkout at {path} (PAPERPLANE_MENU)")
        os.environ["PAPERPLANE_BASE"] = ROOT
        sys.path.insert(0, os.path.join(path, "scripts"))
        import make_frontend
        import stage_packages
        self.pack, self.stage = make_frontend, stage_packages
        self.root = make_frontend.ROOT_PATH.strip("/")

    def places(self, chip):
        """{package: [(output, folder or path below the frontend's, is an archive)]} for the chip's systems, as
        make_frontend.pack lays them out."""
        s = self.stage
        out = {"retroarch": [("retroarch", "retroarch", False)]}
        for core in s.cores_of(chip):
            out[s.CORE_PACKAGE[core]] = [(core, "cores/" + core, False)]
            if core in s.SYSTEM_FILES:
                out[s.CORE_PACKAGE[core]].append((s.SYSTEM_FILES[core], "system/", True))
            if core in s.STANDALONE:
                package, archive, folder, _program = s.STANDALONE[core]
                out[package] = [(archive, folder, True)]
        return out

    def programs(self, chip):
        """{path below the frontend's folder: its file in out/}: what scripts/build_menu.sh builds."""
        c = self.pack.CHIPS[chip]
        names = {"pp-menu": "binary", "bin/ppthemec": "themec", "bin/pp-scrape": "scrape", "bin/pp-raproxy": "raproxy"}
        return {rel: os.path.join(self.path, c[key]) for rel, key in names.items()}

    def env(self, chip, device):
        env = dict(os.environ, PLATFORM=chip)
        env.pop("DEVICE", None)
        if device in self.pack.CHIPS[chip]["devices"]:
            env["DEVICE"] = device
        return env

    def run(self, argv, env):
        """argv in the checkout, its output shown as it comes. Returns the output's last FRONTEND_DIR."""
        folder = None
        with subprocess.Popen(argv, cwd=self.path, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              text=True) as p:
            for line in p.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                if line.startswith("FRONTEND_DIR="):
                    folder = line.strip().split("=", 1)[1]
        if p.returncode:
            raise PushError(f"{' '.join(argv)} failed in {self.path}")
        return folder


def tar_files(path, below, program_mode):
    """The plain files of an archive as (path, bytes, mode)."""
    with tarfile.open(path) as t:
        for m in t.getmembers():
            if m.isdir():
                continue
            if not m.isfile() or m.name.startswith("/") or ".." in m.name.split("/"):
                raise PushError(f"{path}: {m.name}: not a plain file in a folder of its own")
            rel = below + m.name
            yield rel, t.extractfile(m).read(), program_mode(rel)


class Targets:
    """What each TARGET puts on the root of one device."""

    def __init__(self, device, chip, menu_dir, rebuild="none"):
        self.device, self.chip, self.menu_dir, self.rebuild = device, chip, menu_dir, rebuild
        self.pins = locks.read(ROOT, f"chips/{chip}/chip.json")
        self._menu = None

    @property
    def menu(self):
        if self._menu is None:
            self._menu = Menu(self.menu_dir)
        return self._menu

    def build(self, package):
        """The package's folder in the build cache, for the device's chip."""
        target = package
        with open(pkg.recipe_path(package)) as fh:
            chips = (json.load(fh).get("build") or {}).get("chips")
        if chips:
            if self.chip not in chips:
                raise PushError(f"{package} is not built for {self.chip}")
            target = f"{package}:{self.chip}"
        print(f"== {target}", flush=True)
        try:
            entry = pkg.ensure(target, ROOT)
            changed = pkg.check_locks(target, entry, ROOT)
        except (pkg.PkgError, sdk.SdkError, fetch.FetchError) as exc:
            raise PushError(f"{target}: {exc}") from None
        if changed:
            print(f"   not the pinned build, so an image does not take it yet: {'; '.join(changed)}")
        return entry

    def package(self, name):
        """(files, needs) of one package."""
        name, _, chip = name.partition(":")
        if chip and chip != self.chip:
            raise PushError(f"{name}:{chip} is for another chip: this device ({self.device}) has the {self.chip}")
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", name) or not os.path.isfile(pkg.recipe_path(name)):
            raise PushError(f"{name}: no such package (packages/), and not menu, pp-menu, mesa or system")
        places = chip_places(self.pins).get(name)
        if places:
            return self.tools(places), DEVICE
        try:
            places = self.menu.places(self.chip).get(name)
        except self.menu.stage.StageError as exc:
            raise PushError(str(exc)) from None
        if not places:
            raise PushError(f"{name} has no file of its own on a {self.chip} image that a push could replace (the "
                            "kernel, the boot loader, firmware, Debian's libraries and the Ports' come with an image)")
        entry, out = self.build(name), []
        programs = {s[3] for s in self.menu.stage.STANDALONE.values()} | set(self.menu.pack.EXECUTABLE)
        for output, rel, archive in places:
            path = os.path.join(entry, output)
            if archive:
                out += [File(f"{self.menu.root}/{r}", data, mode)
                        for r, data, mode in tar_files(path, rel, lambda r: 0o755 if r in programs else 0o644)]
            else:
                out.append(File(f"{self.menu.root}/{rel}", read(path), 0o755 if rel in programs else 0o644))
        return out, NONE

    def tools(self, places):
        out = []
        for pin, rel, mode, optional in places:
            if "output" in pin:
                data = read(os.path.join(self.build(pin["package"]), pin["output"]))
            else:  # an upstream program from its pinned tarball (image/netapps.py)
                data = netapps.read_member(common.pinned_file(ROOT, {k: pin[k] for k in ("package", "file")}),
                                           pin["member"], pin["package"])
                if hashlib.sha256(data).hexdigest() != pin["sha256"]:
                    raise PushError(f"{pin['package']} {pin['member']} is not as its pin says")
            out.append(File(rel, data, mode, optional))
        return out

    def menu_programs(self):
        m = self.menu
        env = m.env(self.chip, self.device)
        # The checkout's own stamps say whether its last build is still what its source gives.
        if subprocess.run([sys.executable, "-I", "scripts/buildstamp.py", "check", "menu"], cwd=m.path, env=env,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            m.run(["sh", "scripts/build_menu.sh"], env)
        else:
            print("== the menu's programs: already built from this source")
        return [File(f"{m.root}/{rel}", read(path), 0o755) for rel, path in m.programs(self.chip).items()], MENU

    def menu_folder(self):
        """Every file the image builder takes from the menu's packed folder (common.stage_frontend_release and
        copy_overlay, run on an empty stage)."""
        m = self.menu
        folder = m.run(["sh", "scripts/frontend.sh", "build", self.rebuild], m.env(self.chip, self.device))
        if not folder:
            raise PushError("the menu's build named no folder")
        with tempfile.TemporaryDirectory(prefix="pp-push-") as stage:
            spec, folder = common.load_frontend(folder)
            common.copy_overlay(stage, os.path.join(folder, spec["overlay"]))
            # No links: they lead to GAMES, and an image has them already.
            release = {k: v for k, v in spec.items() if k not in ("links_to_game_partition", "compiled_in_path")}
            common.stage_frontend_release(stage, release, folder)
            return staged(stage), MENU

    def mesa(self):
        item = self.pins["games"]["mesa"]
        tree = os.path.join(ROOT, item["default_dir"])
        if not os.path.isdir(tree):
            raise PushError(f"no Mesa build in {item['default_dir']}: tools/build_mesa.sh builds it")
        files = games.load_games_mesa(tree, self.pins["games"])["files"]
        return [File(rel, f["data"], f["mode"]) for rel, f in sorted(files.items()) if "data" in f], DEVICE

    def system(self, only=None):
        """system/'s files as the builder copies them, the device's own overlay over them."""
        part = locks.read(ROOT, locks.read(ROOT, f"devices/{self.device}/device.json")["pins"])["device"]
        # Only a test kit's or the diagnostic image has these.
        some = (common.TEXT_MENU_FILES + common.REBOOT_TEST_FILES + common.SOAK_TEST_FILES + common.SLOT_TEST_FILES
                + common.SLEEP_TEST_FILES + common.BT_AUDIO_TEST_FILES)
        found = {}
        for top in [os.path.join(ROOT, self.pins["system"])] + \
                ([os.path.join(ROOT, part["path"], part["overlay"])] if part.get("overlay") else []):
            for rel, _mode in common.overlay_files(top):
                if only is None or rel == only or rel.startswith(only.rstrip("/") + "/"):
                    found[rel] = File(rel, read(os.path.join(top, rel)), common.overlay_mode(rel), rel in some)
        if not found:
            raise PushError(f"system/{only}: no such file")
        return [found[r] for r in sorted(found)], DEVICE

    def resolve(self, target):
        if target == "menu":
            return self.menu_folder()
        if target == "pp-menu":
            return self.menu_programs()
        if target == "mesa":
            return self.mesa()
        if target == "system":
            return self.system()
        if target.startswith("system/"):
            return self.system(target[len("system/"):])
        return self.package(target)


def staged(stage):
    out = []
    for base, _dirs, names in os.walk(stage):
        for name in names:
            path = os.path.join(base, name)
            if not os.path.islink(path):
                out.append(File(os.path.relpath(path, stage).replace(os.sep, "/"), read(path),
                                os.stat(path).st_mode & 0o777))
    return sorted(out, key=lambda f: f.rel)


# ------------------------------------------------------------- the device ---

class Device:
    """pppush.sh on the device, over SSH: each command is one connection that carries the script and its files."""

    def __init__(self, to, key=None):
        m = HOST.fullmatch(to or "")
        if not m or (m.group(3) and not 0 < int(m.group(3)) < 65536):
            raise PushError(f"--to {to!r}: [USER@]HOST[:PORT]")
        self.user, self.host, self.port = m.group(1) or "root", m.group(2).strip("[]"), m.group(3) or "22"
        # From a Mac's container the computer itself, where the emulator listens, has another name.
        here = self.host in ("127.0.0.1", "localhost")
        if here:
            self.host = os.environ.get("PP_PUSH_LOCALHOST") or self.host
        self.key = key
        known = os.path.join(pkg.cache_root(), "push")
        os.makedirs(known, exist_ok=True)
        self.known = os.path.join(known, "known_hosts")
        # Each emulated device has a key of its own on the same address, and the connection stays in this computer.
        self.trust = ["StrictHostKeyChecking=no", "UserKnownHostsFile=/dev/null"] if here else [
            "StrictHostKeyChecking=accept-new", f"UserKnownHostsFile={self.known}"]

    def argv(self, command):
        opts = ["-T", "-p", self.port, "-l", self.user, "-F", "none", "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=6", "-o", "LogLevel=ERROR",
                "-o", self.trust[0], "-o", self.trust[1],
                "-o", "NumberOfPasswordPrompts=1", "-o", "PreferredAuthentications=publickey,password"]
        if self.key:
            opts += ["-i", self.key, "-o", "IdentitiesOnly=yes"]
        return ["sshpass", "-e", "ssh", *opts, self.host, command]

    def call(self, args, entries=(), show=False):
        """pppush.sh ARGS on the device with entries [(name, bytes, mode)] beside it. Returns (exit status, output)."""
        work = f"/run/paperplane-push.{secrets.token_hex(8)}"
        command = (f"mkdir -m 700 {work} && cd {work} && /bin/busybox tar -xf - && "
                   f"exec /bin/busybox sh {work}/pppush.sh {' '.join(args)}; r=$?; rm -rf {work}; exit $r")
        env = dict(os.environ, SSHPASS=os.environ.get("PP_PUSH_PASSWORD") or DEFAULT_PASSWORD)
        with tempfile.TemporaryFile() as fh:
            with tarfile.open(fileobj=fh, mode="w", format=tarfile.GNU_FORMAT) as t:
                for name, data, mode in [("pppush.sh", read(DEVICE_SCRIPT), 0o755), *entries]:
                    info = tarfile.TarInfo(name)
                    info.size, info.mode, info.mtime = len(data), mode, common.FIXED_EPOCH
                    t.addfile(info, io.BytesIO(data))
            fh.seek(0)
            out = []
            with subprocess.Popen(self.argv(command), stdin=fh, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=env) as p:
                for raw in p.stdout:
                    line = raw.decode("utf-8", "replace").rstrip("\n")
                    out.append(line)
                    if show:
                        print("   " + line, flush=True)
                err = p.stderr.read().decode("utf-8", "replace").strip()
        if p.returncode in (5, 6, 255) and not out:
            if "REMOTE HOST IDENTIFICATION HAS CHANGED" in err or "Host key verification failed" in err:
                raise PushError(f"{self.host} has another host key than last time (it is kept on the games card). If "
                                f"that is expected: tools/dev run ssh-keygen -R '{self.known_name()}' -f {self.known}")
            if p.returncode == 5 or "Permission denied" in err:
                raise PushError(f"{self.user}@{self.host} refused the login: PP_PUSH_PASSWORD or --key")
            if args[0] in ("probe", "status") or "connect to host" in err or "Could not resolve" in err:
                raise PushError(f"no SSH connection to {self.host} port {self.port}: {err or 'cut off'}. Is Wi-Fi and SSH "
                                "on in its Settings?")
        if err and p.returncode:
            print(err, file=sys.stderr)
        return p.returncode, out

    def known_name(self):
        return self.host if self.port == "22" else f"[{self.host}]:{self.port}"

    def probe(self, paths=()):
        """(facts, {path: its sha256, "absent", "link" or "other"})."""
        rc, out = self.call(["probe"], [("paths", "".join(p + "\n" for p in paths).encode(), 0o644)] if paths else [])
        facts, found = {}, {}
        for line in out:
            if line.startswith("path "):
                _, what, path = line.split(" ", 2)
                found[path] = what
            elif "=" in line:
                k, v = line.split("=", 1)
                facts[k] = v
        if rc or not facts.get("build") or not facts.get("part"):
            raise PushError(f"{self.host} does not answer as a PaperPlane device")
        if set(paths) - set(found):
            raise PushError(f"{self.host} did not say what it has: {sorted(set(paths) - set(found))[:3]}")
        return facts, found


def device_of(facts):
    """(name, chip) of the device, both known here."""
    name = facts.get("device", "")
    known = sorted(d for d in os.listdir(os.path.join(ROOT, "devices"))
                   if os.path.isfile(os.path.join(ROOT, "devices", d, "device.json")))
    if name not in known:
        raise PushError(f"the device says it is {name!r}, which is not in devices/: nothing is pushed")
    chip = locks.read(ROOT, f"devices/{name}/device.json")["chip"]
    if facts.get("CHIP") != chip:
        raise PushError(f"the device's image is for the {facts.get('CHIP')!r}, but devices/{name} has the {chip}")
    return name, chip


# ------------------------------------------------------------ the commands ---

def plan(files, found):
    """(to put, already there, left out) of files, against what the device has."""
    put, same, left = [], [], []
    for f in files:
        have = found[f.rel]
        if have in ("link", "other"):
            raise PushError(f"/{f.rel} is a link or a folder on the device: not replaced")
        if have == f.sha256:
            same.append(f)
        elif have == "absent" and f.optional:
            left.append(f)
        else:
            put.append(f)
    return put, same, left


def size(n):
    return f"{n / 1048576:.1f} MiB" if n >= 1048576 else f"{n / 1024:.1f} KiB" if n >= 1024 else f"{n} bytes"


def push(dev, args):
    facts, _ = dev.probe()
    name, chip = device_of(facts)
    print(f"{name} ({chip}), PaperPlane {facts.get('VERSION')}, build {facts['build']} on {facts['part']}")
    if facts["state"] == "other":
        raise PushError("the files kept on the device belong to another system: tools/dev push --status")
    if facts["busy"] and not args.dry_run:
        raise PushError(facts["busy"])
    targets = Targets(name, chip, args.menu, args.rebuild)
    files, needs = {}, set()
    for target in args.targets:
        found, need = targets.resolve(target)
        for f in found:
            if f.rel in files and files[f.rel].sha256 != f.sha256:
                raise PushError(f"/{f.rel} comes from two targets with different contents")
            files[f.rel] = f
        needs.add(need)
    bad = [r for r in files if not re.fullmatch(r"[^\n\r\\]+", r)]
    if bad:
        raise PushError(f"{bad[0]!r}: a name the device's tools cannot take")
    _, there = dev.probe(sorted(files))
    put, same, left = plan([files[r] for r in sorted(files)], there)
    for f in put:
        print(f"   {'add    ' if there[f.rel] == 'absent' else 'replace'} /{f.rel} ({size(len(f.data))})")
    if same:
        print(f"   {len(same)} file(s) already the same")
    for f in left:
        print(f"   /{f.rel}: not on this image, left out")
    need = "+".join(sorted(needs - {NONE}, reverse=True)) or NONE
    if not put:
        print("Nothing to push.")
        if facts["mode"] == "ro" or args.dry_run:
            return 0
        print("The root is still writable from a push that was cut off: finishing that.")
        rc, _ = dev.call(["settle", facts["build"], need], show=True)
        return ended(rc, rc == 0)
    kib = sum(-(-len(f.data) // 4096) * 4 for f in put)
    print(f"   {len(put)} file(s), {size(kib * 1024)}; {size(int(facts['root_kb']) * 1024)} free on the root")
    # The files wait in memory (/run) until the root is writable.
    room = min(int(facts["run_kb"]), int(facts.get("mem_kb", 0)) // 2)
    if kib > room:
        raise PushError(f"too much at once for the device's memory ({size(room * 1024)}): push fewer packages at a time")
    if args.dry_run:
        print("Dry run: nothing changed.")
        return 0
    sums = "".join(f"{f.sha256}  {f.rel}\n" for f in put).encode()
    rc, out = dev.call(["push", facts["build"], need],
                       [("sums", sums, 0o644)] + [("files/" + f.rel, f.data, f.mode) for f in put], show=True)
    if rc == 0 and need == NONE:
        print("Used from the next game's start.")
    return ended(rc, "pushed" in out)


def ended(rc, done):
    if rc == 255 and not done:
        print("push: the connection was cut. The device finishes a swap it has begun; look with --status, then push "
              "again or --undo.", file=sys.stderr)
        return 2
    return rc


def undo(dev):
    facts, _ = dev.probe()
    rc, out = dev.call(["undo", facts["build"]], show=True)
    return ended(rc, "undone" in out or "nothing to undo" in out)


def status(dev):
    rc, out = dev.call(["status"])
    if rc or not out:
        raise PushError(f"{dev.host} does not answer as a PaperPlane device")
    lines = [l.split(" ", 1) for l in out]
    n = 0
    for word, rest in ((l + [""])[:2] for l in lines):
        if word == "system":
            print(f"build {rest.replace(' ', ' on ')}")
        elif word == "other":
            print(f"Files kept for another system ({rest}): they are never put onto this one.")
            n += 1
        elif word == "mode":
            print("The root is WRITABLE: a push was cut off. Run --undo, or push again.")
        elif word == "running":
            print("A push or undo is running on the device now.")
        elif word == "old":
            print("Replaced files wait for their programs to end: after a restart the next push or undo removes them.")
        elif word == "file":
            how, path = rest.split(" ", 1)
            print(f"   {how:<10} /{path}")
            n += 1
    if not n:
        print("Nothing is replaced: the system is as its image made it.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tools/dev push", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("targets", nargs="*", metavar="TARGET")
    ap.add_argument("--to", default=os.environ.get("PP_PUSH_HOST"), metavar="[USER@]HOST[:PORT]")
    ap.add_argument("--key", metavar="FILE")
    ap.add_argument("--menu", default=os.environ.get("PAPERPLANE_MENU") or os.path.join(ROOT, "..", "paperplane-menu"),
                    help=argparse.SUPPRESS)
    ap.add_argument("--rebuild", choices=("quick", "full", "none"), default="none")
    what = ap.add_mutually_exclusive_group()
    what.add_argument("--undo", action="store_true")
    what.add_argument("--status", action="store_true")
    what.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(line_buffering=True)  # in order with the builds' output and the errors
    if bool(args.targets) == (args.undo or args.status):
        ap.error("name what to push" if not args.targets else "--undo and --status take no TARGET: they are for all")
    if not args.to:
        ap.error("--to [USER@]HOST[:PORT], or PP_PUSH_HOST")
    args.menu = os.path.abspath(args.menu)
    try:
        dev = Device(args.to, args.key)
        return undo(dev) if args.undo else status(dev) if args.status else push(dev, args)
    except (PushError, common.BuildError) as exc:
        print(f"push: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
