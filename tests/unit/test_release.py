#!/usr/bin/env python3
"""The image's release facts (image/release.py): the version and its sequence, the development version of a test
image, /etc/paperplane-release, BOOT's card.txt and the trusted update keys with the plain image's guard.

Run with: python3 -I tests/unit/test_release.py

Host only, standard library only. Scratch folders only (removed afterwards); no bytecode.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from image import release  # noqa: E402

BuildError = release.BuildError
DEV = "443c701cdd7fb29a00db90b5805eb96c1fa66e482ee627d19be088acd7226fb5"
REL = "1" * 64


class Scratch(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="pp-release-")
        os.makedirs(os.path.join(self.root, "manifest"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, rel, doc):
        with open(os.path.join(self.root, rel), "w") as fh:
            fh.write(doc if isinstance(doc, str) else json.dumps(doc))

    def keys(self, *entries):
        self.write(release.UPDATE_KEYS_JSON, {"format": 1, "keys": [
            {"name": n, "role": r, "public": p} for n, r, p in entries]})
        return release.load_keys(self.root)


class Version(Scratch):
    def test_sequence(self):
        self.assertEqual(release.version_sequence("2026.12.1"), 202612001)
        self.assertEqual(release.version_sequence("2027.01.999"), 202701999)
        self.assertEqual(release.version_sequence("0000.00.1"), 1)
        # Every release sorts above every development version.
        self.assertGreater(release.version_sequence("2026.01.1"), release.version_sequence("0000.00.999"))
        for bad in ("2026.13.1", "2026.00.1", "0000.01.1", "2026.12.0", "2026.12.1000", "26.12.1", "2026.1.1",
                    "2026.12.01", "", None):
            with self.subTest(version=bad), self.assertRaises(BuildError):
                release.version_sequence(bad)

    def test_the_repository_version_is_a_release(self):
        found = release.load_version(False)
        self.assertFalse(found["development"])
        self.assertEqual(found["sequence"], release.version_sequence(found["version"]))

    def test_plain_takes_release_json_and_test_takes_a_development_version(self):
        self.write(release.RELEASE_JSON, {"format": 1, "version": "2026.12.3"})
        plain = release.load_version(False, root=self.root)
        self.assertEqual((plain["version"], plain["sequence"], plain["development"]), ("2026.12.3", 202612003, False))
        test = release.load_version(True, root=self.root)
        self.assertEqual((test["version"], test["sequence"], test["development"]), ("0000.00.1", 1, True))
        self.assertEqual(release.load_version(True, 42, root=self.root)["version"], "0000.00.42")

    def test_refusals(self):
        self.write(release.RELEASE_JSON, {"format": 1, "version": "2026.12.3"})
        with self.assertRaisesRegex(BuildError, "--dev-version goes with a test image"):
            release.load_version(False, 2, root=self.root)
        for n in (0, 1000, -1, True, "3"):
            with self.subTest(n=n), self.assertRaisesRegex(BuildError, "--dev-version"):
                release.load_version(True, n, root=self.root)
        # A development version in release.json: no plain image takes it (nor a test image: the file is wrong).
        self.write(release.RELEASE_JSON, {"format": 1, "version": "0000.00.5"})
        for test in (False, True):
            with self.subTest(test=test), self.assertRaisesRegex(BuildError, "a plain image takes a release"):
                release.load_version(test, root=self.root)
        for doc in ({"format": 2, "version": "2026.12.3"}, {"format": 1}, {"format": 1, "version": "2026.12.3", "x": 1},
                    {"format": 1, "version": "2026.13.1"}, "not json"):
            self.write(release.RELEASE_JSON, doc)
            with self.subTest(doc=doc), self.assertRaises(BuildError):
                release.load_version(False, root=self.root)

    def test_release_file_is_what_ppupdate_reads(self):
        version = {"version": "2026.12.1", "sequence": 202612001}
        self.assertEqual(release.release_text(version, "rg-sp", "h700"),
                         "VERSION=2026.12.1\nSEQUENCE=202612001\nDEVICE=rg-sp\nCHIP=h700\nLAYOUT=1\nLOADER=ppslot\n")
        self.assertEqual(release.chip_name({"chip": "chips/rk3326/chip.json"}), "rk3326")
        with self.assertRaises(BuildError):
            release.chip_name({"chip": "manifest/x.json"})

    def test_card_text(self):
        self.assertEqual(release.card_text("m3h"), "LAYOUT=1\nLOADER=m3h\nLOADER_CAPS=ppslot\n")
        self.assertEqual(release.card_text("t4"), "LAYOUT=1\nLOADER=t4\nLOADER_CAPS=ppslot\n")
        for bad in ("T4", "", "a b", None, "x\nLOADER_CAPS=y"):
            with self.subTest(loader=bad), self.assertRaises(BuildError):
                release.card_text(bad)


class Keys(Scratch):
    def test_the_repository_lists_the_development_key_as_development(self):
        found = release.load_keys()
        self.assertEqual([(k["name"], k["role"], k["public"]) for k in found["keys"]],
                         [("development", "development", DEV)])
        self.assertEqual(release.keys_text(found["keys"], False), "")
        self.assertEqual(release.keys_text(found["keys"], True), f"{DEV} development\n")

    def test_plain_trusts_release_keys_only(self):
        keys = self.keys(("dev", "development", DEV), ("rel", "release", REL))["keys"]
        self.assertEqual(release.keys_text(keys, False), f"{REL} rel\n")
        self.assertEqual(release.keys_text(keys, True), f"{REL} rel\n{DEV} dev\n")

    def test_listing_refusals(self):
        for entries in ((("a", "release", DEV), ("b", "release", DEV)),
                        (("a", "release", DEV), ("a", "development", REL)),
                        (("a", "owner", DEV),),
                        (("A", "release", DEV),),
                        (("a", "release", DEV.upper()),),
                        (("a", "release", DEV[:-1]),)):
            with self.subTest(entries=entries), self.assertRaises(BuildError):
                self.keys(*entries)

    def test_guard_refuses_a_development_key_in_a_plain_image(self):
        keys = self.keys(("dev", "development", DEV), ("rel", "release", REL))["keys"]
        self.assertEqual(release.check_keys_file(f"{REL} rel\n", keys, False, "k"), ["rel"])
        self.assertEqual(release.check_keys_file("", keys, False, "k"), [])
        self.assertEqual(release.check_keys_file(f"{REL} rel\n{DEV} dev\n", keys, True, "k"), ["rel", "dev"])
        with self.assertRaisesRegex(BuildError, "trusts no development key"):
            release.check_keys_file(f"{REL} rel\n{DEV} dev\n", keys, False, "k")
        # The development key's public half under another name is still the development key.
        with self.assertRaises(BuildError):
            release.check_keys_file(f"{DEV} rel\n", keys, False, "k")
        # A line that is no listed key.
        with self.assertRaisesRegex(BuildError, "is not a key of"):
            release.check_keys_file("2" * 64 + " other\n", keys, True, "k")

    def test_stage_writes_both_files_and_warns_without_a_trusted_key(self):
        stage = os.path.join(self.root, "stage")
        os.makedirs(os.path.join(stage, "etc"))
        keys = self.keys(("dev", "development", DEV))
        version = {"version": "2026.12.1", "sequence": 202612001, "development": False, "from": "x",
                   "release_json_sha256": "0" * 64}
        info = {"version": version, "device": "rg-sp", "chip": "h700", "keys": keys, "loader": "m3h",
                "release_text": release.release_text(version, "rg-sp", "h700"),
                "keys_text": release.keys_text(keys["keys"], False), "card_text": release.card_text("m3h")}
        warnings = []
        report = release.stage(stage, info, warnings)
        with open(os.path.join(stage, "etc", "paperplane-release")) as fh:
            self.assertEqual(fh.read(), info["release_text"])
        with open(os.path.join(stage, "etc", "paperplane-update-keys")) as fh:
            self.assertEqual(fh.read(), "")
        self.assertEqual(oct(os.stat(os.path.join(stage, "etc", "paperplane-release")).st_mode & 0o777), "0o644")
        self.assertEqual((report["version"], report["sequence"], report["update_keys"]["trusted"]),
                         ("2026.12.1", 202612001, []))
        self.assertEqual(len(warnings), 1)
        self.assertIn("no update key is trusted", warnings[0])
        # Refused when the file is there already (only the builder writes it).
        with self.assertRaisesRegex(BuildError, "already on the root"):
            release.stage(stage, info, [])

    def test_stage_refuses_a_plain_image_whose_keys_text_holds_a_development_key(self):
        stage = os.path.join(self.root, "stage")
        os.makedirs(stage)
        keys = self.keys(("dev", "development", DEV))
        version = {"version": "2026.12.1", "sequence": 202612001, "development": False, "from": "x",
                   "release_json_sha256": "0" * 64}
        info = {"version": version, "device": "rg-sp", "chip": "h700", "keys": keys, "loader": "m3h",
                "release_text": "", "keys_text": release.keys_text(keys["keys"], True), "card_text": ""}
        with self.assertRaisesRegex(BuildError, "trusts no development key"):
            release.stage(stage, info, [])


if __name__ == "__main__":
    unittest.main()
