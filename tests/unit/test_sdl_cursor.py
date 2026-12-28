#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Host tests for SDL2's hidden cursor (packages/sdl2 patch 0010): hiding a cursor that is not on the display is no
error, as on a CRTC with no cursor plane.

Run with: python3 -I tests/unit/test_sdl_cursor.py

Builds KMSDRM_RemoveCursorFromBO, as the patch leaves it, into a small C harness with a stand-in for drmModeSetCursor.
Skipped without a C compiler.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATCH = os.path.join(ROOT, "packages", "sdl2", "patches",
                     "0010-kmsdrm-hiding-a-cursor-that-is-not-shown-is-no-error.patch")
FUNCTION = "static int KMSDRM_RemoveCursorFromBO(SDL_VideoDisplay *display)"

# argv: ON RET: a cursor of SDL's is on the display or not, and what drmModeSetCursor gives. Prints the function's
# result, whether a cursor is on the display after it, the calls of drmModeSetCursor and the SDL error.
HARNESS = r"""
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
typedef enum { SDL_FALSE, SDL_TRUE } SDL_bool;
typedef struct { uint32_t crtc_id; } drmModeCrtc;
typedef struct { drmModeCrtc *crtc; SDL_bool cursor_on; } SDL_DisplayData;
typedef struct { void *driverdata; } SDL_VideoDisplay;
typedef struct { void *driverdata; } SDL_VideoDevice;
typedef struct { int drm_fd; } SDL_VideoData;
static SDL_VideoData viddata = { 3 };
static SDL_VideoDevice device = { &viddata };
static const char *error = "";
static int calls, gives;
static SDL_VideoDevice *SDL_GetVideoDevice(void) { return &device; }
static int SDL_SetError(const char *text) { error = text; return -1; }
static int KMSDRM_drmModeSetCursor(int fd, uint32_t crtc, uint32_t bo, uint32_t w, uint32_t h)
{
    calls += fd == 3 && crtc == 51 && !bo && !w && !h;
    return gives;
}
%s
int main(int argc, char **argv)
{
    drmModeCrtc crtc = { 51 };
    SDL_DisplayData data = { &crtc, SDL_FALSE };
    SDL_VideoDisplay display = { &data };
    int ret;
    if (argc != 3)
        return 2;
    data.cursor_on = atoi(argv[1]) ? SDL_TRUE : SDL_FALSE;
    gives = atoi(argv[2]);
    ret = KMSDRM_RemoveCursorFromBO(&display);
    printf("%%d %%d %%d %%s\n", ret, data.cursor_on, calls, error);
    return 0;
}
"""


def patched_function():
    """The function as the patch leaves it: the hunk's context and added lines, from its first line to its last."""
    with open(PATCH) as fh:
        lines = [line[1:] for line in fh.read().split("\n") if line[:1] in (" ", "+") and not line.startswith("+++")]
    start = lines.index(FUNCTION)
    return "\n".join(lines[start:lines.index("}", start) + 1])


class HideCursor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not cc:
            raise unittest.SkipTest("no C compiler")
        cls.dir = tempfile.mkdtemp(prefix="pp-sdl-cursor-test-")
        cls.addClassCleanup(shutil.rmtree, cls.dir, ignore_errors=True)
        source = os.path.join(cls.dir, "harness.c")
        with open(source, "w") as fh:
            fh.write(HARNESS % patched_function())
        cls.harness = os.path.join(cls.dir, "harness")
        subprocess.run([cc, "-std=c99", "-Wall", "-Wextra", "-Werror", "-o", cls.harness, source], check=True)

    def hide(self, on, gives):
        """(result, a cursor is on the display after it, calls, SDL error)"""
        p = subprocess.run([self.harness, str(int(on)), str(gives)], capture_output=True, text=True, check=True)
        ret, on, calls, error = p.stdout.rstrip("\n").split(" ", 3)
        return int(ret), on == "1", int(calls), error

    def test_no_cursor_on_the_display(self):
        """Nothing to hide: no error, whatever the kernel says (no cursor plane: ENXIO; not DRM master yet: EACCES),
        and the call is still made, for a cursor another program left."""
        for gives in (0, -6, -13):
            with self.subTest(gives=gives):
                self.assertEqual(self.hide(False, gives), (0, False, 1, ""))

    def test_a_cursor_on_the_display(self):
        """Hidden when the call works; an error, and still there, when it fails."""
        self.assertEqual(self.hide(True, 0), (0, False, 1, ""))
        ret, on, calls, error = self.hide(True, -13)
        self.assertEqual((ret, on, calls), (-1, True, 1))
        self.assertIn("Could not hide current cursor", error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
