#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/wallclock_check.py: this repository's tests compare no measured time with a limit and sleep no fixed time before
a check, but where a comment says why (a hang guard, a bound, a window) or in a timing job; and the checker finds
what it should on small examples. Run with: python3 -I tests/unit/test_wallclock_check.py"""
import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.dont_write_bytecode = True
import wallclock_check  # noqa: E402


class ThisRepository(unittest.TestCase):
    def test_no_wall_clock_limit_or_fixed_sleep_without_its_reason(self):
        found = wallclock_check.check(ROOT)
        self.assertEqual(found, [], "\n" + "\n".join(f"{p}:{n}: {k}: {t}" for p, n, k, t in found) +
                         "\nWait for the event instead, or say why on the line (# hang guard:, # bound:, # window:);"
                         " a device goal goes in a timing job (tests/suites.json \"alone\").")


class Checker(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="pp-clocks-")
        os.makedirs(os.path.join(self.repo, "tests"))
        self.addCleanup(shutil.rmtree, self.repo, True)

    def found(self, code, suites=None):
        with open(os.path.join(self.repo, "tests", "test_x.py"), "w") as fh:
            fh.write(textwrap.dedent(code))
        if suites is not None:
            with open(os.path.join(self.repo, "tests", "suites.json"), "w") as fh:
                json.dump(suites, fh)
        return [(kind, text) for _, _, kind, text in wallclock_check.check(self.repo)]

    def test_a_fixed_sleep_before_a_check_but_not_a_poll(self):
        self.assertEqual(self.found("""
            import time
            class T:
                def test_a(self):
                    time.sleep(0.5)
                    while not done():
                        time.sleep(0.02)
                    for _ in range(9):
                        time.sleep(0.1)
                    time.sleep(1)  # window: a second start would show in this time
                    time.sleep(delay)
        """), [("sleep", "time.sleep(0.5)")])

    def test_an_upper_bound_on_the_hosts_clock_but_not_a_lower_one(self):
        self.assertEqual(self.found("""
            import time
            def run():
                t0 = time.monotonic()
                go()
                return out, time.monotonic() - t0
            class T:
                def test_a(self):
                    t0 = time.time()
                    go()
                    took = time.time() - t0
                    self.assertLess(took, 3)
                    self.assertGreaterEqual(took, 1)
                    self.assertTrue(time.time() - t0 < 4)
                    self.assertGreater(5, took)
                    self.assertLess(took, HANG_GUARD_S)
                    self.assertLess(took, 60)  # hang guard: far past the 1 s it waits
                    r, secs = run()
                    self.assertLess(secs, 7)
                    self.assertLess(len(r), 8)
        """), [("clock", "self.assertLess(took, 3)"), ("clock", "self.assertTrue(time.time() - t0 < 4)"),
               ("clock", "self.assertGreater(5, took)"), ("clock", "self.assertLess(secs, 7)")])

    def test_an_upper_bound_on_a_logged_time(self):
        self.assertEqual(self.found("""
            import re
            class T:
                def test_a(self):
                    m = re.search(r"wait_ms=(\\d+) bytes=(\\d+)", out)
                    self.assertLess(int(m.group(1)), 300)
                    self.assertLess(int(m.group(2)), 300)
                    self.assertLess(int(self.field(z, "label_ms")), 60)
                    waits = [int(w) for w in re.findall(r"release wait_us=(\\d+)", out)]
                    self.assertLess(waits[0], 50000)
                    k = re.findall(r"max_ms=(\\d+) keys=(\\d+)", out)
                    self.assertLess(int(k[-1][0]), 400)
                    self.assertLess(int(k[-1][1]), 400)
                    t = [int(l.split()[0]) for l in out.splitlines() if "x" in l]
                    self.assertLess(t[1] - t[0], 100)
                    self.assertLess(t[0], t[1])
                    sizes = [int(l.split()[0]) for l in fh.read().splitlines()]
                    self.assertLess(sizes[0], 100)
                    self.assertLess(int(self.field(z, "end_ms")), 5000)  # bound: not the 5 s job it must not wait for
        """), [("log-time", "self.assertLess(int(m.group(1)), 300)"),
               ("log-time", 'self.assertLess(int(self.field(z, "label_ms")), 60)'),
               ("log-time", "self.assertLess(waits[0], 50000)"), ("log-time", "self.assertLess(int(k[-1][0]), 400)"),
               ("log-time", "self.assertLess(t[1] - t[0], 100)")])

    def test_a_timing_jobs_tests_are_not_checked(self):
        code = """
            import time
            class Fast:
                def test_a(self):
                    time.sleep(0.5)
            class Slow:
                def test_b(self):
                    time.sleep(0.5)
                def test_c(self):
                    time.sleep(0.5)
        """
        suites = {"jobs": [{"name": "x", "argv": ["python3", "-I", "tests/test_x.py"]},
                           {"name": "x_timing", "alone": True, "argv": ["python3", "-I", "tests/test_x.py", "Slow.test_b"]}]}
        self.assertEqual(len(self.found(code, suites)), 2)
        suites["jobs"][1]["argv"][-1] = "Slow"
        self.assertEqual(len(self.found(code, suites)), 1)

    def test_a_comment_just_above_says_why(self):
        self.assertEqual(self.found("""
            import time
            class T:
                def test_a(self):
                    # window: a second mount would come in this time, and a
                    # busy host only shortens it
                    time.sleep(0.5)
                    # a plain comment
                    time.sleep(0.5)
        """), [("sleep", "time.sleep(0.5)")])


if __name__ == "__main__":
    unittest.main(verbosity=1)
