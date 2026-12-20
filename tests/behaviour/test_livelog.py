#!/usr/bin/env python3
"""livelog.sh on the host (system/lib/paperplane/livelog.sh, sourced with LIVELOG_SOURCE_ONLY=1) under a scratch
PAPERPLANE_ROOT: one pass's lines from stand-in /proc and /sys files, and that it starts only on a test boot with
pp_livelog=1, which only a diagnostic kit sets.

Run with: python3 -I tests/behaviour/test_livelog.py

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIB = os.path.join(ROOT, "system", "lib", "paperplane")

INTERRUPTS = """           CPU0       CPU1       CPU2       CPU3
 11:        100         20          0          0     GICv2  30 Level     arch_timer
 49:        600          0          0          0     GICv2 127 Level     6511000.lcd-controller
 50:          7          0          0          0     GICv2  67 Level     4020000.mmc
 81:          2          1          0          0  axp20x_irq_chip 22 Edge      PEK_DBF
 82:          2          0          0          0  axp20x_irq_chip 23 Edge      PEK_DBR
 90:          5          0          0          0  sunxi_pio_edge  32 Edge      Key A
"""


class LiveLog(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="pp-livelog-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.write("proc/uptime", "31.50 50.00\n")
        self.write("proc/loadavg", "0.52 0.30 0.10 1/90 400\n")
        self.write("proc/interrupts", INTERRUPTS)
        self.write("proc/cmdline", "root=/dev/mmcblk0p2 pp_testlog=1 pp_livelog=1\n")
        self.write("run/paperplane/frontend.pid", "300\n")
        self.write("proc/300/stat", "300 (pp-menu) S 1 300 300 0\n")
        self.write("proc/300/wchan", "do_epoll_wait\n")
        self.write("proc/300/task/300/stat", "300 (pp-menu) S 1 300 300 0\n")
        self.write("proc/300/task/301/stat", "301 (pp menu io) D 1 300 300 0\n")
        self.write("proc/301/wchan", "mmc_wait_for_req\n")
        self.write("sys/class/regulator/regulator.1/name", "vcc-wifi\n")
        self.write("sys/class/regulator/regulator.1/state", "enabled\n")
        self.write("sys/class/drm/card0-DPI-1/status", "connected\n")
        self.write("sys/class/drm/card0-DPI-1/enabled", "enabled\n")
        self.write("sys/class/drm/card0-DPI-1/dpms", "On\n")
        os.makedirs(os.path.join(self.root, "mnt/games/PaperPlane/logs"))

    def write(self, rel: str, text: str) -> None:
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def sh(self, script: str, source_only=True) -> str:
        env = {"PATH": "/usr/bin:/bin", "PAPERPLANE_PATH": "/usr/bin:/bin", "PAPERPLANE_ROOT": self.root,
               "PAPERPLANE_LIB": LIB}
        if source_only:
            env["LIVELOG_SOURCE_ONLY"] = "1"
        p = subprocess.run(["sh", "-c", '. "$PAPERPLANE_LIB/livelog.sh"; ' + script], env=env, capture_output=True,
                           text=True, check=True)
        return p.stdout

    def test_one_pass(self):
        log = os.path.join(self.root, "live.txt")
        self.sh(f'FILE="{log}"; livelog_pass')
        with open(log) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "T 31.50 load=0.52 menu=S:do_epoll_wait tcon=600 pek=5 keys=5 mmc0=7 "
                                   "D=[301:pp_menu_io:mmc_wait_for_req]")
        self.assertIn("R 31.50 vcc-wifi=enabled", lines)
        self.assertIn("C 31.50 card0-DPI-1=connected,enabled,On", lines)

    def test_a_change_of_state_only_when_it_changes(self):
        log = os.path.join(self.root, "live.txt")
        self.sh(f'FILE="{log}"; livelog_pass; tick=5; livelog_pass; '
                f'echo disabled >"$SYS/class/regulator/regulator.1/state"; tick=10; livelog_pass')
        with open(log) as fh:
            text = fh.read()
        self.assertEqual(text.count("R 31.50 vcc-wifi=enabled"), 1)
        self.assertEqual(text.count("R 31.50 vcc-wifi=disabled"), 1)
        self.assertEqual(text.count("\nT "), 2)

    def test_only_with_the_word_on_a_test_boot(self):
        for cmdline in ("root=/dev/mmcblk0p2 pp_testlog=1\n", "root=/dev/mmcblk0p2 pp_livelog=1\n"):
            self.write("proc/cmdline", cmdline)
            self.sh("", source_only=False)
            self.assertEqual(os.listdir(os.path.join(self.root, "mnt/games/PaperPlane/logs")), [], cmdline)


class OptIn(unittest.TestCase):
    def test_nothing_of_system_starts_it(self):
        """The menu starts livelog.sh, and only with pp_livelog=1 on a test boot; no script of system/ names it."""
        for top, _, files in os.walk(os.path.join(ROOT, "system")):
            for name in files:
                if name == "livelog.sh":
                    continue
                path = os.path.join(top, name)
                with open(path, "rb") as f:
                    self.assertNotIn(b"livelog", f.read(), path)

    def test_only_diagnostic_kits_set_the_word(self):
        """A diagnostic kit is named diag<N>-<device>; no other kit carries the word."""
        kits = os.path.join(ROOT, "tests", "kits")
        for name in sorted(os.listdir(kits)):
            path = os.path.join(kits, name, "kit.json")
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as f:
                words = [a for e in json.load(f).get("entries", []) for a in e.get("args", [])]
            if not re.match(r"diag\d+-", name):
                self.assertFalse([w for w in words if w.startswith("pp_livelog=")], name)

    def test_no_device_boots_with_it(self):
        for top, _, files in os.walk(os.path.join(ROOT, "devices")):
            for name in files:
                if name.endswith(".json"):
                    with open(os.path.join(top, name), encoding="utf-8") as f:
                        self.assertNotIn("pp_livelog", f.read(), os.path.join(top, name))


if __name__ == "__main__":
    unittest.main()
