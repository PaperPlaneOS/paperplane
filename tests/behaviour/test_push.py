#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests of tools/push.py and its device side, tools/device/pppush.sh (tools/dev push).

    python3 -I tests/behaviour/test_push.py

Places, Host: where each package goes on each chip's root, and what is refused, without a device.
Script, Cut: pppush.sh with the image's own BusyBox on a stand-in root in an arm64 container (tests/behaviour/push/drive.sh):
undo gives back the same tree, after repeated pushes and after a stop before every program the script runs. The stops
run where containers are not emulated (an x86-64 computer needs the base image for amd64 too); else only every sixth."""
import concurrent.futures
import contextlib
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path[:0] = [os.path.join(ROOT, "tools"), ROOT]
import locks  # noqa: E402
import push  # noqa: E402  (tools/push.py)
from image import common  # noqa: E402

with open(os.path.join(ROOT, "sdk", "musl", "sdk.json")) as fh:
    BASE_IMAGE = json.load(fh)["base_image"]
MENU = os.environ.get("PAPERPLANE_MENU") or os.path.join(ROOT, "..", "paperplane-menu")
CHIPS = sorted(c for c in os.listdir(os.path.join(ROOT, "chips"))
               if os.path.isfile(os.path.join(ROOT, "chips", c, "chip.json")))


def package_pins(node, path=()):
    """Every pin of a package's program in a chip's chip.json, with where it is."""
    if isinstance(node, dict):
        if isinstance(node.get("package"), str) and ("output" in node or "member" in node):
            yield path, node
        for k, v in node.items():
            yield from package_pins(v, path + (k,))


class Places(unittest.TestCase):
    def test_every_pinned_program_has_a_place(self):
        """A program added to a chip's pins without a place here would be refused as if no image had it."""
        for chip in CHIPS:
            pins = locks.read(ROOT, f"chips/{chip}/chip.json")
            places = push.chip_places(pins)
            for path, pin in package_pins(pins):
                known = [(p.get("output"), p.get("member")) for p, *_ in places.get(pin["package"], [])]
                self.assertIn((pin.get("output"), pin.get("member")), known, f"{chip} {'/'.join(path)}")

    def test_places_are_the_builders(self):
        for chip in CHIPS:
            places = push.chip_places(locks.read(ROOT, f"chips/{chip}/chip.json"))
            self.assertEqual([r for _p, r, *_ in places["ppupdate"]], [common.UPDATE_TOOL])
            self.assertEqual([r for _p, r, *_ in places["dropbear"]], ["usr/sbin/dropbear"])
            for pin, rel, _mode, _optional in places["tailscale"]:
                self.assertEqual(pin["installed_as"], "/" + rel)

    @unittest.skipUnless(os.path.isfile(os.path.join(MENU, "scripts", "stage_packages.py")), "needs the menu's checkout")
    def test_menu_packages(self):
        menu = push.Menu(MENU)
        for chip in CHIPS:
            places = menu.places(chip)
            self.assertEqual(places["retroarch"], [("retroarch", "retroarch", False)])
            self.assertIn(("mgba_libretro.so", "cores/mgba_libretro.so", False), places["libretro-mgba"])
            for core in menu.stage.cores_of(chip):
                self.assertIn(menu.stage.CORE_PACKAGE[core], places)

    def test_system_files_as_the_builder_copies_them(self):
        t = push.Targets("rg35xx-sp", "h700", MENU)
        files, needs = t.resolve("system/lib/paperplane/ppssh")
        self.assertEqual([(f.rel, f.mode, f.optional) for f in files], [("lib/paperplane/ppssh", 0o755, False)])
        self.assertEqual(needs, push.DEVICE)
        by = {f.rel: f for f in t.resolve("system")[0]}
        self.assertEqual(by["etc/shadow"].mode, 0o600)
        self.assertTrue(by[common.TEXT_MENU_FILES[0]].optional)
        with self.assertRaises(push.PushError):
            t.resolve("system/lib/nothing")

    @unittest.skipUnless(os.path.isfile(os.path.join(MENU, "scripts", "stage_packages.py")), "needs the menu's checkout")
    def test_menu_folder(self):
        """The packed folder's files as the image builder stages them: the zip's, over them the overlay's; no links."""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "release"))
            start = os.path.join(tmp, "overlay", "frontend", "paperplane", "start.sh")
            os.makedirs(os.path.dirname(start))
            with open(start, "w") as out:
                out.write("#!/bin/busybox-boot sh\n")
            path = os.path.join(tmp, "release", "m.zip")
            with zipfile.ZipFile(path, "w") as z:
                for name, mode in (("pp-menu", 0o755), ("Beetle PCE Fast/a.cfg", 0o644)):
                    info = zipfile.ZipInfo(name)
                    info.external_attr = mode << 16
                    z.writestr(info, name)
            spec = {"format": 1, "name": "paperplane", "build_prefix": "pp", "overlay": "overlay", "zip_prefix": "",
                    "release": {"asset": "m.zip", "cache_path": "release/m.zip", "sha256": common.sha256_file(path)},
                    "root_path": "/frontend/paperplane", "files": ["pp-menu", "Beetle PCE Fast/a.cfg"],
                    "links_to_game_partition": ["Saves"], "image_status": "test", "game_partition_dirs": []}
            with open(os.path.join(tmp, "frontend.json"), "w") as out:
                json.dump(spec, out)
            t = push.Targets("rg35xx-sp", "h700", MENU)
            t.menu.run = lambda argv, env: tmp if env["DEVICE"] == "rg35xx-sp" and env["PLATFORM"] == "h700" else None
            files, needs = t.resolve("menu")
        self.assertEqual(needs, push.MENU)
        self.assertEqual([(f.rel[len("frontend/paperplane/"):], f.mode) for f in files],
                         [("Beetle PCE Fast/a.cfg", 0o644), ("pp-menu", 0o755), ("start.sh", 0o755)])

    def test_the_menu_is_built_only_when_its_source_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "scripts"))
            os.makedirs(os.path.join(tmp, "out"))
            with open(os.path.join(tmp, "scripts", "buildstamp.py"), "w") as fh:
                fh.write("import os, sys\nsys.exit(0 if sys.argv[1:] == ['check', 'menu'] and os.path.exists('fresh') else 1)\n")
            built, program = [], os.path.join(tmp, "out", "pp-menu")
            with open(program, "wb") as fh:
                fh.write(b"menu")
            menu = types.SimpleNamespace(path=tmp, root="frontend/paperplane", env=lambda chip, device: dict(os.environ),
                                         run=lambda argv, env: built.append(argv), programs=lambda chip: {"pp-menu": program})
            targets = push.Targets("rg35xx-sp", "h700", tmp)
            targets._menu = menu
            files, needs = targets.menu_programs()
            self.assertEqual((built, needs), ([["sh", "scripts/build_menu.sh"]], push.MENU))
            self.assertEqual([(f.rel, f.data, f.mode) for f in files], [("frontend/paperplane/pp-menu", b"menu", 0o755)])
            open(os.path.join(tmp, "fresh"), "w").close()
            with contextlib.redirect_stdout(io.StringIO()):
                targets.menu_programs()
            self.assertEqual(len(built), 1)

    def test_refused_packages(self):
        t = push.Targets("rg35xx-sp", "h700", MENU)
        for target, why in (("retroarch:rk3326", "another chip"), ("no-such", "no such package"),
                            ("../x", "no such package")):
            with self.assertRaisesRegex(push.PushError, why):
                t.resolve(target)
        if os.path.isdir(MENU):
            with self.assertRaisesRegex(push.PushError, "come with an image"):
                t.resolve("linux")
            with self.assertRaisesRegex(push.PushError, "come with an image"):
                push.Targets("r36s", "rk3326", MENU).resolve("ppbt-audio")  # no Bluetooth audio on this chip


class FakeDevice:
    """push.Device's answers without a device."""
    host = "device.example"

    def __init__(self, **facts):
        self.facts = {"device": "rg35xx-sp", "CHIP": "h700", "VERSION": "0.2.0", "build": "pp-00000001",
                      "part": "/dev/mmcblk0p2", "state": "none", "mode": "ro", "busy": "", "root_kb": "90000", "run_kb": "400000",
                      "mem_kb": "700000", **facts}
        self.has, self.calls = {}, []

    def probe(self, paths=()):
        return self.facts, {p: self.has.get(p, "absent") for p in paths}

    def call(self, args, entries=(), show=False):
        self.calls.append((args, dict((n, d) for n, d, _m in entries)))
        return 0, ["pushed"]


class Host(unittest.TestCase):
    def push(self, dev, *targets, dry=False):
        import argparse
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = push.push(dev, argparse.Namespace(targets=targets, dry_run=dry, menu=MENU, rebuild="none"))
        return rc, out.getvalue()

    def test_addresses(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, os.environ["PP_CACHE"] = os.environ.get("PP_CACHE"), tmp
            try:
                for to, want in (("a.example", ("root", "a.example", "22")), ("me@10.0.0.1:2222", ("me", "10.0.0.1", "2222")),
                                 ("[fe80::1]:22", ("root", "fe80::1", "22"))):
                    d = push.Device(to)
                    self.assertEqual((d.user, d.host, d.port), want)
                    self.assertIn("StrictHostKeyChecking=accept-new", d.argv(""))
                # Every emulated device answers there, each with a host key of its own: none is kept.
                self.assertIn("UserKnownHostsFile=/dev/null", push.Device("127.0.0.1:2222").argv(""))
                for bad in ("", "-oProxyCommand=x", "a b", "a:0", "a:99999", "a;b", "x@-y"):
                    with self.assertRaises(push.PushError, msg=bad):
                        push.Device(bad)
            finally:
                if old is None:
                    del os.environ["PP_CACHE"]
                else:
                    os.environ["PP_CACHE"] = old

    def test_unknown_or_wrong_device(self):
        for facts, why in (({"device": "gameboy"}, "not in devices/"), ({"device": ""}, "not in devices/"),
                           ({"CHIP": "rk3326"}, "is for the 'rk3326'"), ({"busy": "a game is running"}, "a game"),
                           ({"state": "other"}, "another system")):
            dev = FakeDevice(**facts)
            with self.assertRaisesRegex(push.PushError, why):
                self.push(dev, "system/lib/paperplane/ppssh")
            self.assertEqual(dev.calls, [])

    def test_only_what_differs_is_sent(self):
        dev = FakeDevice()
        rel = "lib/paperplane/ppssh"
        same = push.File("lib/paperplane/ppwifi", push.read(os.path.join(ROOT, "system/lib/paperplane/ppwifi")))
        dev.has = {rel: "0" * 64, same.rel: same.sha256}
        rc, out = self.push(dev, "system/" + rel, "system/" + same.rel)
        self.assertEqual(rc, 0)
        (args, sent), = dev.calls
        self.assertEqual(args, ["push", "pp-00000001", "device"])
        self.assertEqual(sorted(sent), ["files/" + rel, "sums"])
        self.assertIn("1 file(s) already the same", out)
        # Nothing left to send, then a dry run: no call.
        dev.calls.clear()
        self.push(dev, "system/" + same.rel)
        self.push(dev, "system/" + rel, dry=True)
        self.assertEqual(dev.calls, [])
        # The same after a push that was stopped with the root writable: the device ends it.
        dev.facts["mode"] = "rw"
        self.push(dev, "system/" + same.rel)
        self.assertEqual([args for args, _sent in dev.calls], [["settle", "pp-00000001", "device"]])

    def test_links_memory_and_kit_files(self):
        dev = FakeDevice()
        dev.has = {"lib/paperplane/ppssh": "link"}
        with self.assertRaisesRegex(push.PushError, "link"):
            self.push(dev, "system/lib/paperplane/ppssh")
        with self.assertRaisesRegex(push.PushError, "memory"):
            self.push(FakeDevice(run_kb="4"), "system/lib/paperplane/ppssh")
        dev = FakeDevice()
        _rc, out = self.push(dev, "system/" + common.TEXT_MENU_FILES[0])
        self.assertIn("left out", out)
        self.assertEqual(dev.calls, [])


def have_container():
    return shutil.which("docker") and \
        subprocess.run(["docker", "image", "inspect", BASE_IMAGE], capture_output=True).returncode == 0


HEAD = """
. /d/drive.sh
stand_in
payload one usr/sbin/tool second "frontend/paperplane/Beetle PCE Fast/a b.cfg" changed usr/share/new/deep/file added
payload two usr/sbin/tool third lib/paperplane/part.sh other usr/share/new/more also
tree >/t/before
back() { tree >/t/after; cmp -s /t/before /t/after && echo same || { echo different; $B diff /t/before /t/after | grep '^[-+]' | head -n 6; }; }
"""

SCRIPT = HEAD + r"""
send - status; say "clean $RC $(tr '\n' ' ' </t/out)"
send one push pp-00000001 none; say "push $RC $MODE $(cat $ROOT/usr/sbin/tool) $(cat $ROOT/usr/share/new/deep/file)"
send - status; say "status $(tr '\n' ' ' </t/out)"
send two push pp-00000001 device; say "again $RC $MODE $(cat $ROOT/usr/sbin/tool) $(cat $ROOT/.paperplane-push/kept/usr/sbin/tool)"
send one push pp-00000001 none; say "third $RC $MODE $(cat $ROOT/usr/sbin/tool)"
send - undo pp-00000001; say "undo $RC $MODE $(back)"; say "undo-says $(tr '\n' ' ' </t/out)"
send - undo pp-00000001; say "undo-again $RC $MODE $(back) $(cat /t/out)"

send one push pp-0000000f none; say "wrong-build $RC $(back) $(cat /t/out)"
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/root 1000 999 1 99%% /\n' >/t/df
send one push pp-00000001 none; say "low-space $RC $MODE $(back) $(cat /t/out)"; rm /t/df
sh -c 'printf retroarch >/proc/$$/comm; echo $$ >/t/game; while :; do sleep 1; done' & game=$!
until [ -s /t/game ]; do sleep 0.1; done
send one push pp-00000001 none; say "game $RC $(back) $(cat /t/out)"
send - undo pp-00000001; say "game-undo $RC $(cat /t/out)"
kill $game; wait $game 2>/dev/null
: >/t/run/paperplane/shutting_down
send one push pp-00000001 none; say "switching-off $RC $(back)"; rm /t/run/paperplane/shutting_down

payload link usr/games/x bad; send link push pp-00000001 none; say "through-link $RC $(back) $(cat /t/out)"
payload linked roms bad; send linked push pp-00000001 none; say "at-link $RC $(back) $(cat /t/out)"
payload games mnt/games/x bad; send games push pp-00000001 none; say "games-card $RC $(back) $(cat /t/out)"
echo "/dev/mmcblk0p9 /lib/paperplane ext4 rw" >/t/more; cat /t/more >>/t/facts/mounts
send two push pp-00000001 none; say "other-mount $RC $(back) $(cat /t/out)"; echo "/dev/root / ext4 ro" >/t/facts/mounts
payload torn usr/sbin/tool whole; echo x >/t/p/torn/files/usr/sbin/tool
send torn push pp-00000001 none; say "torn $RC $(back) $(cat /t/out)"
mkdir /t/run/paperplane-push.lock; sh -c 'echo $$ >/t/run/paperplane-push.lock/pid; : pppush; while :; do sleep 1; done' pppush & holder=$!
until [ -s /t/run/paperplane-push.lock/pid ]; do sleep 0.1; done
send one push pp-00000001 none; say "locked $RC $(back) $(cat /t/out)"; kill $holder; wait $holder 2>/dev/null
send one push pp-00000001 none; say "stale-lock $RC $MODE"

# The other slot's or an updated system's files are never mixed with this one's.
build pp-00000002
send - undo pp-00000002; say "other-system $RC $(cat $ROOT/usr/sbin/tool) $(cat /t/out)"
send two push pp-00000002 none; say "other-system-push $RC $(cat $ROOT/usr/sbin/tool)"
build pp-00000001
sed -i s/p2/p4/ /t/facts/cmdline
send - undo pp-00000001; say "other-slot $RC $(cat $ROOT/usr/sbin/tool)"
sed -i s/p4/p2/ /t/facts/cmdline
# A damaged original is not put back.
cp $ROOT/.paperplane-push/kept/usr/sbin/tool /t/good; echo bad >$ROOT/.paperplane-push/kept/usr/sbin/tool
send - undo pp-00000001; say "damaged $RC $(cat $ROOT/usr/sbin/tool) $(cat /t/out)"
cat /t/good >$ROOT/.paperplane-push/kept/usr/sbin/tool; touch -d "2026-11-07 00:00:00" $ROOT/.paperplane-push/kept/usr/sbin/tool

# A pushed file that a program has open keeps a name until it closes it.
sleep 1000 <$ROOT/usr/sbin/tool & open=$!
send two push pp-00000001 none; say "open $RC $(cat $ROOT/.paperplane-push/old/1) $(tail -n 1 /t/out)"
send - status; say "open-status $(grep -c '^old$' /t/out)"
kill $open; wait $open 2>/dev/null
send - undo pp-00000001; say "closed $RC $MODE $(back)"

# Stopped with every file in place and the root writable.
send one push pp-00000001 none; echo "/dev/root / ext4 rw" >/t/facts/mounts
send - status; say "writable $(grep -c '^mode rw$' /t/out)"
send - settle pp-00000001 none; say "settled $RC $MODE $(cat $ROOT/usr/sbin/tool)"
send - undo pp-00000001

: >/t/mount-fails
send one push pp-00000001 none; say "no-remount $RC $(back) $(cat /t/out)"; rm /t/mount-fails

# The menu: boot.sh's part is played by a session that starts it again.
cat >/t/menu.sh <<'M'
printf pp-menu >/proc/$$/comm
echo start >>/t/starts
while :; do sleep 0.1; done
M
setsid sh -c 'echo $$ >/t/run/paperplane/frontend.pid; while :; do sh /t/menu.sh; done' >/dev/null 2>&1 &
until [ -s /t/starts ]; do sleep 0.1; done
send one push pp-00000001 menu; say "menu $RC $MODE $(wc -l </t/starts) $(tail -n 1 /t/out)"
send - undo pp-00000001; say "menu-undo $RC $MODE $(wc -l </t/starts) $(back) $(tail -n 1 /t/out)"
say "violations $(wc -l </t/violations) $(head -n 3 /t/violations)"
say "left $(ls /t/run)"
"""

# Each: a stop before program 1, 2, 3 ... of one command, then the way out, until the command ends by itself.
CUTS = {
    "undo after a cut push": 'cut one push; send - undo pp-00000001',
    "push again after a cut push": 'cut one push; send one push pp-00000001 none; pushed; send - undo pp-00000001',
    "undo after a cut undo": 'send one push pp-00000001 none; cut - undo; send - undo pp-00000001',
    "undo after a cut second push":
        'send one push pp-00000001 none; cut two push TERM; [ "$MODE" = ro ] || say "bad $k left $MODE"; '
        'send - undo pp-00000001',
}
CUT = HEAD + r"""
cut() { stop_at $k $3; send $1 $2 pp-00000001 none; stop_at 0; first=$COUNT; }
pushed() { [ "$RC" = 0 ] && [ "$(cat $ROOT/usr/sbin/tool)" = second ] || say "bad $k push again: $RC $(cat /t/out)"; }
k=__START__
while :; do
    first=0
    __STEPS__
    r=$(back)
    [ "$RC $MODE $r" = "0 ro same" ] || { say "bad $k: $RC $MODE $r $(cat /t/out)"; break; }
    [ "$first" -ge "$k" ] || break
    k=$((k + __STRIDE__))
done
[ ! -s /t/violations ] || say "bad violations $(head -n 3 /t/violations)"
say "ended $k"
"""


@unittest.skipUnless(have_container(), "needs Docker and the musl SDK's base image")
class Container(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-push-test-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        pins = locks.read(ROOT, "chips/h700/chip.json")
        path = os.path.join(cls.tmp, "busybox")
        with open(path, "wb") as out:
            out.write(common.extract_deb_member(common.busybox_deb(ROOT, pins["busybox"]), "./usr/bin/busybox"))
        os.chmod(path, 0o755)

    @classmethod
    def run_script(cls, name, text, platform="linux/arm64", bb=None):
        path = os.path.join(cls.tmp, name + ".sh")
        with open(path, "w") as out:
            out.write(text)
        r = subprocess.run(
            ["docker", "run", "--rm", "--init", "--pull=never", "--platform", platform, "--network", "none",
             "--tmpfs", "/t:exec", "-v", (bb or cls.tmp) + ":/bb:ro", "-v", path + ":/t.sh:ro",
             "-v", os.path.join(ROOT, "tools", "device") + ":/td:ro",
             "-v", os.path.join(ROOT, "tests", "behaviour", "push") + ":/d:ro", BASE_IMAGE, "/bb/busybox", "sh", "/t.sh"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)  # hang guard
        return r.stdout, r.stderr


class Script(Container):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.out, cls.err = cls.run_script("script", SCRIPT)
        cls.lines = {}
        key = None
        for line in cls.out.splitlines():
            if line.startswith("@@ "):
                key, _, rest = line[3:].partition(" ")
                cls.lines[key] = rest
            elif key:
                cls.lines[key] += "\n" + line

    def is_(self, key, want):
        self.assertIn(key, self.lines, self.out + self.err)
        self.assertEqual(self.lines[key][:len(want)], want, f"{key}: {self.lines[key]}")

    def says(self, key, want):
        self.assertIn(want, self.lines.get(key, ""), key)

    def test_push_and_undo(self):
        self.is_("clean", "0 system pp-00000001 /dev/mmcblk0p2 ")
        self.is_("push", "0 ro second added")
        self.says("status", "file replaced usr/sbin/tool")
        self.says("status", "file added usr/share/new/deep/file")
        self.is_("again", "0 ro third first")
        self.is_("third", "0 ro second")
        self.is_("undo", "0 ro same")
        self.says("undo-says", "Restart the device")
        self.is_("undo-again", "0 ro same nothing to undo")

    def test_refused_with_nothing_changed(self):
        for key, why in (("wrong-build", "runs build pp-00000001"), ("low-space", "not enough room"),
                         ("game", "retroarch"), ("switching-off", ""), ("through-link", "/usr/games is a link"),
                         ("at-link", "not a regular file"), ("games-card", "not a place of the root"),
                         ("other-mount", "another file system"), ("torn", "did not arrive whole"),
                         ("locked", "another push"), ("no-remount", "could not be made writable")):
            with self.subTest(key):
                self.is_(key, "1 ")
                self.says(key, "same")
                self.says(key, why)
        self.is_("game-undo", "1 ")
        self.is_("stale-lock", "0 ro")

    def test_another_systems_files_stay_out(self):
        self.is_("other-system", "1 second")
        self.is_("other-system-push", "1 second")
        self.is_("other-slot", "1 second")
        self.is_("damaged", "1 second")

    def test_open_files(self):
        self.is_("open", "0 second 1 replaced file(s) stay")
        self.is_("open-status", "1")
        self.is_("closed", "0 ro same")

    def test_settle(self):
        self.is_("writable", "1")
        self.is_("settled", "0 ro second")

    def test_menu_restarts(self):
        self.is_("menu", "0 ro 2 The menu was restarted.")
        self.is_("menu-undo", "0 ro 3 same The menu was restarted.")

    def test_root_changes_only_while_writable(self):
        self.is_("violations", "0 ")
        self.is_("left", "paperplane")


class Cut(Container):
    def native(self):
        """(platform, folder of its BusyBox) for containers that run without emulation, or None."""
        arch = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine())
        if arch == "arm64":
            return "linux/arm64", None
        r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", f"linux/{arch}", "--network", "none",
                            BASE_IMAGE, "cat", "/bin/busybox"], stdin=subprocess.DEVNULL, capture_output=True)
        if r.returncode or r.stdout[:4] != b"\x7fELF" or r.stdout[18] != 62:
            return None
        folder = os.path.join(self.tmp, "native")
        os.makedirs(folder)
        with open(os.path.join(folder, "busybox"), "wb") as out:
            out.write(r.stdout)
        os.chmod(out.name, 0o755)
        return f"linux/{arch}", folder

    def test_a_stop_before_every_program(self):
        """Each of CUTS over the programs of the command."""
        native = self.native()
        where, starts, stride = native or ("linux/arm64", None), 2 if native else 1, 2 if native else 6
        jobs = {}
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            for i, (name, steps) in enumerate(CUTS.items()):
                for start in range(1, starts + 1):
                    text = CUT.replace("__STEPS__", steps).replace("__START__", str(start)) \
                        .replace("__STRIDE__", str(stride))
                    jobs[name, start] = pool.submit(self.run_script, f"cut-{i}-{start}", text, *where)
        for (name, start), job in jobs.items():
            out, err = job.result()
            with self.subTest(name, start=start):
                self.assertNotIn("@@ bad", out, out + err)
                ended = [int(line.split()[2]) for line in out.splitlines() if line.startswith("@@ ended ")]
                self.assertTrue(ended and ended[0] > 25, out + err)


if __name__ == "__main__":
    unittest.main()
