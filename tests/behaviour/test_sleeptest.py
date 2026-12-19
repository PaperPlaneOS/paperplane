#!/usr/bin/env python3
"""sleeptest's steps on the host (system/lib/paperplane/sleeptest, sourced alone with SLEEPTEST_SOURCE_ONLY=1) under a
scratch PAPERPLANE_ROOT: the uptime of each boot's first sleep, the RTC it arms, the sleep itself (the alarm, then mem
written to the power state file) and the regulators' states; and its call in boot.sh, which only an image with the
sleep test carries (image/common.py add_sleep_test_hooks).

Run with: python3 -I tests/behaviour/test_sleeptest.py

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIB = os.path.join(ROOT, "system", "lib", "paperplane")
sys.path.insert(0, ROOT)
from image import common  # noqa: E402  (add_sleep_test_hooks, root_skip)


class SleepTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="pp-sleeptest-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.write("proc/uptime", "100.25 50.00\n")
        self.write("proc/cmdline", "root=/dev/mmcblk0p2 pp_testlog=1\n")
        os.makedirs(os.path.join(self.root, "run/paperplane"))

    def write(self, rel: str, text: str) -> None:
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def read(self, rel: str) -> str:
        with open(os.path.join(self.root, rel)) as fh:
            return fh.read()

    def sh(self, script: str) -> str:
        env = {"PATH": "/usr/bin:/bin", "PAPERPLANE_ROOT": self.root, "PAPERPLANE_LIB": LIB,
               "SLEEPTEST_SOURCE_ONLY": "1"}
        p = subprocess.run(["sh", "-c", '. "$PAPERPLANE_LIB/sleeptest"; ' + script], env=env, capture_output=True,
                           text=True, check=True)
        return p.stdout

    def test_each_boot_takes_the_next_uptime(self):
        out = self.sh('for n in 0 1 2 3 4 5 14; do planned_at $n; printf "%s " "$AT"; done')
        self.assertEqual(out.split(), ["30600", "30900", "31200", "31500", "31800", "30600", "31800"])

    def test_the_rtc_that_can_wake(self):
        self.assertEqual(self.sh('find_rtc; printf "[%s]" "$RTC"'), "[]")
        self.write("sys/class/rtc/rtc0/wakealarm", "")
        self.assertEqual(self.sh('find_rtc; printf "[%s]" "$RTC"'), "[rtc0]")
        self.write("sys/class/rtc/rtc1/wakealarm", "")
        self.assertEqual(self.sh('find_rtc; printf "[%s]" "$RTC"'), "[rtc1]")

    def test_a_sleep_arms_the_alarm_then_writes_mem(self):
        self.write("sys/class/rtc/rtc1/wakealarm", "")
        self.write("sys/power/state", "")
        out = self.sh('find_rtc; sleep_once 30600; printf "%s" "$SLEPT"')
        self.assertEqual(out, "100.25 100.25 rc=0")
        self.assertEqual(self.read("sys/class/rtc/rtc1/wakealarm"), "+5\n")
        self.assertEqual(self.read("sys/power/state"), "mem\n")
        self.assertIn("sleep at 30600: 100.25 100.25 rc=0", self.read("run/paperplane/sleeptest.log"))

    def test_a_refused_sleep_is_reported(self):
        out = self.sh('find_rtc; sleep_once 30600; printf "%s" "$SLEPT"')
        self.assertNotEqual(out.rsplit("rc=", 1)[1], "0")

    def test_regulator_states(self):
        self.write("sys/class/regulator/regulator.1/name", "aldo3\n")
        self.write("sys/class/regulator/regulator.1/state", "disabled\n")
        self.write("sys/class/regulator/regulator.2/name", "vcc-dram\n")
        self.write("sys/class/regulator/regulator.2/state", "enabled\n")
        self.write("sys/class/regulator/regulator.3/name", "fixed\n")
        self.assertEqual(self.sh('regulators; printf "%s" "$REGS"'), "aldo3=disabled vcc-dram=enabled")


class SleepTestHook(unittest.TestCase):
    def test_a_sleep_test_image_starts_sleeptest_from_the_services_timer(self):
        stage = self.enterContext(tempfile.TemporaryDirectory())
        lib = os.path.join(stage, "lib", "paperplane")
        os.makedirs(lib)
        shutil.copy(os.path.join(LIB, "boot.sh"), lib)
        with self.assertRaisesRegex(common.BuildError, "the sleep test needs /lib/paperplane/sleeptest"):
            common.add_sleep_test_hooks(stage)
        shutil.copy(os.path.join(LIB, "sleeptest"), lib)
        self.assertEqual(common.add_sleep_test_hooks(stage), ["/lib/paperplane/boot.sh"])
        with open(os.path.join(lib, "boot.sh")) as fh:
            text = fh.read()
        line = '    "$LIB/sleeptest" boot &\n'
        self.assertEqual(text.count(line), 1)
        self.assertLess(text.index("    reboot_test_early\n"), text.index(line))
        self.assertEqual(subprocess.run(["sh", "-n"], input=text, text=True).returncode, 0)
        with open(os.path.join(LIB, "boot.sh")) as fh:
            self.assertNotIn("sleeptest", fh.read(), "a plain image carries no sleep test call")
        self.assertIn("lib/paperplane/sleeptest", common.root_skip({"text_menu": False, "reboot_test": False}))


if __name__ == "__main__":
    unittest.main()
