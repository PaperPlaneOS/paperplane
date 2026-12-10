#!/usr/bin/env python3
"""Host tests for RetroArch's quarter turn at the swap (packages/retroarch patch 0011, pp_turn.h).

Run with: python3 -I tests/unit/test_retroarch_turn.py

Builds pp_turn.h from the patch into a small C harness, rasterises the turn's quad with GL's rules and checks every
pixel of the panel's memory against the panel geometry, for both angles. Skipped without a C compiler.
"""

import array
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATCH = os.path.join(ROOT, "packages", "retroarch", "patches", "0011-turn-picture-quarter-turn-at-swap.patch")
HEADER = "gfx/drivers_context/pp_turn.h"

# argv: angle NAME W H        prints pp_turn_angle(NAME, W, H) ("-" for NULL)
#       size ANGLE W H        prints the logical size
#       raster ANGLE WM HM    rasterises pp_turn_quad(ANGLE) over a WM x HM window onto a texture of the logical
#                             size, as GL does: writes, for each memory pixel (row 0 first), the logical pixel it
#                             shows (X, Y: two little-endian uint16); on stderr the smallest distance of a sample
#                             from a texel's edge, in texels. Exit 4: a pixel no triangle covers.
HARNESS = r"""
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "pp_turn.h"

/* edge function of (a, b) at p: > 0 on the left (counter-clockwise inside) */
static float edge(const float *a, const float *b, float px, float py)
{
   return (b[0] - a[0]) * (py - a[1]) - (b[1] - a[1]) * (px - a[0]);
}

int main(int argc, char **argv)
{
   if (argc == 5 && !strcmp(argv[1], "angle"))
   {
      const char *name = strcmp(argv[2], "-") ? argv[2] : NULL;
      printf("%u\n", pp_turn_angle(name, (unsigned)atoi(argv[3]), (unsigned)atoi(argv[4])));
      return 0;
   }
   if (argc == 5 && !strcmp(argv[1], "size"))
   {
      unsigned w, h;
      pp_turn_size((unsigned)atoi(argv[2]), (unsigned)atoi(argv[3]), (unsigned)atoi(argv[4]), &w, &h);
      printf("%u %u\n", w, h);
      return 0;
   }
   if (argc == 5 && !strcmp(argv[1], "raster"))
   {
      unsigned angle = (unsigned)atoi(argv[2]);
      int wm = atoi(argv[3]), hm = atoi(argv[4]), xw, yw, k;
      unsigned wl, hl;
      float q[16], win[4][4], margin = 1.0f;
      /* a triangle strip: (0, 1, 2), (2, 1, 3) */
      static const int tri[2][3] = { { 0, 1, 2 }, { 2, 1, 3 } };
      uint16_t *out = calloc((size_t)wm * hm * 2, sizeof(uint16_t));
      pp_turn_size(angle, (unsigned)wm, (unsigned)hm, &wl, &hl);
      pp_turn_quad(angle, q);
      /* viewport (0, 0, wm, hm): normalised device coordinates to window coordinates */
      for (k = 0; k < 4; k++)
      {
         win[k][0] = (q[k * 4 + 0] + 1.0f) * 0.5f * (float)wm;
         win[k][1] = (q[k * 4 + 1] + 1.0f) * 0.5f * (float)hm;
         win[k][2] = q[k * 4 + 2];
         win[k][3] = q[k * 4 + 3];
      }
      for (yw = 0; yw < hm; yw++)
         for (xw = 0; xw < wm; xw++)
         {
            float px = (float)xw + 0.5f, py = (float)yw + 0.5f;
            int t, done = 0;
            for (t = 0; t < 2 && !done; t++)
            {
               const float *a = win[tri[t][0]], *b = win[tri[t][1]], *c = win[tri[t][2]];
               float area = edge(a, b, c[0], c[1]);
               float la = edge(b, c, px, py) / area, lb = edge(c, a, px, py) / area, lc = edge(a, b, px, py) / area;
               float s, tc, us, vt, fs, ft;
               long i, j;
               int xm, ym;
               if (la < 0.0f || lb < 0.0f || lc < 0.0f)
                  continue;
               s  = la * a[2] + lb * b[2] + lc * c[2];
               tc = la * a[3] + lb * b[3] + lc * c[3];
               /* nearest: texel floor(s * width), floor(t * height), clamped to the edge */
               us = s * (float)wl;
               vt = tc * (float)hl;
               i  = (long)floorf(us);
               j  = (long)floorf(vt);
               fs = fabsf(us - floorf(us) - 0.5f);
               ft = fabsf(vt - floorf(vt) - 0.5f);
               if (0.5f - fs < margin)
                  margin = 0.5f - fs;
               if (0.5f - ft < margin)
                  margin = 0.5f - ft;
               if (i < 0) i = 0;
               if (i >= (long)wl) i = (long)wl - 1;
               if (j < 0) j = 0;
               if (j >= (long)hl) j = (long)hl - 1;
               /* window row yw is memory row hm-1-yw; texel row j holds logical row hl-1-j */
               xm = xw;
               ym = hm - 1 - yw;
               out[((size_t)ym * wm + xm) * 2 + 0] = (uint16_t)i;
               out[((size_t)ym * wm + xm) * 2 + 1] = (uint16_t)(hl - 1 - j);
               done = 1;
            }
            if (!done)
               return 4;
         }
      fwrite(out, sizeof(uint16_t), (size_t)wm * hm * 2, stdout);
      fprintf(stderr, "%f\n", margin);
      free(out);
      return 0;
   }
   return 2;
}
"""


def compiler():
    for name in ("cc", "gcc", "clang"):
        found = shutil.which(name)
        if found:
            return found
    return None


def header_from_patch():
    """pp_turn.h as the patch creates it: the added lines of its new-file part."""
    with open(PATCH) as fh:
        lines = fh.read().split("\n")
    start = lines.index("+++ b/" + HEADER)
    assert lines[start - 1] == "--- /dev/null", "pp_turn.h is a new file in the patch"
    assert lines[start + 1].startswith("@@ -0,0 "), lines[start + 1]
    body = []
    for line in lines[start + 2:]:
        if not line.startswith("+"):
            break
        body.append(line[1:] + "\n")
    return "".join(body)


@unittest.skipUnless(compiler(), "no C compiler")
class Turn(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-turn-test-")
        for name, text in (("pp_turn.h", header_from_patch()), ("harness.c", HARNESS)):
            with open(os.path.join(cls.tmp, name), "w") as fh:
                fh.write(text)
        cls.harness = os.path.join(cls.tmp, "harness")
        subprocess.run([compiler(), "-std=c99", "-Wall", "-Wextra", "-Werror", "-O2", "-o", cls.harness,
                        os.path.join(cls.tmp, "harness.c"), "-lm"], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_harness(self, *args):
        p = subprocess.run([self.harness] + [str(a) for a in args], capture_output=True, text=True, check=True)
        return p.stdout.split()

    def angle(self, name, w, h):
        return int(self.run_harness("angle", "-" if name is None else name, w, h)[0])

    def raster(self, angle, wm, hm):
        """The logical pixel each memory pixel shows, row 0 first, and the smallest sample margin (texels)."""
        p = subprocess.run([self.harness, "raster", str(angle), str(wm), str(hm)], capture_output=True, check=True)
        shown = array.array("H")
        shown.frombytes(p.stdout)
        if sys.byteorder != "little":
            shown.byteswap()
        self.assertEqual(len(shown), wm * hm * 2)
        return shown, float(p.stderr.decode().strip())

    def check_every_pixel(self, angle, wm, hm, expected):
        shown, margin = self.raster(angle, wm, hm)
        wl, hl = hm, wm
        wrong = []
        seen = set()
        for ym in range(hm):
            for xm in range(wm):
                k = (ym * wm + xm) * 2
                got = (shown[k], shown[k + 1])
                seen.add(got)
                if got != expected(xm, ym, wl, hl) and len(wrong) < 5:
                    wrong.append(((xm, ym), got, expected(xm, ym, wl, hl)))
        self.assertEqual(wrong, [], f"angle {angle} {wm}x{hm}: (memory pixel, shown, expected)")
        self.assertEqual(len(seen), wl * hl, "every logical pixel shown exactly once")
        # Each sample lands near a texel centre (0.5 = exactly), far from any edge: nearest sampling is exact.
        self.assertGreater(margin, 0.45, f"angle {angle} {wm}x{hm}")

    def test_270_left_side_up_every_pixel(self):
        """The RG28XX: memory (xm, ym) shows logical (Wl-1-ym, xm)."""
        for wm, hm in ((480, 640), (240, 320), (720, 1280)):
            self.check_every_pixel(270, wm, hm, lambda xm, ym, wl, hl: (wl - 1 - ym, xm))

    def test_90_right_side_up_every_pixel(self):
        """Memory (xm, ym) shows logical (ym, Hl-1-xm)."""
        for wm, hm in ((480, 640), (240, 320), (720, 1280)):
            self.check_every_pixel(90, wm, hm, lambda xm, ym, wl, hl: (ym, hl - 1 - xm))

    def test_the_corners_of_the_rg28xx_panel(self):
        """270 on 480x640: the logical top-left (0, 0) is at the memory's bottom-left, its top-right (639, 0) at the
        memory's top-left (scanned first)."""
        shown, _ = self.raster(270, 480, 640)

        def at(xm, ym):
            k = (ym * 480 + xm) * 2
            return shown[k], shown[k + 1]
        self.assertEqual(at(0, 639), (0, 0))
        self.assertEqual(at(0, 0), (639, 0))
        self.assertEqual(at(479, 0), (639, 479))
        self.assertEqual(at(479, 639), (0, 479))

    def test_angle_from_the_panel_orientation(self):
        self.assertEqual(self.angle("Left Side Up", 480, 640), 270)
        self.assertEqual(self.angle("Right Side Up", 480, 640), 90)
        for name in ("Normal", "Upside Down", "", "left side up", "Left Side Up ", "Unknown", None):
            self.assertEqual(self.angle(name, 480, 640), 0, name)

    def test_no_turn_on_a_landscape_or_square_mode(self):
        """Every other PaperPlane device and every HDMI mode is landscape: never turned, whatever the property."""
        for w, h in ((640, 480), (1920, 1080), (720, 720), (480, 480)):
            for name in ("Left Side Up", "Right Side Up", "Normal", None):
                self.assertEqual(self.angle(name, w, h), 0, (name, w, h))

    def test_logical_size(self):
        """The size the context reports: the mode's swapped with a turn, as it is without one."""
        self.assertEqual(self.run_harness("size", 270, 480, 640), ["640", "480"])
        self.assertEqual(self.run_harness("size", 90, 480, 640), ["640", "480"])
        for angle in (0, 180):
            self.assertEqual(self.run_harness("size", angle, 480, 640), ["480", "640"])
            self.assertEqual(self.run_harness("size", angle, 640, 480), ["640", "480"])


if __name__ == "__main__":
    unittest.main()
