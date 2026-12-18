#!/usr/bin/env python3
"""The boot control record's step after the menu's first frame (system/lib/paperplane/boot.sh bootctl_step, which the
services timer runs), and slottest's checks, on the host.

common.sh is sourced, with boot.sh's bootctl_step, by the host's sh under a scratch PAPERPLANE_ROOT holding the kernel command line, the menu's
first-frame marker and ppbootctl built from packages/ppbootctl with the host's C compiler; the card is a disk image
file named by root= on the command line. A normal start (no pp_bc=) neither reads nor writes the card; a trial start
marks its slot good once the menu has drawn, a fallback start records the failure, each once per boot. ppupdate is a
stand-in that logs its arguments: only a trial marked good runs its done step (the update file that installed the
system is removed), with GAMES's mount point.

Run with: python3 -I tests/behaviour/test_bootctl.py

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIB = os.path.join(ROOT, "system", "lib", "paperplane")
BYTES = 512


def record(good=2, trial=0, tries=0, last=0, seq=1) -> bytes:
    head = struct.pack("<IBBBBB", 0x43425050, 1, good, trial, tries, last) + b"\0\0\0" + struct.pack("<I", seq)
    return (head + struct.pack("<I", zlib.crc32(head))).ljust(BYTES, b"\0")


@unittest.skipUnless(shutil.which("cc"), "no C compiler")
class BootControlStep(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-bootctl-")
        cls.tool = os.path.join(cls.tmp, "ppbootctl")
        subprocess.run(["cc", "-std=gnu11", "-O2", "-o", cls.tool,
                        os.path.join(ROOT, "packages", "ppbootctl", "ppbootctl.c")], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.root = os.path.join(self.tmp, self._testMethodName)
        for d in ("proc", "run/paperplane", "usr/sbin"):
            os.makedirs(os.path.join(self.root, d))
        shutil.copy(self.tool, os.path.join(self.root, "usr/sbin/ppbootctl"))
        self.calls = os.path.join(self.root, "ppupdate.calls")
        stand_in = os.path.join(self.root, "usr/sbin/ppupdate")
        with open(stand_in, "w") as fh:
            fh.write(f'#!/bin/sh\nprintf "%s\\n" "$*" >>"{self.calls}"\necho "removed 1"\n')
        os.chmod(stand_in, 0o755)
        self.disk = os.path.join(self.root, "disk")
        with open(self.disk, "wb") as fh:
            fh.truncate(32 * BYTES)

    def card(self, two: bytes = None) -> bytes:
        with open(self.disk, "r+b") as fh:
            fh.seek(8 * BYTES)
            if two is not None:
                fh.write(two)
                return two
            return fh.read(2 * BYTES)

    def boot(self, words: str, drawn: bool) -> None:
        with open(os.path.join(self.root, "proc/cmdline"), "w") as fh:
            fh.write(f"console=tty0 root={self.disk}p{words}\n")
        marker = os.path.join(self.root, "run/paperplane/menu_first_draw")
        if drawn:
            with open(marker, "w") as fh:
                fh.write("1.234\n")
        elif os.path.exists(marker):
            os.unlink(marker)

    def step(self) -> str:
        """The services timer's step, bootctl_step. Returns the status file (empty: not written)."""
        with open(os.path.join(LIB, "boot.sh")) as fh:
            step = re.search(r"(?ms)^bootctl_step\(\) \{\n.*?^\}\n", fh.read()).group(0)
        env = {"PATH": "/usr/bin:/bin", "PAPERPLANE_ROOT": self.root, "PAPERPLANE_LIB": LIB}
        subprocess.run(["sh", "-c", '. "$PAPERPLANE_LIB/common.sh"; ' + step + "bootctl_step; exit 0"],
                       env=env, check=True, capture_output=True)
        status = os.path.join(self.root, "run/paperplane/bootctl")
        if not os.path.exists(status):
            return ""
        with open(status) as fh:
            return fh.read()

    def failures(self) -> str:
        """What the boot noted as failed (common.sh failure_mark), "" if nothing."""
        path = os.path.join(self.root, "run/paperplane/failure")
        if not os.path.exists(path):
            return ""
        with open(path) as fh:
            return fh.read()

    def ppupdate_calls(self) -> list:
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as fh:
            return fh.read().splitlines()

    def test_normal_start_touches_nothing(self):
        before = self.card(record(good=2, trial=4, tries=1) + record(good=2, seq=0))
        self.boot("2 ro rootwait", drawn=True)
        self.assertEqual(self.step(), "")
        self.assertEqual(self.card(), before)
        self.assertEqual(self.ppupdate_calls(), [])
        self.assertEqual(self.failures(), "", "a normal start writes no record for it")

    def test_trial_waits_for_the_first_frame_then_marks_good_once(self):
        self.card(record(good=2, trial=4, tries=0, seq=2) + b"\0" * BYTES)
        self.boot("4 ro pp_bc=trial panic=5", drawn=False)
        self.assertEqual(self.step(), "")
        self.assertEqual(self.ppupdate_calls(), [])
        self.boot("4 ro pp_bc=trial panic=5", drawn=True)
        status = self.step()
        self.assertIn("result=ok action=good", status)
        self.assertIn("exit 0", status)
        self.assertEqual(self.card()[BYTES:], record(good=4, last=1, seq=3))
        # The trial passed: the installed update file is removed, once, on GAMES.
        self.assertEqual(self.ppupdate_calls(), [f"done {self.root}/mnt/games"])
        with open(os.path.join(self.root, "run/paperplane/update_done")) as fh:
            self.assertEqual(fh.read(), "removed 1\n")
        # The trial start is in the boot record (the logger writes one from then on: common.sh record_on).
        self.assertEqual(self.failures(), "update-trial\n")
        # Once per boot: the record is not written again, nor ppupdate run.
        after = self.card()
        self.assertEqual(self.step(), status)
        self.assertEqual(self.card(), after)
        self.assertEqual(len(self.ppupdate_calls()), 1)
        self.assertEqual(self.failures(), "update-trial\n")

    def test_fallback_records_the_failed_trial(self):
        self.card(b"\0" * BYTES + record(good=2, trial=4, tries=0, seq=5))
        self.boot("2 ro pp_bc=fallback", drawn=True)
        self.assertIn("result=ok action=failed", self.step())
        self.assertEqual(self.card()[:BYTES], record(good=2, last=2, seq=6))
        self.assertEqual(self.ppupdate_calls(), [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/paperplane/update_done")))
        self.assertEqual(self.failures(), "update-fallback\n")

    def test_a_refusal_is_in_the_status(self):
        before = self.card(record(good=2) + b"\0" * BYTES)
        self.boot("4 ro pp_bc=trial", drawn=True)
        status = self.step()
        self.assertIn("result=refused", status)
        self.assertIn("exit 2", status)
        self.assertEqual(self.card(), before)
        self.assertEqual(self.ppupdate_calls(), [])


class SlotTestChecks(unittest.TestCase):
    """slottest's checks of a start (expect), with its functions sourced alone (SLOTTEST_SOURCE_ONLY=1): the start
    from the command line, the boot control step's line and the record as ppbootctl shows it."""

    def verdict(self, step: str, cmdline: str, wrote: str, rec: str) -> str:
        root = tempfile.mkdtemp(prefix="pp-slottest-")
        try:
            os.makedirs(os.path.join(root, "proc"))
            with open(os.path.join(root, "proc/cmdline"), "w") as fh:
                fh.write(cmdline + "\n")
            env = {"PATH": "/usr/bin:/bin", "PAPERPLANE_ROOT": root, "PAPERPLANE_LIB": LIB,
                   "SLOTTEST_SOURCE_ONLY": "1", "WROTE_IN": wrote, "REC_IN": rec, "STEP": step}
            script = ('. "$PAPERPLANE_LIB/slottest"; read_start; WROTE=$WROTE_IN; REC=$REC_IN; '
                      'for w in $REC; do case $w in valid=*) R_VALID=${w#*=} ;; good=*) R_GOOD=${w#*=} ;; '
                      'trial=*) R_TRIAL=${w#*=} ;; last=*) R_LAST=${w#*=} ;; esac; done; '
                      'expect "$STEP"; printf "%s\\n" "$VERDICT"')
            p = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, check=True)
            return p.stdout.strip()
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_checks(self):
        fresh = "valid=0 copy=none good=2 trial=0 tries=0 last=none seq=0"
        failed = "valid=1 copy=9 good=2 trial=0 tries=0 last=failed seq=3"
        good_b = "valid=1 copy=8 good=4 trial=0 tries=0 last=passed seq=3"
        cases = [
            ("fresh", "root=/dev/mmcblk0p2 ro", "none", fresh, "pass"),
            ("fresh", "root=/dev/mmcblk0p2 ro", "none", good_b, "FAIL: a record on a fresh card"),
            ("a-normal", "root=/dev/mmcblk0p4 ro", "none", good_b, "FAIL: slot 4"),
            ("a-failed", "root=/dev/mmcblk0p2 pp_bc=fallback", "result=ok action=failed exit 0", failed, "pass"),
            ("a-failed", "root=/dev/mmcblk0p2 ro", "none", failed, "FAIL: slot 2 pp_bc="),
            ("b-good", "root=/dev/mmcblk0p4 pp_bc=trial panic=5", "result=ok action=good exit 0", good_b, "pass"),
            ("b-good", "root=/dev/mmcblk0p4 pp_bc=trial panic=5", "result=refused action=good exit 2", good_b,
             "FAIL: not marked good"),
            ("b-passed", "root=/dev/mmcblk0p4 ro", "none", good_b, "pass"),
            ("after-cut", "root=/dev/mmcblk0p4 pp_bc=fallback", "result=ok action=failed exit 0",
             "valid=1 copy=8 good=4 trial=0 tries=0 last=failed seq=7", "pass (the cut came after"),
            ("after-cut", "root=/dev/mmcblk0p2 pp_bc=trial panic=5", "result=ok action=good exit 0",
             "valid=1 copy=8 good=2 trial=0 tries=0 last=passed seq=7", "pass (the cut came before"),
            ("after-cut", "root=/dev/mmcblk0p2 ro", "none", fresh, "FAIL: slot 2 pp_bc=: neither"),
        ]
        for step, cmdline, wrote, rec, want in cases:
            self.assertTrue(self.verdict(step, cmdline, wrote, rec).startswith(want), (step, cmdline, want))


if __name__ == "__main__":
    unittest.main()
