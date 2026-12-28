#!/usr/bin/env python3
"""The RK3326 root's Ports (image/ports.py, shared with the H700): what it writes on a small staged root of stand-in
files, the GL names that lead to the root's glvnd, and the chip part's Ports pins.

Run with: python3 -I tests/integration/test_rk3326_ports.py

Host only, standard library only. The load check of real ELF files runs in every image build with Ports.
"""

import json
import os
import sys
import tempfile
import unittest
from xml.etree import ElementTree

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, ROOT)  # image/
from image.boot import rockchip as builder  # noqa: E402
root_lib = sys.modules["image.root"]
from image import ports, common  # noqa: E402

LIB = "usr/lib/aarch64-linux-gnu"


def write(stage, rel, data=b"x", link=None):
    path = os.path.join(stage, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if link is not None:
        os.symlink(link, path)
    else:
        with open(path, "wb") as fh:
            fh.write(data)


def stand_in_ports() -> dict:
    """The three trees, the least the stage needs: the programs, the SDL libraries, libopenal."""
    libs = {"usr/bin/bash": {"data": b"bash", "mode": 0o755}, "usr/bin/python3.13": {"data": b"py", "mode": 0o755},
            f"{LIB}/libopenal.so.1": {"data": b"openal", "mode": 0o644}}
    build = {f"{LIB}/{n}": {"data": n.encode(), "mode": 0o644} for n in ports.PORTS_SDL_LIBS}
    extra = {f"{LIB}/libjpeg.so.8": {"data": b"jpeg", "mode": 0o644}}
    return {k: {"files": v, "manifest": f"manifest/{k}.json", "manifest_sha256": "0" * 64}
            for k, v in (("libs", libs), ("build", build), ("extra", extra))}


def stand_in_root(stage):
    """A games root as stage_games leaves it: libc, glvnd's GL front ends at Debian's paths."""
    write(stage, f"{LIB}/libc.so.6", b"libc")
    for name in ("libEGL.so.1", "libGLESv2.so.2", "libGLESv1_CM.so.1"):
        write(stage, f"{LIB}/{name}", name.encode())
    os.makedirs(os.path.join(stage, "bin"))
    write(stage, "lib/aarch64-linux-gnu", link="../usr/lib/aarch64-linux-gnu")


class Stage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stage = self.tmp.name
        stand_in_root(self.stage)

    def tearDown(self):
        self.tmp.cleanup()

    def test_writes_the_trees_links_and_os_release(self):
        report = ports.stage_ports(self.stage, stand_in_ports(), ["awk", "sed"], False)
        links = report["links"]
        # GL from the root's glvnd, not a frontend's ml/mesa.
        self.assertEqual(links[f"/{LIB}/libEGL.so"]["target"], "libEGL.so.1")
        self.assertEqual(links[f"/{LIB}/libGLESv2.so"]["target"], "libGLESv2.so.2")
        self.assertEqual(links[f"/{LIB}/libGLESv1_CM.so"]["target"], "libGLESv1_CM.so.1")
        self.assertFalse([t for t in links.values() if "/ml/" in t["target"]])
        # SDL2 by its unversioned name, which SoLoud (Apotris's sound) opens: without it Apotris crashes on a game's start.
        self.assertEqual(links[f"/{LIB}/libSDL2.so"]["target"], "libSDL2-2.0.so.0")
        with open(os.path.join(self.stage, LIB, "libSDL2.so"), "rb") as fh:
            self.assertEqual(fh.read(), b"libSDL2-2.0.so.0")
        self.assertEqual(links["/bin/bash"]["target"], "/usr/bin/bash")
        self.assertEqual(links["/roms"]["target"], "/mnt/games/Roms")
        self.assertEqual(links["/usr/bin/awk"]["target"], "/bin/busybox")
        with open(os.path.join(self.stage, "etc", "os-release")) as fh:
            self.assertIn('NAME="PaperPlane"', fh.read())

    def test_fontconfig_gets_the_frontend_s_fonts(self):
        """Without /etc/fonts/fonts.conf fontconfig finds no font, and a port that asks it for one shows no text."""
        report = ports.stage_ports(self.stage, stand_in_ports(), [], False)
        self.assertEqual(report["files"]["/etc/fonts/fonts.conf"]["from"], "fonts")
        conf = ElementTree.parse(os.path.join(self.stage, "etc", "fonts", "fonts.conf")).getroot()
        self.assertEqual(conf.tag, "fontconfig")
        self.assertEqual([d.text for d in conf.findall("dir")], ["/frontend/paperplane/assets/pkg"])
        self.assertEqual([d.text for d in conf.findall("cachedir")], ["/tmp/fontconfig"], "the root is read-only")

    def test_os_release_from_elsewhere_is_refused(self):
        write(self.stage, "etc/os-release", b"NAME=Other\n")
        with self.assertRaisesRegex(common.BuildError, "etc/os-release is on the root before the Ports files"):
            ports.stage_ports(self.stage, stand_in_ports(), [], False)

    def test_a_gl_name_that_leads_nowhere_is_refused(self):
        os.unlink(os.path.join(self.stage, LIB, "libEGL.so.1"))
        with self.assertRaisesRegex(common.BuildError, "libEGL.so leads to no file on the root"):
            ports.stage_ports(self.stage, stand_in_ports(), [], False)


class Gamepad(unittest.TestCase):
    """The device's gamepad for SDL, one line made from the device data (image/ports.py gamepad_line; the image's
    /usr/share/paperplane/gamecontrollerdb.txt, SDL_GAMECONTROLLERCONFIG_FILE), in place of lines built into SDL by
    patches: SDL's button and axis numbers from the codes."""
    LINES = {
        "a10mini-v4": "1900bb3e4b4800000011000000010000,GO-Super Gamepad,crc:3ebb,a:b1,b:b0,back:b12,dpdown:b9,dpleft:b10,"
                      "dpright:b11,dpup:b8,guide:b16,leftshoulder:b4,leftstick:b14,lefttrigger:b6,leftx:a0,lefty:a1,"
                      "rightshoulder:b5,rightstick:b15,righttrigger:b7,rightx:a2,righty:a3,start:b13,x:b2,y:b3,"
                      "platform:Linux,\n",
        "rg-sp": "19007b94010000000100000000010000,gpio-keys-gamepad,crc:947b,a:b1,b:b0,back:b8,dpdown:b12,dpleft:b13,"
                 "dpright:b14,dpup:b11,guide:b10,leftshoulder:b4,lefttrigger:b6,leftx:a0,lefty:a1,rightshoulder:b5,"
                 "righttrigger:b7,start:b9,x:b3,y:b2,platform:Linux,\n"}

    def test_every_device_s_line(self):
        for device, line in dict(self.LINES, r36s=self.LINES["a10mini-v4"], rg34xx=self.LINES["rg-sp"]).items():
            self.assertEqual(ports.gamepad_line(common.device_data(ROOT, device)["data"]["input"], device), line, device)

    def test_a_one_stick_device_s_line_maps_one_stick(self):
        """A device with one stick (capabilities.sticks 1, the RG40XX V's shape: the RG40XXH's gamepad with the left
        stick's axes only): SDL gets leftx and lefty and no right stick, whatever axes the joypad reports beside them."""
        inp = json.loads(json.dumps(common.device_data(ROOT, "rg40xxh")["data"]["input"]))
        two = ports.gamepad_line(inp, "rg40xxh")
        self.assertIn("leftx:a0,lefty:a1,", two)
        self.assertIn("rightx:a2,righty:a3,", two)
        inp["gamepad"]["axes"] = {"leftx": 0, "lefty": 1}
        one = ports.gamepad_line(inp, "rgone")
        self.assertIn("leftx:a0,lefty:a1,", one)
        self.assertNotIn("right" + "x", one)
        self.assertNotIn("right" + "y", one)
        self.assertEqual(one.replace("leftx:a0,lefty:a1,", ""), two.replace("leftx:a0,lefty:a1,", "").replace(
            "rightx:a2,righty:a3,", ""))

    def test_a_label_that_is_not_the_device_s_code_is_refused(self):
        inp = json.loads(json.dumps(common.device_data(ROOT, "rg-sp")["data"]["input"]))
        inp["gamepad"]["buttons"]["x"] = 307
        with self.assertRaisesRegex(common.BuildError, "buttons.x is not input.x_code"):
            ports.gamepad_line(inp, "rg-sp")
        del inp["gamepad"]
        with self.assertRaisesRegex(common.BuildError, "input.gamepad is missing"):
            ports.gamepad_line(inp, "rg-sp")


class Pins(unittest.TestCase):
    def setUp(self):
        self.pins = builder.load_pins()

    def test_the_pins_name_the_h700s_three_trees(self):
        h700 = locks.read(ROOT, "chips/h700/chip.json")["ports"]
        found = ports.load_ports_pins(self.pins, builder.MANIFEST)
        for key in ("libs", "build", "extra"):
            self.assertEqual(found[key], h700[key], key)

    def test_loop_and_squashfs_with_their_closure_for_the_g7_kernel(self):
        mods = self.pins["ports"]["modules"]["g7"]
        self.assertEqual(sorted(os.path.basename(p) for p in mods),
                         ["loop.ko", "lz4_decompress.ko", "lzo_decompress.ko", "squashfs.ko", "xxhash.ko",
                          "zlib_inflate.ko", "zstd_common.ko", "zstd_decompress.ko"])

    def test_a_frontend_with_ports_not_a_bool_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "frontend.json"), "w") as fh:
                json.dump({"name": "demo", "overlay": "overlay", "ports": "yes"}, fh)
            os.makedirs(os.path.join(tmp, "overlay", "frontend", "demo"))
            with open(os.path.join(tmp, "overlay", "frontend", "demo", "start.sh"), "w") as fh:
                fh.write("#!/bin/sh\n")
            with self.assertRaisesRegex(common.BuildError, "ports must be true or false"):
                root_lib.load_frontend(frontend_dir=tmp)


if __name__ == "__main__":
    unittest.main()
