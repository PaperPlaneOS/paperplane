#!/usr/bin/env python3
"""Host tests for the analog stick shaping both joypad drivers use (pp-stick.h, packages/linux patch 0004).

Run with: python3 -I tests/unit/test_sticks.py

Takes pp-stick.h out of its patch, builds a small harness around it with the host's C compiler (the kernel helpers it
needs given by a host shim), and feeds it polls: output 0 at rest with noise and a centre read with an error; full
output at the learnt range on each side, a range that never narrows and never passes the ADC's end; one stray reading,
or two or three in a row, never widening the range; a slight off-axis push reaching the side axis (also after the input
core's fuzz); the round clamp keeping the direction at the rim; an output that rises from 0 at the deadzone's edge; a
centre that follows the stick at rest but not a stick held off or pushed slowly. Then the device trees: one set of
stick values per driver, none of the properties the drivers no longer read. Skipped without a C compiler.

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATCH = os.path.join(ROOT, "packages", "linux", "patches", "0004-input-joystick-shared-analog-stick-shaping.patch")
FULL = 1800
SUSTAIN = 4      # PP_STICK_SUSTAIN
MARGIN = 3       # PP_STICK_MARGIN

# The H700's values: GPADC 12 bits x scale 2, and the device trees' stick-range and stick-deadzone.
H700 = {"full": FULL, "range": 2766, "deadzone": 45, "adc_max": 4095 * 2}
# The R36S's: SARADC in mV (1800 mV) x scale 2.
R36S = {"full": FULL, "range": 1150, "deadzone": 45, "adc_max": 1800 * 2}

SHIM = r"""
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
typedef int64_t s64;
typedef uint64_t u64;
typedef uint32_t u32;
#define min(a, b) ((a) < (b) ? (a) : (b))
#define max(a, b) ((a) > (b) ? (a) : (b))
static inline u32 int_sqrt64(u64 x)
{
	u64 r = 0, b = 1ULL << 62;

	while (b > x)
		b >>= 2;
	while (b) {
		if (x >= r + b) {
			x -= r + b;
			r = (r >> 1) + b;
		} else {
			r >>= 1;
		}
		b >>= 2;
	}
	return (u32)r;
}
static inline s64 div64_s64(s64 a, s64 b) { return a / b; }
"""

# argv: full range deadzone adc_max [max_step]. stdin: "S cx cy" (a centre at open) or "P x y" (a poll).
# Each poll prints: out_x out_y centre_x centre_y range_x- range_x+ range_y- range_y+ reach_x- reach_x+, then the
# outputs after pp_glitch_filter() with max_step (as the RK3326 driver applies it; the outputs again when 0).
# Exit 3: pp_stick_cfg_valid() refused the values.
HARNESS = r"""
#include <stdio.h>
#include "shim.h"
#include "pp-stick.h"

int main(int argc, char **argv)
{
	struct pp_stick_cfg c;
	struct pp_stick s;
	struct pp_glitch gx = { 0 }, gy = { 0 };
	char op;
	int a, b, ox, oy, step = 0;

	if (argc != 5 && argc != 6)
		return 2;
	if (argc == 6)
		step = atoi(argv[5]);
	c.full = atoi(argv[1]);
	c.range = atoi(argv[2]);
	c.deadzone = atoi(argv[3]);
	c.adc_max = atoi(argv[4]);
	if (!pp_stick_cfg_valid(&c))
		return 3;
	pp_stick_init(&s, &c);
	while (scanf(" %c %d %d", &op, &a, &b) == 3) {
		if (op == 'S') {
			pp_stick_centre_at(&s, a, b);
			continue;
		}
		pp_stick_update(&s, &c, a, b, &ox, &oy);
		printf("%d %d %d %d %d %d %d %d %d %d %d %d\n", ox, oy, pp_stick_centre(&s.x), pp_stick_centre(&s.y),
		       s.x.range[0], s.x.range[1], s.y.range[0], s.y.range[1], s.x.reach[0], s.x.reach[1],
		       step ? pp_glitch_filter(&gx, ox, step) : ox, step ? pp_glitch_filter(&gy, oy, step) : oy);
	}
	return 0;
}
"""


def compiler():
    for name in ("cc", "gcc", "clang"):
        found = shutil.which(name)
        if found:
            return found
    return None


def header_from_patch():
    """pp-stick.h as the patch creates it (a new-file patch: its added lines)."""
    with open(PATCH) as fh:
        text = fh.read()
    body = text[text.index("+++ b/drivers/input/joystick/pp-stick.h\n"):].split("\n")[2:]
    return "".join(line[1:] + "\n" for line in body if line.startswith("+"))


def defuzz(value, old, fuzz):
    """Linux 7.2 input_defuzz_abs_value() (drivers/input/input.c): what every evdev reader gets."""
    if fuzz:
        if old - fuzz // 2 < value < old + fuzz // 2:
            return old
        if old - fuzz < value < old + fuzz:
            return int((old * 3 + value) / 4)
        if old - fuzz * 2 < value < old + fuzz * 2:
            return int((old + value) / 2)
    return value


class Poll:
    def __init__(self, row):
        (self.x, self.y, self.cx, self.cy, self.xn, self.xp, self.yn, self.yp, self.reach_xn,
         self.reach_xp, self.fx, self.fy) = row


@unittest.skipUnless(compiler(), "no C compiler")
class Shaping(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-stick-test-")
        for name, text in (("pp-stick.h", header_from_patch()), ("shim.h", SHIM), ("harness.c", HARNESS)):
            with open(os.path.join(cls.tmp, name), "w") as fh:
                fh.write(text)
        cls.harness = os.path.join(cls.tmp, "harness")
        subprocess.run([compiler(), "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2", "-o", cls.harness,
                        os.path.join(cls.tmp, "harness.c")], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_polls(self, cfg, centre, polls, max_step=0):
        """Init, a centre at open, then the polls [(x, y), ...]: one Poll per poll."""
        lines = [f"S {centre[0]} {centre[1]}"] + [f"P {x} {y}" for x, y in polls]
        p = subprocess.run([self.harness, str(cfg["full"]), str(cfg["range"]), str(cfg["deadzone"]),
                            str(cfg["adc_max"]), str(max_step)], input="\n".join(lines) + "\n",
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return [Poll(list(map(int, line.split()))) for line in p.stdout.splitlines()]

    @staticmethod
    def hold(x, y, n):
        return [(x, y)] * n

    def test_rest_output_is_zero_with_noise_and_a_centre_read_with_an_error(self):
        """Noise at the recordings' worst around a centre read with its worst error: the H700 (+-6 counts of 12 bits,
        x 2; one reading at open, off by as much) and the R36S (+-6 mV x 2; ten readings averaged, off by 3): every
        output 0."""
        rnd = random.Random(1)
        for cfg, c, noise, error in ((H700, 4100, 12, 12), (R36S, 1800, 6, 3)):
            for err in (0, error, -error):
                polls = [(c + rnd.randint(-noise, noise), c + rnd.randint(-noise, noise)) for _ in range(2000)]
                out = self.run_polls(cfg, (c + err, c - err), polls)
                self.assertEqual({(o.x, o.y) for o in out}, {(0, 0)}, (cfg["range"], err))

    def test_full_output_at_the_learnt_range_on_each_side(self):
        """A push held at the rim (further than the default range) sets that side's range to 97 % of it; a push to
        that range gives full output, 90 % of the rim less. The other sides keep the default."""
        c, rim = 4100, 3990
        out = self.run_polls(H700, (c, c), self.hold(c, c, 5) + self.hold(c + rim, c, 10) + self.hold(c, c, 5)
                             + [(c + rim - rim * MARGIN // 100, c), (c + rim, c), (c + round(rim * 0.9), c)])
        learnt = rim - rim * MARGIN // 100
        self.assertEqual((out[-1].xp, out[-1].xn, out[-1].yp, out[-1].yn), (learnt, 2766, 2766, 2766))
        self.assertEqual([o.x for o in out[-3:-1]], [FULL, FULL])
        self.assertTrue(1640 <= out[-1].x <= 1680, out[-1].x)     # 0.9 / 0.97 of the way, past the deadzone
        # The default reaches full before the rim: 2766 of 3990.
        self.assertEqual(out[5].x, FULL)

    def test_the_range_never_narrows_and_a_new_centre_keeps_it(self):
        c = 1800
        polls = self.hold(c, c - 1500, 8) + self.hold(c, c, 5) + self.hold(c, c - 1300, 8) + self.hold(c, c, 5)
        lines_out = self.run_polls(R36S, (c, c), polls)
        self.assertEqual(lines_out[-1].yn, 1500 - 1500 * MARGIN // 100)
        again = self.run_polls(R36S, (c, c), polls + [(c, c)])
        self.assertEqual(again[-1].yn, lines_out[-1].yn)

    def test_stray_readings_never_widen_the_range(self):
        """One, two or three readings in a row at the ADC's ends, at rest or during a push, change no range; four
        in a row (PP_STICK_SUSTAIN) are a held position, and widen it to the smallest of the four."""
        c = 4100
        for burst in (1, 2, 3):
            for base in ((c, c), (c + 2000, c), (c - 2000, c + 1000)):
                spikes = []
                for end in ((0, base[1]), (H700["adc_max"], base[1]), (base[0], 0), (base[0], H700["adc_max"])):
                    spikes += self.hold(*base, 10) + self.hold(*end, burst) + self.hold(*base, 10)
                out = self.run_polls(H700, (c, c), spikes)
                self.assertEqual({(o.xn, o.xp, o.yn, o.yp) for o in out}, {(2766, 2766, 2766, 2766)}, (burst, base))
                self.assertTrue(all(abs(o.x) <= FULL and abs(o.y) <= FULL for o in out))
        out = self.run_polls(H700, (c, c), self.hold(c, c, 10) + [(c + 3900, c), (c + 4000, c), (c + 3800, c),
                                                                   (c + 3950, c)] + self.hold(c, c, 5))
        self.assertEqual(out[-1].reach_xp, 3800)
        self.assertEqual(out[-1].xp, 3800 - 3800 * MARGIN // 100)

    def test_the_range_stops_at_the_adc_end(self):
        """A centre near one end: the furthest held distance is capped at that end, seen from the centre."""
        c = 1200
        out = self.run_polls(R36S, (c, c), self.hold(0, c, 8) + self.hold(c, c, 4))
        self.assertEqual(out[-1].reach_xn, c)
        self.assertEqual(out[-1].xn, max(1150, c - c * MARGIN // 100))

    def test_a_slight_off_axis_push_moves_the_side_axis(self):
        """A slow push from the centre to the rim, 5 degrees off each axis, on both drivers' values: the side axis
        leaves 0 before the main axis passes 3.5 % of full, also after the input core's fuzz of 4; it keeps the angle.
        The old per-axis band (fuzz 32) held it at 0 to about 10 %."""
        for cfg, c, rim in ((H700, 4100, 3900), (R36S, 1800, 1500)):
            for deg in (5, 85, 95, 175, 185, 265, 275, 355):
                a = math.radians(deg)
                polls = self.hold(c, c, 40) + [(c + round(r * rim / 600 * math.cos(a)), c + round(r * rim / 600 * math.sin(a)))
                                               for r in range(601)]
                out = self.run_polls(cfg, (c, c), polls)[40:]
                main_is_x = abs(math.cos(a)) > abs(math.sin(a))
                ex = ey = 0
                first = None
                for o in out:
                    ex, ey = defuzz(o.x, ex, 4), defuzz(o.y, ey, 4)
                    side, main = (ey, ex) if main_is_x else (ex, ey)
                    if side and first is None:
                        first = abs(main)
                self.assertIsNotNone(first, (cfg["range"], deg))
                self.assertLess(first, 0.035 * FULL, (cfg["range"], deg))
                o = out[300]
                self.assertAlmostEqual(math.degrees(math.atan2(o.y, o.x)) % 360, deg, delta=1.5)

    def test_the_rim_is_round_and_keeps_the_direction(self):
        """Past the range in any direction the output's length is full (within rounding) and its angle the push's;
        at 45 degrees each axis is about 1273, not 1800."""
        c = 4100
        for deg in range(0, 360, 15):
            a = math.radians(deg)
            out = self.run_polls(H700, (c, c), [(c + round(3800 * math.cos(a)), c + round(3800 * math.sin(a)))])[0]
            self.assertTrue(FULL - 3 <= math.hypot(out.x, out.y) <= FULL + 1, (deg, out.x, out.y))
            self.assertTrue(abs(out.x) <= FULL and abs(out.y) <= FULL)
            self.assertAlmostEqual(math.degrees(math.atan2(out.y, out.x)) % 360, deg, delta=0.5)
        out = self.run_polls(H700, (c, c), [(c + 3800, c + 3800)])[0]
        self.assertTrue(1270 <= out.x <= 1273 and out.x == out.y, (out.x, out.y))

    def test_the_output_rises_from_zero_at_the_deadzone_edge(self):
        """Pushed out one count at a time from just outside the rest window: 0 inside the deadzone, then 1 or 2 just
        past it, rising by at most 2 per count (the gain is about 0.67) to full output."""
        c = 4100
        out = self.run_polls(H700, (c, c), [(c + d, c) for d in range(40, 2767)])
        xs = [o.x for o in out]
        first = next(i for i, v in enumerate(xs) if v)
        self.assertTrue(65 <= first + 40 <= 75, first)             # 45 of 1800 at a range of 2766
        self.assertLessEqual(xs[first], 2)
        self.assertTrue(all(0 <= b - a <= 2 for a, b in zip(xs, xs[1:])))
        self.assertEqual(xs[-1], FULL)

    def test_the_centre_follows_the_stick_at_rest(self):
        """At rest 9 counts from the centre read at open (inside the rest window, half the deadzone): the centre moves
        there within two seconds of polls, not before a block of 32 polls at rest."""
        c = 4100
        out = self.run_polls(H700, (c, c), self.hold(c + 9, c - 9, 200))
        self.assertEqual((out[30].cx, out[30].cy), (c, c))
        self.assertEqual((out[-1].cx, out[-1].cy), (c + 9, c - 9))

    def test_a_stick_held_off_or_pushed_slowly_does_not_carry_the_centre(self):
        """Held just past the rest window, or shaking within it by more than the window: the centre stays. Crept
        out slowly (0.1 count per poll): the centre never leaves the window around the centre read at open, and
        comes back when the stick rests there."""
        c = 4100
        window = H700["deadzone"] * H700["range"] // FULL // 2
        out = self.run_polls(H700, (c, c), self.hold(c + window + 3, c, 500))
        self.assertEqual({o.cx for o in out}, {c})
        out = self.run_polls(H700, (c, c), [(c + (window if k % 2 else -1), c) for k in range(500)])
        self.assertEqual({o.cx for o in out}, {c})
        creep = [(c + k // 10, c) for k in range(0, 3000)]
        out = self.run_polls(H700, (c, c), creep + self.hold(c, c, 400))
        self.assertLessEqual(max(o.cx for o in out), c + window)
        self.assertEqual(out[-1].cx, c)

    # A flick back to the centre on the R36S: the left stick's X readings (mV x 2) as one poll after another, from
    # a stick recording on the earlier driver; its glitch filter kept full output for three polls after the stick
    # had left the rim. Y rested at 1806.
    FLICK = [3276, 3272, 3276, 3276, 3272, 3272, 3226, 3090, 2756, 1968, 1814, 1814, 1810, 1814, 1814]

    def test_the_glitch_filter_follows_a_flick_back_to_the_centre(self):
        """Through the R36S's values and max-step 225: on the way back the output is held one poll at most, follows
        the stick in the poll before it reaches the centre, and is 0 when it is back."""
        polls = [(1810, 1806)] * 40 + [(x, 1806) for x in self.FLICK]
        out = self.run_polls(R36S, (1809, 1801), polls, max_step=225)[40:]
        fx = [o.fx for o in out]
        back = self.FLICK.index(1814)
        self.assertEqual(fx[back:], [0] * (len(fx) - back), fx)
        held = [i for i, o in enumerate(out) if o.fx != o.x]
        self.assertTrue(all(b - a > 1 for a, b in zip(held, held[1:])), held)    # never two polls in a row
        leave = self.FLICK.index(3226)
        self.assertLessEqual(len([i for i in held if i >= leave]), 1, fx)
        self.assertEqual(fx[back - 1], out[back - 1].x)
        # The earlier filter (hold while a reading is more than max-step from both the last reported value and
        # the last reading) on the same outputs still reported the stick far out when it was nearly back.
        rep = prev = 0
        old = []
        for o in out:
            if abs(o.x - rep) > 225 and abs(o.x - prev) > 225:
                old.append(rep)
            else:
                rep = o.x
                old.append(o.x)
            prev = o.x
        self.assertGreater(old[back - 1] - out[back - 1].x, 1000, old)

    def test_the_glitch_filter_drops_one_stray_reading(self):
        """At rest, and held at a partial push, one reading at either ADC end is never reported; two in a row are
        (one poll late)."""
        for base in (1810, 2400):
            for end in (0, 3600):
                polls = [(base, 1806)] * 40 + [(end, 1806)] + [(base, 1806)] * 5
                out = self.run_polls(R36S, (1809, 1801), polls, max_step=225)[40:]
                self.assertEqual({o.fx for o in out}, {out[-1].x}, (base, end))
                polls = [(base, 1806)] * 40 + [(end, 1806)] * 3
                out = self.run_polls(R36S, (1809, 1801), polls, max_step=225)[39:]
                self.assertEqual([o.fx for o in out], [out[0].x, out[0].x, out[2].x, out[3].x], (base, end))

    def test_values_the_drivers_refuse(self):
        def code(cfg):
            p = subprocess.run([self.harness] + [str(cfg[k]) for k in ("full", "range", "deadzone", "adc_max")],
                               input="", capture_output=True)
            return p.returncode
        self.assertEqual(code(H700), 0)
        self.assertEqual(code(R36S), 0)
        for change in ({"range": 0}, {"range": 8191}, {"deadzone": 1800}, {"deadzone": -1}, {"full": 0},
                       {"adc_max": 2 ** 30}):
            self.assertEqual(code(dict(H700, **change)), 3, change)


class DeviceTrees(unittest.TestCase):
    """One set of stick values per driver, in every tree that binds it; none of the properties the drivers stopped
    reading (the per-direction tuning and the ADC-unit deadzone)."""

    STICK = re.compile(r"^\s*(button-adc-(?:fuzz|flat|scale|deadzone|max-step)|stick-range|stick-deadzone|"
                       r"abs_r?[xy]-[pn]-tuning)\s*=\s*<([^>]*)>;", re.M)

    def trees(self, compatible):
        found = {}
        for top in (os.path.join(ROOT, "devices"), os.path.join(ROOT, "chips")):
            for folder, _, files in os.walk(top):
                for name in files:
                    if name.endswith((".dts", ".dtsi")):
                        path = os.path.join(folder, name)
                        with open(path) as fh:
                            text = fh.read()
                        if f'compatible = "{compatible}"' in text:
                            found[os.path.relpath(path, ROOT)] = {k: int(v, 0) for k, v in self.STICK.findall(text)}
        return found

    def test_h700_stick_models_share_one_set_of_values(self):
        trees = self.trees("rocknix-singleadc-joypad")
        self.assertEqual(len(trees), 6, sorted(trees))
        want = {"button-adc-scale": 2, "button-adc-fuzz": 4, "button-adc-flat": 0, "stick-range": 2766,
                "stick-deadzone": 45}
        for path, values in trees.items():
            self.assertEqual(values, want, path)

    def test_r36s_values(self):
        trees = self.trees("odroidgo3-joypad")
        r36s = {p: v for p, v in trees.items() if "r36s" in p}
        self.assertEqual(list(r36s.values()), [{"button-adc-scale": 2, "button-adc-fuzz": 4, "button-adc-flat": 0,
                                                "button-adc-max-step": 225, "stick-range": 1150,
                                                "stick-deadzone": 45}])
        for path, values in trees.items():
            self.assertFalse([k for k in values if "tuning" in k or k == "button-adc-deadzone"], path)


if __name__ == "__main__":
    unittest.main()
