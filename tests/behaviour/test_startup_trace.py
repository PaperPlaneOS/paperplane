#!/usr/bin/env python3
"""The start-up path under the real interpreters, in Docker: tools/trace_startup.py.

Run with: python3 -I tests/behaviour/test_startup_trace.py   (about 15 s with Docker; skipped without it)

Host shells cannot show a missing applet or a wrong interpreter, so tools/trace_startup.py boots each device's staged
root in an arm64 container and checks every exec and command before the first frame against busybox-boot's applet
table. Skipped without Docker, the container image (tools/build_busybox_h700.sh) or the pinned busybox-boot binary.
"""

import importlib.util
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


trace = load("trace_startup", "tools/trace_startup.py")


class Static(unittest.TestCase):
    def test_the_rg_sp_table_is_the_builders(self):
        """The applets the trace allows on the RG SP are the pinned list the builder checks in the binary."""
        pin = trace.games_lib.load_busybox_boot_pin(trace.h700.load_pins(), trace.h700.MANIFEST, trace.ROOT)
        self.assertEqual(pin["applets"], ["ash", "busybox", "insmod", "mkdir", "mkfifo", "mount", "rm", "setsid",
                                          "sh", "sleep", "stty"])

    def test_builtins_from_help(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "h.txt"), "w") as fh:
                fh.write("Built-in commands:\n------------------\n\t. : [ [[ alias wait ash mkdir mount\n")
            self.assertEqual(trace.builtins_of(tmp, "h.txt"), {".", ":", "[", "[[", "alias", "wait"})

    def test_classify(self):
        got = trace.classify(["/bin/busybox-boot mount -t proc proc /proc", "mkdir -p /run/paperplane",
                              "LINE=x", "read -r LINE", "note hello", "/lib/paperplane/boot.sh"],
                             {"read"}, {"note"})
        self.assertEqual(got, [("applet", "mount"), ("applet", "mkdir"), ("builtin", "read"),
                               ("function", "note"), ("script", "/lib/paperplane/boot.sh")])


class InDocker(unittest.TestCase):
    def test_both_devices_plain_and_test(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = trace.main([])
        if rc == 2:
            self.skipTest(out.getvalue().strip())
        self.assertEqual(rc, 0, out.getvalue())
        self.assertTrue(out.getvalue().rstrip().endswith("OK"), out.getvalue()[-3000:])


if __name__ == "__main__":
    unittest.main()
