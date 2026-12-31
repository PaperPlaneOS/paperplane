#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Host tests for pploader (packages/pploader/pploader.c), the in-place upgrade of the boot loader's first stage.

Run with: python3 -I tests/unit/test_pploader.py

Builds pploader with the host's C compiler twice, once with -DPPLOADER_TEST, whose PPLOADER_TEST_WRITES makes chosen
writes go wrong, and runs it on a disk image file with made-up loaders. Every case compares the whole card with what it
held before. The real loaders are used too when they have been built.

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SRC = os.path.join(ROOT, "packages", "pploader", "pploader.c")
SHA256_H = os.path.join(ROOT, "packages", "ppupdate")
UPGRADES = os.path.join(ROOT, "chips", "h700", "loader", "upgrades.json")
LOADERS = os.path.join(ROOT, "work", "loader-build", "h700")
HOOK_WORD = b"PPLOADER_TEST_WRITES"
SECTOR = 512
AT = 16 * SECTOR
STAGE = 40960
LENGTH = 100 * SECTOR + 100  # the last sector is only partly the loader's


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def noise(seed: str, size: int) -> bytes:
    return random.Random(seed).randbytes(size)


@unittest.skipUnless(shutil.which("cc"), "no C compiler")
class Pploader(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-pploader-")
        flags = ["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-Os", "-I", SHA256_H]
        cls.device_tool = os.path.join(cls.tmp, "pploader-device")
        cls.tool = os.path.join(cls.tmp, "pploader")
        subprocess.run(flags + ["-o", cls.device_tool, SRC], check=True)
        subprocess.run(flags + ["-DPPLOADER_TEST", "-o", cls.tool, SRC], check=True)
        cls.new_stage, cls.old_stage = noise("new", STAGE), noise("old", STAGE)
        cls.tail = noise("tail", LENGTH - STAGE)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.dir = os.path.join(self.tmp, self._testMethodName)
        os.makedirs(self.dir)
        self.disk = os.path.join(self.dir, "disk")
        self.old, self.new = self.old_stage + self.tail, self.new_stage + self.tail
        self.data(self.new_stage, self.new, [self.old])

    def data(self, stage: bytes, to: bytes, froms: list) -> None:
        with open(os.path.join(self.dir, "first-stage.bin"), "wb") as fh:
            fh.write(stage)
        self.conf(f"# a comment\nbytes={len(to)}\nto={sha(to)}\n" + "".join(f"from={sha(f)}\n" for f in froms))

    def conf(self, text: str) -> None:
        with open(os.path.join(self.dir, "upgrade.conf"), "w") as fh:
            fh.write(text)

    def card(self, loader: bytes) -> bytes:
        """The disk: noise everywhere but the loader. Returns its bytes."""
        data = bytearray(noise("card", AT + len(loader) + 64 * SECTOR))
        data[AT:AT + len(loader)] = loader
        with open(self.disk, "wb") as fh:
            fh.write(data)
        return bytes(data)

    def read(self) -> bytes:
        with open(self.disk, "rb") as fh:
            return fh.read()

    def run_tool(self, code: int, writes: str = "", tool: str = None) -> str:
        p = subprocess.run([tool or self.tool, self.dir, self.disk], capture_output=True, text=True,
                           env={"PPLOADER_TEST_WRITES": writes})
        self.assertEqual((p.returncode, p.stderr), (code, ""), p.stdout)
        self.assertEqual(p.stdout.count("\n"), 1)
        return p.stdout.rstrip("\n")

    def with_loader(self, before: bytes, loader: bytes) -> bytes:
        return before[:AT] + loader + before[AT + len(loader):]

    # ---- nothing to do

    def test_the_current_loader_is_never_opened_for_writing(self):
        before = self.card(self.new)
        os.chmod(self.disk, 0o444)
        self.assertEqual(self.run_tool(0, writes="f"), "result=current")
        self.assertEqual(self.read(), before)

    def test_the_current_first_stage_is_enough(self):
        """The rest of the loader is not read: this runs at every power-off."""
        self.card(self.new)
        with open(self.disk, "r+b") as fh:
            fh.truncate(AT + STAGE)
        self.assertEqual(self.run_tool(0), "result=current")

    # ---- the upgrade

    def test_a_listed_loader_becomes_the_new_one(self):
        for tool in (self.tool, self.device_tool):
            before = self.card(self.old)
            self.assertEqual(self.run_tool(0, tool=tool), "result=upgraded attempts=1")
            self.assertEqual(self.read(), self.with_loader(before, self.new))
            self.assertEqual(self.run_tool(0, tool=tool), "result=current")

    def test_any_listed_loader_is_taken(self):
        older = noise("older", STAGE) + self.tail
        self.data(self.new_stage, self.new, [self.old, older])
        before = self.card(older)
        self.assertEqual(self.run_tool(0), "result=upgraded attempts=1")
        self.assertEqual(self.read(), self.with_loader(before, self.new))

    # ---- refused, the card as it was

    def test_an_unknown_loader_is_left_alone(self):
        changed_tail = self.old[:-1] + bytes([self.old[-1] ^ 1])
        for loader in (noise("other", LENGTH), changed_tail):
            before = self.card(loader)
            self.assertEqual(self.run_tool(2), f"result=unknown sha256={sha(loader)}")
            self.assertEqual(self.read(), before)

    def test_a_listed_loader_with_another_rest_is_left_alone(self):
        loader = self.old_stage + noise("another tail", LENGTH - STAGE)
        self.data(self.new_stage, self.new, [self.old, loader])
        before = self.card(loader)
        self.assertEqual(self.run_tool(3), f"result=mismatch sha256={sha(self.new_stage + loader[STAGE:])}")
        self.assertEqual(self.read(), before)

    def test_a_damaged_first_stage_file_is_never_written(self):
        damaged = bytearray(self.new_stage)
        damaged[100] ^= 1
        self.data(bytes(damaged), self.new, [self.old])
        before = self.card(self.old)
        self.assertTrue(self.run_tool(3).startswith("result=mismatch "))
        self.assertEqual(self.read(), before)

    def test_bad_files_are_errors(self):
        before = self.card(self.old)
        good = f"bytes={LENGTH}\nto={sha(self.new)}\nfrom={sha(self.old)}\n"
        for text in ("", good.replace("bytes=", "size="), good.replace("to=", "too="), good.replace("from=", "form="),
                     good.replace(f"bytes={LENGTH}", f"bytes={STAGE}"), good.replace(f"bytes={LENGTH}", "bytes=99999999"),
                     good.replace(sha(self.new), sha(self.new)[:-1]), good + "from=x\n", good + f"from={'A' * 64}\n"):
            self.conf(text)
            self.assertRegex(self.run_tool(4), r"^result=error .*/upgrade\.conf: not valid$")
        self.conf(good)
        for stage in (b"", self.new_stage[:-1]):
            with open(os.path.join(self.dir, "first-stage.bin"), "wb") as fh:
                fh.write(stage)
            self.assertRegex(self.run_tool(4), r"^result=error .*/first-stage\.bin: not valid$")
        self.assertEqual(self.read(), before)

    def test_a_card_that_cannot_be_read_or_opened_for_writing(self):
        self.assertRegex(self.run_tool(4), r"^result=error .*/disk: No such file")
        before = self.card(self.old)
        if os.geteuid():
            os.chmod(self.disk, 0o444)
            self.assertRegex(self.run_tool(4), r"^result=error .*/disk: Permission denied")
            os.chmod(self.disk, 0o644)
        self.assertEqual(self.read(), before)
        with open(self.disk, "r+b") as fh:
            fh.truncate(AT + LENGTH - 2 * SECTOR)
        self.assertRegex(self.run_tool(4), r"^result=error .*/disk: ")
        self.assertEqual(self.read(), before[:AT + LENGTH - 2 * SECTOR])

    # ---- writes that go wrong

    def test_a_bad_write_is_made_again(self):
        for writes, attempts in (("b", 2), ("s", 2), ("f", 2), ("bs", 3), ("fb", 3), ("sf", 3)):
            with self.subTest(writes=writes):
                before = self.card(self.old)
                self.assertEqual(self.run_tool(0, writes=writes), f"result=upgraded attempts={attempts}")
                self.assertEqual(self.read(), self.with_loader(before, self.new))

    def test_three_bad_writes_are_a_failure(self):
        for writes, why in (("bbb.", "read back differs"), ("sss.", "short write"), ("fff.", "Input/output error")):
            with self.subTest(writes=writes):
                before = self.card(self.old)
                self.assertEqual(self.run_tool(5, writes=writes), f"result=failed attempts=3: {why}")
                after = self.read()
                self.assertEqual(after[:AT], before[:AT])
                self.assertEqual(after[AT + STAGE:], before[AT + STAGE:])

    # ---- the device build, the real loaders

    def test_the_device_build_has_no_test_hook(self):
        for tool, there in ((self.device_tool, False), (self.tool, True)):
            with open(tool, "rb") as fh:
                self.assertEqual(HOOK_WORD in fh.read(), there)

    def test_the_listed_releases_become_the_pinned_loader(self):
        with open(UPGRADES) as fh:
            spec = json.load(fh)
        with open(os.path.join(ROOT, "locks", "chips", "h700", "loader", "pins.json")) as fh:
            (variant, pin), = json.load(fh)["locked"]["outputs"].items()

        def build(name):
            path = os.path.join(LOADERS, name, "u-boot-sunxi-with-spl.bin")
            if not os.path.isfile(path):
                self.skipTest(f"no {name} build in work/loader-build/h700")
            with open(path, "rb") as fh:
                return fh.read()
        new = build(variant)
        self.assertEqual(sha(new), pin["u-boot-sunxi-with-spl.bin"]["sha256"])
        for name, item in spec["from"].items():
            old = build(name)
            self.assertEqual((sha(old), len(old)), (item["sha256"], item["size"]))
            self.data(new[:spec["first_stage_bytes"]], new, [old])
            before = self.card(old)
            self.assertEqual(self.run_tool(0, tool=self.device_tool), "result=upgraded attempts=1")
            self.assertEqual(self.read(), self.with_loader(before, new))

    def test_usage(self):
        p = subprocess.run([self.tool], capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (1, "", "usage: pploader DIR [DEV]\n"))


if __name__ == "__main__":
    unittest.main()
