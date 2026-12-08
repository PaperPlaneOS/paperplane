#!/usr/bin/env python3
"""The system's ext4 room (image/root.py make_ext4, image/games.py): a root that does not fit is refused, one more
than games.ROOT_FULL_WARN_PERCENT full (blocks or inodes, metadata included) builds with a warning, and one below
builds without. A small file system (8 MiB, the image's inode count) made with mke2fs from a scratch root.

Run with: python3 -I tests/unit/test_root_room.py

Host only, standard library and image/. Needs mke2fs (brew install e2fsprogs). Scratch folders only (removed
afterwards); no bytecode.
"""

import os
import shutil
import sys
import tempfile
import types
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from image import common, games, root  # noqa: E402

SECTORS = 16384     # 8 MiB: 2048 blocks of 4 KiB, about 1000 of them the inode tables


def mke2fs():
    try:
        return common.find_tool("mke2fs")
    except common.BuildError:
        return None


@unittest.skipUnless(mke2fs(), "no mke2fs")
class RootRoom(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pp-root-room-")
        self.conf = os.path.join(self.tmp, "mke2fs.conf")
        with open(self.conf, "w") as fh:
            fh.write("[fs_types]\n\text4 = {\n\t\tinode_size = 256\n\t}\n\tsmall = {\n\t\tblocksize = 4096\n\t}\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pack(self, kib: int) -> tuple:
        stage = os.path.join(self.tmp, f"root-{kib}")
        os.makedirs(stage)
        with open(os.path.join(stage, "data"), "wb") as fh:
            fh.write(b"x" * kib * 1024)
        warnings = []
        found = root.make_ext4(config_file=self.conf, layout=types.SimpleNamespace(p2_fs_sectors=SECTORS),
                               mke2fs=mke2fs(), p2_path=os.path.join(self.tmp, f"p2-{kib}.ext4"), stage=stage,
                               warnings=warnings)
        return found["room"]["after_mke2fs"], warnings

    def test_half_full_builds_without_a_warning(self):
        after, warnings = self.pack(1000)
        self.assertLess((after["blocks"] - after["free_blocks"]) * 100, after["blocks"] * 90)
        self.assertEqual(warnings, [])

    def test_over_ninety_percent_builds_with_a_warning(self):
        after, warnings = self.pack(3600)
        self.assertGreater((after["blocks"] - after["free_blocks"]) * 100, after["blocks"] * 90)
        self.assertEqual(len(warnings), 1)
        self.assertIn("more than 90% full", warnings[0])
        self.assertIn(f"blocks {after['blocks'] - after['free_blocks']} of {after['blocks']}", warnings[0])

    def test_a_root_that_does_not_fit_is_refused(self):
        with self.assertRaisesRegex(common.BuildError, "does not fit its partition"):
            self.pack(6000)

    def test_inodes_count_too(self):
        self.assertIsNone(games.root_full_warning({"blocks": 100, "free_blocks": 10, "inodes": 100, "free_inodes": 50}))
        self.assertIn("inodes 91 of 100 (91.0%)", games.root_full_warning(
            {"blocks": 100, "free_blocks": 50, "inodes": 100, "free_inodes": 9}))


if __name__ == "__main__":
    unittest.main()
