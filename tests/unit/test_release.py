#!/usr/bin/env python3
"""The image's release facts (image/release.py): the version and its sequence, the development version of a test
image, the update URLs (release.json's https URLs; a test image's test server) with the plain image's guard,
/etc/paperplane-release, BOOT's card.txt and the trusted update keys with the plain image's guard.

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

sys.path.insert(0, os.path.join(ROOT, "tools"))
import make_update  # noqa: E402

BuildError = release.BuildError
DEV = "443c701cdd7fb29a00db90b5805eb96c1fa66e482ee627d19be088acd7226fb5"
RELEASE_1 = "41e60850238c84d39066763b2c7b074ab8926bf44de20e8fdfb1d90b6ba8fea7"
RELEASE_2 = "7d885d537591dab0fcb6fdd449cdd693a15ab46c3cc620abc83738ee43c459fa"
REL = "1" * 64
STABLE = "https://github.com/PaperPlaneOS/paperplane/releases/latest/download/paperplane.index"
BETA = "https://paperplaneos.github.io/updates/beta.index"
FILES = "https://github.com/PaperPlaneOS/paperplane/releases/download/"
URLS = {"update_stable": STABLE, "update_beta": BETA, "update_files": FILES}
LAN = "http://192.0.2.50:8080"  # RFC 5737 documentation address
LAN_URLS = {"update_stable": LAN + "/paperplane.index", "update_beta": LAN + "/beta.index", "update_files": LAN + "/"}


def release_json(version="1.0.3", **change):
    doc = dict({"format": 2, "version": version}, **URLS)
    doc.update(change)
    return {k: v for k, v in doc.items() if v is not ...}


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
        self.assertEqual(release.version_sequence("1.0.0"), 1000000)
        self.assertEqual(release.version_sequence("1.2.3"), 1002003)
        self.assertEqual(release.version_sequence("999.999.999"), 999999999)
        self.assertEqual(release.version_sequence("0.1.0"), 1000)
        self.assertEqual(release.version_sequence("0.0.1"), 1)
        self.assertEqual(release.version_sequence("10.0.10"), 10000010)
        # Every release sorts above every development version.
        self.assertGreater(release.version_sequence("0.1.0"), release.version_sequence("0.0.999"))
        self.assertTrue(release.is_development("0.0.999"))
        for v in ("0.1.0", "1.0.0", "0.1.999"):
            self.assertFalse(release.is_development(v))
        for bad in ("0.0.0", "1.0", "1.0.0.0", "1000.0.0", "1.1000.0", "1.0.1000", "01.0.0", "1.00.0", "1.0.01",
                    "1.0.0 ", " 1.0.0", "1..0", "1.0.", ".1.0", "v1.0.0", "1.0.0-rc1", "1.-1.0", "+1.0.0",
                    "1.0.١", "2026.12.1", "", None):
            with self.subTest(version=bad), self.assertRaises(BuildError):
                release.version_sequence(bad)

    def test_the_repository_version_is_a_release(self):
        found = release.load_version(False)
        self.assertFalse(found["development"])
        self.assertEqual(found["sequence"], release.version_sequence(found["version"]))

    def test_plain_takes_release_json_and_test_takes_a_development_version(self):
        self.write(release.RELEASE_JSON, release_json())
        plain = release.load_version(False, root=self.root)
        self.assertEqual((plain["version"], plain["sequence"], plain["development"]), ("1.0.3", 1000003, False))
        test = release.load_version(True, root=self.root)
        self.assertEqual((test["version"], test["sequence"], test["development"]), ("0.0.1", 1, True))
        self.assertEqual(release.load_version(True, 42, root=self.root)["version"], "0.0.42")

    def test_refusals(self):
        self.write(release.RELEASE_JSON, release_json())
        with self.assertRaisesRegex(BuildError, "--dev-version goes with a test image"):
            release.load_version(False, 2, root=self.root)
        for n in (0, 1000, -1, True, "3"):
            with self.subTest(n=n), self.assertRaisesRegex(BuildError, "--dev-version"):
                release.load_version(True, n, root=self.root)
        # A development version in release.json: no plain image takes it (nor a test image: the file is wrong).
        self.write(release.RELEASE_JSON, release_json("0.0.5"))
        for test in (False, True):
            with self.subTest(test=test), self.assertRaisesRegex(BuildError, "a plain image takes a release"):
                release.load_version(test, root=self.root)
        for doc in (release_json(format=1), release_json(version=...), release_json(update_beta=...),
                    release_json(x=1), release_json("1.0.1000"), release_json(update_url=STABLE), "not json"):
            self.write(release.RELEASE_JSON, doc)
            with self.subTest(doc=doc), self.assertRaises(BuildError):
                release.load_version(False, root=self.root)

    def test_release_file_is_what_ppupdate_reads(self):
        version = {"version": "1.0.1", "sequence": 1000001}
        self.assertEqual(release.release_text(version, "rg-sp", "h700", URLS),
                         "VERSION=1.0.1\nSEQUENCE=1000001\nDEVICE=rg-sp\nCHIP=h700\nLAYOUT=1\nLOADER=ppslot\n"
                         f"UPDATE_STABLE={STABLE}\nUPDATE_BETA={BETA}\nUPDATE_FILES={FILES}\n")
        self.assertEqual(release.chip_name({"chip": "chips/rk3326/chip.json"}), "rk3326")
        with self.assertRaises(BuildError):
            release.chip_name({"chip": "manifest/x.json"})

    def test_card_text(self):
        self.assertEqual(release.card_text("m3h"), "LAYOUT=1\nLOADER=m3h\nLOADER_CAPS=ppslot\n")
        self.assertEqual(release.card_text("t4"), "LAYOUT=1\nLOADER=t4\nLOADER_CAPS=ppslot\n")
        for bad in ("T4", "", "a b", None, "x\nLOADER_CAPS=y"):
            with self.subTest(loader=bad), self.assertRaises(BuildError):
                release.card_text(bad)


class UpdateUrls(Scratch):
    # The forms ppupdate's url_scheme (packages/ppupdate/ppupdate.c) accepts and refuses.
    GOOD = (STABLE, BETA, LAN, "https://a", "http://a.b-c.d:1", "https://h:65535/x", "https://example.com/a/b.c/~d_e-f",
            "https://1.2.3.4/x..y", "https://h/.a/..b")
    BAD = ("ftp://h", "https:/h", "https://", "https://-h", "https://h-", "https://.h", "https://h.", "https://h/",
           "https://h//x", "https://h/x/", "https://h/./x", "https://h/..", "https://h:0", "https://h:080",
           "https://h:65536", "https://h:123456", "https://h:", "https://u@h", "https://h?x=1", "https://h#x",
           "https://h/a%20b", "https://h/a b", "HTTPS://h", "https://h\n", "https://h_x", "https://h/\u00e9",
           "https://h/" + "x" * 502, "", None, 1)

    def test_the_repository_urls_are_the_projects_https_releases(self):
        found = release.load_update_urls(False)
        self.assertEqual({k: found[k] for k in URLS}, URLS)
        self.assertEqual(found["release_json"], URLS)

    def test_form_matches_ppupdate_and_make_update(self):
        for url in self.GOOD:
            with self.subTest(url=url):
                self.assertIsNotNone(release.update_url_scheme(url))
                self.assertEqual(release.files_url_scheme(url + "/"), release.update_url_scheme(url))
                self.assertIsNone(release.files_url_scheme(url))
                self.assertEqual(make_update.url_scheme(url), release.update_url_scheme(url))
        self.assertEqual(release.update_url_scheme(LAN), "http")
        self.assertEqual(release.files_url_scheme(FILES), "https")
        for url in self.BAD:
            with self.subTest(url=url):
                self.assertIsNone(release.update_url_scheme(url))
                self.assertIsNone(make_update.url_scheme(url))
                if isinstance(url, str) and url != "https://h/":
                    self.assertIsNone(release.files_url_scheme(url + "/"))
        self.assertIsNone(release.files_url_scheme("https://h//"))
        # Under ppupdate's 512-byte buffer: 511 bytes is the longest.
        long = "https://h/" + "x" * 501
        self.assertEqual((len(long), release.update_url_scheme(long)), (511, "https"))
        self.assertIsNone(release.update_url_scheme(long + "x"))
        self.assertEqual(release.files_url_scheme(long[:-1] + "/"), "https")
        self.assertIsNone(release.files_url_scheme(long + "/"))

    def test_plain_takes_release_json_and_refuses_the_option(self):
        self.write(release.RELEASE_JSON, release_json())
        found = release.load_update_urls(False, root=self.root)
        self.assertEqual(({k: found[k] for k in URLS}, found["from"]), (URLS, "manifest/release.json"))
        for url in (LAN, "https://other.example/x", STABLE):
            with self.subTest(url=url), self.assertRaisesRegex(BuildError, "--update-url goes with a test image"):
                release.load_update_urls(False, url, root=self.root)

    def test_test_image_takes_the_test_server_or_release_json(self):
        self.write(release.RELEASE_JSON, release_json())
        self.assertEqual({k: v for k, v in release.load_update_urls(True, root=self.root).items() if k in URLS},
                         URLS)
        found = release.load_update_urls(True, LAN, root=self.root)
        self.assertEqual(({k: found[k] for k in URLS}, found["release_json"], found["from"]),
                         (LAN_URLS, URLS, "--update-url"))
        for url in self.BAD:
            if url is None:
                continue
            with self.subTest(url=url), self.assertRaisesRegex(BuildError, "--update-url"):
                release.load_update_urls(True, url, root=self.root)
        # The longest URL under the address, the Stable index's, is 511 bytes.
        base = "http://h/" + "x" * (511 - len("http://h/") - len("/paperplane.index"))
        self.assertEqual(release.load_update_urls(True, base, root=self.root)["update_stable"],
                         base + "/paperplane.index")
        with self.assertRaisesRegex(BuildError, "too long"):
            release.load_update_urls(True, base + "x", root=self.root)

    def test_release_json_urls_must_be_https(self):
        bad = {"update_stable": ("http://github.com/x", "https://h/", STABLE + "/", FILES, "", None),
               "update_beta": ("http://h/beta.index", BETA + "/", "ftp://h", None),
               "update_files": (FILES[:-1], "http" + FILES[5:], FILES + "/", STABLE, "https://h//", None)}
        for key, values in bad.items():
            for url in values:
                self.write(release.RELEASE_JSON, release_json(**{key: url}))
                for test in (False, True):
                    with self.subTest(key=key, url=url, test=test), self.assertRaisesRegex(BuildError, key):
                        release.load_update_urls(test, root=self.root)
                    with self.subTest(key=key, url=url, test=test, version=True), \
                            self.assertRaisesRegex(BuildError, key):
                        release.load_version(test, root=self.root)

    def test_guard_reads_the_staged_file_back(self):
        urls = dict(URLS, release_json=URLS, **{"from": "x"})
        text = release.release_text({"version": "1.0.1", "sequence": 1000001}, "rg-sp", "h700", URLS)
        self.assertEqual(release.check_release_file(text, urls, False, "r"), URLS)
        lines = {k: f"{line}={URLS[k]}\n" for line, k in release.UPDATE_KEYS}
        # A plain image: release.json's three, exactly one line each, of the form.
        bad = [text.replace(lines["update_beta"], ""), text + lines["update_files"],
               text.replace(STABLE, LAN + "/paperplane.index"), text.replace(BETA, "https://other.example/beta.index"),
               text.replace(FILES, FILES[:-1]), text.replace(FILES, FILES + "x/"), text.replace(BETA, BETA + "/")]
        for t in bad:
            with self.subTest(text=t), self.assertRaisesRegex(BuildError, "UPDATE_|a plain image"):
                release.check_release_file(t, urls, False, "r")
        # A test image takes a test server's, in the same form.
        lan = release.release_text({"version": "0.0.1", "sequence": 1}, "rg-sp", "h700", LAN_URLS)
        self.assertEqual(release.check_release_file(lan, urls, True, "r"), LAN_URLS)
        with self.assertRaisesRegex(BuildError, "UPDATE_FILES"):
            release.check_release_file(lan.replace(LAN + "/\n", "http://u@h/\n"), urls, True, "r")

    def test_stage_refuses_a_plain_image_with_other_urls(self):
        stage = os.path.join(self.root, "stage")
        os.makedirs(stage)
        keys = self.keys(("dev", "development", DEV))
        version = {"version": "1.0.1", "sequence": 1000001, "development": False, "from": "x",
                   "release_json_sha256": "0" * 64}
        urls = dict(LAN_URLS, release_json=URLS, **{"from": "--update-url"})
        info = {"version": version, "update_urls": urls, "device": "rg-sp", "chip": "h700", "keys": keys,
                "loader": "m3h", "release_text": release.release_text(version, "rg-sp", "h700", LAN_URLS),
                "keys_text": "", "card_text": ""}
        with self.assertRaisesRegex(BuildError, "a plain image checks manifest/release.json's https update URLs"):
            release.stage(stage, info, [])


class Keys(Scratch):
    def test_the_repository_lists_both_release_keys_and_the_development_key(self):
        found = release.load_keys()
        self.assertEqual([(k["name"], k["role"], k["public"]) for k in found["keys"]],
                         [("release-1", "release", RELEASE_1), ("release-2", "release", RELEASE_2),
                          ("development", "development", DEV)])
        self.assertEqual(release.keys_text(found["keys"], False), f"{RELEASE_1} release-1\n{RELEASE_2} release-2\n")
        self.assertEqual(release.keys_text(found["keys"], True),
                         f"{RELEASE_1} release-1\n{RELEASE_2} release-2\n{DEV} development\n")

    def test_plain_trusts_release_keys_only(self):
        keys = self.keys(("dev", "development", DEV), ("rel", "release", REL))["keys"]
        self.assertEqual(release.keys_text(keys, False), f"{REL} rel\n")
        self.assertEqual(release.keys_text(keys, True), f"{REL} rel\n{DEV} dev\n")

    def test_a_second_release_key(self):
        rel2 = "2" * 64
        keys = self.keys(("release-1", "release", REL), ("release-2", "release", rel2), ("dev", "development", DEV))
        self.assertEqual(release.keys_text(keys["keys"], False), f"{REL} release-1\n{rel2} release-2\n")
        self.assertEqual(release.keys_text(keys["keys"], True), f"{REL} release-1\n{rel2} release-2\n{DEV} dev\n")
        self.assertEqual(release.check_keys_file(f"{REL} release-1\n{rel2} release-2\n", keys["keys"], False, "k"),
                         ["release-1", "release-2"])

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
        version = {"version": "1.0.1", "sequence": 1000001, "development": False, "from": "x",
                   "release_json_sha256": "0" * 64}
        urls = dict(URLS, release_json=URLS, **{"from": "x"})
        info = {"version": version, "update_urls": urls, "device": "rg-sp", "chip": "h700", "keys": keys,
                "loader": "m3h", "release_text": release.release_text(version, "rg-sp", "h700", URLS),
                "keys_text": release.keys_text(keys["keys"], False), "card_text": release.card_text("m3h")}
        warnings = []
        report = release.stage(stage, info, warnings)
        with open(os.path.join(stage, "etc", "paperplane-release")) as fh:
            self.assertEqual(fh.read(), info["release_text"])
        with open(os.path.join(stage, "etc", "paperplane-update-keys")) as fh:
            self.assertEqual(fh.read(), "")
        self.assertEqual(oct(os.stat(os.path.join(stage, "etc", "paperplane-release")).st_mode & 0o777), "0o644")
        self.assertEqual((report["version"], report["sequence"], report["update_keys"]["trusted"]),
                         ("1.0.1", 1000001, []))
        self.assertEqual((report["update"], report["update_from"]), (URLS, "x"))
        self.assertEqual(len(warnings), 1)
        self.assertIn("no update key is trusted", warnings[0])
        # Refused when the file is there already (only the builder writes it).
        with self.assertRaisesRegex(BuildError, "already on the root"):
            release.stage(stage, info, [])

    def test_stage_refuses_a_plain_image_whose_keys_text_holds_a_development_key(self):
        stage = os.path.join(self.root, "stage")
        os.makedirs(stage)
        keys = self.keys(("dev", "development", DEV))
        version = {"version": "1.0.1", "sequence": 1000001, "development": False, "from": "x",
                   "release_json_sha256": "0" * 64}
        urls = dict(URLS, release_json=URLS, **{"from": "x"})
        info = {"version": version, "update_urls": urls, "device": "rg-sp", "chip": "h700", "keys": keys,
                "loader": "m3h", "release_text": release.release_text(version, "rg-sp", "h700", URLS),
                "keys_text": release.keys_text(keys["keys"], True), "card_text": ""}
        with self.assertRaisesRegex(BuildError, "trusts no development key"):
            release.stage(stage, info, [])


if __name__ == "__main__":
    unittest.main()
