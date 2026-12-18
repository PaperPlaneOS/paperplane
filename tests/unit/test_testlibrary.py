#!/usr/bin/env python3
"""A test kit's game library (image/testlibrary.py): the kit key and its refusals, the library (the same bytes every
time; a gamelist.xml that parses, with the mix of ratings, dates and synopses the list shows; names FAT keeps apart;
valid PNG covers), and the root a kit stages (the archive and gamessetup.sh's hooks) against the plain root (neither).
The hook's unpack on a real FAT is tests/behaviour/test_games_setup.py's (the library cases).

Run with: python3 -I tests/unit/test_testlibrary.py

Host only, standard library and image/. Scratch folders only (removed afterwards); no bytecode.
"""

import collections
import gzip
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zlib

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from image import common, testkit, testlibrary  # noqa: E402

SPEC = {"system": "GBA", "games": 2000}
SYSTEM_SCRIPT = os.path.join(ROOT, "system", *testlibrary.SCRIPT.split("/"))
SHELL = shutil.which("dash") or "/bin/sh"


def png_info(data):
    """(width, height) of a PNG whose chunks and CRCs check and whose IDAT holds every row; else AssertionError."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, []
    while pos < len(data):
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + size]
        assert struct.unpack(">I", data[pos + 8 + size:pos + 12 + size])[0] == zlib.crc32(kind + body)
        chunks.append((kind, body))
        pos += 12 + size
    assert [k for k, _b in chunks] == [b"IHDR", b"IDAT", b"IEND"]
    width, height, depth, colour, _c, _f, _i = struct.unpack(">IIBBBBB", chunks[0][1])
    assert (depth, colour) == (8, 2)
    raw = zlib.decompress(chunks[1][1])
    assert len(raw) == height * (1 + 3 * width)
    assert all(raw[y * (1 + 3 * width)] == 0 for y in range(height))
    return width, height


class Library(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = testlibrary.make(SPEC)
        cls.data = testlibrary.archive(cls.lib)
        cls.root = ET.fromstring(cls.lib["gamelist"])
        cls.games = {g.findtext("path"): g for g in cls.root}

    def test_the_same_bytes_every_time(self):
        self.assertEqual(testlibrary.archive(testlibrary.make(SPEC)), self.data)
        self.assertNotEqual(testlibrary.archive(testlibrary.make({"system": "GBA", "games": 1999})), self.data)

    def test_names_fat_keeps_apart(self):
        names = [g["name"] for g in self.lib["games"]]
        self.assertEqual(len(names), 2000)
        self.assertEqual(len({n.casefold() for n in names}), 2000)
        for name in names:
            self.assertFalse(set(name) & set('\\/:*?"<>|'), name)
            self.assertEqual(name, name.strip())
            self.assertLessEqual(len(name.encode()), testlibrary.NAME_MAX_BYTES)
        self.assertGreaterEqual(sum(len(n) >= 60 for n in names), 15)
        for mark in ("'", "&", "-", "!"):
            self.assertGreaterEqual(sum(mark in n for n in names), 20, mark)
        self.assertGreaterEqual(sum(any(ord(c) > 127 for c in n) for n in names), 20)
        self.assertTrue(any(n[0].isdigit() for n in names))
        self.assertTrue(any(n[0].islower() for n in names))

    def test_the_gamelist_parses_with_the_mix(self):
        self.assertEqual(self.root.tag, "gameList")
        self.assertTrue(self.lib["gamelist"].startswith(b'<?xml version="1.0"?>\n<gameList>'))
        self.assertLess(len(self.lib["gamelist"]), 2 << 20)
        self.assertEqual(len(self.games), 2000)
        files = {p for p, d in self.lib["members"] if d == b""}
        self.assertEqual({"Roms/GBA/" + p[2:] for p in self.games}, files)
        for g in self.lib["games"]:
            self.assertEqual(self.games["./" + g["file"]].findtext("name"), g["name"])
        descs = [g.findtext("desc") for g in self.root]
        none = sum(d is None for d in descs)
        self.assertTrue(140 <= none <= 260, none)
        zh = [d for d in descs if d and re.search("[一-鿿]", d)]
        self.assertTrue(80 <= len(zh) <= 120, len(zh))
        for text in zh:
            self.assertNotIn(" ", text)
            self.assertTrue(set(text) & set("，。、！？"), text)
        self.assertGreaterEqual(sum(len(d) >= 600 for d in zh), 10)
        long = [d for d in descs if d and not re.search("[一-鿿]", d) and len(d) >= 1500]
        self.assertEqual(len(long), 20)
        for text in long:
            self.assertLessEqual(len(text), 3000)
            self.assertGreaterEqual(text.count("\n\n"), 2)
        latin = [d for d in descs if d and re.search("[ñáéíóúãçõ¿]", d)]
        self.assertGreaterEqual(len(latin), 10)
        short = [d for d in descs if d and d.count(". ") == 0 and not re.search("[一-鿿]", d)]
        medium = [d for d in descs if d and 2 <= d.count(". ") <= 5 and len(d) < 1500]
        self.assertGreaterEqual(len(short), 600)
        self.assertGreaterEqual(len(medium), 500)
        self.assertGreater(sum(testlibrary.TRICKY in (d or "") for d in descs), 5)
        self.assertIn(b'"LEFT &amp; RIGHT" at the title screen for the &lt;secret&gt; mode', self.lib["gamelist"])

    def test_ratings_and_dates(self):
        ratings = collections.Counter(g.findtext("rating") for g in self.root)
        self.assertTrue(200 <= ratings[None] <= 400, ratings[None])
        for value in ("0", "0.25", "0.5", "0.75", "0.85", "1", ".5"):
            self.assertGreater(ratings[value], 0, value)
        dates = [g.findtext("releasedate") for g in self.root]
        good = [d for d in dates if d and re.fullmatch(r"(19[89]\d|20[01]\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d)T000000", d)]
        self.assertGreaterEqual(len(good), 1600)
        self.assertGreater(dates.count(None), 100)
        for bad in ("not-a-date-time", "19xx"):
            self.assertIn(bad, dates)
        self.assertEqual(len(good) + dates.count(None) + sum(d in testlibrary.BAD_DATES for d in dates), 2000)

    def test_every_field_and_nothing_but_the_name(self):
        tags = [[e.tag for e in g] for g in self.root]
        every = {"path", "name", "desc", "rating", "releasedate", "developer", "publisher", "genre", "players", "image"}
        self.assertGreaterEqual(sum(set(t) == every for t in tags), 5)
        self.assertGreaterEqual(sum(t == ["path", "name"] for t in tags), 5)

    def test_covers_are_pngs_for_nine_games_in_ten(self):
        covers = {p: d for p, d in self.lib["members"] if p.startswith("Roms/GBA/boxart/")}
        self.assertTrue(1700 <= len(covers) <= 1900, len(covers))
        shapes = collections.Counter(png_info(d) for d in covers.values())
        self.assertEqual(set(shapes), {(200, 280), (240, 240), (280, 200)})
        self.assertLess(max(map(len, covers.values())), 4096)
        for g in self.root:
            image = g.findtext("image")
            if image is not None:
                self.assertIn("Roms/GBA/" + image[2:], covers)
        named = {"Roms/GBA/boxart/" + p[2:-4] + ".png" for p in self.games}
        self.assertLessEqual(set(covers), named)

    def test_the_archive(self):
        with tarfile.open(fileobj=io.BytesIO(self.data), mode="r:gz") as tar:
            members = tar.getmembers()
            self.assertEqual([m.name for m in members], [p for p, _d in self.lib["members"]])
            self.assertEqual([m.name for m in members[:3]], ["Roms", "Roms/GBA", "Roms/GBA/boxart"])
            for m in members:
                self.assertEqual((m.uid, m.gid, m.mtime), (0, 0, common.FIXED_EPOCH), m.name)
                self.assertEqual(m.mode, 0o755 if m.isdir() else 0o644, m.name)
            self.assertEqual(tar.extractfile("Roms/GBA/gamelist.xml").read(), self.lib["gamelist"])
        raw = gzip.decompress(self.data)
        self.assertEqual(raw[257:263], b"ustar\0")
        self.assertNotIn(b"PaxHeader", raw)


class Kit(unittest.TestCase):
    def kit(self, spec, device="rg-sp"):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        with open(os.path.join(tmp, "kit.json"), "w") as fh:
            json.dump(dict({"format": 1, "name": "k", "devices": [device],
                            "entries": [{"name": "test", "args": ["pp_testlog=1"]}]}, **spec), fh)
        return testkit.load_kit(tmp, device)

    def test_values_refused(self):
        self.assertEqual(testlibrary.wanted(self.kit({"test_library": SPEC})), SPEC)
        self.assertIsNone(testlibrary.wanted(self.kit({})))
        self.assertIsNone(testlibrary.wanted(None))
        for value in ({"system": "GBA"}, {"system": "NES", "games": 10}, {"system": "GBA", "games": 0},
                      {"system": "GBA", "games": 5001}, {"system": "GBA", "games": "2000"},
                      {"system": "GBA", "games": True}, {"system": "GBA", "games": 10, "seed": 1}, True, "GBA"):
            with self.subTest(value=value), self.assertRaisesRegex(common.BuildError, "test_library must be"):
                self.kit({"test_library": value})

    def test_the_test_image_kits(self):
        kit = testkit.load_kit(os.path.join(ROOT, "tests", "kits", "artbook-rg-sp"), "rg-sp")
        spec = kit["spec"]
        self.assertEqual(testlibrary.wanted(kit), SPEC)
        self.assertEqual([(e["name"], e["args"], e["boots"]) for e in spec["entries"]],
                         [("setup", ["pp_testlog=1"], 1), ("test", ["pp_testlog=1"], 2), ("plain", [], 1)])
        readme = testkit.readme_text({"spec": spec, "options": {"sequence": True}, "entries": spec["entries"],
                                      "where": kit["where"]})
        self.assertTrue(readme.startswith("PaperPlane game list test image for the RG SP\n\n5 boots."), readme)
        self.assertLessEqual(max(map(len, readme.splitlines())), 62)
        kit = testkit.load_kit(os.path.join(ROOT, "tests", "kits", "artbook-rk3326"), "a10mini-v4")
        self.assertEqual(testlibrary.wanted(kit), SPEC)
        self.assertEqual(testkit.kit_test_words(kit, testkit.TESTLOG_WORD), (True, [], kit["dir"]))
        extra = testkit.load_boot_extra(kit["dir"], {"README.txt", "extlinux", "card.txt"})
        (full, name, _sha), = extra["files"]
        self.assertEqual((name, extra["label"]), ("ARTBOOK-TEST.txt", "artbook"))
        with open(full, "rb") as fh:
            text = fh.read().decode("ascii")
        self.assertTrue(text.startswith("PaperPlane game list test image for the A10 Mini V4\n"))
        self.assertLessEqual(max(map(len, text.splitlines())), 62)
        with self.assertRaisesRegex(common.BuildError, "the kit is for a10mini-v4, not r36s"):
            testkit.load_kit(kit["dir"], "r36s")


class Root(unittest.TestCase):
    def staged(self):
        stage = self.enterContext(tempfile.TemporaryDirectory())
        os.makedirs(os.path.join(stage, "lib", "paperplane"))
        shutil.copy(SYSTEM_SCRIPT, os.path.join(stage, *testlibrary.SCRIPT.split("/")))
        return stage

    def test_the_plain_root_has_neither(self):
        with open(SYSTEM_SCRIPT) as fh:
            text = fh.read()
        self.assertNotIn("test_library", text)
        self.assertNotIn("test-library", text)
        self.assertIsNone(testlibrary.wanted({"spec": {}, "where": "kit.json"}))

    def test_a_kit_root_has_the_archive_and_the_hooks(self):
        stage = self.staged()
        small = {"system": "GBA", "games": 60}
        with self.assertRaisesRegex(common.BuildError, "needs BusyBox's gunzip"):
            testlibrary.stage(stage, small, ["sh", "tar"])
        self.assertFalse(os.path.exists(os.path.join(stage, *testlibrary.ARCHIVE.split("/"))))
        report = testlibrary.stage(stage, small, ["sh", "tar", "gunzip"])
        path = os.path.join(stage, *testlibrary.ARCHIVE.split("/"))
        with open(path, "rb") as fh:
            data = fh.read()
        self.assertEqual(data, testlibrary.archive(testlibrary.make(small)))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)
        self.assertEqual((report["games"], report["hooks"], report["bytes"]),
                         (60, ["/" + testlibrary.SCRIPT] * 3, len(data)))
        self.assertEqual(report["files"], 61 + report["covers"])
        with open(os.path.join(stage, *testlibrary.SCRIPT.split("/"))) as fh:
            script = fh.read()
        self.assertEqual(subprocess.run([SHELL, "-n"], input=script, text=True).returncode, 0)
        self.assertIn('"$BUSYBOX" tar -xzof "$TEST_LIBRARY" -C "$SETUP_MNT"', script)
        self.assertIn("TEST_LIBRARY=${PAPERPLANE_TEST_LIBRARY:-$PAPERPLANE_ROOT/" + testlibrary.ARCHIVE + "}", script)
        # The unpack after the skeleton's copy (setup, and a resume that formats again), before the unmount; and after
        # the missing skeleton files in a resume that keeps p3.
        skel = script.index("do_skeleton() {")
        copy = script.index("    step skeleton copy_skeleton\n", skel)
        call = script.index("    test_library\n", skel)
        self.assertLess(copy, call)
        self.assertLess(call, script.index("    step unmount unmount_p3\n", skel))
        missing = script.index("step skeleton copy_missing\n")
        call = script.index("                    test_library\n")
        self.assertLess(missing, call)
        self.assertLess(call, script.index("step unmount unmount_p3\n", missing))
        self.assertEqual(sum(line.strip() == "test_library" for line in script.splitlines()), 2)
        with self.assertRaisesRegex(common.BuildError, "is on the root before the test library"):
            testlibrary.stage(stage, small, ["tar", "gunzip"])


if __name__ == "__main__":
    unittest.main()
