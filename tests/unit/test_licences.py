#!/usr/bin/env python3
"""Licence notices on the root: PaperPlane's notices file (system/usr/share/doc/paperplane/LICENSES, made by
tools/licences.py from manifest/licences.json) and the Debian packages' copyright files (image/licences.py).

The notices file's texts are checked against the pinned sources in the download cache: each source a cached archive
holds must appear in the file byte for byte, and with every source cached the file must be exactly what
tools/licences.py write makes. Every archive named must still be pinned by a recipe, so a component's update cannot
leave its notice behind.

Run with: python3 -I tests/unit/test_licences.py

Host only, standard library only. Archives are read as data; scratch folders only (removed afterwards).
"""

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)
import fetch  # noqa: E402
import licences as tool  # noqa: E402  (tools/licences.py)
from image import common, licences  # noqa: E402

BuildError = common.BuildError


class NoticesFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = tool.load()
        with open(os.path.join(ROOT, cls.doc["out"]), "rb") as fh:
            cls.file = fh.read()
        cls.archives = {t["archive_sha256"]: t["archive"] for c in cls.doc["components"] for t in c["texts"]
                        if "archive" in t}
        cls.cached = {s for s in cls.archives if os.path.isfile(fetch.entry_path(s))}
        # Every cached archive read once (seconds of decompression), for both checks below.
        cls.texts = tool.gather(cls.doc, only=cls.cached)

    def test_every_source_is_still_pinned(self):
        pinned = {e["sha256"] for e in fetch.catalogue()}
        self.assertEqual(sorted(n for s, n in self.archives.items() if s not in pinned), [])

    def test_the_update_tool_and_its_libraries_are_covered(self):
        # ppupdate links Monocypher and zstd: their notices name the archives its recipe pins.
        with open(os.path.join(ROOT, "packages", "ppupdate", "package.json")) as fh:
            recipe = json.dumps(json.load(fh))
        by_name = {c["name"]: c for c in self.doc["components"]}
        for name in ("Monocypher", "Zstandard"):
            with self.subTest(name=name):
                self.assertIn(by_name[name]["texts"][0]["archive_sha256"], recipe)
                self.assertIn("/usr/sbin/ppupdate", by_name[name]["where"])

    def test_texts_from_cached_sources_are_in_the_file(self):
        if not self.cached:
            self.skipTest("no source of manifest/licences.json is in the download cache")
        for (ci, ti), data in sorted(self.texts.items()):
            text = self.doc["components"][ci]["texts"][ti]
            with self.subTest(component=self.doc["components"][ci]["name"], text=tool.label(text)):
                self.assertTrue(data in self.file, "not in the notices file byte for byte")

    def test_the_file_is_what_the_sources_make(self):
        missing = sorted(n for s, n in self.archives.items() if s not in self.cached)
        if missing:
            self.skipTest(f"not in the download cache: {', '.join(missing[:5])}")
        # With every archive cached, gather(only=cached) reads what gather(doc) reads.
        self.assertEqual(tool.render(self.doc, self.texts), self.file)

    def test_on_every_root_as_data(self):
        # A file of system/, staged on every root; data, so not executable.
        self.assertTrue(self.doc["out"].startswith("system/"))
        self.assertEqual(common.overlay_mode(self.doc["out"][len("system/"):]), 0o644)

    def test_plain_text(self):
        # Texts keep their bytes: PokeMini's LICENSE is Latin-1 and some have CRLF line ends.
        self.assertTrue(self.file.startswith(b"PaperPlane licence notices\n"))
        self.assertFalse(b"\0" in self.file, "a NUL byte in the notices file")


class DebianCopyrights(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="pp-licences-")
        self.stage = os.path.join(self.root, "stage")
        os.makedirs(self.stage)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def debian_set(self, name, packages):
        """A set's manifest and its tree folder, with copyright/<package>/copyright beside it."""
        tree = os.path.join(self.root, name, "root")
        os.makedirs(tree)
        records = []
        for package, data in packages.items():
            folder = os.path.join(self.root, name, "copyright", package)
            os.makedirs(folder)
            with open(os.path.join(folder, "copyright"), "wb") as fh:
                fh.write(data)
            records.append({"name": package, "files": [], "copyright": {
                "from": f"usr/share/doc/{package}/copyright", "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest()}})
        records.append({"name": "no-record", "files": []})
        rel = f"{name}.json"
        with open(os.path.join(self.root, rel), "w") as fh:
            json.dump({"packages": records}, fh)
        return rel, tree

    def test_loads_checks_and_stages(self):
        sets = [self.debian_set("a", {"libc6": b"glibc\n", "bash": b"bash\n"}),
                self.debian_set("b", {"libc6": b"glibc\n", "libcurl4t64": b"curl\n"})]
        found = licences.load_debian_copyrights(sets, self.root)
        self.assertEqual(sorted(found), ["bash", "libc6", "libcurl4t64"])
        self.assertEqual(found["libc6"]["from"], "a.json")
        report = licences.stage_debian_copyrights(self.stage, found)
        path = os.path.join(self.stage, "usr", "share", "doc", "libcurl4t64", "copyright")
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"curl\n")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
        self.assertEqual(report["bytes"], len(b"glibc\nbash\ncurl\n"))
        self.assertEqual(set(report["files"]), {f"/usr/share/doc/{n}/copyright" for n in found})
        with self.assertRaisesRegex(BuildError, "before the copyright files"):
            licences.stage_debian_copyrights(self.stage, found)

    def test_refusals(self):
        rel, tree = self.debian_set("a", {"libc6": b"glibc\n"})
        with open(os.path.join(self.root, "a", "copyright", "libc6", "copyright"), "wb") as fh:
            fh.write(b"changed\n")
        with self.assertRaisesRegex(BuildError, "is not the file"):
            licences.load_debian_copyrights([(rel, tree)], self.root)
        os.remove(os.path.join(self.root, "a", "copyright", "libc6", "copyright"))
        with self.assertRaisesRegex(BuildError, "cannot read"):
            licences.load_debian_copyrights([(rel, tree)], self.root)
        sets = [self.debian_set("b", {"libc6": b"one\n"}), self.debian_set("c", {"libc6": b"two\n"})]
        with self.assertRaisesRegex(BuildError, "differs between"):
            licences.load_debian_copyrights(sets, self.root)

    def test_the_sets_a_root_takes(self):
        games_in = {"libs": {"manifest": "g.json", "dir": "/t/libs/root",
                             "glvnd": {"manifest": "v.json", "dir": "work/glvnd/root"}}}
        sets = licences.debian_sets(games_in, {"libs": {"manifest": "b.json", "dir": "/t/bt/root"}},
                                    {"libs": {"manifest": "p.json", "dir": "/t/ports/root"}}, "/repo")
        self.assertEqual(sets, [("g.json", "/t/libs/root"), ("v.json", "/repo/work/glvnd/root"),
                                ("b.json", "/t/bt/root"), ("p.json", "/t/ports/root")])
        self.assertEqual(licences.debian_sets(None, None, None, "/repo"), [])


if __name__ == "__main__":
    unittest.main()
