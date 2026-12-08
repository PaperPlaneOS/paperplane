#!/usr/bin/env python3
"""Host tests for the boot control record (packages/ppbootctl/ppbc.h) and its Linux tool (ppbootctl.c).

Run with: python3 -I tests/unit/test_ppbootctl.py

Builds ppbootctl and a small harness around ppbc.h's ppbc_select (U-Boot's choice at a start) with the host's C
compiler, then runs them against a disk image file: the record's format and CRC-32 (checked against zlib's), every
invalid form, the choice between the two copies (sequence numbers, wrapping), every state change of a trial, what the
tool refuses, the kernel command line's words, and every write torn by a power cut at every byte, or lost whole.
Skipped without a C compiler.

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
RECORD = 20
MAGIC = 0x43425050
NORMAL, TRIAL, FALLBACK = 0, 1, 2
ZERO = b"\0" * BYTES

# ppbc_select on a file holding both copies ("-" for a failed read): prints "kind slot good at", writes the sector to
# write (if any) to OUT.
HARNESS = r"""
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "ppbc.h"
int main(int argc, char **argv)
{
	uint8_t two[PPBC_COPIES_BYTES], out[PPBC_SECTOR_BYTES];
	unsigned int slot = 0, good = 0, at = 9;
	int kind;
	FILE *f;

	if (argc != 3)
		return 1;
	memset(out, 0, sizeof out);
	if (strcmp(argv[1], "-")) {
		f = fopen(argv[1], "rb");
		if (!f || fread(two, 1, sizeof two, f) != sizeof two)
			return 1;
		fclose(f);
		kind = ppbc_select(two, out, &at, &slot, &good);
	} else {
		kind = ppbc_select(NULL, out, &at, &slot, &good);
	}
	f = fopen(argv[2], "wb");
	if (!f || fwrite(out, 1, sizeof out, f) != sizeof out)
		return 1;
	fclose(f);
	printf("%d %u %u %u\n", kind, slot, good, at);
	return 0;
}
"""


def record(good=2, trial=0, tries=0, last=0, seq=1, magic=MAGIC, version=1, reserved=b"\0\0\0", crc=None) -> bytes:
    """One copy's sector as ppbc.h writes it, made here from the format alone (CRC-32 from zlib)."""
    head = struct.pack("<IBBBBB", magic, version, good, trial, tries, last) + reserved + struct.pack("<I", seq)
    if crc is None:
        crc = zlib.crc32(head)
    return (head + struct.pack("<I", crc)).ljust(BYTES, b"\0")


def state(sector: bytes) -> tuple:
    """(good, trial, tries, last) of a valid copy, for comparing states whatever their sequence numbers."""
    return tuple(sector[5:9])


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
            fh.seek(10 * BYTES)
            fh.write(b"\xaa" * BYTES * 6)  # and for what follows the two copies

    # ---- helpers

    def put(self, copy8: bytes, copy9: bytes = ZERO) -> None:
        with open(self.disk, "r+b") as fh:
            fh.seek(SECTOR * BYTES)
            fh.write(copy8 + copy9)

    def get(self) -> bytes:
        with open(self.disk, "rb") as fh:
            fh.seek(SECTOR * BYTES)
            return fh.read(2 * BYTES)

    def neighbours_untouched(self):
        with open(self.disk, "rb") as fh:
            data = fh.read()
        self.assertEqual(data[:BYTES], b"\x55" * BYTES)
        self.assertEqual(data[BYTES:SECTOR * BYTES], b"\0" * (SECTOR - 1) * BYTES)
        self.assertEqual(data[10 * BYTES:16 * BYTES], b"\xaa" * BYTES * 6)

    def run_tool(self, *args, code=0) -> str:
        p = subprocess.run([self.tool] + list(args), capture_output=True, text=True)
        self.assertEqual(p.returncode, code, f"{args}: {p.stdout} {p.stderr}")
        return p.stdout.strip()

    def show(self) -> dict:
        line = self.run_tool("show", self.disk)
        return dict(word.split("=", 1) for word in line.split())

    def select(self, two) -> tuple:
        """(kind, slot, good, at, sector to write) from both copies (None: the read failed)."""
        path = os.path.join(self.tmp, "sel-in")
        out = os.path.join(self.tmp, "sel-out")
        if two is None:
            path = "-"
        else:
            self.assertEqual(len(two), 2 * BYTES)
            with open(path, "wb") as fh:
                fh.write(two)
        p = subprocess.run([self.harness, path, out], capture_output=True, text=True, check=True)
        kind, slot, good, at = (int(x) for x in p.stdout.split())
        with open(out, "rb") as fh:
            written = fh.read()
        return kind, slot, good, at, written

    def start(self) -> tuple:
        """One start as U-Boot makes it: select from the card's copies, the trial's write on the card."""
        kind, slot, _good, at, written = self.select(self.get())
        if kind == TRIAL:
            with open(self.disk, "r+b") as fh:
                fh.seek((SECTOR + at) * BYTES)
                fh.write(written)
        return kind, slot

    def cmdline(self, text: str) -> str:
        path = os.path.join(self.tmp, f"cmdline-{self._testMethodName}")
        with open(path, "w") as fh:
            fh.write(text + "\n")
        return path

    def current(self) -> dict:
        s = self.show()
        return {k: s[k] for k in ("good", "trial", "tries", "last")}

    # ---- the format

    def test_crc_is_zlibs_and_the_first_write_goes_to_sector_8(self):
        self.run_tool("trial", "2", "4", "1", self.disk)
        self.assertEqual(self.get(), record(good=2, trial=4, tries=1, seq=1) + ZERO)
        self.neighbours_untouched()

    def test_valid_records_read_as_written_from_either_copy(self):
        for rec in ({"good": 2}, {"good": 4}, {"good": 2, "trial": 4, "tries": 3},
                    {"good": 4, "trial": 2, "tries": 0, "last": 2}, {"good": 4, "last": 1, "seq": 0xFFFFFFFF}):
            want = {"valid": "1", "good": str(rec["good"]), "trial": str(rec.get("trial", 0)),
                    "tries": str(rec.get("tries", 0)), "last": ("none", "passed", "failed")[rec.get("last", 0)],
                    "seq": str(rec.get("seq", 1))}
            for copy8, copy9, where in ((record(**rec), ZERO, "8"), (ZERO, record(**rec), "9")):
                self.put(copy8, copy9)
                self.assertEqual(self.show(), dict(want, copy=where), rec)

    def test_invalid_forms_read_as_slot_a(self):
        bad = {
            "zero": ZERO,
            "erased": b"\xff" * BYTES,
            "crc": record(good=4, crc=zlib.crc32(record(good=4)[:16]) ^ 1),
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
            for other in bad.values():
                self.put(sector, other)
                self.assertEqual(self.show(), {"valid": "0", "copy": "none", "good": "2", "trial": "0",
                                               "tries": "0", "last": "none", "seq": "0"}, name)
            kind, slot, good, _at, written = self.select(sector + sector)
            self.assertEqual((kind, slot, good), (NORMAL, 2, 2), name)
            self.assertEqual(written, ZERO, name)

    def test_every_bit_of_the_record_is_covered(self):
        good = record(good=4, trial=2, tries=1, last=1)
        for byte in range(RECORD):
            for bit in range(8):
                sector = bytearray(good)
                sector[byte] ^= 1 << bit
                self.assertEqual(self.select(bytes(sector) + ZERO)[:3], (NORMAL, 2, 2), (byte, bit))
                # With the other copy valid, that one is the record.
                self.assertEqual(self.select(bytes(sector) + record(good=4, seq=0))[:3], (NORMAL, 4, 4), (byte, bit))

    def test_bytes_after_the_record_are_not_read(self):
        sector = bytearray(record(good=4))
        sector[RECORD:] = b"\x5a" * (BYTES - RECORD)
        self.assertEqual(self.select(bytes(sector) + ZERO)[:3], (NORMAL, 4, 4))

    def test_failed_read_is_slot_a(self):
        self.assertEqual(self.select(None)[:3], (NORMAL, 2, 2))

    def test_the_newer_copy_is_the_record(self):
        a, b = dict(good=2), dict(good=4)
        cases = [
            (record(seq=5, **a), record(seq=6, **b), 4),
            (record(seq=6, **a), record(seq=5, **b), 2),
            (record(seq=7, **a), record(seq=7, **b), 2),                   # equal: the first copy
            (record(seq=0xFFFFFFFF, **a), record(seq=0, **b), 4),          # wrapped
            (record(seq=0, **a), record(seq=0xFFFFFFFF, **b), 2),
            (record(seq=0x7FFFFFFF, **a), record(seq=0, **b), 2),          # 2^31 - 1 apart: the higher
            (record(seq=0, **a), record(seq=0x7FFFFFFF, **b), 4),
            (record(seq=0x80000000, **a), record(seq=0, **b), 2),          # 2^31 apart: neither newer, the first
            (record(seq=3, **a), record(seq=9, crc=0, **b), 2),            # the newer one invalid
        ]
        for copy8, copy9, slot in cases:
            self.assertEqual(self.select(copy8 + copy9)[:3], (NORMAL, slot, slot), (copy8[:20].hex(), copy9[:20].hex()))

    # ---- U-Boot's choice at a start

    def test_select(self):
        cases = [
            (record(good=2) + ZERO, (NORMAL, 2, 2), None),
            (ZERO + record(good=4, last=1), (NORMAL, 4, 4), None),
            (record(good=2, trial=4, tries=1, seq=3) + ZERO, (TRIAL, 4, 2), (1, record(good=2, trial=4, seq=4))),
            (record(good=2, seq=2) + record(good=4, trial=2, tries=3, last=2, seq=3), (TRIAL, 2, 4),
             (0, record(good=4, trial=2, tries=2, last=2, seq=4))),
            (record(good=2, trial=4, tries=0) + ZERO, (FALLBACK, 2, 2), None),
        ]
        for two, want, write in cases:
            kind, slot, good, at, written = self.select(two)
            self.assertEqual((kind, slot, good), want)
            if write:
                self.assertEqual((at, written), write)
            else:
                self.assertEqual(written, ZERO)

    # ---- every state change, as the card goes through them

    def test_fresh_card_then_a_trial_that_passes(self):
        self.assertEqual(self.start(), (NORMAL, 2))
        self.assertEqual(self.get(), ZERO + ZERO)  # a normal start writes nothing
        self.run_tool("trial", "2", "4", "1", self.disk)
        self.assertEqual(self.show()["copy"], "8")
        self.assertEqual(self.start(), (TRIAL, 4))
        self.assertEqual((self.show()["copy"], self.show()["tries"], self.show()["seq"]), ("9", "0", "2"))
        self.run_tool("boot", self.cmdline(f"console=tty0 root={self.disk}p4 rootwait ro pp_bc=trial panic=5"))
        self.assertEqual(self.show(), {"valid": "1", "copy": "8", "good": "4", "trial": "0", "tries": "0",
                                       "last": "passed", "seq": "3"})
        for _ in range(3):
            self.assertEqual(self.start(), (NORMAL, 4))
        # The next update goes the other way.
        self.run_tool("trial", "4", "2", "1", self.disk)
        self.assertEqual(self.start(), (TRIAL, 2))
        self.run_tool("good", "2", self.disk)
        self.assertEqual(self.start(), (NORMAL, 2))
        self.assertEqual(self.show()["seq"], "6")
        self.neighbours_untouched()

    def test_trial_that_never_reaches_the_menu_falls_back(self):
        self.run_tool("trial", "2", "4", "1", self.disk)
        self.assertEqual(self.start(), (TRIAL, 4))
        # No first frame: the next start goes back, and keeps going back until Linux records the failure.
        for _ in range(2):
            self.assertEqual(self.start(), (FALLBACK, 2))
        self.run_tool("boot", self.cmdline(f"root={self.disk}p2 pp_bc=fallback"))
        self.assertEqual(self.current(), {"good": "2", "trial": "0", "tries": "0", "last": "failed"})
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

    def test_refusals_leave_the_copies(self):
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
        self.put(ZERO)
        self.run_tool("trial", "4", "2", "1", self.disk, code=2)
        self.run_tool("trial", "2", "4", "1", self.disk)

    def test_reset(self):
        self.put(record(good=4, last=1), record(good=2, seq=2))
        self.run_tool("reset", self.disk)
        self.assertEqual(self.get(), ZERO + ZERO)
        self.neighbours_untouched()

    def test_io_error(self):
        self.run_tool("show", os.path.join(self.tmp, "missing"), code=3)
        short = os.path.join(self.tmp, "short")
        with open(short, "wb") as fh:
            fh.write(b"\0" * 9 * BYTES)  # ends inside the second copy
        self.run_tool("show", short, code=3)

    # ---- power cuts during a write

    def changes(self) -> list:
        """Every write a card makes in a long life, as (both copies before, copy written, sector written): two updates
        that pass, one that fails and is recorded, another that passes, each with U-Boot's count."""
        out = []

        def tool(*args):
            before = self.get()
            self.run_tool(*args, self.disk)
            after = self.get()
            at = 0 if before[:BYTES] != after[:BYTES] else 1
            self.assertEqual(before[(1 - at) * BYTES:(2 - at) * BYTES], after[(1 - at) * BYTES:(2 - at) * BYTES])
            out.append((before, at, after[at * BYTES:(at + 1) * BYTES]))

        def count():
            before = self.get()
            kind, _slot, _good, at, written = self.select(before)
            self.assertEqual(kind, TRIAL)
            self.start()
            out.append((before, at, written))

        tool("trial", "2", "4", "1")
        count()
        tool("good", "4")
        tool("trial", "4", "2", "1")
        count()
        tool("failed", "4")
        tool("trial", "4", "2", "2")
        count()
        count()
        tool("good", "2")
        tool("trial", "2", "4", "1")
        count()
        tool("failed", "2")
        return out

    def test_every_torn_write_starts_as_before_or_after(self):
        """A write torn at any byte, or not made at all, or leaving the sector erased or garbage, leaves a card whose
        record is the one before the write or the one after: the start is the one either of them gives."""
        changes = self.changes()
        self.assertEqual(len(changes), 13)
        for before, at, new in changes:
            after = bytearray(before)
            after[at * BYTES:(at + 1) * BYTES] = new
            want_before, want_after = self.select(before)[:3], self.select(bytes(after))[:3]
            old = before[at * BYTES:(at + 1) * BYTES]
            self.assertEqual(old[RECORD:], new[RECORD:])
            tears = [new[:cut] + old[cut:] for cut in range(RECORD + 1)]
            tears += [b"\xff" * BYTES, ZERO, bytes((i * 37 + 11) & 0xFF for i in range(BYTES))]
            for torn in tears:
                two = bytearray(before)
                two[at * BYTES:(at + 1) * BYTES] = torn
                got = self.select(bytes(two))[:3]
                self.assertIn(got, (want_before, want_after), (before[:20].hex(), before[512:532].hex(), at))
                # And the record Linux reads is one of the two, field for field.
                self.put(bytes(two[:BYTES]), bytes(two[BYTES:]))
                rec = self.current()
                self.put(before[:BYTES], before[BYTES:])
                rec_before = self.current()
                self.put(bytes(after[:BYTES]), bytes(after[BYTES:]))
                rec_after = self.current()
                self.assertIn(rec, (rec_before, rec_after))
                if torn != new:
                    self.assertEqual(rec, rec_before)
                    self.assertEqual(got, want_before)


if __name__ == "__main__":
    unittest.main()
