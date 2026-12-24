#!/usr/bin/env python3
"""Host tests for the D-pad as the left stick (packages/linux/patches/0007).

Run with: python3 -I tests/unit/test_dpad_stick.py

Builds the patch's pp-dpad.c with the host's C compiler against a stand-in for the kernel's input core, which passes on
only what changes, as the real one does. Skipped without a C compiler.

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATCH = os.path.join(ROOT, "packages", "linux", "patches", "0007-input-the-d-pad-as-the-left-stick.patch")
HEADERS = ("cleanup", "device", "input", "kstrtox", "moduleparam", "spinlock")
EV_KEY, EV_ABS = 1, 3
A, MENU, UP, DOWN, LEFT, RIGHT = 0x131, 0x13c, 0x220, 0x221, 0x222, 0x223
X, Y = 0, 1
FULL, DIAGONAL = 1800, 1272
NAMES = {(EV_KEY, A): "A", (EV_KEY, MENU): "Menu", (EV_KEY, UP): "Up", (EV_KEY, DOWN): "Down", (EV_KEY, LEFT): "Left",
         (EV_KEY, RIGHT): "Right", (EV_ABS, X): "x", (EV_ABS, Y): "y"}

STAND_IN = r"""
#pragma once
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>

#define CONFIG_INPUT_PP_DPAD 1
#define EV_KEY 1
#define EV_ABS 3
#define ABS_X 0
#define ABS_Y 1
#define BTN_DPAD_UP 0x220
#define BTN_DPAD_DOWN 0x221
#define BTN_DPAD_LEFT 0x222
#define BTN_DPAD_RIGHT 0x223
#define KEY_CNT 0x300
#define ARRAY_SIZE(a) ((int)(sizeof(a) / sizeof((a)[0])))
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))

typedef int spinlock_t;
#define __SPIN_LOCK_UNLOCKED(x) 0
#define guard(kind) (void)

struct input_dev {
	struct { void *parent; } dev;
	bool key[KEY_CNT], keybit[KEY_CNT], absbit[2];
	int abs[2], max[2];
};
#define test_bit(n, bits) ((bits)[n])
void input_event(struct input_dev *d, unsigned int type, unsigned int code, int value);
void input_sync(struct input_dev *d);
#define input_report_key(d, code, value) input_event(d, EV_KEY, code, !!(value))
#define input_report_abs(d, code, value) input_event(d, EV_ABS, code, value)
#define input_abs_get_max(d, axis) ((d)->max[axis])
static inline void input_set_abs_params(struct input_dev *d, unsigned int axis, int min, int max, int fuzz, int flat)
{
	(void)min, (void)fuzz, (void)flat;
	d->absbit[axis] = true;
	d->max[axis] = max;
}
extern void (*released)(void *);
#define devm_add_action_or_reset(dev, action, data) ((void)(dev), (void)(data), released = (action))

struct kernel_param { void *arg; };
struct kernel_param_ops {
	int (*set)(const char *val, const struct kernel_param *kp);
	int (*get)(char *buf, const struct kernel_param *kp);
};
static inline int param_get_uint(char *buf, const struct kernel_param *kp) { (void)buf, (void)kp; return 0; }
#define module_param_cb(name, ops, arg, mode) int set_##name(const char *val) { return (ops)->set(val, NULL); }
static inline int kstrtouint(const char *s, int base, unsigned int *out)
{
	char *end;
	unsigned long v = strtoul(s, &end, base);

	if (end == s || (*end && *end != '\n'))
		return -EINVAL;
	*out = v;
	return 0;
}
"""

CORE = r"""
#include <linux/input.h>
#include <linux/input/pp-dpad.h>

void (*released)(void *);
int sent[256][3], n_sent;

void input_event(struct input_dev *d, unsigned int type, unsigned int code, int value)
{
	int *have = &d->abs[code & 1];

	if (type == EV_KEY) {
		if (!d->keybit[code] || d->key[code] == !!value)
			return;
		d->key[code] = value;
	} else {
		if (!d->absbit[code] || *have == value)
			return;
		*have = value;
	}
	sent[n_sent][0] = type;
	sent[n_sent][1] = code;
	sent[n_sent++][2] = value;
}

void input_sync(struct input_dev *d) { (void)d; }

struct input_dev *pad_new(const int *keys, int n, int range)
{
	struct input_dev *d = calloc(1, sizeof(*d));

	while (n--)
		d->keybit[keys[n]] = true;
	for (n = 0; range && n < 2; n++)
		input_set_abs_params(d, n, -range, range, 4, 0);
	return d;
}
int pad_axes(struct input_dev *d) { return d->absbit[ABS_X] + d->absbit[ABS_Y]; }
void pad_sleep(struct input_dev *d) { memset(d->key, 0, sizeof(d->key)); }
void pad_gone(struct input_dev *d) { released(d); free(d); }
"""


def compiler():
    return next((shutil.which(n) for n in ("cc", "gcc", "clang") if shutil.which(n)), None)


def new_files():
    """The files the patch adds, by path."""
    files, name = {}, None
    with open(PATCH) as fh:
        lines = fh.read().split("\n")
    for before, line in zip([""] + lines, lines):
        if line.startswith("+++ b/"):
            name = line[6:] if before == "--- /dev/null" else None
        elif line.startswith("--- "):
            name = None
        elif name and line.startswith("+"):
            files.setdefault(name, []).append(line[1:])
    return {n: "\n".join(text) + "\n" for n, text in files.items()}


@unittest.skipUnless(compiler(), "no C compiler")
class DpadStick(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-dpad-stick-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        files = new_files()
        files["core.c"] = CORE
        files["stand-in.h"] = STAND_IN
        for name in HEADERS:
            files[f"include/linux/{name}.h"] = '#include "../../stand-in.h"\n'
        for name, text in files.items():
            path = os.path.join(cls.tmp, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)

    def setUp(self):
        # A library per test: the driver has one pad for the whole kernel.
        path = os.path.join(self.tmp, self._testMethodName + ".so")
        r = subprocess.run([compiler(), "-std=gnu11", "-O1", "-Wall", "-shared", "-fPIC", "-o", path, "core.c",
                            "drivers/input/pp-dpad.c", "-Iinclude"], cwd=self.tmp, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.lib = ctypes.CDLL(path)
        self.lib.pad_new.restype = ctypes.c_void_p
        for fn in ("pp_dpad_attach", "pp_dpad_event", "pad_axes", "pad_sleep", "pad_gone"):
            getattr(self.lib, fn).argtypes = [ctypes.c_void_p] + [ctypes.c_int] * (3 if fn == "pp_dpad_event" else 0)

    def pad(self, keys=(A, MENU, UP, DOWN, LEFT, RIGHT), sticks=False):
        dev = self.lib.pad_new((ctypes.c_int * len(keys))(*keys), len(keys), FULL if sticks else 0)
        self.lib.pp_dpad_attach(dev)
        return dev

    def sent(self):
        """What the readers got since the last call."""
        n = ctypes.c_int.in_dll(self.lib, "n_sent")
        table = ((ctypes.c_int * 3) * 256).in_dll(self.lib, "sent")
        out = {NAMES[tuple(e[:2])]: e[2] for e in table[:n.value]}
        self.assertEqual(len(out), n.value, "something was reported twice")
        n.value = 0
        return out

    def key(self, dev, code, down):
        self.lib.pp_dpad_event(dev, EV_KEY, code, down)
        return self.sent()

    def stick(self, dev, x, y):
        self.lib.pp_dpad_event(dev, EV_ABS, X, x)
        self.lib.pp_dpad_event(dev, EV_ABS, Y, y)
        return self.sent()

    def set(self, value):
        r = self.lib.set_stick(str(value).encode() + b"\n")
        return self.sent() if r == 0 else r

    def test_off_the_keys_are_reported_as_they_are(self):
        dev = self.pad()
        self.assertEqual(self.key(dev, UP, 1), {"Up": 1})
        self.assertEqual(self.key(dev, A, 1), {"A": 1})
        self.assertEqual(self.key(dev, UP, 0), {"Up": 0})
        self.assertEqual(self.lib.pad_axes(dev), 2)

    def test_each_direction_is_the_stick_at_its_end(self):
        dev = self.pad()
        self.set(MENU)
        for code, axis, value in ((UP, "y", -FULL), (DOWN, "y", FULL), (LEFT, "x", -FULL), (RIGHT, "x", FULL)):
            self.assertEqual(self.key(dev, code, 1), {axis: value})
            self.assertEqual(self.key(dev, code, 0), {axis: 0})
        self.assertEqual(self.key(dev, A, 1), {"A": 1})

    def test_a_diagonal_is_on_the_round_edge_and_opposites_cancel(self):
        dev = self.pad()
        self.set(MENU)
        self.key(dev, UP, 1)
        self.assertEqual(self.key(dev, RIGHT, 1), {"x": DIAGONAL, "y": -DIAGONAL})
        self.assertEqual(self.key(dev, LEFT, 1), {"x": 0, "y": -FULL})
        self.assertEqual(self.key(dev, RIGHT, 0), {"x": -DIAGONAL, "y": -DIAGONAL})
        self.assertEqual(self.key(dev, UP, 0), {"x": -FULL, "y": 0})
        self.assertEqual(self.key(dev, LEFT, 0), {"x": 0})

    def test_switched_with_directions_held(self):
        dev = self.pad()
        self.key(dev, UP, 1)
        self.key(dev, LEFT, 1)
        self.assertEqual(self.set(MENU), {"Up": 0, "Left": 0, "x": -DIAGONAL, "y": -DIAGONAL})
        self.assertEqual(self.key(dev, UP, 0), {"x": -FULL, "y": 0})
        self.assertEqual(self.set(0), {"Left": 1, "x": 0})
        self.assertEqual(self.key(dev, LEFT, 0), {"Left": 0})

    def test_the_d_pad_is_back_while_the_button_is_held(self):
        dev = self.pad()
        self.key(dev, MENU, 1)
        self.key(dev, UP, 1)
        self.assertEqual(self.set(MENU), {})  # shows when the button is let go
        self.assertEqual(self.key(dev, MENU, 0), {"Menu": 0, "Up": 0, "y": -FULL})
        self.assertEqual(self.key(dev, MENU, 1), {"Menu": 1, "Up": 1, "y": 0})
        self.assertEqual(self.key(dev, UP, 0), {"Up": 0})
        self.assertEqual(self.key(dev, LEFT, 1), {"Left": 1})
        self.assertEqual(self.key(dev, MENU, 0), {"Menu": 0, "Left": 0, "x": -FULL})

    def test_a_button_the_pad_does_not_have_is_always_on(self):
        dev = self.pad()
        self.set(1)
        self.key(dev, MENU, 1)
        self.assertEqual(self.key(dev, DOWN, 1), {"y": FULL})

    def test_a_real_stick_works_beside_it(self):
        dev = self.pad(sticks=True)
        self.assertEqual(self.stick(dev, 300, -900), {"x": 300, "y": -900})
        self.assertEqual(self.set(MENU), {})
        self.assertEqual(self.stick(dev, 400, -800), {"x": 400, "y": -800})
        self.assertEqual(self.key(dev, RIGHT, 1), {"x": FULL, "y": 0})
        self.assertEqual(self.stick(dev, 500, -700), {})
        self.assertEqual(self.key(dev, RIGHT, 0), {"x": 500, "y": -700})
        self.assertEqual(self.set(0), {})
        self.assertEqual(self.key(dev, RIGHT, 1), {"Right": 1})

    def test_a_direction_let_go_during_a_sleep_is_let_go_after_it(self):
        dev = self.pad()
        self.set(MENU)
        self.key(dev, UP, 1)
        self.lib.pad_sleep(dev)  # the input core releases the keys; the axes stay
        self.assertEqual(self.key(dev, UP, 0), {"y": 0})
        self.assertEqual(self.key(dev, LEFT, 1), {"x": -FULL})  # still on

    def test_other_devices_are_not_touched(self):
        volume = self.pad(keys=(A,))
        self.assertEqual(self.lib.pad_axes(volume), 0)
        dev, second = self.pad(), self.pad()
        self.set(MENU)
        self.assertEqual(self.key(volume, A, 1), {"A": 1})
        self.assertEqual(self.key(second, UP, 1), {"Up": 1})
        self.assertEqual(self.key(dev, UP, 1), {"y": -FULL})

    def test_it_can_be_set_without_a_pad(self):
        self.assertEqual(self.set(MENU), {})
        dev = self.pad()
        self.assertEqual(self.key(dev, UP, 1), {"y": -FULL})
        self.lib.pad_gone(dev)
        self.assertEqual(self.set(0), {})

    def test_a_value_that_is_no_key_is_refused(self):
        dev = self.pad()
        self.set(MENU)
        for bad in ("768", "-1", "on", ""):
            self.assertLess(self.set(bad), 0, bad)
        self.assertEqual(self.key(dev, UP, 1), {"y": -FULL})


if __name__ == "__main__":
    unittest.main()
