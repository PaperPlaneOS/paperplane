#!/usr/bin/env python3
"""The image builders' refusals, by class.

Each class below drives one real builder function with an input of that class gone wrong and checks that the build is
refused (BuildError), and, where it matters, that the good input of the same shape is not. A refusal's wording may
change freely; losing a class of refusal fails here. The finer refusals of each family stay with their own tests
(test_diag_image, test_h700_image, test_r36s_image, test_rg34xx, test_device_data).

Run with: python3 -I tests/integration/test_refusals.py. Host only, standard library only.
"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
from image import common, testkit  # noqa: E402
from image.boot import extlinux  # noqa: E402

BuildError = common.BuildError


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="refusals-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write(self, rel, data):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb" if isinstance(data, bytes) else "w") as fh:
            fh.write(data)
        return path


class Pins(Tmp):
    """A pinned input whose bytes are not the pin's, or a pin that names something outside the repository."""

    def test_a_file_that_is_not_its_pin(self):
        self.write("blob.bin", b"one\n")
        good = {"path": "blob.bin", "sha256": hashlib.sha256(b"one\n").hexdigest()}
        self.assertEqual(common.read_pinned(self.tmp, good, "blob"), b"one\n")
        with self.assertRaises(BuildError):
            common.read_pinned(self.tmp, dict(good, sha256=hashlib.sha256(b"two\n").hexdigest()), "blob")

    def test_a_pin_outside_the_repository(self):
        with self.assertRaises(BuildError):
            common.read_pinned(self.tmp, {"path": "../elsewhere.bin", "sha256": "0" * 64}, "blob")

    def test_a_pins_file_that_is_not_json(self):
        self.write("pins.json", "{not json")
        with self.assertRaises(BuildError):
            common.read_locked(self.tmp, "pins.json")


class TestWords(unittest.TestCase):
    """A test word in a plain image's boot script."""

    def test_refused_in_a_plain_image_and_kept_in_a_test_image(self):
        record = common.load_test_words()
        names = set(record["words"])
        word = record["words"][0]
        name = "extlinux/extlinux.conf"
        script = {name: f"LABEL x\n  APPEND root=/dev/mmcblk0p2 {word}=1\n".encode()}
        with self.assertRaises(BuildError):
            testkit.check_test_words(script, False, names)
        self.assertEqual(testkit.check_test_words(script, True, names), {name: [f"{word}=1"]})
        self.assertEqual(testkit.check_test_words({name: b"LABEL x\n  APPEND quiet\n"}, False, names),
                         {name: []})


class TheRootIsTheBuilders(Tmp):
    """A file only the builder writes, already on the staged root (from system/ or an overlay)."""

    def test_the_device_facts(self):
        facts = {"text": "PP_TITLE='X'\n", "hooks": None}
        self.write(os.path.join("stage", common.DEVICE_FACTS_CONF), "PP_TITLE='Y'\n")
        with self.assertRaises(BuildError):
            common.stage_device_facts(os.path.join(self.tmp, "stage"), facts)


class Output(Tmp):
    """Writing anywhere but a regular file or a new path, or under /dev and /Volumes (a card)."""

    def test_a_card_or_a_folder_is_never_written(self):
        for path in ("/dev/null", "/dev/disk9", "/Volumes/BOOT/image.img", self.tmp):
            with self.subTest(path=path), self.assertRaises(BuildError):
                common.check_output_file(path)
        self.assertTrue(common.check_output_file(os.path.join(self.tmp, "new.img")).endswith("new.img"))


class FrontendData(unittest.TestCase):
    """A frontend's frontend.json asking for something a FAT32 game partition can't hold."""

    def test_game_folders(self):
        self.assertEqual(common.check_game_dirs(["Roms", "Roms/GBA"]), ["Roms", "Roms/GBA"])
        for bad in ("Roms", ["../up"], ["Roms/"], ["a/./b"], ["trailing."]):
            with self.subTest(bad=bad), self.assertRaises(BuildError):
                common.check_game_dirs(bad)


class Formats(unittest.TestCase):
    """A boot file that is not the format its loader reads."""

    def test_not_an_lz4_frame(self):
        with self.assertRaises(BuildError):
            common.check_lz4_frame(b"\x00" * 32)

    def test_not_an_elf(self):
        with self.assertRaises(BuildError):
            common.inspect_elf(b"#!/bin/sh\necho not an ELF\n")

    def test_a_loader_without_its_egon_header(self):
        with self.assertRaises(BuildError):
            extlinux.check_egon(b"\x00" * 8192, "loader")


class Kits(Tmp):
    """A test kit the builder can't read: no kit.json, not JSON, a key it does not know, another device."""

    def kit(self, spec):
        d = os.path.join(self.tmp, "kit")
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
        if spec is not None:
            with open(os.path.join(d, testkit.KIT_FILE), "w") as fh:
                fh.write(spec if isinstance(spec, str) else json.dumps(spec))
        return d

    def test_bad_kits(self):
        with open(os.path.join(ROOT, "tests", "kits", "testlog", testkit.KIT_FILE)) as fh:
            good = json.load(fh)
        device = good["devices"][0]
        testkit.load_kit(self.kit(good), device)
        for bad in (None, "{not json", dict(good, unknown_key=1), dict(good, format=2), dict(good, name="Bad Name")):
            with self.subTest(bad=bad), self.assertRaises(BuildError):
                testkit.load_kit(self.kit(bad), device)
        with self.assertRaises(BuildError):
            testkit.load_kit(self.kit(good), "no-such-device")


if __name__ == "__main__":
    unittest.main()
