#!/usr/bin/env python3
"""Host tests for RetroArch's frame log on test boots (packages/retroarch patch 0014, pp_frame_log.h).

Run with: python3 -I tests/unit/test_retroarch_frame_log.py

Builds pp_frame_log.h from the patch into a small C harness that plays runs of a core on a made-up clock and reads the
lines it writes. Skipped without a C compiler.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATCH = os.path.join(ROOT, "packages", "retroarch", "patches", "0014-frame-log-on-test-boots.patch")
HEADER = "pp_frame_log.h"

# argv: triples RUNS CORE_US EVERY_US, each RUNS runs that work CORE_US and then wait, a new one every EVERY_US;
# CORE_US negative: a run with no picture; RUNS 0: a pause of EVERY_US.
HARNESS = r"""
#include <stdlib.h>
#include "pp_frame_log.h"

int main(int argc, char **argv)
{
   static struct pp_frame_log l;
   int64_t now = 1000000;
   int i, k;
   for (i = 1; i + 2 < argc; i += 3)
   {
      int64_t core = atoll(argv[i + 1]), every = atoll(argv[i + 2]);
      int shown = core >= 0;
      core = core < 0 ? -core : core;
      if (!atoi(argv[i]))
         now += every;
      for (k = 0; k < atoi(argv[i]); k++)
      {
         l.waited += 500;
         if (shown)
            pp_frame_shown(&l, now + core + 500, 50.0);
         pp_frame_ran(&l, stdout, now, now + core + 500, 50.0);
         now += every;
      }
   }
   pp_frame_line(stdout, &l.all, "all", 50.0);
   return 0;
}
"""


def lines_of(patch, name):
    """The new file name of a patch, from its added lines."""
    out, on = [], False
    with open(patch, encoding="latin-1") as fh:
        for line in fh:
            if line.startswith("+++ "):
                on = line.split()[1] == "b/" + name
            elif on and line.startswith("+"):
                out.append(line[1:])
            elif on and line.startswith("--- "):
                on = False
    return "".join(out)


class FrameLog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not cc:
            raise unittest.SkipTest("no C compiler")
        cls.dir = tempfile.mkdtemp(prefix="pp-frame-log-")
        cls.addClassCleanup(shutil.rmtree, cls.dir, True)
        for name, text in ((HEADER, lines_of(PATCH, HEADER)), ("harness.c", HARNESS)):
            with open(os.path.join(cls.dir, name), "w") as fh:
                fh.write(text)
        cls.exe = os.path.join(cls.dir, "harness")
        subprocess.run([cc, "-Wall", "-Werror", "-fsanitize=undefined,address", "-o", cls.exe,
                        os.path.join(cls.dir, "harness.c")], check=True)

    def run_it(self, *args):
        out = subprocess.run([self.exe, *map(str, args)], check=True, capture_output=True, text=True).stdout
        return [dict(f.split("=") for f in line.split()[1:]) for line in out.splitlines()]

    def test_a_steady_game(self):
        """100 runs of 8 ms at the core's own 50 a second: nothing late, nothing over, the waits not counted."""
        (a,) = self.run_it(100, 8000, 20000)
        self.assertEqual((a["part"], a["runs"], a["shown"], a["late"], a["over"]), ("all", "100", "100", "0", "0"))
        self.assertEqual((a["core_fps"], a["core_ms"], a["max"]), ("50.00", "8.00", "8.00"))
        self.assertEqual((a["p95"], a["p99"]), ("8.25", "8.25"))

    def test_slow_runs_are_over_and_late(self):
        a = self.run_it(90, 8000, 20000, 10, 35000, 40000, 1, 8000, 20000)[-1]
        self.assertEqual((a["over"], a["max"]), ("10", "35.00"))
        # The first slow run's picture is 47 ms after the one before, the next nine 40, the last 13.
        self.assertEqual(a["late"], "10")
        self.assertEqual((a["p95"], a["p99"]), ("35.25", "35.25"))

    def test_a_run_without_a_picture(self):
        a = self.run_it(5, 8000, 20000, 1, -8000, 20000, 5, 8000, 20000)[-1]
        self.assertEqual((a["runs"], a["shown"], a["late"]), ("11", "10", "1"))

    def test_a_pause_is_not_play(self):
        a = self.run_it(50, 8000, 20000, 0, 0, 5000000, 50, 8000, 20000)[-1]
        self.assertEqual((a["late"], a["secs"]), ("0", "2.0"))

    def test_a_line_for_every_30_seconds(self):
        out = self.run_it(3200, 8000, 20000)
        self.assertEqual([a["part"] for a in out], ["1", "2", "all"])
        self.assertEqual(out[1]["runs"], "1500")


if __name__ == "__main__":
    unittest.main()
