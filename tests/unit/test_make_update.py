#!/usr/bin/env python3
"""Host tests for tools/make_update.py, the tool that makes and signs update files.

Run with: python3 -I tests/unit/test_make_update.py

Checks: Ed25519 against RFC 8032's test vectors and against openssl (signatures made by each verified by the other,
the same bytes for the same key and message); versions and sequences; keygen; build from a small image made here (an
MBR and a SYSTEM-A ext4 made with mke2fs -d from a staged root holding /etc/paperplane-release,
/etc/paperplane-build-id and /boot/extlinux/extlinux.conf, with its manifest): the header's lines, order and values, the signature, the payload
(zstd, one frame, the system's bytes), the file's name, the same bytes from two builds; every refusal (a key's role
against the version, a key not listed, an image that is not its manifest's, a system without the release file or
without its boot entry, a manifest whose release record is missing or differs from the release file, a label other than SYSTEM-A); verify's checks of a changed header, payload, length and key.
The zstd setting: the window log within ppupdate's decoder limit (WINDOW_LOG_MAX in packages/ppupdate/ppupdate.c, read
here), frame windows read from frame headers, a frame over the limit refused. The index: its exact text from two
devices' files, the same bytes twice, verify-index; every refusal (files of two versions, two files for one device, a
file for several devices, a file not named as the index names it, a file or index key with the wrong role or not
listed) writes nothing; verify-index refuses a changed byte, an untrusted key, unsorted devices, text after the
signature.

Keys are made here; no other key is read. Skipped parts: openssl without Ed25519, no mke2fs (brew install
e2fsprogs). Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import hashlib
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import make_update as mu  # noqa: E402

TOOL = os.path.join(ROOT, "tools", "make_update.py")
PPUPDATE_C = os.path.join(ROOT, "packages", "ppupdate", "ppupdate.c")
# A release's folder (an index's base) under the files prefix of manifest/release.json.
FILES = "https://github.com/PaperPlaneOS/paperplane/releases/download/"
BASE = FILES + "v1.0.2"
TOOL_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/opt/e2fsprogs/sbin", "/usr/local/bin",
             "/usr/local/opt/e2fsprogs/sbin", "/usr/sbin", "/sbin")
SECTOR = 512
P2_START, P2_FS_SECTORS = 2048, 4096  # a 2 MiB system
# PaperPlane's ext4 features (image/common.py EXT4_FEATURES)
EXT4_FEATURES = "none,filetype,extent,sparse_super,large_file"

# RFC 8032 section 7.1: (secret key, public key, message, signature)
RFC8032 = [
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe2465"
     "5141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aee"
     "b00d291612bb0c00"),
    ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28d"
     "c027beceea1ec40a"),
    ("833fe62409237b9d62ec77587520911e9a759cec1d19755b7da901b96dca3d42",
     "ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf",
     "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e"
     "2a9ac94fa54ca49f",
     "dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b58909351fc9ac90b3ecfdfbc7c66431e0303dca179c138ac17a"
     "d9bef1177331a704"),
]


def find_tool(name: str):
    return shutil.which(name, path=os.pathsep.join([os.environ.get("PATH", "")] + list(TOOL_DIRS)))


def openssl_ed25519():
    """An openssl that signs raw Ed25519 messages, or None."""
    for path in (shutil.which("openssl"), "/opt/homebrew/bin/openssl", "/usr/local/bin/openssl"):
        if path and os.path.exists(path):
            p = subprocess.run([path, "genpkey", "-algorithm", "ed25519"], capture_output=True)
            if p.returncode == 0:
                return path
    return None


def pem(kind: str, der: bytes) -> bytes:
    import base64
    return (f"-----BEGIN {kind}-----\n".encode() + base64.encodebytes(der) + f"-----END {kind}-----\n".encode())


class Signatures(unittest.TestCase):
    def test_rfc8032_vectors(self):
        for sk, pk, msg, sig in RFC8032:
            sk, pk, msg, sig = (bytes.fromhex(x) for x in (sk, pk, msg, sig))
            self.assertEqual(mu.public_key(sk), pk)
            self.assertEqual(mu.sign(sk, msg), sig)
            self.assertTrue(mu.verify_signature(pk, msg, sig))
            bad = bytearray(sig)
            bad[0] ^= 1
            self.assertFalse(mu.verify_signature(pk, msg, bytes(bad)))
            self.assertFalse(mu.verify_signature(pk, msg + b"x", sig))

    def test_s_not_reduced_is_refused(self):
        sk, pk, msg, sig = (bytes.fromhex(x) for x in RFC8032[0])
        s = int.from_bytes(sig[32:], "little") + mu._Q
        self.assertFalse(mu.verify_signature(pk, msg, sig[:32] + s.to_bytes(32, "little")))

    @unittest.skipUnless(openssl_ed25519(), "no openssl with Ed25519")
    def test_openssl_agrees(self):
        openssl = openssl_ed25519()
        tmp = tempfile.mkdtemp(prefix="make-update-ssl-")
        try:
            for i, msg in enumerate((b"", b"PPUPDATE 1\nformat=1\n", os.urandom(3000))):
                seed = os.urandom(32)
                key, pub, m, sig = (os.path.join(tmp, f"{n}{i}") for n in ("key", "pub", "msg", "sig"))
                with open(key, "wb") as fh:
                    fh.write(pem("PRIVATE KEY", bytes.fromhex("302e020100300506032b657004220420") + seed))
                with open(pub, "wb") as fh:
                    fh.write(pem("PUBLIC KEY", bytes.fromhex("302a300506032b6570032100") + mu.public_key(seed)))
                with open(m, "wb") as fh:
                    fh.write(msg)
                p = subprocess.run([openssl, "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", m],
                                   capture_output=True, check=True)
                self.assertEqual(p.stdout, mu.sign(seed, msg))
                self.assertTrue(mu.verify_signature(mu.public_key(seed), msg, p.stdout))
                with open(sig, "wb") as fh:
                    fh.write(mu.sign(seed, msg))
                p = subprocess.run([openssl, "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", pub, "-in", m,
                                    "-sigfile", sig], capture_output=True)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Versions(unittest.TestCase):
    def test_sequences(self):
        self.assertEqual(mu.version_sequence("1.0.1"), 1000001)
        self.assertEqual(mu.version_sequence("999.999.999"), 999999999)
        self.assertEqual(mu.version_sequence("0.0.7"), 7)
        self.assertLess(mu.version_sequence("0.0.999"), mu.version_sequence("0.1.0"))
        self.assertTrue(mu.is_development("0.0.999"))
        self.assertFalse(mu.is_development("0.1.0"))
        for bad in ("0.0.0", "1.0", "1.0.0.0", "1000.0.0", "1.1000.0", "1.0.1000", "01.0.0", "1.00.0", "1.0.01",
                    "1.0.0-rc1", "v1.0.0", "1.0.\u0661", "2026.12.1", "1-0-1", ""):
            with self.assertRaises(mu.UpdateError, msg=bad):
                mu.version_sequence(bad)


class Keys(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="make-update-keys-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_keygen(self):
        p = subprocess.run([sys.executable, "-I", TOOL, "keygen", self.tmp, "--name", "release1"],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        key, pub = os.path.join(self.tmp, "release1.key"), os.path.join(self.tmp, "release1.pub")
        self.assertEqual(stat.S_IMODE(os.stat(key).st_mode), 0o600)
        with open(pub) as fh:
            self.assertEqual(fh.read().strip(), mu.public_key(mu.read_seed(key)).hex())
        self.assertIn(f"public {mu.public_key(mu.read_seed(key)).hex()}", p.stdout)
        p = subprocess.run([sys.executable, "-I", TOOL, "keygen", self.tmp, "--name", "release1"],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn("never overwritten", p.stderr)


    def add_key(self, keys_json, *args):
        return subprocess.run([sys.executable, "-I", TOOL, "add-key", "--keys-json", keys_json, *args],
                              capture_output=True, text=True)

    def test_add_key(self):
        keys_json = os.path.join(self.tmp, "update-keys.json")
        shutil.copy(os.path.join(ROOT, "manifest", "update-keys.json"), keys_json)
        with open(keys_json) as fh:
            before = fh.read()
        # the repository's listing is in the form add-key writes
        self.assertEqual(mu.keys_json_text(json.loads(before)), before)
        p = subprocess.run([sys.executable, "-I", TOOL, "keygen", self.tmp, "--name", "release-3"],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(os.path.join(self.tmp, "release-3.pub")) as fh:
            public = fh.read()
        p = self.add_key(keys_json, "--name", "release-3", "--role", "release", "--public", public)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"added release-3 (release) {public.strip()}", p.stdout)
        with open(keys_json) as fh:
            after = fh.read()
        doc = json.loads(after)
        self.assertEqual([(k["name"], k["role"]) for k in doc["keys"]],
                         [("release-1", "release"), ("release-2", "release"), ("release-3", "release"),
                          ("development", "development")])
        self.assertEqual(doc["keys"][2]["public"], public.strip())
        self.assertEqual({k: v for k, v in doc.items() if k != "keys"},
                         {k: v for k, v in json.loads(before).items() if k != "keys"})
        self.assertEqual(mu.keys_json_text(doc), after)
        self.assertEqual(stat.S_IMODE(os.stat(keys_json).st_mode), 0o644)
        # every release key signs a release; the listing reads as the image builder reads it
        roles = mu.key_roles(keys_json)
        self.assertEqual(roles[public.strip()], ("release-3", "release"))
        sys.path.insert(0, ROOT)
        from image import release as image_release
        root = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(root, "manifest"))
        shutil.copy(keys_json, os.path.join(root, "manifest", "update-keys.json"))
        found = image_release.load_keys(root)["keys"]
        self.assertEqual(image_release.keys_text(found, False).splitlines()[2], f"{public.strip()} release-3")

    def test_add_key_refusals(self):
        keys_json = os.path.join(self.tmp, "update-keys.json")
        shutil.copy(os.path.join(ROOT, "manifest", "update-keys.json"), keys_json)
        with open(keys_json) as fh:
            before = fh.read()
        listed = json.loads(before)["keys"][0]
        fresh = mu.public_key(os.urandom(32)).hex()
        not_a_point = next(h for h in (f"{i:02x}" * 32 for i in range(2, 256))
                           if mu._decompress(bytes.fromhex(h)) is None)
        cases = {
            "name listed": (["--name", listed["name"], "--role", "release", "--public", fresh], "listed already"),
            "key listed": (["--name", "release-9", "--role", "release", "--public", listed["public"]],
                           "listed already"),
            "short hex": (["--name", "release-9", "--role", "release", "--public", fresh[:-2]], "not 64"),
            "upper-case hex": (["--name", "release-9", "--role", "release", "--public", fresh.upper()], "not 64"),
            "not a point": (["--name", "release-9", "--role", "release", "--public", not_a_point], "Ed25519"),
            "name": (["--name", "Release-9", "--role", "release", "--public", fresh], "key name"),
            "name too long": (["--name", "r" * 33, "--role", "release", "--public", fresh], "key name"),
            "role": (["--name", "release-9", "--role", "owner", "--public", fresh], "invalid choice"),
        }
        for name, (args, word) in cases.items():
            with self.subTest(name=name):
                p = self.add_key(keys_json, *args)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn(word, p.stderr)
                with open(keys_json) as fh:
                    self.assertEqual(fh.read(), before)


@unittest.skipUnless(find_tool("mke2fs"), "no mke2fs")
class Build(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="make-update-build-")
        self.dev_seed, self.rel_seed, self.other_seed = os.urandom(32), os.urandom(32), os.urandom(32)
        self.dev_key = self.key_file("dev", self.dev_seed)
        self.rel_key = self.key_file("rel", self.rel_seed)
        self.other_key = self.key_file("other", self.other_seed)
        self.keys_json = os.path.join(self.tmp, "update-keys.json")
        with open(self.keys_json, "w") as fh:
            json.dump({"format": 1, "keys": [
                {"name": "test-development", "role": "development", "public": mu.public_key(self.dev_seed).hex()},
                {"name": "test-release", "role": "release", "public": mu.public_key(self.rel_seed).hex()}]}, fh)
        self.device_keys = os.path.join(self.tmp, "paperplane-update-keys")
        with open(self.device_keys, "w") as fh:
            fh.write(f"{mu.public_key(self.dev_seed).hex()} test-development\n"
                     f"{mu.public_key(self.rel_seed).hex()} test-release\n")
        self.out = os.path.join(self.tmp, "out")
        os.makedirs(self.out)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def key_file(self, name: str, seed: bytes) -> str:
        path = os.path.join(self.tmp, name + ".key")
        with open(path, "w") as fh:
            fh.write(seed.hex() + "\n")
        return path

    def image(self, version="0.0.3", release=True, label="SYSTEM-A", build_id="pp-0123abcd", name="img",
              system_build_id=None, record=None, boot=True) -> tuple:
        """(image, manifest): an MBR with SYSTEM-A at P2_START and its ext4 made from a staged root, with the system's
        boot entry unless boot is False. The manifest's release record is the release file's facts, or record (None:
        as the file; False: none)."""
        stage = os.path.join(self.tmp, name + "-root")
        os.makedirs(os.path.join(stage, "etc"))
        if boot:
            os.makedirs(os.path.join(stage, "boot", "extlinux"))
            with open(os.path.join(stage, "boot", "extlinux", "extlinux.conf"), "w") as fh:
                fh.write("LABEL test\n  LINUX /boot/Image\n")
        os.makedirs(os.path.join(stage, "usr", "sbin"))
        with open(os.path.join(stage, "usr", "sbin", "ppupdate"), "wb") as fh:
            fh.write(os.urandom(70000))  # extents past one block
        if release:
            with open(os.path.join(stage, "etc", "paperplane-release"), "w") as fh:
                fh.write(f"VERSION={version}\nSEQUENCE={mu.version_sequence(version)}\nDEVICE=rg-sp\nCHIP=h700\n"
                         "LAYOUT=1\nLOADER=ppslot\n")
        with open(os.path.join(stage, "etc", "paperplane-build-id"), "w") as fh:
            fh.write((system_build_id or build_id) + "\n")
        fs = os.path.join(self.tmp, name + ".ext4")
        subprocess.run([find_tool("mke2fs"), "-q", "-t", "ext4", "-b", "4096", "-I", "256", "-m", "0", "-O",
                        EXT4_FEATURES, "-L", label, "-E", "root_owner=0:0", "-d", stage, "-F", fs,
                        str(P2_FS_SECTORS * SECTOR // 4096)], check=True, capture_output=True,
                       env={"PATH": "/usr/bin:/bin", "E2FSPROGS_FAKE_TIME": "1794009600"})
        img = os.path.join(self.tmp, name + ".img")
        mbr = bytearray(SECTOR)
        struct.pack_into("<B3xB3xII", mbr, 446 + 16, 0, 0x83, P2_START, 2 * P2_FS_SECTORS)
        mbr[510:512] = b"\x55\xaa"
        with open(img, "wb") as fh, open(fs, "rb") as src:
            fh.write(mbr)
            fh.seek(P2_START * SECTOR)
            fh.write(src.read())
        with open(img, "rb") as fh:
            sha = hashlib.sha256(fh.read()).hexdigest()
        manifest = img[:-4] + ".manifest.json"
        with open(manifest, "w") as fh:
            doc = {"build_id": build_id, "image_sha256": sha,
                   "release": {"version": version, "sequence": mu.version_sequence(version), "device": "rg-sp",
                               "chip": "h700"},
                   "layout": {"partition_constants": {"P2_START": P2_START, "P2_FS_SECTORS": P2_FS_SECTORS}}}
            if record is False:
                del doc["release"]
            elif record:
                doc["release"].update(record)
            json.dump(doc, fh)
        with open(fs, "rb") as fh:
            self.system = fh.read()
        return img, manifest

    def build(self, img, manifest, key, *extra):
        return subprocess.run([sys.executable, "-I", TOOL, "build", "--image", img, "--manifest", manifest, "--key",
                               key, "--keys-json", self.keys_json, "--out", self.out] + list(extra),
                              capture_output=True, text=True)

    def verify(self, path, keys=None):
        return subprocess.run([sys.executable, "-I", TOOL, "verify", path, "--keys", keys or self.device_keys],
                              capture_output=True, text=True)

    def test_dev_build_format(self):
        img, manifest = self.image()
        p = self.build(img, manifest, self.dev_key)
        self.assertEqual(p.returncode, 0, p.stderr)
        path = p.stdout.strip()
        self.assertEqual(path, os.path.join(self.out, "paperplane-rg-sp-0.0.3.update"))
        with open(path, "rb") as fh:
            data = fh.read()
        head_end = data.index(b"\n\n") + 2
        lines = data[:head_end].decode().split("\n")
        self.assertEqual(lines[0], "PPUPDATE 1")
        self.assertEqual([x.split("=")[0] for x in lines[1:14]], list(mu.HEADER_KEYS))
        f = dict(x.split("=", 1) for x in lines[1:14])
        payload = data[head_end:]
        self.assertEqual(f, {
            "format": "1", "version": "0.0.3", "sequence": "3", "devices": "rg-sp", "chip": "h700",
            "layout": "1", "loader": "ppslot", "compression": "zstd", "payload_bytes": str(len(payload)),
            "payload_sha256": hashlib.sha256(payload).hexdigest(), "system_bytes": str(P2_FS_SECTORS * SECTOR),
            "system_sha256": hashlib.sha256(self.system).hexdigest(), "build_id": "pp-0123abcd"})
        self.assertLessEqual(head_end, mu.HEADER_MAX)
        sig_line = lines[14]
        self.assertTrue(sig_line.startswith("sig="))
        pub, sig = sig_line[4:].split(" ")
        self.assertEqual(pub, mu.public_key(self.dev_seed).hex())
        signed = data[:data.index(b"sig=")]
        self.assertTrue(mu.verify_signature(bytes.fromhex(pub), signed, bytes.fromhex(sig)))
        from compression import zstd
        self.assertEqual(payload[:4], b"\x28\xb5\x2f\xfd")
        self.assertEqual(zstd.decompress(payload), self.system)
        p = self.verify(path)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("ok version=0.0.3 sequence=3 devices=rg-sp chip=h700 key=test-development", p.stdout)
        self.assertEqual(self.verify(path, self.keys_json).returncode, 0)

    def test_same_bytes_twice(self):
        img, manifest = self.image()
        p = self.build(img, manifest, self.dev_key)
        with open(p.stdout.strip(), "rb") as fh:
            first = fh.read()
        os.unlink(p.stdout.strip())
        p = self.build(img, manifest, self.dev_key)
        with open(p.stdout.strip(), "rb") as fh:
            self.assertEqual(fh.read(), first)
        self.assertEqual(sorted(os.listdir(self.out)), ["paperplane-rg-sp-0.0.3.update"])

    def test_out_folder_missing(self):
        img, manifest = self.image()
        p = self.build(img, manifest, self.dev_key, "--out", os.path.join(self.out, "missing"))
        self.assertEqual(p.returncode, 1)
        self.assertIn("no such folder", p.stderr)
        self.assertEqual(os.listdir(self.out), [])

    def test_release_build(self):
        img, manifest = self.image(version="1.0.1")
        p = self.build(img, manifest, self.rel_key)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.strip().endswith("paperplane-rg-sp-1.0.1.update"))
        self.assertIn("sequence=1000001", self.verify(p.stdout.strip()).stdout)

    def test_roles_refused(self):
        img, manifest = self.image(version="1.0.1", name="rel")
        p = self.build(img, manifest, self.dev_key)
        self.assertEqual(p.returncode, 1)
        self.assertIn("signed only with a release key", p.stderr)
        img, manifest = self.image(version="0.0.2", name="dev")
        p = self.build(img, manifest, self.rel_key)
        self.assertEqual(p.returncode, 1)
        self.assertIn("signed only with a development key", p.stderr)
        p = self.build(img, manifest, self.other_key)
        self.assertEqual(p.returncode, 1)
        self.assertIn("is not in", p.stderr)
        self.assertEqual(os.listdir(self.out), [])

    def test_image_not_its_manifests(self):
        img, manifest = self.image()
        with open(img, "r+b") as fh:
            fh.seek(100)
            fh.write(b"x")
        p = self.build(img, manifest, self.dev_key)
        self.assertEqual(p.returncode, 1)
        self.assertIn("image_sha256", p.stderr)

    def test_build_id_not_the_systems(self):
        img, manifest = self.image(system_build_id="pp-ffffffff")
        p = self.build(img, manifest, self.dev_key)
        self.assertEqual(p.returncode, 1)
        self.assertIn("paperplane-build-id", p.stderr)

    def test_label_not_system_a(self):
        img, manifest = self.image(label="rootfs")
        p = self.build(img, manifest, self.dev_key)
        self.assertEqual(p.returncode, 1)
        self.assertIn("label", p.stderr)

    def test_without_release_file(self):
        img, manifest = self.image(release=False)
        p = self.build(img, manifest, self.dev_key)
        self.assertEqual(p.returncode, 1)
        self.assertIn("has no /etc/paperplane-release", p.stderr)
        # The version comes from the image alone: there is no option for it.
        img, manifest = self.image(name="with")
        p = self.build(img, manifest, self.dev_key, "--version", "0.0.4")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(os.listdir(self.out), [])

    def test_without_the_systems_boot_entry(self):
        """A system with no /boot/extlinux/extlinux.conf (a boot-sequence card's: its boot files are on BOOT) could
        not start from its slot after an install: refused, nothing written."""
        img, manifest = self.image(boot=False)
        p = self.build(img, manifest, self.dev_key)
        self.assertEqual(p.returncode, 1)
        self.assertIn("SYSTEM-A has no /boot/extlinux/extlinux.conf", p.stderr)
        self.assertIn('"sequence": false', p.stderr)
        self.assertEqual(os.listdir(self.out), [])

    def test_manifest_release_record_must_match(self):
        for n, (record, word) in enumerate(((False, "no release record"),
                                            ({"version": "0.0.4", "sequence": 4}, "release version"),
                                            ({"sequence": 4}, "release sequence"),
                                            ({"device": "rg34xx"}, "release device"),
                                            ({"chip": "rk3326"}, "release chip"))):
            with self.subTest(record=record):
                img, manifest = self.image(name=f"r{n}", record=record)
                p = self.build(img, manifest, self.dev_key)
                self.assertEqual(p.returncode, 1)
                self.assertIn(word, p.stderr)
        self.assertEqual(os.listdir(self.out), [])

    def test_verify_refusals(self):
        img, manifest = self.image()
        path = self.build(img, manifest, self.dev_key).stdout.strip()
        with open(path, "rb") as fh:
            good = fh.read()
        head_end = good.index(b"\n\n") + 2
        cases = {
            "header": good.replace(b"chip=h700", b"chip=h701"),
            "payload": good[:-50] + bytes([good[-50] ^ 1]) + good[-49:],
            "length": good + b"\0",
            "unsigned": good[:good.index(b"sig=")] + b"\n" + good[head_end:],
            "order": good.replace(b"format=1\nversion", b"version", 1),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                bad = os.path.join(self.tmp, name + ".update")
                with open(bad, "wb") as fh:
                    fh.write(data)
                self.assertEqual(self.verify(bad).returncode, 1)
        with open(self.device_keys, "w") as fh:
            fh.write(f"{mu.public_key(self.rel_seed).hex()} test-release\n")
        p = self.verify(path)
        self.assertEqual(p.returncode, 1)
        self.assertIn("not in", p.stderr)



class Zstd(unittest.TestCase):
    def test_window_within_the_decoders_limit(self):
        import re
        with open(PPUPDATE_C) as fh:
            m = re.search(r"^#define WINDOW_LOG_MAX (\d+)\b", fh.read(), re.M)
        self.assertTrue(m, "ppupdate.c has no WINDOW_LOG_MAX")
        self.assertEqual(int(m.group(1)), mu.DEVICE_WINDOW_LOG_MAX)
        self.assertTrue(mu.ZSTD_WINDOW_LOG is None or 10 <= mu.ZSTD_WINDOW_LOG <= mu.DEVICE_WINDOW_LOG_MAX)
        self.assertIn(mu.ZSTD_LEVEL, range(1, 23))

    def test_frame_window(self):
        data = os.urandom(5000) * 20
        frame = mu.compress(data)
        self.assertEqual(mu.frame_window(frame), len(data))  # one segment: the window is the content
        for descriptor, window in ((17 << 3, 1 << 27), ((17 << 3) | 4, (1 << 27) + (1 << 26)), (0, 1024)):
            self.assertEqual(mu.frame_window(mu.ZSTD_MAGIC + bytes([0, descriptor])), window)
        limit = (mu.DEVICE_WINDOW_LOG_MAX - 10) << 3  # the descriptor of a window of exactly the limit
        mu.check_window(mu.ZSTD_MAGIC + bytes([0, limit]))
        with self.assertRaises(mu.UpdateError):
            mu.check_window(mu.ZSTD_MAGIC + bytes([0, limit | 1]))
        with self.assertRaises(mu.UpdateError):
            mu.frame_window(b"PK\3\4xx")

    def test_frame_over_the_limit_refused(self):
        saved = mu.DEVICE_WINDOW_LOG_MAX
        mu.DEVICE_WINDOW_LOG_MAX = 12
        try:
            with self.assertRaises(mu.UpdateError):
                mu.compress(os.urandom(8192))
        finally:
            mu.DEVICE_WINDOW_LOG_MAX = saved


def update_file(folder, seed, version, device="rg-sp", layout="1", loader="ppslot", name=None):
    """An update file made with make_update's functions from a small stand-in system (an ext4 superblock magic)."""
    system = bytearray(os.urandom(4096) * 16)
    system[1024:2048] = bytes(1024)
    struct.pack_into("<H", system, 1024 + 0x38, 0xEF53)
    payload = mu.compress(bytes(system))
    fields = {"format": 1, "version": version, "sequence": mu.version_sequence(version), "devices": device,
              "chip": "h700", "layout": layout, "loader": loader, "compression": "zstd",
              "payload_bytes": len(payload), "payload_sha256": hashlib.sha256(payload).hexdigest(),
              "system_bytes": len(system), "system_sha256": hashlib.sha256(system).hexdigest(), "build_id": "pp-1"}
    head = mu.header_text(fields)
    head += f"sig={mu.public_key(seed).hex()} {mu.sign(seed, head).hex()}\n\n".encode()
    path = os.path.join(folder, name or mu.update_name(device, version))
    with open(path, "wb") as fh:
        fh.write(head + payload)
    return path


class Index(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="make-update-index-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dev_seed, self.rel_seed, self.other_seed = os.urandom(32), os.urandom(32), os.urandom(32)
        self.keys_json = os.path.join(self.tmp, "update-keys.json")
        with open(self.keys_json, "w") as fh:
            json.dump({"keys": [
                {"name": "test-development", "role": "development", "public": mu.public_key(self.dev_seed).hex()},
                {"name": "test-release", "role": "release", "public": mu.public_key(self.rel_seed).hex()}]}, fh)
        self.device_keys = os.path.join(self.tmp, "paperplane-update-keys")
        with open(self.device_keys, "w") as fh:
            fh.write(f"{mu.public_key(self.dev_seed).hex()} test-development\n"
                     f"{mu.public_key(self.rel_seed).hex()} test-release\n")
        self.keys = {}
        for name, seed in (("dev", self.dev_seed), ("rel", self.rel_seed), ("other", self.other_seed)):
            self.keys[name] = os.path.join(self.tmp, name + ".key")
            with open(self.keys[name], "w") as fh:
                fh.write(seed.hex() + "\n")
        self.files = os.path.join(self.tmp, "files")
        self.out = os.path.join(self.tmp, "out")
        os.makedirs(self.files)
        os.makedirs(self.out)

    def run_tool(self, *args):
        return subprocess.run([sys.executable, "-I", TOOL] + list(args), capture_output=True, text=True)

    def index(self, key, *files, base=BASE, prefix=FILES):
        return self.run_tool("index", "--key", self.keys[key], "--out", self.out, "--keys-json", self.keys_json,
                             "--base", base, *(["--files", prefix] if prefix else []), *files)

    def test_index_text_and_verify(self):
        a = update_file(self.files, self.rel_seed, "1.0.2", "rg34xx")
        b = update_file(self.files, self.rel_seed, "1.0.2", "rg-sp")
        p = self.index("rel", a, b)
        self.assertEqual(p.returncode, 0, p.stderr)
        path = os.path.join(self.out, "paperplane.index")
        self.assertEqual(p.stdout.strip(), path)
        with open(path, "rb") as fh:
            text = fh.read()
        lines = text.decode().split("\n")
        file_lines = []
        for f in (b, a):  # sorted by device: rg-sp before rg34xx
            with open(f, "rb") as fh:
                data = fh.read()
            dev = os.path.basename(f).split("-1.0.")[0][len("paperplane-"):]
            file_lines.append(f"file={dev} {os.path.basename(f)} {len(data)} {hashlib.sha256(data).hexdigest()}")
        self.assertEqual(lines[:9], ["PPINDEX 2", "format=2", "version=1.0.2", "sequence=1000002", "layout=1",
                                     "loader=ppslot", f"base={BASE}"] + file_lines)
        pub, sig = lines[9][4:].split(" ")
        self.assertEqual(pub, mu.public_key(self.rel_seed).hex())
        self.assertEqual(lines[10:], ["", ""])
        self.assertTrue(mu.verify_signature(bytes.fromhex(pub), text[:text.index(b"sig=")], bytes.fromhex(sig)))
        for keys in (self.device_keys, self.keys_json):
            for prefix in ([], ["--files", FILES]):
                p = self.run_tool("verify-index", path, "--keys", keys, *prefix)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(p.stdout, f"ok version=1.0.2 sequence=1000002 layout=1 loader=ppslot base={BASE} "
                                           "key=test-release devices=rg-sp,rg34xx\n")
        # the device's check of base: the image's prefix and one segment
        for prefix in ("https://github.com/PaperPlaneOS/other/releases/download/", BASE + "/", FILES[:-1],
                       "http://192.0.2.50:8080/"):
            with self.subTest(prefix=prefix):
                p = self.run_tool("verify-index", path, "--keys", self.device_keys, "--files", prefix)
                self.assertEqual(p.returncode, 1)
                self.assertRegex(p.stderr, "base .* is not a folder of|files prefix .* is not")
        os.unlink(path)
        self.assertEqual(self.index("rel", b, a).returncode, 0)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), text, "the same files give the same index")

    def test_a_second_release_key_signs_the_index(self):
        # files signed with one release key, the index with another: both listed as release keys
        second = os.urandom(32)
        with open(self.keys_json) as fh:
            doc = json.load(fh)
        doc["keys"].append({"name": "test-release-2", "role": "release", "public": mu.public_key(second).hex()})
        with open(self.keys_json, "w") as fh:
            json.dump(doc, fh)
        self.keys["rel2"] = os.path.join(self.tmp, "rel2.key")
        with open(self.keys["rel2"], "w") as fh:
            fh.write(second.hex() + "\n")
        f = update_file(self.files, self.rel_seed, "1.0.2")
        p = self.index("rel2", f)
        self.assertEqual(p.returncode, 0, p.stderr)
        path = os.path.join(self.out, "paperplane.index")
        p = self.run_tool("verify-index", path, "--keys", self.keys_json)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("key=test-release-2", p.stdout)
        # a device that trusts the first release key only refuses it
        p = self.run_tool("verify-index", path, "--keys", self.device_keys)
        self.assertEqual(p.returncode, 1)

    def test_development_index(self):
        f = update_file(self.files, self.dev_seed, "0.0.4")
        self.assertEqual(self.index("dev", f).returncode, 0)

    def test_refusals(self):
        rel = update_file(self.files, self.rel_seed, "1.0.2")
        cases = {
            "two versions": ("rel", [rel, update_file(self.files, self.rel_seed, "1.0.3", "rg34xx")],
                             "one version"),
            "two layouts": ("rel", [rel, update_file(self.files, self.rel_seed, "1.0.2", "rg34xx", layout="2")],
                            "one version"),
            "several devices": ("rel", [update_file(self.files, self.rel_seed, "1.0.2", "rg-sp,rg34xx")],
                                "several devices"),
            "misnamed": ("rel", [update_file(self.files, self.rel_seed, "1.0.2", name="update.update")],
                         "names this file"),
            "release file signed with a development key": (
                "rel", [update_file(self.files, self.dev_seed, "1.0.4", "rg40xxh")], "release key"),
            "file key not listed": ("rel", [update_file(self.files, self.other_seed, "1.0.2", "rg28xx")],
                                    "not in"),
            "index key with the wrong role": ("dev", [rel], "release key"),
            "index key not listed": ("other", [rel], "is not in"),
            "no file": ("rel", [], "the following arguments are required"),
        }
        bases = {
            "base with a trailing slash": BASE + "/",
            "base not of the form": "https://h/a b",
            "base not under the prefix": "https://github.com/PaperPlaneOS/other/releases/download/v1.0.2",
            "base two segments under the prefix": FILES + "v1.0.2/x",
            "base the prefix itself": FILES[:-1],
            "base http under an https prefix": "http" + BASE[5:],
        }
        for name, base in bases.items():
            cases[name] = ("rel", [rel], "base", base)
        for name, (key, files, word, *base) in cases.items():
            with self.subTest(name=name):
                p = self.index(key, *files, base=base[0] if base else BASE)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn(word, p.stderr)
                self.assertEqual(os.listdir(self.out), [])

    def test_index_out_folder_missing(self):
        f = update_file(self.files, self.dev_seed, "0.0.4")
        p = self.run_tool("index", "--key", self.keys["dev"], "--out", os.path.join(self.out, "missing"),
                          "--keys-json", self.keys_json, "--base", BASE, f)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no such folder", p.stderr)

    def test_two_files_for_one_device(self):
        a = update_file(self.files, self.rel_seed, "1.0.2")
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        b = update_file(other, self.rel_seed, "1.0.2")
        p = self.index("rel", a, b)
        self.assertEqual(p.returncode, 1)
        self.assertIn("a second file for rg-sp", p.stderr)

    def test_verify_index_refusals(self):
        f = update_file(self.files, self.rel_seed, "1.0.2")
        self.assertEqual(self.index("rel", f).returncode, 0)
        path = os.path.join(self.out, "paperplane.index")
        with open(path, "rb") as fh:
            good = fh.read()

        def signed(text: bytes, seed=self.rel_seed) -> bytes:
            return text + f"sig={mu.public_key(seed).hex()} {mu.sign(seed, text).hex()}\n\n".encode()

        body = good[:good.index(b"sig=")]
        extra = f"file=a-dev paperplane-a-dev-1.0.2.update 5 {'0' * 64}\n".encode()
        cases = {
            "changed": good.replace(b"layout=1", b"layout=2"),
            "after": good + b"x",
            "unsorted": signed(body + extra),
            "untrusted": signed(body, self.other_seed),
            "no file": signed(body[:body.index(b"file=")]),
            "sequence": signed(body.replace(b"sequence=1000002", b"sequence=1000003")),
            "format 1": signed(body.replace(b"PPINDEX 2\nformat=2", b"PPINDEX 1\nformat=1")),
            "no base": signed(body.replace(f"base={BASE}\n".encode(), b"")),
            "base after the files": signed(body.replace(f"base={BASE}\n".encode(), b"") + f"base={BASE}\n".encode()),
            "base with a trailing slash": signed(body.replace(f"base={BASE}".encode(), f"base={BASE}/".encode())),
            "base twice": signed(body.replace(f"base={BASE}\n".encode(), f"base={BASE}\nbase={BASE}\n".encode())),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                bad = os.path.join(self.tmp, name + ".index")
                with open(bad, "wb") as fh:
                    fh.write(data)
                self.assertEqual(self.run_tool("verify-index", bad, "--keys", self.device_keys).returncode, 1)


if __name__ == "__main__":
    unittest.main()
