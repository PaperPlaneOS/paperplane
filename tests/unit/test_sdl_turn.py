#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Host tests for SDL's quarter turn at the swap (packages/sdl2 patch 0009, packages/ppsspp-standalone patch 0002,
which carry the same SDL_kmsdrmturn.h).

Run with: python3 -I tests/unit/test_sdl_turn.py

Builds SDL_kmsdrmturn.h from the patches into a small C harness, rasterises the turned draw with GL's rules and checks
every pixel of the panel's memory against the panel geometry, for both angles and with SDL_KMSDRM_SCALE_FROM. Also the
modes a turned display offers and the cursor's turned image and place. Skipped without a C compiler.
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
PATCHES = (
    os.path.join(ROOT, "packages", "sdl2", "patches", "0009-kmsdrm-quarter-turned-panel-turned-at-the-swap.patch"),
    os.path.join(ROOT, "packages", "ppsspp-standalone", "patches", "0002-sdl3-kmsdrm-turned-panels-turned-at-the-swap.patch"),
)
HEADER = "src/video/kmsdrm/SDL_kmsdrmturn.h"

# argv: turn NAME W H                     prints KMSDRM_TurnFor(W, H, NAME) ("-" for NULL)
#       raster TURN W H X Y RW RH PW PH   the W x H screen's rectangle X, Y, RW x RH (y down) showing a PW x PH
#                                         picture, drawn turned onto the H x W panel as SDL does: for each memory
#                                         pixel (row 0 first) the picture's pixel it shows (two little-endian uint16,
#                                         65535 65535 for none); on stderr the smallest distance of a sample from a
#                                         texel's edge, in texels.
#       offered TURN W H                  KMSDRM_TurnModeOffered (1 or 0)
#       point TURN W H X Y                KMSDRM_TurnPoint
#       place TURN W H w h HX HY X Y      KMSDRM_TurnCursorPlace
#       pixel TURN w h I J                KMSDRM_TurnImagePixel
HARNESS = r"""
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "SDL_kmsdrmturn.h"

/* edge function of (a, b) at p: > 0 on the left */
static float edge(const float *a, const float *b, float px, float py)
{
    return (b[0] - a[0]) * (py - a[1]) - (b[1] - a[1]) * (px - a[0]);
}

int main(int argc, char **argv)
{
    if (argc == 5 && !strcmp(argv[1], "turn")) {
        const char *name = strcmp(argv[2], "-") ? argv[2] : NULL;
        printf("%d\n", KMSDRM_TurnFor(atoi(argv[3]), atoi(argv[4]), name));
        return 0;
    }
    if (argc == 5 && !strcmp(argv[1], "offered")) {
        printf("%d\n", KMSDRM_TurnModeOffered(atoi(argv[2]), atoi(argv[3]), atoi(argv[4])) ? 1 : 0);
        return 0;
    }
    if (argc == 7 && !strcmp(argv[1], "point")) {
        int x = atoi(argv[5]), y = atoi(argv[6]);
        KMSDRM_TurnPoint(atoi(argv[2]), atoi(argv[3]), atoi(argv[4]), &x, &y);
        printf("%d %d\n", x, y);
        return 0;
    }
    if (argc == 11 && !strcmp(argv[1], "place")) {
        int x = atoi(argv[9]), y = atoi(argv[10]);
        KMSDRM_TurnCursorPlace(atoi(argv[2]), atoi(argv[3]), atoi(argv[4]), atoi(argv[5]), atoi(argv[6]),
                               atoi(argv[7]), atoi(argv[8]), &x, &y);
        printf("%d %d\n", x, y);
        return 0;
    }
    if (argc == 7 && !strcmp(argv[1], "pixel")) {
        int xm, ym;
        KMSDRM_TurnImagePixel(atoi(argv[2]), atoi(argv[3]), atoi(argv[4]), atoi(argv[5]), atoi(argv[6]), &xm, &ym);
        printf("%d %d\n", xm, ym);
        return 0;
    }
    if (argc == 11 && !strcmp(argv[1], "raster")) {
        int turn = atoi(argv[2]), W = atoi(argv[3]), H = atoi(argv[4]);
        int X = atoi(argv[5]), Y = atoi(argv[6]), RW = atoi(argv[7]), RH = atoi(argv[8]);
        int PW = atoi(argv[9]), PH = atoi(argv[10]);
        int wm = H, hm = W, view[4], xw, yw, k, t;
        float a[2], b[2], win[4][4], margin = 1.0f;
        /* the quad's corners in clip space, as a triangle strip: (0, 1, 2), (2, 1, 3) */
        static const float quad[4][2] = { { -1.0f, -1.0f }, { 1.0f, -1.0f }, { -1.0f, 1.0f }, { 1.0f, 1.0f } };
        static const int tri[2][3] = { { 0, 1, 2 }, { 2, 1, 3 } };
        uint16_t *out = malloc((size_t)wm * hm * 2 * sizeof(uint16_t));
        memset(out, 0xff, (size_t)wm * hm * 2 * sizeof(uint16_t));
        KMSDRM_TurnViewport(turn, W, H, X, Y, RW, RH, view);
        KMSDRM_TurnAxes(turn, a, b);
        for (k = 0; k < 4; k++) {
            const float *p = quad[k];
            /* the vertex shader: t = 0.5 + 0.5 * (a . p, b . p); the viewport transform */
            win[k][0] = (float)view[0] + (p[0] + 1.0f) * 0.5f * (float)view[2];
            win[k][1] = (float)view[1] + (p[1] + 1.0f) * 0.5f * (float)view[3];
            win[k][2] = 0.5f + 0.5f * (a[0] * p[0] + a[1] * p[1]);
            win[k][3] = 0.5f + 0.5f * (b[0] * p[0] + b[1] * p[1]);
        }
        for (yw = 0; yw < hm; yw++)
            for (xw = 0; xw < wm; xw++) {
                float px = (float)xw + 0.5f, py = (float)yw + 0.5f;
                int done = 0;
                for (t = 0; t < 2 && !done; t++) {
                    const float *A = win[tri[t][0]], *B = win[tri[t][1]], *C = win[tri[t][2]];
                    float area = edge(A, B, C[0], C[1]);
                    float la = edge(B, C, px, py) / area, lb = edge(C, A, px, py) / area, lc = edge(A, B, px, py) / area;
                    float s, tc, us, vt, fs, ft;
                    long i, j;
                    if (la < 0.0f || lb < 0.0f || lc < 0.0f)
                        continue;
                    s = la * A[2] + lb * B[2] + lc * C[2];
                    tc = la * A[3] + lb * B[3] + lc * C[3];
                    /* nearest: texel floor(s * PW), floor(t * PH); texel row 0 is the picture's top row */
                    us = s * (float)PW;
                    vt = tc * (float)PH;
                    i = (long)floorf(us);
                    j = (long)floorf(vt);
                    fs = fabsf(us - floorf(us) - 0.5f);
                    ft = fabsf(vt - floorf(vt) - 0.5f);
                    if (0.5f - fs < margin)
                        margin = 0.5f - fs;
                    if (0.5f - ft < margin)
                        margin = 0.5f - ft;
                    if (i < 0) i = 0;
                    if (i >= PW) i = PW - 1;
                    if (j < 0) j = 0;
                    if (j >= PH) j = PH - 1;
                    /* window row yw is memory row hm-1-yw */
                    out[((size_t)(hm - 1 - yw) * wm + xw) * 2 + 0] = (uint16_t)i;
                    out[((size_t)(hm - 1 - yw) * wm + xw) * 2 + 1] = (uint16_t)j;
                    done = 1;
                }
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


def header_from_patch(path):
    """SDL_kmsdrmturn.h as the patch creates it: the added lines of its new-file part."""
    with open(path) as fh:
        lines = fh.read().split("\n")
    start = lines.index("+++ b/" + HEADER)
    assert lines[start - 1] == "--- /dev/null", "SDL_kmsdrmturn.h is a new file in the patch"
    assert lines[start + 1].startswith("@@ -0,0 "), lines[start + 1]
    body = []
    for line in lines[start + 2:]:
        if not line.startswith("+"):
            break
        body.append(line[1:] + "\n")
    return "".join(body)


def expected(turn, xm, ym, w, h):
    """The screen's pixel memory (xm, ym) shows on a W x H screen turned by turn."""
    return (w - 1 - ym, xm) if turn == 270 else (ym, h - 1 - xm)


class SameHeader(unittest.TestCase):
    def test_sdl2_and_sdl3_carry_the_same_geometry(self):
        """One geometry for ports (SDL2) and standalone PPSSPP (SDL3)."""
        self.assertEqual(header_from_patch(PATCHES[0]), header_from_patch(PATCHES[1]))


@unittest.skipUnless(compiler(), "no C compiler")
class Turn(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-sdl-turn-test-")
        for name, text in (("SDL_kmsdrmturn.h", header_from_patch(PATCHES[0])), ("harness.c", HARNESS)):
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
        return [int(v) for v in p.stdout.split()]

    def raster(self, turn, w, h, rect, picture):
        """For each memory pixel (row 0 first, H x W) the picture pixel it shows or None; the smallest margin."""
        args = [self.harness, "raster", turn, w, h, *rect, *picture]
        p = subprocess.run([str(a) for a in args], capture_output=True, check=True)
        shown = array.array("H")
        shown.frombytes(p.stdout)
        if sys.byteorder != "little":
            shown.byteswap()
        self.assertEqual(len(shown), w * h * 2)
        return shown, float(p.stderr.decode().strip())

    def check_screen(self, turn, w, h, rect, picture, want, exact=True):
        """Every memory pixel against want(X, Y): the picture pixel the screen's (X, Y) shows, or None (black)."""
        shown, margin = self.raster(turn, w, h, rect, picture)
        wm, hm = h, w
        wrong = []
        for ym in range(hm):
            for xm in range(wm):
                k = (ym * wm + xm) * 2
                got = None if shown[k] == 0xFFFF else (shown[k], shown[k + 1])
                X, Y = expected(turn, xm, ym, w, h)
                if got != want(X, Y) and len(wrong) < 5:
                    wrong.append(((xm, ym), (X, Y), got, want(X, Y)))
        self.assertEqual(wrong, [], f"turn {turn} {w}x{h} {rect} {picture}: (memory, screen, shown, expected)")
        if exact:  # samples at texel centres: nearest sampling is exact
            self.assertGreater(margin, 0.45, f"turn {turn} {w}x{h}")
        return margin

    def test_the_rg28xx_screen_every_pixel(self):
        """640x480 on the 480x640 panel, one texel a pixel: memory (xm, ym) shows the rule's screen pixel."""
        for turn in (270, 90):
            for w, h in ((640, 480), (320, 240), (1280, 720)):
                self.check_screen(turn, w, h, (0, 0, w, h), (w, h), lambda X, Y: (X, Y))

    def test_the_corners_of_the_rg28xx_panel(self):
        """270: the screen's top-left is at the memory's bottom-left, its top-right at the memory's top-left
        (scanned first)."""
        shown, _ = self.raster(270, 640, 480, (0, 0, 640, 480), (640, 480))

        def at(xm, ym):
            k = (ym * 480 + xm) * 2
            return shown[k], shown[k + 1]
        self.assertEqual(at(0, 639), (0, 0))
        self.assertEqual(at(0, 0), (639, 0))
        self.assertEqual(at(479, 0), (639, 479))
        self.assertEqual(at(479, 639), (0, 479))

    def test_a_program_scaled_into_the_turned_screen(self):
        """SDL_KMSDRM_SCALE_FROM on a turned panel: 320x240 doubled, and 640x400 with bars above and below (the
        rectangle KMSDRM_AddDisplay gives), each upright on the turned screen."""
        for turn in (270, 90):
            self.check_screen(turn, 640, 480, (0, 0, 640, 480), (320, 240), lambda X, Y: (X // 2, Y // 2),
                              exact=False)
            self.check_screen(turn, 640, 480, (0, 40, 640, 400), (640, 400),
                              lambda X, Y: (X, Y - 40) if 40 <= Y < 440 else None)
            self.check_screen(turn, 640, 480, (80, 0, 480, 480), (480, 480),
                              lambda X, Y: (X - 80, Y) if 80 <= X < 560 else None)

    def test_angle_from_the_panel_orientation(self):
        self.assertEqual(self.run_harness("turn", "Left Side Up", 480, 640), [270])
        self.assertEqual(self.run_harness("turn", "Right Side Up", 480, 640), [90])
        for name in ("Normal", "Upside Down", "", "left side up", "Left Side Up ", "Left", "Unknown", None):
            self.assertEqual(self.run_harness("turn", "-" if name is None else name, 480, 640), [0], name)

    def test_no_turn_on_a_landscape_or_square_mode(self):
        """Every other PaperPlane device and every HDMI mode is landscape (the CubeXX square): never turned."""
        for w, h in ((640, 480), (720, 480), (1920, 1080), (720, 720), (480, 480)):
            for name in ("Left Side Up", "Right Side Up", "Normal", None):
                self.assertEqual(self.run_harness("turn", "-" if name is None else name, w, h), [0], (name, w, h))

    def test_the_modes_a_turned_display_offers(self):
        """SDL3 lists a turned display's modes sides swapped: only its portrait modes, the ones the turn decided from
        the CRTC's mode applies to; a landscape or square mode of the same connector would be shown unturned. An
        unturned display offers every mode."""
        modes = ((480, 640), (720, 1280), (640, 480), (1920, 1080), (720, 720))
        for w, h in modes:
            self.assertEqual(self.run_harness("offered", 0, w, h), [1], (w, h))
        for turn in (270, 90):
            for w, h in modes:
                self.assertEqual(self.run_harness("offered", turn, w, h), [1 if h > w else 0], (turn, w, h))
                if h > w:
                    self.assertEqual(self.run_harness("turn", "Left Side Up" if turn == 270 else "Right Side Up",
                                                      w, h), [turn], "an offered mode is turned the same way")

    def test_a_screen_point_on_the_panel(self):
        """KMSDRM_TurnPoint is the rule backwards: memory (xm, ym) shows the point it gives."""
        for turn in (270, 90):
            for X, Y in ((0, 0), (639, 0), (0, 479), (639, 479), (123, 45)):
                xm, ym = self.run_harness("point", turn, 640, 480, X, Y)
                self.assertTrue(0 <= xm < 480 and 0 <= ym < 640, (turn, X, Y, xm, ym))
                self.assertEqual(expected(turn, xm, ym, 640, 480), (X, Y))

    def test_the_cursor_turned(self):
        """The cursor's image turned and placed: each of its pixels lands where the turned screen shows it, so the
        hot spot is on the mouse's point."""
        for turn in (270, 90):
            for cw, ch, hx, hy, mx, my in ((16, 24, 0, 0, 100, 50), (11, 19, 5, 3, 0, 0), (32, 32, 31, 31, 639, 479)):
                px, py = self.run_harness("place", turn, 640, 480, cw, ch, hx, hy, mx, my)
                for i, j in ((0, 0), (cw - 1, 0), (0, ch - 1), (cw - 1, ch - 1), (hx, hy), (cw // 2, ch // 3)):
                    ix, iy = self.run_harness("pixel", turn, cw, ch, i, j)
                    self.assertTrue(0 <= ix < ch and 0 <= iy < cw, "the turned image is h x w")
                    # that image pixel is at the screen's (mx - hx + i, my - hy + j)
                    self.assertEqual(expected(turn, px + ix, py + iy, 640, 480), (mx - hx + i, my - hy + j),
                                     (turn, cw, ch, hx, hy, mx, my, i, j))


if __name__ == "__main__":
    unittest.main()
