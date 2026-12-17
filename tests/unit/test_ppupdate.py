#!/usr/bin/env python3
"""Host tests for the update installer ppupdate (packages/ppupdate).

Run with: python3 -I tests/unit/test_ppupdate.py

Builds ppupdate from the same files as the device build (ppupdate.c, sha256.h, and the Monocypher and zstd files
packages/ppupdate/sources.txt names, taken from the pinned archives in the download cache), once with the host-test
hook that ends the program at a chosen write (a power cut there) and once without it, and ppbootctl
(packages/ppbootctl), with the host's C compiler. Then runs them in a folder that stands in for the device
(PPUPDATE_ROOT): etc/paperplane-release, etc/paperplane-update-keys, proc/cmdline, proc/mounts, GAMES at mnt/games,
and the card as the file dev/mmcblk0 (MBR with BOOT, SYSTEM-A, GAMES and SYSTEM-B entries in the order of
image/common.py's LAYOUT, smaller; BOOT a FAT32 made by the image builder's own common.build_fat with mtools, holding
card.txt, extlinux/ and sdtune.bin).
Update files are made with tools/make_update.py's own functions (header, Ed25519, zstd), so the two implementations
are checked against each other. Keys are made here; no other key is read.

Checks: SHA-256 against FIPS 180-4's examples and hashlib; a good install (the slot written and read back, its label,
the record a trial of the other slot with one try as ppbootctl decodes it, every other byte of the card and every
file on BOOT and GAMES unchanged); every refusal (signature, key, unsigned, payload, device and chip ("device"),
layout, loader and slot size ("reflash"), versions, record states, a mounted slot) writes nothing or leaves the
record as it was; card.txt read from BOOT's FAT32 without a mount, and every malformed BOOT (no file, a deleted
entry, a long name only, a corrupt boot sector, a broken cluster chain, entry 1 not FAT) gives "reflash"; a cut at
every write leaves the record naming the running system and the next install works; check's choice among several
files and the order of its results (found, invalid, reflash, device, current, none); done removes only the installed
version's file; the device build has no test hook.

Skipped without a C compiler or mtools, or when the pinned archives are neither in the download cache nor downloadable.
Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import hashlib
import os
import random
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)
import fetch  # noqa: E402
import make_update  # noqa: E402
from image import common  # noqa: E402  (build_fat: BOOT as the image builder makes it)

PKG = os.path.join(ROOT, "packages", "ppupdate")
BOOTCTL_SRC = os.path.join(ROOT, "packages", "ppbootctl")
SECTOR = 512
MiB = 1 << 20
# The test image (512-byte sectors): partitions in LAYOUT's order, small.
P1, P1_N = 32768, 2048
P2, P2_N = 34816, 8192
P4, P4_N = 43008, 8192
P3, P3_N = 51200, 4096
DISK_SECTORS = P3 + P3_N
SYSTEM_BYTES = 3 * MiB  # three 1 MiB writes
CMDLINE = "console=ttyS0 root=/dev/mmcblk0p2 rootwait init=/init\n"
DEVICE, CHIP = "rg-sp", "h700"
RUNNING = "1.0.1"
HOOK_WORD = b"PPUPDATE_TEST_CUT"
FREE_HOOK_WORD = b"PPUPDATE_TEST_FREE"
CARD = "LAYOUT=1\nLOADER=m3h\nLOADER_CAPS=ppslot\n"


def compiler():
    for name in ("cc", "gcc", "clang"):
        found = shutil.which(name)
        if found:
            return found
    return None


def sources(folder: str) -> str:
    """The files sources.txt names, from the pinned archives (download cache), written under folder. Returns folder,
    or raises unittest.SkipTest when an archive cannot be had."""
    import json
    with open(os.path.join(PKG, "package.json")) as fh:
        pins = {s["file"]: s for s in json.load(fh)["sources"]}
    wanted = {}
    with open(os.path.join(PKG, "sources.txt")) as fh:
        for line in fh:
            if line.strip() and not line.startswith("#"):
                archive, member = line.split()
                wanted.setdefault(archive, set()).add(member)
    for archive, members in wanted.items():
        pin = pins[archive]
        local = os.path.join(folder, archive)
        try:
            fetch.get(local, [pin["url"]] + ([pin["mirror_url"]] if pin.get("mirror_url") else []), pin["sha256"],
                      pin["bytes"])
        except fetch.FetchError as exc:
            raise unittest.SkipTest(f"{archive}: {exc}")
        with tarfile.open(local) as tar:
            for m in tar.getmembers():
                if m.name in members and m.isfile():
                    dst = os.path.join(folder, m.name)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    with open(dst, "wb") as out:
                        out.write(tar.extractfile(m).read())
                    members.discard(m.name)
        if members:
            raise AssertionError(f"{archive} lacks {sorted(members)}")
        os.unlink(local)
    return folder


def source_top(name: str) -> str:
    """The top folder of a pinned archive (name-version), from package.json."""
    import json
    with open(os.path.join(PKG, "package.json")) as fh:
        pin = {s["name"]: s for s in json.load(fh)["sources"]}[name]
    return f"{name}-{pin['version']}"


def build_ppupdate(cc: str, src: str, out: str, hooks: bool) -> None:
    mono, zstd = os.path.join(src, source_top("monocypher"), "src"), os.path.join(src, source_top("zstd"), "lib")
    files = [os.path.join(PKG, "ppupdate.c"), os.path.join(mono, "monocypher.c"),
             os.path.join(mono, "optional", "monocypher-ed25519.c")]
    files += [os.path.join(zstd, "common", n + ".c") for n in
              ("debug", "entropy_common", "error_private", "fse_decompress", "xxhash", "zstd_common")]
    files += [os.path.join(zstd, "decompress", n + ".c") for n in
              ("huf_decompress", "zstd_ddict", "zstd_decompress", "zstd_decompress_block")]
    flags = ["-std=gnu11", "-O2", "-DZSTD_DISABLE_ASM", "-DZSTD_LEGACY_SUPPORT=0", "-DZSTD_TRACE=0",
             "-I", mono, "-I", os.path.join(mono, "optional"), "-I", zstd, "-I", PKG]
    if hooks:
        flags.append("-DPPUPDATE_TEST_HOOKS")
    # ppupdate.c alone with the device build's warnings as errors
    subprocess.run([cc] + flags + ["-Wall", "-Wextra", "-Werror", "-fsyntax-only", files[0]], check=True)
    subprocess.run([cc] + flags + ["-o", out] + files, check=True)


def fake_system(seed: int = 1, label: bytes = b"SYSTEM-A", size: int = SYSTEM_BYTES, csum: bool = False) -> bytes:
    """A stand-in for SYSTEM-A's ext4: varied bytes with an ext4 superblock ppupdate accepts."""
    rnd = random.Random(seed)
    data = bytearray()
    while len(data) < size:
        data += bytes(rnd.getrandbits(8) for _ in range(512)) + bytes(rnd.randrange(64)) * 1536
    data = data[:size]
    sb = 1024
    data[sb:sb + 1024] = bytes(1024)
    struct.pack_into("<IIIIIII", data, sb, 1024, size // 4096, 0, 100, 10, 0, 2)
    struct.pack_into("<H", data, sb + 0x38, 0xEF53)
    struct.pack_into("<I", data, sb + 0x64, 0x400 if csum else 0)
    data[sb + 0x78:sb + 0x88] = label.ljust(16, b"\0")
    return bytes(data)


def update_file(seed: bytes, system: bytes, *, version="1.0.2", sequence=None, devices=DEVICE, chip=CHIP,
                layout="1", loader="ppslot", system_bytes=None, build_id="pp-test", signed=True,
                payload=None, pub=None) -> bytes:
    payload = make_update.compress(system) if payload is None else payload
    fields = {"format": 1, "version": version,
              "sequence": make_update.version_sequence(version) if sequence is None else sequence,
              "devices": devices, "chip": chip, "layout": layout, "loader": loader, "compression": "zstd",
              "payload_bytes": len(payload), "payload_sha256": hashlib.sha256(payload).hexdigest(),
              "system_bytes": len(system) if system_bytes is None else system_bytes,
              "system_sha256": hashlib.sha256(system).hexdigest(), "build_id": build_id}
    head = make_update.header_text(fields)
    if signed:
        key = pub or make_update.public_key(seed)
        head += f"sig={key.hex()} {make_update.sign(seed, head).hex()}\n\n".encode()
    else:
        head += b"\n"
    return head + payload


def server_urls(server: str) -> dict:
    """The release file's update lines for a test server at server (image/release.py's test image layout)."""
    return {"UPDATE_STABLE": f"{server}/paperplane.index", "UPDATE_BETA": f"{server}/beta.index",
            "UPDATE_FILES": f"{server}/"}


def find_tool_or_none(name):
    try:
        return common.find_tool(name)
    except Exception:
        return None


@unittest.skipUnless(compiler(), "no C compiler")
@unittest.skipUnless(all(find_tool_or_none(n) for n in ("mformat", "mcopy", "mmd")), "no mtools")
class Card(unittest.TestCase):
    """The programs built once, and a fresh device folder with its card for each test (no tests of its own; also
    used by tests/unit/test_update_online.py)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ppupdate-test-")
        cc = compiler()
        try:
            src = sources(os.path.join(cls.tmp, "src"))
        except unittest.SkipTest:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise
        cls.tool = os.path.join(cls.tmp, "ppupdate-hooks")
        cls.device_tool = os.path.join(cls.tmp, "ppupdate")
        build_ppupdate(cc, src, cls.tool, hooks=True)
        build_ppupdate(cc, src, cls.device_tool, hooks=False)
        cls.bootctl = os.path.join(cls.tmp, "ppbootctl")
        subprocess.run([cc, "-std=gnu11", "-O2", "-I", BOOTCTL_SRC, "-o", cls.bootctl,
                        os.path.join(BOOTCTL_SRC, "ppbootctl.c")], check=True)
        cls.sha_harness = os.path.join(cls.tmp, "sha")
        harness = os.path.join(cls.tmp, "sha.c")
        with open(harness, "w") as fh:
            fh.write(SHA_HARNESS)
        subprocess.run([cc, "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror", "-I", PKG, "-o", cls.sha_harness,
                        harness], check=True)
        cls.seed = bytes(range(32))
        cls.pub = make_update.public_key(cls.seed)
        cls.other_seed = bytes(range(1, 33))
        cls.system = fake_system()
        cls.good = update_file(cls.seed, cls.system)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ---- the device folder

    def setUp(self):
        self.root = os.path.join(self.tmp, "root-" + self._testMethodName)
        r = self.root
        for d in ("etc", "proc", "usr/sbin", "dev", "mnt/games/Update",
                  "mnt/games/Roms/GBA", "mnt/games/Saves/GBA"):
            os.makedirs(os.path.join(r, d))
        self.release(RUNNING)
        self.write("etc/paperplane-update-keys", f"{self.pub.hex()} test-release\n")
        self.write("proc/cmdline", CMDLINE)
        self.write("proc/mounts", "/dev/mmcblk0p2 / ext4 ro,relatime 0 0\n"
                                  "/dev/mmcblk0p1 /run/paperplane-boot vfat rw,noatime 0 0\n"
                                  "/dev/mmcblk0p3 /mnt/games vfat rw,noatime 0 0\n")
        shutil.copy(self.bootctl, os.path.join(r, "usr/sbin/ppbootctl"))
        self.write("mnt/games/Roms/GBA/game.gba", os.urandom(4096))
        self.write("mnt/games/Saves/GBA/game.srm", os.urandom(512))
        self.write("mnt/games/Update/readme.txt", "notes\n")
        self.disk = os.path.join(r, "dev/mmcblk0")
        self.make_disk()

    def write(self, rel: str, data) -> str:
        path = os.path.join(self.root, rel)
        with open(path, "wb" if isinstance(data, bytes) else "w") as fh:
            fh.write(data)
        return path

    def release(self, version: str, device=DEVICE, chip=CHIP, urls=None) -> None:
        """etc/paperplane-release; urls: {"UPDATE_STABLE": URL, ...}, the lines written in that order."""
        self.write("etc/paperplane-release", f"VERSION={version}\nSEQUENCE={make_update.version_sequence(version)}\n"
                                             f"DEVICE={device}\nCHIP={chip}\nLAYOUT=1\nLOADER=ppslot\n"
                                             + "".join(f"{k}={v}\n" for k, v in (urls or {}).items()))

    def card_txt(self, text, fillers: int = 0) -> None:
        """BOOT (MBR entry 1) rebuilt as the image builder makes it (common.build_fat, FAT32, one-sector clusters
        here so chains are long), with card.txt holding text (None: no card.txt) after fillers other files."""
        src = os.path.join(self.root, "boot-src")
        shutil.rmtree(src, ignore_errors=True)
        os.makedirs(src)
        files = []
        base = [("extlinux.conf", b"LABEL rescue\n"), ("panel-swap", b""), ("sdtune.bin", bytes(range(64)))]
        for name, data in base + \
                [(f"filler{i:02d}.txt", b"x" * 700) for i in range(fillers)] + \
                ([("card.txt", text.encode())] if text is not None else []):
            with open(os.path.join(src, name), "wb") as fh:
                fh.write(data)
            dest = f"extlinux/{name}" if name in ("extlinux.conf", "panel-swap") else name
            files.append((os.path.join(src, name), dest))
        fat = os.path.join(self.root, "boot.fat")
        common.build_fat(fat, files, common.find_tool("mformat"), common.find_tool("mcopy"), sectors=P1_N, start=P1,
                         cluster=1, dirs=("extlinux",))
        with open(fat, "rb") as fh, open(self.disk, "r+b") as out:
            out.seek(P1 * SECTOR)
            out.write(fh.read())
        os.unlink(fat)
        shutil.rmtree(src)

    def card_entry(self) -> int:
        """The card's byte offset of card.txt's 8.3 entry (in the root directory's first cluster)."""
        with open(self.disk, "rb") as fh:
            fh.seek(P1 * SECTOR)
            boot = fh.read(SECTOR)
            reserved, fats, fat_sectors = struct.unpack_from("<H", boot, 14)[0], boot[16], \
                struct.unpack_from("<I", boot, 36)[0]
            root = (P1 + reserved + fats * fat_sectors + (struct.unpack_from("<I", boot, 44)[0] - 2) * boot[13]) \
                * SECTOR
            fh.seek(root)
            data = fh.read(boot[13] * SECTOR)
        for i in range(0, len(data), 32):
            if data[i:i + 11] == b"CARD    TXT":
                return root + i
        raise AssertionError("no card.txt entry")

    def poke(self, offset: int, data: bytes) -> None:
        with open(self.disk, "r+b") as fh:
            fh.seek(offset)
            fh.write(data)

    def make_disk(self, p4_sectors=P4_N) -> None:
        rnd = random.Random(7)
        mbr = bytearray(SECTOR)
        mbr[:10] = b"PaperPlane"
        for i, (t, start, n) in enumerate(((0x0B, P1, P1_N), (0x83, P2, P2_N), (0x0C, P3, P3_N),
                                           (0x83, P4, p4_sectors))):
            struct.pack_into("<B3xB3xII", mbr, 446 + 16 * i, 0, t, start, n)
        mbr[510:512] = b"\x55\xaa"
        with open(self.disk, "wb") as fh:
            fh.write(mbr)
            fh.write(bytes(SECTOR * 15))  # the record's sectors and around: zero, as flashed
            fh.write(bytes(rnd.getrandbits(8) for _ in range((P1 - 16) * SECTOR // 64)) * 64)  # loader stand-in
            for start, n in ((P1, P1_N), (P2, P2_N), (P4, P4_N), (P3, P3_N)):
                fh.seek(start * SECTOR)
                fh.write(bytes([start & 0xFF]) * 1024 + os.urandom(1024) + bytes([n & 0xFF]) * (n * SECTOR - 2048))
            fh.truncate(DISK_SECTORS * SECTOR)
        self.card_txt(CARD)

    def snapshot(self) -> dict:
        """Every file on GAMES (except Update/) with its bytes, and the card's bytes (BOOT among them)."""
        out = {}
        for top in ("mnt/games",):
            for dp, _, fn in os.walk(os.path.join(self.root, top)):
                for n in fn:
                    p = os.path.join(dp, n)
                    if "/Update" not in p:
                        with open(p, "rb") as fh:
                            out[os.path.relpath(p, self.root)] = fh.read()
        with open(self.disk, "rb") as fh:
            out["disk"] = fh.read()
        return out

    def put(self, name: str, data: bytes) -> str:
        return self.write(os.path.join("mnt/games/Update", name), data)

    def run_tool(self, *args, tool=None, cut=None):
        env = {"PATH": "/usr/bin:/bin", "PPUPDATE_ROOT": self.root}
        if cut is not None:
            env["PPUPDATE_TEST_CUT"] = str(cut)
        return subprocess.run([tool or self.tool] + list(args), capture_output=True, text=True, env=env)

    def check(self) -> str:
        return self.run_tool("check", os.path.join(self.root, "mnt/games")).stdout

    def install(self, path, **kw):
        return self.run_tool("install", path, **kw)

    def record(self) -> dict:
        p = subprocess.run([self.bootctl, "show", self.disk], capture_output=True, text=True, check=True)
        return dict(w.split("=", 1) for w in p.stdout.split())

    def assert_unchanged_except_slot(self, before: dict, slot_start=P4, slot_bytes=SYSTEM_BYTES):
        after = self.snapshot()
        a, b = before.pop("disk"), after.pop("disk")
        self.assertEqual(before, after, "a file on BOOT or GAMES changed")
        lo, hi = slot_start * SECTOR, slot_start * SECTOR + slot_bytes
        self.assertEqual(len(a), len(b))
        self.assertEqual(a[:8 * SECTOR], b[:8 * SECTOR], "MBR or sectors before the record changed")
        self.assertEqual(a[10 * SECTOR:lo], b[10 * SECTOR:lo], "bytes before the slot changed")
        self.assertEqual(a[hi:], b[hi:], "bytes after the written system changed")

    def assert_refused(self, data: bytes, word: str, *, check_word=None, record=None):
        """The file is refused with word by install (and check_word by check, default word); nothing on the card
        changes, the record stays."""
        self.put(f"paperplane-{DEVICE}-x.update", data)
        before = self.snapshot()
        rec = self.record()
        self.assertEqual(self.check().split()[0], check_word or word)
        p = self.install(os.path.join(self.root, "mnt/games/Update", f"paperplane-{DEVICE}-x.update"))
        self.assertEqual(p.stdout, f"error {word}\n", p.stderr)
        self.assertEqual(p.returncode, 3 if word == "failed" else 2)
        if (check_word or word) in ("none", "current"):
            self.assertEqual(self.run_tool("check", os.path.join(self.root, "mnt/games")).returncode, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(rec, self.record())


class Installer(Card):
    # ---- SHA-256

    def test_sha256_examples_and_hashlib(self):
        cases = [b"", b"abc", b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq",
                 b"abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrs"
                 b"mnopqrstnopqrstu", b"a" * 1000000]
        rnd = random.Random(3)
        cases += [bytes(rnd.getrandbits(8) for _ in range(n)) for n in (55, 56, 63, 64, 65, 119, 120, 127, 128, 1000)]
        self.assertEqual(hashlib.sha256(cases[1]).hexdigest(),
                         "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        for data in cases:
            path = os.path.join(self.tmp, "sha-in")
            with open(path, "wb") as fh:
                fh.write(data)
            for step in ("1", "7", "64", "1000"):
                p = subprocess.run([self.sha_harness, path, step], capture_output=True, text=True, check=True)
                self.assertEqual(p.stdout.strip(), hashlib.sha256(data).hexdigest(), (len(data), step))

    # ---- install

    def test_good_install(self):
        path = self.put(f"paperplane-{DEVICE}-1.0.2.update", self.good)
        before = self.snapshot()
        self.assertEqual(self.check(), f"found 1.0.2 {path}\n")
        p = self.install(path)
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        self.assertEqual(lines[-1], "ready")
        nums = [int(x.split()[1]) for x in lines[:-1]]
        self.assertTrue(all(x.startswith("progress ") for x in lines[:-1]))
        self.assertEqual((nums[0], nums[-1]), (0, 100))
        self.assertEqual(nums, sorted(set(nums)))
        with open(self.disk, "rb") as fh:
            fh.seek(P4 * SECTOR)
            slot = fh.read(SYSTEM_BYTES)
        want = bytearray(self.system)
        want[1024 + 0x78:1024 + 0x88] = b"SYSTEM-B".ljust(16, b"\0")
        self.assertEqual(slot, bytes(want))
        rec = self.record()
        self.assertEqual((rec["valid"], rec["good"], rec["trial"], rec["tries"]), ("1", "2", "4", "1"))
        self.assert_unchanged_except_slot(before)
        self.assertTrue(os.path.exists(path), "install never removes the file")

    def test_install_from_slot_b_writes_slot_a(self):
        self.write("proc/cmdline", CMDLINE.replace("p2", "p4"))
        self.write("proc/mounts", "/dev/mmcblk0p4 / ext4 ro 0 0\n")
        subprocess.run([self.bootctl, "trial", "2", "4", "1", self.disk], check=True, capture_output=True)
        subprocess.run([self.bootctl, "good", "4", self.disk], check=True, capture_output=True)
        path = self.put("a.update", self.good)
        before = self.snapshot()
        p = self.install(path)
        self.assertEqual(p.stdout.splitlines()[-1], "ready", p.stderr)
        rec = self.record()
        self.assertEqual((rec["good"], rec["trial"], rec["tries"]), ("4", "2", "1"))
        with open(self.disk, "rb") as fh:
            fh.seek(P2 * SECTOR)
            self.assertEqual(fh.read(SYSTEM_BYTES), self.system)  # label SYSTEM-A, as built
        after = self.snapshot()
        lo, hi = P2 * SECTOR, P2 * SECTOR + SYSTEM_BYTES
        self.assertEqual(before["disk"][hi:], after["disk"][hi:])
        self.assertEqual(before["disk"][:8 * SECTOR], after["disk"][:8 * SECTOR])

    def test_signature_not_valid(self):
        data = bytearray(self.good)
        at = data.index(b"build_id=pp-test") + len("build_id=pp-")
        data[at] = ord("X")
        self.assert_refused(bytes(data), "invalid")

    def test_untrusted_key(self):
        self.assert_refused(update_file(self.other_seed, self.system), "invalid")

    def test_a_second_release_key(self):
        # the keys file of an image with two release keys: a file signed with either installs
        second = make_update.public_key(self.other_seed)
        self.write("etc/paperplane-update-keys", f"{self.pub.hex()} release-1\n{second.hex()} release-2\n")
        for name, seed in (("first", self.seed), ("second", self.other_seed)):
            with self.subTest(key=name):
                self.make_disk()
                path = self.put(f"paperplane-{DEVICE}-1.0.2.update", update_file(seed, self.system))
                self.assertEqual(self.check(), f"found 1.0.2 {path}\n")
                self.assertEqual(self.install(path).stdout.splitlines()[-1], "ready")
                os.unlink(path)
        # a third key, listed nowhere
        self.make_disk()
        self.assert_refused(update_file(bytes(range(2, 34)), self.system), "invalid")

    def test_trusted_key_named_with_another_keys_signature(self):
        # the sig line names the trusted key, the signature is another key's
        self.assert_refused(update_file(self.other_seed, self.system, pub=self.pub), "invalid")

    def test_unsigned(self):
        self.assert_refused(update_file(self.seed, self.system, signed=False), "invalid")

    def test_not_an_update_file(self):
        self.assert_refused(b"PK\x03\x04" + os.urandom(5000), "invalid")

    def test_truncated(self):
        self.assert_refused(self.good[:-1], "invalid")

    def test_sequence_not_the_versions(self):
        self.assert_refused(update_file(self.seed, self.system, sequence=1000003), "invalid")

    def test_version_not_major_minor_patch(self):
        # signed headers whose version is not MAJOR.MINOR.PATCH (each 0-999, no leading zero), with the sequence the
        # parts would give
        for version, sequence in (("0.0.0", 0), ("01.0.2", 1000002), ("1.00.2", 1000002), ("1.0.02", 1000002),
                                  ("1000.0.0", 1000000000), ("1.1000.0", 2000000), ("1.0.1000", 1001000),
                                  ("1.0", 1000000), ("1.0.2.0", 1000002), ("1..2", 1000002), ("1.0.2-rc1", 1000002),
                                  ("v1.0.2", 1000002), (".1.0", 1000), ("1.0.", 1000000), ("2026.12.2", 202612002)):
            with self.subTest(version=version):
                self.assert_refused(update_file(self.seed, self.system, version=version, sequence=sequence),
                                    "invalid")

    def test_corrupted_payload(self):
        data = bytearray(self.good)
        data[-100] ^= 0x55
        path = self.put("a.update", bytes(data))
        rec = self.record()
        before = self.snapshot()
        self.assertEqual(self.check(), f"found 1.0.2 {path}\n")  # check reads the header only
        p = self.install(path)
        self.assertEqual(p.stdout.splitlines()[-1], "error invalid", p.stderr)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(rec, self.record())
        self.assert_unchanged_except_slot(before)

    def test_payload_larger_than_system_bytes(self):
        data = update_file(self.seed, self.system, system_bytes=2 * MiB)
        path = self.put("a.update", data)
        before = self.snapshot()
        p = self.install(path)
        self.assertEqual(p.stdout.splitlines()[-1], "error invalid", p.stderr)
        self.assert_unchanged_except_slot(before, slot_bytes=2 * MiB)  # nothing past the declared size

    def test_payload_smaller_than_system_bytes(self):
        data = update_file(self.seed, self.system, system_bytes=4 * MiB)
        path = self.put("a.update", data)
        before = self.snapshot()
        p = self.install(path)
        self.assertEqual(p.stdout.splitlines()[-1], "error invalid", p.stderr)
        self.assert_unchanged_except_slot(before, slot_bytes=4 * MiB)
        self.assertEqual(self.record()["trial"], "0")

    def test_window_over_the_decoders_limit(self):
        # a frame without its content size keeps the window it was made with: one step over ppupdate's limit
        from compression import zstd
        p = zstd.CompressionParameter
        c = zstd.ZstdCompressor(options={p.compression_level: 3, p.window_log: make_update.DEVICE_WINDOW_LOG_MAX + 1,
                                         p.checksum_flag: 1, p.content_size_flag: 0})
        payload = c.compress(self.system) + c.flush(zstd.ZstdCompressor.FLUSH_FRAME)
        self.assertEqual(make_update.frame_window(payload), 1 << (make_update.DEVICE_WINDOW_LOG_MAX + 1))
        path = self.put("a.update", update_file(self.seed, self.system, payload=payload))
        before = self.snapshot()
        p = self.install(path)
        self.assertEqual((p.stdout, p.returncode), ("progress 0\nerror invalid\n", 2), p.stderr)
        self.assertEqual(before, self.snapshot())

    def test_system_with_metadata_checksums(self):
        # found by the first write's check, before any byte reaches the card
        path = self.put("a.update", update_file(self.seed, fake_system(csum=True)))
        before = self.snapshot()
        p = self.install(path)
        self.assertEqual((p.stdout, p.returncode), ("progress 0\nerror invalid\n", 2), p.stderr)
        self.assertEqual(before, self.snapshot())

    def test_wrong_device(self):
        self.assert_refused(update_file(self.seed, self.system, devices="rg34xx"), "device")

    def test_one_of_several_devices(self):
        path = self.put("a.update", update_file(self.seed, self.system, devices="rg34xx,rg-sp"))
        self.assertEqual(self.check(), f"found 1.0.2 {path}\n")

    def test_wrong_chip(self):
        self.assert_refused(update_file(self.seed, self.system, chip="rk3326"), "device")

    def test_layout_mismatch(self):
        self.assert_refused(update_file(self.seed, self.system, layout="2"), "reflash")

    def test_loader_lacks_a_capability(self):
        self.assert_refused(update_file(self.seed, self.system, loader="ppslot,ppother"), "reflash")

    def test_card_txt_missing_or_other(self):
        self.card_txt(None)
        self.assert_refused(self.good, "reflash")
        self.card_txt("LAYOUT=1\nLOADER=m3g\nLOADER_CAPS=\n")
        self.assert_refused(self.good, "reflash")
        self.card_txt("LAYOUT=1\r\nLOADER=m3h\r\nLOADER_CAPS=ppslot\r\n")  # edited on Windows: still read
        path = os.path.join(self.root, "mnt/games/Update", f"paperplane-{DEVICE}-x.update")
        self.assertEqual(self.check(), f"found 1.0.2 {path}\n")

    def test_boot_mounted_or_not(self):
        # card.txt is read from the card's FAT32 either way: BOOT is never mounted
        path = self.put("a.update", self.good)
        self.assertEqual(self.check(), f"found 1.0.2 {path}\n")
        self.write("proc/mounts", "/dev/mmcblk0p2 / ext4 ro 0 0\n")
        self.assertEqual(self.check(), f"found 1.0.2 {path}\n")
        self.assertEqual(self.install(path).stdout.splitlines()[-1], "ready")

    def test_card_txt_across_clusters(self):
        # a root directory over several clusters, card.txt last, its text over three clusters
        self.card_txt("# " + "x" * 1200 + "\n" + CARD, fillers=40)
        path = self.put("a.update", self.good)
        self.assertEqual(self.check(), f"found 1.0.2 {path}\n")

    def test_card_txt_deleted(self):
        self.poke(self.card_entry(), b"\xe5")
        self.assert_refused(self.good, "reflash")

    def test_card_txt_long_name_only(self):
        # the long name says card.txt, the 8.3 name does not: only the 8.3 name counts
        self.poke(self.card_entry(), b"CARD~1  TXT")
        self.assert_refused(self.good, "reflash")

    def test_card_txt_lower_case_short_name(self):
        entry = self.card_entry()
        self.poke(entry, b"card    txt")
        path = self.put("a.update", self.good)
        self.assertEqual(self.check(), f"found 1.0.2 {path}\n")

    def test_boot_sector_corrupt(self):
        for name, offset, data in (("signature", 510, b"\0\0"), ("sector size", 11, b"\0\4"),
                                   ("16-bit FAT size", 22, b"\1\0"), ("root cluster", 44, b"\xff\xff\xff\x0f"),
                                   ("zero", 0, bytes(SECTOR))):
            with self.subTest(name=name):
                self.make_disk()
                self.poke(P1 * SECTOR + offset, data)
                self.assert_refused(self.good, "reflash")

    def test_card_txt_chain_broken(self):
        self.card_txt("# " + "x" * 1200 + "\n" + CARD)
        entry = self.card_entry()
        with open(self.disk, "rb") as fh:
            fh.seek(entry)
            e = fh.read(32)
            fh.seek(P1 * SECTOR)
            boot = fh.read(SECTOR)
        first = struct.unpack_from("<H", e, 20)[0] << 16 | struct.unpack_from("<H", e, 26)[0]
        fat = (P1 + struct.unpack_from("<H", boot, 14)[0]) * SECTOR
        for name, value in (("loop", first), ("free", 0), ("past the end", 0x0FFFFFF0), ("bad", 0x0FFFFFF7)):
            with self.subTest(name=name):
                self.poke(fat + first * 4, struct.pack("<I", value))
                self.assert_refused(self.good, "reflash")

    def test_mbr_entry_1_not_fat(self):
        self.poke(446 + 4, b"\x83")
        self.assert_refused(self.good, "reflash")

    def test_slot_too_small(self):
        self.make_disk(p4_sectors=(SYSTEM_BYTES // SECTOR) - 8)
        self.assert_refused(self.good, "reflash")

    def test_older_and_same_version(self):
        for version in ("1.0.1", "0.9.9", "0.0.5"):
            with self.subTest(version=version):
                self.assert_refused(update_file(self.seed, self.system, version=version), "none",
                                    check_word="current")

    def test_dev_build_takes_a_newer_dev_file(self):
        self.release("0.0.1")
        path = self.put("a.update", update_file(self.seed, self.system, version="0.0.2"))
        self.assertEqual(self.check(), f"found 0.0.2 {path}\n")
        self.assertEqual(self.install(path).stdout.splitlines()[-1], "ready")

    def test_trial_pending(self):
        subprocess.run([self.bootctl, "trial", "2", "4", "1", self.disk], check=True, capture_output=True)
        self.assert_refused(self.good, "failed", check_word="found")

    def test_record_names_the_target_good(self):
        subprocess.run([self.bootctl, "trial", "2", "4", "1", self.disk], check=True, capture_output=True)
        subprocess.run([self.bootctl, "good", "4", self.disk], check=True, capture_output=True)
        self.assert_refused(self.good, "failed", check_word="found")

    def test_target_mounted(self):
        with open(os.path.join(self.root, "proc/mounts"), "a") as fh:
            fh.write("/dev/mmcblk0p4 /mnt/other ext4 ro 0 0\n")
        self.assert_refused(self.good, "failed", check_word="found")

    def test_no_root_on_the_command_line(self):
        self.write("proc/cmdline", "console=ttyS0 rootwait\n")
        self.assert_refused(self.good, "reflash")

    def test_missing_file(self):
        p = self.install(os.path.join(self.root, "mnt/games/Update/none.update"))
        self.assertEqual((p.stdout, p.returncode), ("error none\n", 2))

    def test_usage(self):
        for args in ((), ("install",), ("check", "a", "b"), ("frob",)):
            p = self.run_tool(*args)
            self.assertEqual((p.stdout, p.returncode), ("", 1))

    def test_cut_at_every_write(self):
        path = self.put("a.update", self.good)
        clean = os.path.join(self.tmp, f"clean-{self._testMethodName}")
        shutil.copyfile(self.disk, clean)
        p = self.install(path)
        self.assertEqual(p.stdout.splitlines()[-1], "ready", p.stderr)
        count = int(p.stderr.rsplit("boundaries=", 1)[1].split()[0])
        self.assertEqual(count, 5)  # three slot writes, the label, the record
        for cut in range(1, count + 1):
            with self.subTest(cut=cut):
                shutil.copyfile(clean, self.disk)
                p = self.install(path, cut=cut)
                self.assertEqual(p.returncode, 99)
                self.assertNotIn("ready", p.stdout)
                rec = self.record()
                self.assertEqual((rec["good"], rec["trial"]), ("2", "0"), "a cut started the new system")
                p = self.install(path)
                self.assertEqual(p.stdout.splitlines()[-1], "ready", p.stderr)
                rec = self.record()
                self.assertEqual((rec["good"], rec["trial"], rec["tries"]), ("2", "4", "1"))
        os.unlink(clean)

    # ---- check

    def test_check_none(self):
        self.assertEqual(self.check(), "none\n")
        shutil.rmtree(os.path.join(self.root, "mnt/games/Update"))
        self.assertEqual(self.check(), "none\n")
        p = self.run_tool("check", os.path.join(self.root, "mnt/nothing"))
        self.assertEqual((p.stdout, p.returncode), ("none\n", 0))

    def test_check_default_games_dir(self):
        path = self.put("a.update", self.good)
        p = self.run_tool("check")
        self.assertEqual((p.stdout, p.returncode), (f"found 1.0.2 {path}\n", 0))

    def test_dot_files_ignored(self):
        self.put("._paperplane-rg-sp-1.0.2.update", b"\0\5\x16\7" + bytes(4000))
        self.put(".paperplane-rg-sp-1.0.3.update", update_file(self.seed, self.system, version="1.0.3"))
        self.assertEqual(self.check(), "none\n")
        path = self.put("paperplane-rg-sp-1.0.2.update", self.good)
        self.assertEqual(self.check(), f"found 1.0.2 {path}\n")

    def test_newest_of_several_chosen(self):
        self.put("b.update", self.good)
        newest = self.put("a.update", update_file(self.seed, self.system, version="1.1.1"))
        self.put("c.update", update_file(self.seed, self.system, version="1.0.5"))
        self.put("d.update", update_file(self.seed, self.system, version="1.2.1", devices="rg34xx"))
        self.put("e.update", b"PPUPDATE 1\nformat=1\n")
        self.put("f.UPDATE", update_file(self.seed, self.system, version="1.0.9"))
        self.assertEqual(self.check(), f"found 1.1.1 {newest}\n")

    def test_check_order_of_results(self):
        # found > invalid > reflash > device > current > none
        steps = (
            ("a.update", update_file(self.seed, self.system, version="1.0.1"), "current"),  # the running version
            ("b.update", update_file(self.seed, self.system, devices="rg34xx"), "device"),
            ("c.update", update_file(self.seed, self.system, layout="2"), "reflash"),
            ("d.update", b"garbage", "invalid"),
            ("e.update", self.good, "found"),
        )
        self.assertEqual(self.check(), "none\n")
        for name, data, word in steps:
            with self.subTest(word=word):
                self.put(name, data)
                p = self.run_tool("check", os.path.join(self.root, "mnt/games"))
                self.assertEqual(p.stdout.split()[0], word)
                self.assertEqual(p.returncode, 0 if word in ("found", "current", "none") else 2)

    # ---- done

    def test_done_removes_only_the_installed_version(self):
        installed = self.put("paperplane-rg-sp-1.0.2.update", self.good)
        self.release("1.0.2")
        keep = {
            "older.update": update_file(self.seed, self.system, version="1.0.1"),
            "newer.update": update_file(self.seed, self.system, version="1.0.3"),
            "other-device.update": update_file(self.seed, self.system, devices="rg34xx"),
            "untrusted.update": update_file(self.other_seed, self.system),
            "broken.update": self.good[:200],
            "._paperplane-rg-sp-1.0.2.update": self.good,
            "copy.update.txt": self.good,
        }
        for name, data in keep.items():
            self.put(name, data)
        before = self.snapshot()
        p = self.run_tool("done", os.path.join(self.root, "mnt/games"))
        self.assertEqual((p.stdout, p.returncode), ("removed 1\n", 0), p.stderr)
        self.assertFalse(os.path.exists(installed))
        for name, data in keep.items():
            with open(os.path.join(self.root, "mnt/games/Update", name), "rb") as fh:
                self.assertEqual(fh.read(), data, name)
        self.assertEqual(before, self.snapshot())
        p = self.run_tool("done")
        self.assertEqual(p.stdout, "removed 0\n")

    # ---- the device build

    def test_device_build_has_no_test_hook(self):
        with open(self.device_tool, "rb") as fh:
            data = fh.read()
            self.assertNotIn(HOOK_WORD, data)
            self.assertNotIn(FREE_HOOK_WORD, data)
        with open(self.tool, "rb") as fh:
            data = fh.read()
            self.assertIn(HOOK_WORD, data)
            self.assertIn(FREE_HOOK_WORD, data)
        path = self.put("a.update", self.good)
        p = self.install(path, tool=self.device_tool, cut=1)
        self.assertEqual(p.stdout.splitlines()[-1], "ready", p.stderr)
        self.assertNotIn("boundaries=", p.stderr)


SHA_HARNESS = r"""
#include <stdio.h>
#include <stdlib.h>
#include "sha256.h"
int main(int argc, char **argv)
{
	static uint8_t data[1 << 21];
	struct sha256 s;
	uint8_t out[32];
	size_t n, at, step;
	FILE *f;

	if (argc != 3 || !(f = fopen(argv[1], "rb")))
		return 1;
	n = fread(data, 1, sizeof data, f);
	fclose(f);
	step = (size_t)atoi(argv[2]);
	sha256_init(&s);
	for (at = 0; at < n; at += step)
		sha256_update(&s, data + at, n - at < step ? n - at : step);
	sha256_final(&s, out);
	for (at = 0; at < 32; at++)
		printf("%02x", out[at]);
	printf("\n");
	return 0;
}
"""


if __name__ == "__main__":
    unittest.main()
