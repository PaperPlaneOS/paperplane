#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Host tests for the emulator's own data (tools/devenv/emulate/emulate.py): nothing is started.

Run with: python3 -I tests/unit/test_emulate.py

Every device in devices/ must give the emulator a screen, a gamepad and a command line without a line of code for it;
a card must keep its GAMES when another image is put on it; and nothing the emulator makes may be an image's input.

Host only, standard library only. Writes only a scratch folder (removed afterwards); no bytecode.
"""

import contextlib
import importlib.util
import io
import json
import os
import re
import struct
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HERE = os.path.join(ROOT, "tools", "devenv", "emulate")
spec = importlib.util.spec_from_file_location("emulate", os.path.join(HERE, "emulate.py"))
emulate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(emulate)
controls = emulate.controls

APPEND = ("root=/dev/mmcblk0p${pp_slot} ${pp_bc} rootfstype=ext4 rootwait ro init=/init console=tty0 quiet "
          "video=HDMI-A-1:d frontend=paperplane pp_rotate=90 pp_screen=480x640 pp_panel=${panel_boot}")


def sector0(parts):
    raw = bytearray(512)
    for number, (first, count) in parts.items():
        struct.pack_into("<8xII", raw, 446 + 16 * (number - 1), first, count)
    raw[510:] = b"\x55\xaa"
    return bytes(raw)


class Devices(unittest.TestCase):
    def test_every_device_has_a_screen_and_a_whole_gamepad(self):
        self.assertTrue(emulate.device_names())
        for name in emulate.device_names():
            with self.subTest(name):
                loaded = emulate.common.device_data(ROOT, name)
                w, h = emulate.screen_size(loaded["data"]["display"])
                self.assertGreaterEqual(w, h)
                conf = emulate.init_conf(loaded["data"], "ssh-ed25519 AAAA emulator").splitlines()
                facts = loaded["facts"]
                self.assertTrue(conf[0].endswith(f" {facts['PP_INPUT_JOYPAD']}"), conf[0])
                self.assertTrue(conf[1].endswith(f" {facts['PP_INPUT_POWER']}"), conf[1])
                self.assertEqual(conf[-1], "sshkey ssh-ed25519 AAAA emulator")
                keys = [tuple(map(int, line.split()[1:])) for line in conf if line.startswith("key ")]
                self.assertEqual(len({k[1] for k in keys}), len(keys), "one keyboard key, two buttons")
                pressed = {k[2] for k in keys if k[0] == 0}
                self.assertEqual(pressed, set(loaded["data"]["input"]["gamepad"]["buttons"].values()))

    def test_the_default_device_is_one(self):
        self.assertIn(emulate.DEFAULT_DEVICE, emulate.device_names())

    def test_a_turned_panel_is_shown_upright(self):
        self.assertEqual(emulate.screen_size({"width_px": 480, "height_px": 640}), (640, 480))
        self.assertEqual(emulate.screen_size({"width_px": 720, "height_px": 720}), (720, 720))


class CommandLine(unittest.TestCase):
    def test_the_images_words_with_the_emulators_screen(self):
        words = emulate.kernel_words(APPEND, (640, 480)).split()
        self.assertEqual([w for w in words if w.startswith("root=")], ["root=/dev/mmcblk0p2"])
        self.assertEqual([w for w in words if w.startswith("pp_screen=")], ["pp_screen=640x480"])
        self.assertEqual([w for w in words if w.startswith("pp_rotate=")], ["pp_rotate=0"])
        self.assertIn("frontend=paperplane", words)
        self.assertFalse([w for w in words if "$" in w or w.startswith(("pp_panel", "video="))])
        self.assertNotIn("virtio_gpu", " ".join(words))
        self.assertIn("virtio_gpu.name=rockchip", emulate.kernel_words(APPEND, (640, 480), "rockchip").split())
        # /dev/console, where the image writes, is the last console= word.
        self.assertEqual([w for w in words if w.startswith("console=")][-1], "console=tty0")

    def test_the_first_entrys_tree_with_the_loaders_variables(self):
        conf = (f"LABEL a\n  FDT /boot/x-${{panel}}-${{memory_type}}.dtb\n  APPEND {APPEND}\n"
                "LABEL b\n  FDT /boot/other.dtb\n  APPEND x\n")
        self.assertEqual(emulate.boot_entry(conf), ("/boot/x-*-*.dtb", APPEND))
        with self.assertRaises(emulate.EmulateError):
            emulate.boot_entry("LABEL a\n")

    def test_ssh_is_the_only_way_in(self):
        command = emulate.qemu_command("/s", "/k", "/d", "x", "cortex-a53", (720, 480), 2300, ["-display", "none"])
        self.assertIn("user,id=net,hostfwd=tcp::2300-:22", command)
        self.assertIn("virtio-gpu-gl-pci,xres=720,yres=480,edid=off,romfile=", command)
        self.assertIn("hda-output,audiodev=snd,mixer=off", command, "its volume controls start muted")
        with open(os.path.join(ROOT, "tools/devenv/host-emulate.sh"), encoding="utf-8") as f:
            self.assertEqual(re.findall(r" -p (\S+)", f.read()), ['127.0.0.1:$_port:$_port"', "127.0.0.1:$_vnc:5900"])


class Screen(unittest.TestCase):
    def test_one_server_for_each_kind_of_screen(self):
        def command(headless, **env):
            return emulate.x_command((640, 480), "PaperPlane: X", headless, env)

        self.assertEqual(command(True, DISPLAY=":0")[0], "Xvfb")
        window = command(False, DISPLAY=":0")
        self.assertIn("PaperPlane: X", window)
        self.assertEqual(window[window.index("-rfbport") + 1], "-1", "the window's server is on no port")
        vnc = command(False, PP_VNC_PASSWORD="x")
        self.assertEqual((vnc[0], vnc[vnc.index("-SecurityTypes") + 1]), ("Xtigervnc", "VncAuth"))
        for one in (command(True), window, vnc):
            self.assertIn(emulate.XDISPLAY, one)
            self.assertEqual(one[one.index("-nolisten") + 1], "tcp")
        with self.assertRaisesRegex(emulate.EmulateError, "--headless"):
            command(False)


    def viewer(self, desktop: str) -> list:
        """The programs of start_viewer for a 720x720 device."""
        with tempfile.TemporaryDirectory() as run, mock.patch.object(emulate, "RUN", run), \
                mock.patch.object(emulate.os, "chown") as chown, mock.patch.object(emulate.subprocess, "Popen") as popen, \
                mock.patch.object(emulate.subprocess, "run", return_value=mock.Mock(stdout=desktop)) as asked, \
                mock.patch.dict(os.environ, PP_DEV_UID="1234", PP_DEV_GID="56"):
            emulate.start_viewer(None, (720, 720), "PaperPlane: X")
            chown.assert_any_call(emulate.VNC_SOCKET, 1234, 56)
            chown.assert_any_call(popen.call_args.kwargs["env"]["HOME"], 1234, 56)
        for call in asked.call_args_list + popen.call_args_list:
            self.assertEqual([call.kwargs[k] for k in ("user", "group", "extra_groups")], [1234, 56, []])
        return [call.args[0] for call in popen.call_args_list]

    def test_the_window_gets_the_devices_size(self):
        for desktop in ("1920 1080\n", ""):
            viewer, resize = self.viewer(desktop)
            self.assertNotIn("-FullScreen=1", viewer)
            self.assertEqual(resize[-4:], [r"^PaperPlane:\ X - TigerVNC$", "windowsize", "720", "720"])

    def test_the_window_fills_a_small_desktop(self):
        for desktop in ("1366 768\n", "700 1200\n"):
            [viewer] = self.viewer(desktop)
            self.assertIn("-FullScreen=1", viewer)


class Steps(unittest.TestCase):
    def test_steps(self):
        self.assertEqual(emulate.parse_steps("down*2 A:1500 wait:20 shot:work/A.png"),
                         [("key", "down", 100)] * 2 + [("key", "x", 1500), ("wait", 20), ("shot", os.path.join(os.path.realpath(emulate.ROOT), "work/A.png"))])
        self.assertEqual(emulate.parse_steps(""), [])

    def test_what_is_not_a_step(self):
        for bad in ("jump", "a*0", "wait:", "wait:x", "shot:", "a:0", "up,down"):
            with self.subTest(bad), self.assertRaises(emulate.EmulateError):
                emulate.parse_steps(bad)

    def test_a_picture_stays_in_the_checkout(self):
        self.assertEqual(emulate.picture_path("work/a.png"), os.path.join(os.path.realpath(ROOT), "work", "a.png"))
        for bad in ("/tmp/a.png", "../a.png", "work/../../a.png", ROOT + "-other/a.png"):
            with self.subTest(bad), self.assertRaises(emulate.EmulateError):
                emulate.picture_path(bad)

    def test_the_documents_have_the_keys(self):
        """docs/development.md and docs/emulator.md show the same table, and its keys are BUTTONS'."""
        tables = []
        for name in ("development.md", "emulator.md"):
            with open(os.path.join(ROOT, "docs", name), encoding="utf-8") as f:
                tables.append(re.search(r"\| Button \| Key \| Controller \|\n(?:\|.*\n)+", f.read())[0])
        self.assertEqual(*tables)
        shown = {}
        for row in tables[0].splitlines()[2:]:
            buttons, keys = (cell.strip().lower().split(", ") for cell in row.strip("|").split("|")[:2])
            shown.update(zip(buttons, keys))
        for button, *_, inputs in emulate.BUTTONS:
            if button not in ("up", "down", "left", "right"):
                self.assertEqual("key:" + shown[button], inputs.split()[0])

    def test_every_key_is_in_the_help(self):
        for name in emulate.QCODES:
            self.assertRegex(emulate.__doc__, rf"\b{name}\b")


class Controls(unittest.TestCase):
    """The keys and controllers (controls.py)."""

    def test_a_button_is_down_while_any_input_is_held(self):
        mapping = controls.read_mapping("")
        for held in ({"key:x"}, {"pad:east"}, {"key:x", "pad:east"}):
            self.assertEqual(controls.pressed(mapping, held), {"a"})
        self.assertEqual(controls.pressed(mapping, {"pad:lsup", "pad:start"}), {"up", "start"})
        self.assertEqual(controls.pressed(mapping, {"key:j"}), set())

    def test_the_default_key_is_the_one_that_carries_the_button(self):
        for button, inputs in controls.DEFAULTS.items():
            self.assertEqual(inputs[0], "key:" + {"ret": "enter"}.get(controls.QCODES[button], controls.QCODES[button]))
        every = [i for inputs in controls.DEFAULTS.values() for i in inputs]
        self.assertEqual(len(every), len(set(every)), "one input, two buttons")
        self.assertLessEqual({i[4:] for i in every if i.startswith("pad:")}, controls.PAD_INPUTS)

    def test_the_screen_has_the_names_on_the_device(self):
        self.assertEqual([controls.TITLES[b] for b in controls.DEFAULTS],
                         "Up Down Left Right A B X Y L1 L2 R1 R2 L3 R3 Select Start Menu".split()
                         + ["Volume down", "Volume up", "Power"])

    def test_the_mapping_file(self):
        mapping = controls.read_mapping("# mine\nA = key:Space  pad:south # both\n")
        self.assertEqual(mapping["a"], ["key:space", "pad:south"])
        self.assertEqual(mapping["b"], ["key:z"], "the file's line takes it from the default")
        self.assertEqual(controls.read_mapping(controls.write_mapping(mapping)), mapping)
        self.assertEqual(controls.read_mapping("power =")["power"], [])
        for bad in ("fire = key:x", "a = x", "a = pad:nose"):
            with self.subTest(bad), self.assertRaisesRegex(ValueError, "line 1"):
                controls.read_mapping(bad)

    def test_menu_without_a_guide_button(self):
        for labels, wanted in (([b[1] for b in controls.BUTTONS], ["key:esc", "pad:guide"]),
                               (["a", "guide"], ["key:esc", "pad:guide", "pad:r3"])):
            self.assertEqual(controls.for_device(controls.read_mapping(""), labels)["menu"], wanted)

    def test_the_mapping_screen(self):
        mapper = controls.Mapper(controls.read_mapping(""), ["up", "a", "b", "x", "y"])

        def press(one, seconds=0.1):
            mapper.held({one}, 1.0)
            mapper.held(set(), 1.0 + seconds)

        press("pad:dpdown")
        self.assertEqual(mapper.mapping["up"], ["key:up", "pad:lsup", "pad:dpdown"], "the key and the stick stay")
        self.assertEqual(mapper.mapping["down"], ["key:down", "pad:lsdown"], "it presses one button only")
        press("key:space")
        self.assertEqual(mapper.mapping["a"], ["pad:east", "key:space"])
        press("key:q", mapper.HOLD)
        self.assertEqual((mapper.button, mapper.mapping["b"]), ("x", ["key:z", "pad:south"]), "skipped")
        mapper.add = True
        press("key:q")
        self.assertEqual(mapper.mapping["x"], ["key:s", "pad:north", "key:q"])
        mapper.held({"pad:l1"}, 2.0)
        mapper.held({"pad:l1", "pad:r1"}, 2.1)
        mapper.held({"pad:r1"}, 2.2)
        self.assertEqual((mapper.button, mapper.mapping["y"][-1]), (None, "pad:l1"), "the first of two counts")

    def test_controllers_by_place(self):
        def after(pad, *events):
            for event in events:
                pad.event(*event)
            return pad.held()

        xbox = {n: (-32768, 32767) for n in (0, 1, 3, 4)} | {2: (0, 255), 5: (0, 255), 16: (-1, 1), 17: (-1, 1)}
        for driver, upper in (("xpad", 0x134), ("hid-generic", 0x134), ("playstation", 0x133), ("nintendo", 0x133)):
            self.assertEqual(after(controls.LinuxPad(driver, xbox), (1, upper, 1)), {"pad:north"}, driver)
        pad = controls.LinuxPad("xpad", xbox)
        self.assertEqual(after(pad, (3, 0, -9000), (3, 1, 9000), (3, 2, 20)), set(), "a worn stick's rest")
        self.assertEqual(after(pad, (3, 0, -32768), (3, 17, -1), (3, 5, 255)), {"pad:lsleft", "pad:dpup", "pad:r2"})
        self.assertEqual(after(pad, (3, 0, 0), (3, 17, 0), (3, 5, 0)), set())
        old = controls.LinuxPad("hid-generic", {n: (0, 255) for n in (0, 1, 2, 5)})
        self.assertEqual(after(old, (3, 2, 255), (3, 5, 128)), {"pad:rsright"}, "a second stick, not triggers")

    def test_the_virtual_controller(self):
        self.assertEqual(controls.pad_steps("east*2 back+start:500 wait:30"),
                         [("east", 100), ("", 100)] * 2 + [("back start", 500), ("", 100), ("", 30)])
        self.assertEqual(controls.pad_line("back start\n"), {"pad:back", "pad:start"})
        for bad in ("a", "east+", "wait", "east:0"):
            with self.subTest(bad), self.assertRaises(ValueError):
                controls.pad_steps(bad)

    def test_windows_and_linux_say_the_same_names(self):
        with open(os.path.join(HERE, "xinput.ps1"), encoding="utf-8") as f:
            names = set(re.findall(r'"((?:dp|l|r)?[a-z0-9]+)(?: )?"', f.read()))
        self.assertLessEqual(controls.PAD_INPUTS - controls.STICK, names)


class Card(unittest.TestCase):
    PARTS = {1: (32768, 524288), 2: (557056, 2097152), 4: (2654208, 2097152)}
    GAMES = (4751360, 12025856)

    def test_a_new_image_keeps_games(self):
        new, old = sector0(self.PARTS), sector0({**self.PARTS, 3: self.GAMES})
        kept = emulate.keep_games(new, old)
        self.assertEqual({n: emulate.partition(kept, n) for n in (1, 2, 3, 4)}, {**self.PARTS, 3: self.GAMES})

    def test_another_layout_starts_again(self):
        old = sector0({**self.PARTS, 2: (557056, 1), 3: self.GAMES})
        new = sector0(self.PARTS)
        self.assertEqual(emulate.keep_games(new, old), new)
        self.assertEqual(emulate.keep_games(new, bytes(512)), new)

    def test_games_never_go_without_a_word(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, card = os.path.join(tmp, "a.img"), os.path.join(tmp, "card.img")
            with open(image, "wb") as f:
                f.write(sector0(self.PARTS) + bytes(512))
            emulate.fill_card(image, card, 1)
            with self.assertRaisesRegex(emulate.EmulateError, "reset"):
                emulate.fill_card(image, card, 2, True)
            with open(card, "r+b") as f:
                f.write(sector0({**self.PARTS, 3: self.GAMES}))
            with open(image, "wb") as f:
                f.write(sector0({**self.PARTS, 2: (557056, 1)}) + bytes(1024))
            with contextlib.redirect_stderr(io.StringIO()) as said:
                emulate.fill_card(image, card, 1)
            self.assertIn("GAMES is not kept", said.getvalue())
            with open(card, "rb") as f:
                self.assertEqual(emulate.partition(f.read(512), 3), (0, 0))

    def test_the_image_is_only_read_and_games_bytes_stay(self):
        with tempfile.TemporaryDirectory() as tmp:
            image, card = os.path.join(tmp, "a.img"), os.path.join(tmp, "card.img")
            size = 3 * emulate.CHUNK

            def write_image(fill):
                with open(image, "wb") as f:
                    f.write(sector0(self.PARTS) + bytes(emulate.CHUNK) + fill * 512)
                    f.truncate(size)

            write_image(b"1")
            os.chmod(image, 0o444)
            emulate.fill_card(image, card, 1)
            self.assertEqual(os.path.getsize(card), emulate.GIB)
            with open(card, "r+b") as f:  # the first start: GAMES, and something in what the next image has as zeros
                f.write(sector0({**self.PARTS, 3: self.GAMES}))
                f.seek(2 * emulate.CHUNK + 4096)
                f.write(b"old")
                f.seek(size + 8192)
                f.write(b"a save")
            os.chmod(image, 0o644)
            write_image(b"22")
            with open(image, "rb") as f:
                before = f.read()
            emulate.fill_card(image, card, 1)
            with open(card, "rb") as f:
                got = f.read(size)
                self.assertEqual(got[512:], before[512:])
                self.assertEqual(emulate.partition(got, 3), self.GAMES)
                f.seek(size + 8192)
                self.assertEqual(f.read(6), b"a save")
            with open(image, "rb") as f:
                self.assertEqual(f.read(), before)
            with open(card + ".json", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["file"], image)

    def test_not_an_image(self):
        with self.assertRaises(emulate.EmulateError):
            emulate.partition(bytes(512), 1)


class Files(unittest.TestCase):
    def test_archive(self):
        raw = emulate.startup_archive(b"\x7fELF!", "pad\n", b"mesa")
        names, at = [], 0
        while True:
            self.assertEqual(raw[at:at + 6], b"070701")
            field = [int(raw[at + 6 + 8 * i:at + 14 + 8 * i], 16) for i in range(13)]
            name = raw[at + 110:at + 110 + field[11] - 1].decode()
            data = (at + 110 + field[11] + 3) // 4 * 4
            if name == "TRAILER!!!":
                break
            names.append((name, raw[data:data + field[6]]))
            at = (data + field[6] + 3) // 4 * 4
        self.assertEqual(dict(names)["init"], b"\x7fELF!")
        self.assertEqual(dict(names)["emulate.conf"], b"pad\n")
        self.assertEqual(dict(names)["gallium.so"], b"mesa")

    def test_colours(self):
        self.assertEqual(emulate.colours(b"P6\n2 2\n255\n" + b"\0\0\0" * 3 + b"\1\2\3"), 2)

    def test_a_sparse_copy(self):
        data = b"x" * 10 + bytes(emulate.CHUNK * 2) + b"y"
        with tempfile.TemporaryFile() as f:
            self.assertEqual(emulate.copy_sparse(io.BytesIO(data), f), len(data))
            f.seek(0)
            self.assertEqual(f.read(), data)

    def test_no_image_can_carry_the_emulators_kernel(self):
        """Its folder is named only by the emulator, and its release name is no device kernel's."""
        with open(os.path.join(HERE, "kernel.config"), encoding="utf-8") as f:
            self.assertIn('CONFIG_LOCALVERSION="-emulate"\n', f.read())
        for top in ("image", "chips", "devices", "manifest"):
            for folder, _, files in os.walk(os.path.join(ROOT, top)):
                for name in files:
                    with open(os.path.join(folder, name), "rb") as f:
                        self.assertNotIn(b"work/emulate", f.read(), os.path.join(folder, name))


if __name__ == "__main__":
    unittest.main(verbosity=2)
