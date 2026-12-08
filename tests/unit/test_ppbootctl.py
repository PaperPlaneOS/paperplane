#!/usr/bin/env python3
"""Host tests for the boot control record (packages/ppbootctl/ppbc.h) and its Linux tool (ppbootctl.c).

Run with: python3 -I tests/unit/test_ppbootctl.py

Builds ppbootctl and a small harness around ppbc.h's ppbc_select (U-Boot's choice at a start) with the host's C
compiler, then runs them against a disk image file: the record's format and CRC-32 (checked against zlib's), every
invalid form, every state change of a trial, what the tool refuses, the kernel command line's words, and sectors torn
at every byte boundary by a power cut during a write. Skipped without a C compiler.

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SRC = os.path.join(ROOT, "packages", "ppbootctl")
SECTOR = 8
BYTES = 512
MAGIC = 0x43425050
NORMAL, TRIAL, FALLBACK = 0, 1, 2

# ppbc_select on a sector file ("-" for a failed read): prints "kind slot good", writes the sector to write (if any)
# to OUT.
HARNESS = r"""
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "ppbc.h"
int main(int argc, char **argv)
{
	uint8_t sec[PPBC_SECTOR_BYTES], out[PPBC_SECTOR_BYTES];
	unsigned int slot = 0, good = 0;
	int kind;
	FILE *f;

	if (argc != 3)
		return 1;
	memset(out, 0, sizeof out);
	if (strcmp(argv[1], "-")) {
		f = fopen(argv[1], "rb");
		if (!f || fread(sec, 1, sizeof sec, f) != sizeof sec)
			return 1;
		fclose(f);
		kind = ppbc_select(sec, out, &slot, &good);
	} else {
		kind = ppbc_select(NULL, out, &slot, &good);
	}
	f = fopen(argv[2], "wb");
	if (!f || fwrite(out, 1, sizeof out, f) != sizeof out)
		return 1;
	fclose(f);
	printf("%d %u %u\n", kind, slot, good);
	return 0;
}
"""


def record(good=2, trial=0, tries=0, last=0, magic=MAGIC, version=1, reserved=b"\0\0\0", crc=None) -> bytes:
    """A sector as ppbc.h writes it, made here from the format alone (CRC-32 from zlib)."""
    head = struct.pack("<IBBBBB", magic, version, good, trial, tries, last) + reserved
    if crc is None:
        crc = zlib.crc32(head)
    return (head + struct.pack("<I", crc)).ljust(BYTES, b"\0")


def compiler():
    for name in ("cc", "gcc", "clang"):
        found = shutil.which(name)
        if found:
            return found
    return None


@unittest.skipUnless(compiler(), "no C compiler")
class BootControl(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ppbootctl-test-")
        cc = compiler()
        flags = ["-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2", "-I", SRC]
        cls.tool = os.path.join(cls.tmp, "ppbootctl")
        subprocess.run([cc] + flags + ["-o", cls.tool, os.path.join(SRC, "ppbootctl.c")], check=True)
        harness_c = os.path.join(cls.tmp, "harness.c")
        with open(harness_c, "w") as fh:
            fh.write(HARNESS)
        cls.harness = os.path.join(cls.tmp, "harness")
        subprocess.run([cc] + flags + ["-o", cls.harness, harness_c], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.disk = os.path.join(self.tmp, f"disk-{self._testMethodName}")
        with open(self.disk, "wb") as fh:
            fh.truncate(64 * BYTES)
            fh.seek(0)
            fh.write(b"\x55" * BYTES)      # stands in for the MBR: never touched
            fh.seek(9 * BYTES)
            fh.write(b"\xaa" * BYTES * 7)  # and for what follows sector 8

    # ---- helpers

    def put(self, sector: bytes) -> None:
        with open(self.disk, "r+b") as fh:
            fh.seek(SECTOR * BYTES)
            fh.write(sector)

    def get(self) -> bytes:
        with open(self.disk, "rb") as fh:
            fh.seek(SECTOR * BYTES)
            return fh.read(BYTES)

    def neighbours_untouched(self):
        with open(self.disk, "rb") as fh:
            data = fh.read()
        self.assertEqual(data[:BYTES], b"\x55" * BYTES)
        self.assertEqual(data[BYTES:SECTOR * BYTES], b"\0" * (SECTOR - 1) * BYTES)
        self.assertEqual(data[9 * BYTES:16 * BYTES], b"\xaa" * BYTES * 7)

    def run_tool(self, *args, code=0) -> str:
        p = subprocess.run([self.tool] + list(args), capture_output=True, text=True)
        self.assertEqual(p.returncode, code, f"{args}: {p.stdout} {p.stderr}")
        return p.stdout.strip()

    def show(self) -> dict:
        line = self.run_tool("show", self.disk)
        return dict(word.split("=", 1) for word in line.split())

    def select(self, sector) -> tuple:
        path = os.path.join(self.tmp, "sel-in")
        out = os.path.join(self.tmp, "sel-out")
        if sector is None:
            path = "-"
        else:
            with open(path, "wb") as fh:
                fh.write(sector)
        p = subprocess.run([self.harness, path, out], capture_output=True, text=True, check=True)
        kind, slot, good = (int(x) for x in p.stdout.split())
        with open(out, "rb") as fh:
            written = fh.read()
        return kind, slot, good, written

    def start(self) -> tuple:
        """One start as U-Boot makes it: select from the card's sector, the trial's write on the card."""
        kind, slot, good, written = self.select(self.get())
        if kind == TRIAL:
            self.put(written)
        return kind, slot

    def cmdline(self, text: str) -> str:
        path = os.path.join(self.tmp, f"cmdline-{self._testMethodName}")
        with open(path, "w") as fh:
            fh.write(text + "\n")
        return path

    # ---- the format

    def test_crc_is_zlibs(self):
        # The tool writes what the format says, byte for byte (zlib's CRC-32 of bytes 0-11).
        self.run_tool("trial", "2", "4", "1", self.disk)
        self.assertEqual(self.get(), record(good=2, trial=4, tries=1))
        self.neighbours_untouched()

    def test_valid_records_read_as_written(self):
        for rec in ({"good": 2}, {"good": 4}, {"good": 2, "trial": 4, "tries": 3},
                    {"good": 4, "trial": 2, "tries": 0, "last": 2}, {"good": 4, "last": 1}):
            self.put(record(**rec))
            want = {"valid": "1", "good": str(rec["good"]), "trial": str(rec.get("trial", 0)),
                    "tries": str(rec.get("tries", 0)), "last": ("none", "passed", "failed")[rec.get("last", 0)]}
            self.assertEqual(self.show(), want, rec)

    def test_invalid_forms_read_as_slot_a(self):
        bad = {
            "zero": b"\0" * BYTES,
            "erased": b"\xff" * BYTES,
            "crc": record(good=4, crc=zlib.crc32(record(good=4)[:12]) ^ 1),
            "magic": record(good=4, magic=MAGIC ^ 0x100),
            "version": record(good=4, version=2),
            "good 0": record(good=0),
            "good 3": record(good=3),
            "trial is good": record(good=4, trial=4, tries=1),
            "trial 1": record(good=2, trial=1, tries=1),
            "tries 4": record(good=2, trial=4, tries=4),
            "tries without trial": record(good=4, tries=1),
            "last 3": record(good=4, last=3),
            "reserved": record(good=4, reserved=b"\0\1\0"),
        }
        for name, sector in bad.items():
            self.put(sector)
            self.assertEqual(self.show(), {"valid": "0", "good": "2", "trial": "0", "tries": "0", "last": "none"},
                             name)
            kind, slot, good, written = self.select(sector)
            self.assertEqual((kind, slot, good), (NORMAL, 2, 2), name)
            self.assertEqual(written, b"\0" * BYTES, name)

    def test_every_bit_of_the_record_is_covered(self):
        good = record(good=4, trial=2, tries=1, last=1)
        for byte in range(16):
            for bit in range(8):
                sector = bytearray(good)
                sector[byte] ^= 1 << bit
                self.assertEqual(self.select(bytes(sector))[:3], (NORMAL, 2, 2), (byte, bit))

    def test_bytes_after_the_record_are_not_read(self):
        sector = bytearray(record(good=4))
        sector[16:] = b"\x5a" * (BYTES - 16)
        self.assertEqual(self.select(bytes(sector))[:3], (NORMAL, 4, 4))

    def test_failed_read_is_slot_a(self):
        self.assertEqual(self.select(None)[:3], (NORMAL, 2, 2))

    # ---- U-Boot's choice at a start

    def test_select(self):
        cases = [
            (record(good=2), (NORMAL, 2, 2), None),
            (record(good=4, last=1), (NORMAL, 4, 4), None),
            (record(good=2, trial=4, tries=1), (TRIAL, 4, 2), record(good=2, trial=4, tries=0)),
            (record(good=4, trial=2, tries=3, last=2), (TRIAL, 2, 4), record(good=4, trial=2, tries=2, last=2)),
            (record(good=2, trial=4, tries=0), (FALLBACK, 2, 2), None),
        ]
        for sector, want, write in cases:
            kind, slot, good, written = self.select(sector)
            self.assertEqual((kind, slot, good), want)
            self.assertEqual(written, write if write else b"\0" * BYTES)

    # ---- every state change, as the card goes through them

    def test_fresh_card_then_a_trial_that_passes(self):
        self.assertEqual(self.start(), (NORMAL, 2))
        self.assertEqual(self.get(), b"\0" * BYTES)  # a normal start writes nothing
        self.run_tool("trial", "2", "4", "1", self.disk)
        self.assertEqual(self.start(), (TRIAL, 4))
        self.assertEqual(self.show()["tries"], "0")
        self.run_tool("boot", self.cmdline(f"console=tty0 root={self.disk}p4 rootwait ro pp_bc=trial panic=5"))
        self.assertEqual(self.show(), {"valid": "1", "good": "4", "trial": "0", "tries": "0", "last": "passed"})
        for _ in range(3):
            self.assertEqual(self.start(), (NORMAL, 4))
        # The next update goes the other way.
        self.run_tool("trial", "4", "2", "1", self.disk)
        self.assertEqual(self.start(), (TRIAL, 2))
        self.run_tool("good", "2", self.disk)
        self.assertEqual(self.start(), (NORMAL, 2))
        self.neighbours_untouched()

    def test_trial_that_never_reaches_the_menu_falls_back(self):
        self.run_tool("trial", "2", "4", "1", self.disk)
        self.assertEqual(self.start(), (TRIAL, 4))
        # No first frame: the next start goes back, and keeps going back until Linux records the failure.
        for _ in range(2):
            self.assertEqual(self.start(), (FALLBACK, 2))
        self.run_tool("boot", self.cmdline(f"root={self.disk}p2 pp_bc=fallback"))
        self.assertEqual(self.show(), {"valid": "1", "good": "2", "trial": "0", "tries": "0", "last": "failed"})
        self.assertEqual(self.start(), (NORMAL, 2))
        # The failure stays recorded until the next trial.
        self.run_tool("trial", "2", "4", "1", self.disk)
        self.assertEqual(self.show()["last"], "failed")

    def test_trial_with_more_tries(self):
        self.run_tool("trial", "2", "4", "2", self.disk)
        self.assertEqual(self.start(), (TRIAL, 4))
        self.assertEqual(self.start(), (TRIAL, 4))
        self.assertEqual(self.start(), (FALLBACK, 2))

    def test_boot_with_no_word_does_nothing(self):
        self.run_tool("trial", "2", "4", "1", self.disk)
        before = self.get()
        self.assertEqual(self.run_tool("boot", self.cmdline(f"root={self.disk}p2 ro")), "result=none")
        self.assertEqual(self.run_tool("boot", self.cmdline("console=tty0 pp_testlog=1")), "result=none")
        self.assertEqual(self.get(), before)

    def test_boot_refuses_what_does_not_fit(self):
        self.run_tool("trial", "2", "4", "1", self.disk)
        before = self.get()
        # A trial word in slot 2 while slot 4 is on trial; a fallback while the trial still has its try.
        self.run_tool("boot", self.cmdline(f"root={self.disk}p2 pp_bc=trial"), code=2)
        self.run_tool("boot", self.cmdline(f"root={self.disk}p2 pp_bc=fallback"), code=2)
        self.run_tool("boot", self.cmdline("pp_bc=trial"), code=2)
        self.run_tool("boot", self.cmdline(f"root={self.disk}p4 pp_bc=other"), code=2)
        self.run_tool("boot", self.cmdline(f"root={self.disk}p3 pp_bc=trial"), code=2)
        self.assertEqual(self.get(), before)

    def test_refusals_leave_the_sector(self):
        self.put(record(good=4, last=1))
        before = self.get()
        for args in (("good", "4"), ("good", "2"), ("failed", "4"), ("trial", "2", "4", "1"),
                     ("trial", "4", "4", "1")):
            self.run_tool(*args, self.disk, code=2)
        for args in (("trial", "4", "2", "0"), ("trial", "4", "2", "4"), ("good", "3"), ("trial", "4", "2"),
                     ("frob",)):
            self.run_tool(*args, self.disk, code=1)
        self.assertEqual(self.get(), before)
        # A fresh card: slot 2 is good, so only a trial of 4 from 2.
        self.put(b"\0" * BYTES)
        self.run_tool("trial", "4", "2", "1", self.disk, code=2)
        self.run_tool("trial", "2", "4", "1", self.disk)

    def test_reset(self):
        self.put(record(good=4, last=1))
        self.run_tool("reset", self.disk)
        self.assertEqual(self.get(), b"\0" * BYTES)
        self.neighbours_untouched()

    def test_io_error(self):
        self.run_tool("show", os.path.join(self.tmp, "missing"), code=3)
        short = os.path.join(self.tmp, "short")
        with open(short, "wb") as fh:
            fh.write(b"\0" * 1024)
        self.run_tool("show", short, code=3)

    # ---- power cuts during a write

    def test_torn_writes(self):
        """A write torn at any byte leaves the old record, the new one, or an invalid one (slot 2, no trial). Every
        write but the ones below can tear into an invalid record that starts slot 2 when slot 4 was meant: the
        single-sector design's limit."""
        changes = [
            (record(good=2), record(good=2, trial=4, tries=1)),                    # install, from slot 2
            (record(good=2, trial=4, tries=1), record(good=2, trial=4, tries=0)),  # U-Boot's count, trial of 4
            (record(good=2, trial=4, tries=0), record(good=4, last=1)),            # marked good
            (record(good=2, trial=4, tries=0), record(good=2, last=2)),            # failure recorded
            (record(good=4, last=1), record(good=4, trial=2, tries=1, last=1)),    # install, from slot 4
            (record(good=4, trial=2, tries=1, last=1), record(good=4, trial=2, tries=0, last=1)),
            (record(good=4, trial=2, tries=0, last=1), record(good=2, last=1)),
            (record(good=4, trial=2, tries=0, last=1), record(good=4, last=2)),
        ]
        for old, new in changes:
            # Only the record's 16 bytes differ, so a tear past byte 16 is the new record.
            self.assertEqual(old[16:], new[16:])
            outcomes = set()
            for cut in range(17):
                torn = new[:cut] + old[cut:]
                kind, slot, good, _ = self.select(torn)
                if torn not in (old, new):
                    self.assertEqual((kind, slot, good), (NORMAL, 2, 2))
                outcomes.add((kind, slot))
            starts = {self.select(old)[:2], self.select(new)[:2], (NORMAL, 2)}
            self.assertLessEqual(outcomes, starts, (old[:16].hex(), new[:16].hex()))
            # Writes made while slot 2 is good never start slot 4 by a tear.
            if self.select(old)[2] == 2 and self.select(new)[2] == 2:
                self.assertNotIn((NORMAL, 4), outcomes)


if __name__ == "__main__":
    unittest.main()
