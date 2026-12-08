#!/usr/bin/env python3
"""Host tests for tools/compare_images.py.

Run with: python3 -I tests/unit/test_compare_images.py

Small images are made here as the builders make theirs; one change at a time is made to a copy, and the tool must name
exactly that change. Skipped without mke2fs, mformat and mcopy (brew install e2fsprogs mtools). Reads nothing under
work/.
"""

import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOOL = os.path.join(ROOT, "tools", "compare_images.py")


def load(name, rel):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


v4 = load("image.boot.rockchip", "image/boot/rockchip.py")
common = sys.modules["image.common"]
ci = load("compare_images", "tools/compare_images.py")

SECTOR = 512
EPOCH = common.FIXED_EPOCH
P1, P1_N = 2048, 8192          # BOOT, 4 MiB FAT
P2, P2_N = P1 + P1_N, 8192     # root, 4 MiB ext4
P3, P3_N = P2 + P2_N, 8192     # GAMES, 4 MiB FAT
LOADER = (16, 64)              # sectors with stand-in loader bytes


def tools():
    try:
        return {name: v4.find_tool(name) for name in ("mke2fs", "mformat", "mcopy")}
    except v4.BuildError:
        return None


TOOLS = tools()


def mbr(signature, p2_sectors=P2_N, p4=None):
    out = bytearray(SECTOR)
    out[440:444] = struct.pack("<I", signature)
    for i, (ptype, start, count) in enumerate(((0x0B, P1, P1_N), (0x83, P2, p2_sectors), (0x0C, P3, P3_N))
                                              + ((p4,) if p4 else ())):
        at = 446 + 16 * i
        out[at + 4] = ptype
        out[at + 8:at + 16] = struct.pack("<II", start, count)
    out[510:512] = b"\x55\xaa"
    return bytes(out)


def make_fat(path, sectors, files, label):
    """files: {"name" or "dir/name": bytes}."""
    with open(path, "wb") as fh:
        fh.truncate(sectors * SECTOR)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1", SOURCE_DATE_EPOCH=str(EPOCH), LC_ALL="C", TZ="UTC")
    subprocess.run([TOOLS["mformat"], "-i", path, "-T", str(sectors), "-h", "64", "-s", "32", "-v", label,
                    "-N", "1234ABCD", "::"], check=True, env=env, capture_output=True)
    mmd = os.path.join(os.path.dirname(TOOLS["mcopy"]), "mmd")
    src = path + ".src"
    os.makedirs(src, exist_ok=True)
    made = set()
    for name, data in sorted(files.items()):
        if "/" in name and name.split("/")[0] not in made:
            made.add(name.split("/")[0])
            subprocess.run([mmd, "-i", path, "-D", "s", "::" + name.split("/")[0]], check=True, env=env,
                           capture_output=True)
        local = os.path.join(src, name.replace("/", "_"))
        with open(local, "wb") as fh:
            fh.write(data)
        os.utime(local, (EPOCH, EPOCH))
        subprocess.run([TOOLS["mcopy"], "-i", path, "-m", local, "::" + name], check=True, env=env,
                       capture_output=True)
    shutil.rmtree(src)


def make_ext4(path, stage):
    sectors = P2_N
    with open(path, "wb") as fh:
        fh.truncate(sectors * SECTOR)
    conf = path + ".conf"
    with open(conf, "w") as fh:
        fh.write("[fs_types]\n\text4 = {\n\t\tinode_size = 256\n\t}\n\tsmall = {\n\t\tblocksize = 4096\n\t}\n")
    env = dict(os.environ, E2FSPROGS_FAKE_TIME=str(EPOCH), MKE2FS_CONFIG=conf)
    subprocess.run([TOOLS["mke2fs"], "-q", "-t", "ext4", "-b", "4096", "-I", "256", "-m", "0", "-L", "rootfs",
                    "-U", common.FS_UUID, "-N", "128", "-E", f"hash_seed={common.FS_UUID},lazy_itable_init=0,root_owner=0:0",
                    "-O", common.EXT4_FEATURES, "-d", stage, "-F", path, str(sectors * SECTOR // 4096)],
                   check=True, env=env, capture_output=True, stdin=subprocess.DEVNULL)
    os.remove(conf)
    with open(path, "rb") as fh:
        data = bytearray(fh.read())
    common.normalize_ext4_inodes(data)
    with open(path, "wb") as fh:
        fh.write(data)


def stage_root(base, files, links, modes):
    stage = os.path.join(base, "stage")
    shutil.rmtree(stage, ignore_errors=True)
    for rel, data in files.items():
        full = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)
        os.chmod(full, modes.get(rel, 0o644))
    for rel, target in links.items():
        full = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        os.symlink(target, full)
    os.makedirs(os.path.join(stage, "tmp"), exist_ok=True)
    return stage


BASE_SPEC = {
    "signature": 0x11223344,
    "loader": bytes(range(256)) * ((LOADER[1] - LOADER[0]) * SECTOR // 256),
    "boot": {"boot.ini": b"setenv bootargs root=/dev/mmcblk0p2\n", "Image": b"K" * 5000,
             "extlinux/extlinux.conf": b"LABEL x\n"},
    "root": {"etc/paperplane-build-id": b"p1-00000001\n", "init": b"#!/bin/sh\necho init\n",
             "lib/paperplane/boot.sh": b"#!/bin/sh\necho boot\n", "lib/paperplane/common.sh": b"# common\n",
             "bin/busybox": b"\x7fELF stand-in\n"},
    "links": {"bin/sh": "busybox"},
    "modes": {"init": 0o755, "lib/paperplane/boot.sh": 0o755, "bin/busybox": 0o755},
    "games": {"README.txt": b"games\n"},
    "p2_sectors": P2_N,
}


def make_image(path, spec):
    base = path + ".parts"
    os.makedirs(base, exist_ok=True)
    make_fat(os.path.join(base, "p1"), P1_N, spec["boot"], "BOOT")
    make_ext4(os.path.join(base, "p2"), stage_root(base, spec["root"], spec["links"], spec["modes"]))
    make_fat(os.path.join(base, "p3"), P3_N, spec["games"], "GAMES")
    with open(path, "wb") as fh:
        fh.truncate((P3 + P3_N) * SECTOR)
        fh.write(mbr(spec["signature"], spec["p2_sectors"], spec.get("p4")))
        fh.seek(LOADER[0] * SECTOR)
        fh.write(spec["loader"])
        for name, at in (("p1", P1), ("p2", P2), ("p3", P3)):
            with open(os.path.join(base, name), "rb") as part:
                fh.seek(at * SECTOR)
                fh.write(part.read())
    if spec.get("patch_uid"):
        rel = spec["patch_uid"]
        with open(path, "r+b") as fh:
            fh.seek(P2 * SECTOR)
            data = bytearray(fh.read(P2_N * SECTOR))
            fs = common.Ext4(data)
            at = fs.inode_offset(fs.walk()["/" + rel])
            data[at + 2:at + 4] = struct.pack("<H", 1000)
            fh.seek(P2 * SECTOR)
            fh.write(data)
    shutil.rmtree(base)
    return path


def spec_with(**changes):
    spec = json.loads(json.dumps({k: (v.hex() if isinstance(v, bytes) else v) for k, v in BASE_SPEC.items()
                                  if not isinstance(v, dict)}))
    spec["loader"] = BASE_SPEC["loader"]
    for key in ("boot", "root", "games"):
        spec[key] = dict(BASE_SPEC[key])
    for key in ("links", "modes"):
        spec[key] = dict(BASE_SPEC[key])
    for key, value in changes.items():
        spec[key] = value
    return spec


def sha256(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


@unittest.skipIf(TOOLS is None, "mke2fs, mformat or mcopy not found (brew install e2fsprogs mtools)")
class SmallImages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="pp-compare-")
        cls.base = make_image(os.path.join(cls.dir, "base.img"), spec_with())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def image(self, name, **changes):
        return make_image(os.path.join(self.dir, name + ".img"), spec_with(**changes))

    def run_tool(self, old, new, *extra):
        r = subprocess.run([sys.executable, "-I", TOOL, old, new] + list(extra), capture_output=True, text=True,
                           timeout=120)
        return r

    def expect(self, name, lines):
        path = os.path.join(self.dir, name + ".expect")
        with open(path, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        return path

    def test_identical(self):
        twin = self.image("twin")
        self.assertEqual(sha256(twin), sha256(self.base), "the image recipe is reproducible")
        r = self.run_tool(self.base, twin)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("MBR: equal\n", r.stdout)
        self.assertIn("before the first partition (sectors 1-2047): equal\n", r.stdout)
        self.assertIn("p1 fat12 BOOT: 4 -> 4 paths, equal\n", r.stdout)
        self.assertRegex(r.stdout, r"p2 ext4 rootfs: \d+ -> \d+ paths, equal\n")
        self.assertIn("p3 fat12 GAMES: 1 -> 1 paths, equal\n", r.stdout)
        self.assertIn("result: identical\n", r.stdout)

    def test_an_entry_past_the_image_end_is_compared_by_its_entry(self):
        # PaperPlane's SYSTEM-B: an MBR entry 4 whose sectors are not in the image file.
        p4 = (0x83, P3 + P3_N, 16384)
        old, new = self.image("p4-old", p4=p4), self.image("p4-new", p4=p4)
        r = self.run_tool(old, new)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("p4 not-in-image: equal (whole partition)\n", r.stdout)
        self.assertIn("result: identical\n", r.stdout)
        report = json.loads(self.run_tool(old, new, "--json").stdout)
        self.assertEqual(report["after_last_partition"]["bytes"], [0, 0])
        moved = self.image("p4-moved", p4=(0x83, P3 + P3_N + 8192, 16384))
        r = self.run_tool(old, moved)
        self.assertEqual(r.returncode, 1)
        self.assertIn("partition table: DIFFERS", r.stdout)

    def test_a_stage_that_changes_one_file(self):
        new = self.image("stage", signature=0x55667788,
                         root=dict(BASE_SPEC["root"], **{"etc/paperplane-build-id": b"p1-00000002\n",
                                                         "lib/paperplane/boot.sh": b"#!/bin/sh\necho boot 2\n"}))
        r = self.run_tool(self.base, new)
        self.assertEqual(r.returncode, 1)
        self.assertIn("MBR: disk signature differs, 4 bytes in 440-443 (0x11223344 -> 0x55667788)\n", r.stdout)
        self.assertIn("  changed /etc/paperplane-build-id: sha256 ", r.stdout)
        self.assertIn("  changed /lib/paperplane/boot.sh: sha256 ", r.stdout)
        self.assertIn("; size 20 -> 22\n", r.stdout)
        ok = self.expect("ok", ["# one changed script", "build-id", "disk-signature", "/lib/paperplane/boot.sh"])
        r = self.run_tool(self.base, new, "--expect", ok)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("expected: every difference is listed in the --expect file\n", r.stdout)
        short = self.expect("short", ["build-id", "disk-signature"])
        r = self.run_tool(self.base, new, "--expect", short)
        self.assertEqual(r.returncode, 1)
        self.assertIn("NOT EXPECTED (1):\n  p2:/lib/paperplane/boot.sh changed (sha256, size)\n", r.stdout)
        nosig = self.expect("nosig", ["build-id", "root:/lib/paperplane/*.sh"])
        r = self.run_tool(self.base, new, "--expect", nosig)
        self.assertEqual(r.returncode, 1)
        self.assertIn("  MBR disk signature, bytes 440-443\n", r.stdout)
        extra = self.expect("extra", ["build-id", "disk-signature", "/lib/paperplane/boot.sh", "/init", "loader"])
        r = self.run_tool(self.base, new, "--expect", extra)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("note: listed but the same: root:/init\n", r.stdout)
        self.assertIn("note: listed but the same: loader\n", r.stdout)
        self.assertNotIn("listed but the same: root:/etc/", r.stdout)

    def test_build_id_across_the_rename(self):
        """build-id covers /etc/paperplane-build-id and its old name, so a baseline from before the rename compares."""
        root = dict(BASE_SPEC["root"])
        del root["etc/paperplane-build-id"]
        root["etc/a10diag-build-id"] = b"p1-00000000\n"
        old = self.image("old-name", root=root)
        r = self.run_tool(old, self.base, "--expect", self.expect("rename", ["build-id"]))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertNotIn("listed but the same", r.stdout)
        r = self.run_tool(self.base, self.image("twin-id"), "--expect", self.expect("same-id", ["build-id"]))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("note: listed but the same: root:/etc/paperplane-build-id\n", r.stdout)

    def test_root_types_modes_owners_links_added_removed(self):
        root = dict(BASE_SPEC["root"])
        del root["lib/paperplane/common.sh"]
        root["etc/paperplane-device"] = b"PP_DEVICE='x'\n"
        new = self.image("root", root=root, links={"bin/sh": "busybox-boot"},
                         modes=dict(BASE_SPEC["modes"], init=0o700), patch_uid="bin/busybox")
        r = self.run_tool(self.base, new, "--json")
        self.assertEqual(r.returncode, 1)
        report = json.loads(r.stdout)
        p2 = [p for p in report["partitions"] if p["number"] == 2][0]
        self.assertEqual(p2["added"], ["/etc/paperplane-device"])
        self.assertEqual(p2["removed"], ["/lib/paperplane/common.sh"])
        changed = {c["path"]: c["fields"] for c in p2["changed"]}
        self.assertEqual(changed["/bin/sh"], {"target": ["busybox", "busybox-boot"]})
        self.assertEqual(changed["/init"], {"mode": ["0755", "0700"]})
        self.assertEqual(changed["/bin/busybox"], {"uid": [0, 1000]})
        self.assertEqual(sorted(changed), ["/bin/busybox", "/bin/sh", "/init"])

    def test_boot_and_games_files(self):
        new = self.image("boot", boot=dict(BASE_SPEC["boot"], **{"extlinux/extlinux.conf": b"LABEL y\n",
                                                                 "README.txt": b"readme\n"}),
                         games={"README.txt": b"games 2\n"})
        r = self.run_tool(self.base, new)
        self.assertEqual(r.returncode, 1)
        self.assertIn("p1 fat12 BOOT: 4 -> 5 paths, 1 added, 0 removed, 1 changed\n", r.stdout)
        self.assertIn("  added   /README.txt\n", r.stdout)
        self.assertRegex(r.stdout, r"  changed /(EXTLINUX|extlinux)/extlinux.conf: sha256 ")
        self.assertIn("p3 fat12 GAMES: 1 -> 1 paths, 0 added, 0 removed, 1 changed\n", r.stdout)
        ok = self.expect("boot", ["boot:/extlinux/extlinux.conf", "boot:/README.txt", "p3:/README.txt"])
        r = self.run_tool(self.base, new, "--expect", ok)
        self.assertEqual(r.returncode, 0, r.stdout)
        wrong = self.expect("bootwrong", ["/extlinux/extlinux.conf", "/README.txt", "p3:/README.txt"])
        r = self.run_tool(self.base, new, "--expect", wrong)
        self.assertEqual(r.returncode, 1, "a root path never allows a BOOT path")
        self.assertIn("p1:/README.txt added", r.stdout)

    def test_the_loader_range(self):
        loader = bytearray(BASE_SPEC["loader"])
        loader[(20 - LOADER[0]) * SECTOR + 7] ^= 0xFF
        loader[(30 - LOADER[0]) * SECTOR] ^= 0xFF
        new = self.image("loader", loader=bytes(loader))
        r = self.run_tool(self.base, new)
        self.assertEqual(r.returncode, 1)
        self.assertIn("before the first partition (sectors 1-2047): DIFFERS from sector 20, 2 sectors\n", r.stdout)
        r = self.run_tool(self.base, new, "--expect", self.expect("noloader", ["build-id"]))
        self.assertIn("  range before the first partition, from sector 20\n", r.stdout)
        r = self.run_tool(self.base, new, "--expect", self.expect("loader", ["loader"]))
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_a_changed_partition_table_is_never_expected(self):
        new = self.image("table", p2_sectors=P2_N - 8)
        r = self.run_tool(self.base, new, "--expect",
                          self.expect("all", ["build-id", "disk-signature", "loader", "/*", "boot:/*", "p3:/*"]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("partition table: DIFFERS\n", r.stdout)
        self.assertIn("  MBR partition table, bytes", r.stdout)
        self.assertIn("  partition table\n", r.stdout)

    def test_images_are_only_read(self):
        twin = self.image("ro")
        os.chmod(twin, 0o444)
        before = (sha256(twin), os.stat(twin).st_mtime_ns, sha256(self.base))
        r = self.run_tool(self.base, twin, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((sha256(twin), os.stat(twin).st_mtime_ns, sha256(self.base)), before)

    def test_refusals(self):
        r = self.run_tool(self.base, self.dir)
        self.assertEqual(r.returncode, 2)
        self.assertIn("refusing a directory", r.stderr)
        fifo = os.path.join(self.dir, "fifo")
        if not os.path.exists(fifo):
            os.mkfifo(fifo)
        r = self.run_tool(fifo, self.base)
        self.assertEqual(r.returncode, 2)
        r = self.run_tool(self.base, "/dev/null")
        self.assertEqual(r.returncode, 2)
        self.assertIn("/dev", r.stderr)
        bad = self.expect("bad", ["build-ids"])
        r = self.run_tool(self.base, self.base, "--expect", bad)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not a word", r.stderr)

    def test_the_readers_are_the_existing_ones(self):
        """The tool reads FAT with inspect_image.py's FatReader and ext4 with the V4 builder's Ext4."""
        with open(TOOL) as fh:
            text = fh.read()
        self.assertIn("ii.FatReader(", text)
        self.assertIn("v4.Ext4(", text)
        self.assertNotIn("class Ext4", text)
        self.assertNotIn("class FatReader", text)


if __name__ == "__main__":
    unittest.main()
