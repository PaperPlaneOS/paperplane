#!/usr/bin/env python3
"""Host tests for gpio-keys reading a held key again (chips/h700/kernel/patches/2025).

Run with: python3 -I tests/unit/test_held_keys.py

Takes the driver's report and held-timer functions out of the patch and runs them with the host's C compiler against a
stand-in for the pin, the input core and the kernel's timers, on a clock of its own in microseconds. The interrupt and
the open and close are the harness's, as the driver has them. Skipped without a C compiler.

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PATCH = os.path.join(ROOT, "chips", "h700", "kernel", "patches",
                     "2025-input-gpio-keys-read-a-held-key-again-until-it-is-released.patch")
DEBOUNCE, POLL = 5000, 20000

HARNESS = r"""
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define READ_ONCE(x) (x)
#define container_of(p, type, member) ((type *)((char *)(p) - offsetof(type, member)))
#define guard(kind) (void)
#define ms_to_ktime(ms) ((long)(ms) * 1000)
#define dev_info_ratelimited(dev, ...) printf("log " __VA_ARGS__)
enum hrtimer_restart { HRTIMER_NORESTART, HRTIMER_RESTART };
enum { HRTIMER_MODE_REL };

static long now;
static int pin, reads;

struct hrtimer { enum hrtimer_restart (*fn)(struct hrtimer *); long at; int queued; };
static void hrtimer_start(struct hrtimer *t, long in, int mode) { (void)mode; t->at = now + in; t->queued = 1; }
static bool hrtimer_is_queued(struct hrtimer *t) { return t->queued; }

struct gpio_keys_button { const char *desc; };
struct input_dev { struct { void *parent; } dev; void *data; };
struct gpio_keys_drvdata { bool opened; };
struct gpio_button_data {
	const struct gpio_keys_button *button;
	struct input_dev *input;
	void *gpiod;
	struct hrtimer held_timer, debounce_timer;
	unsigned int held_poll, software_debounce, polled_releases;
	int lock;
	bool by_poll, key_pressed;
};
static void *input_get_drvdata(struct input_dev *i) { return i->data; }
static int gpiod_get_value(void *g) { (void)g; reads++; return pin; }
static bool gpio_keys_testlog;

static int shown = -1;
static int gpio_keys_gpio_report_event(struct gpio_button_data *b)
{
	int v = gpiod_get_value(b->gpiod);

	if (v >= 0 && v != shown) { /* the input core passes changes on */
		if (shown >= 0 || v)
			printf("%ld %s\n", now, v ? "down" : "up");
		shown = v;
	}
	return v;
}

DRIVER

static struct gpio_keys_drvdata dd;
static struct input_dev in = { .data = &dd };
static const struct gpio_keys_button button = { "D-Pad Down" };
static struct gpio_button_data b = { .button = &button, .input = &in, .software_debounce = 5 };
static enum hrtimer_restart debounce(struct hrtimer *t) { (void)t; gpio_keys_report(&b); return HRTIMER_NORESTART; }

static void run(long until)
{
	for (;;) {
		struct hrtimer *t = NULL;

		if (b.debounce_timer.queued)
			t = &b.debounce_timer;
		if (b.held_timer.queued && (!t || b.held_timer.at < t->at))
			t = &b.held_timer;
		if (!t || t->at > until)
			break;
		now = t->at;
		t->queued = 0;
		if (t->fn(t) == HRTIMER_RESTART)
			abort();
	}
	now = until;
}

/* argv: the interval in ms, pp_testlog. stdin: "<us> <word>" lines, in order. */
int main(int argc, char **argv)
{
	long at;
	char word[16];

	if (argc != 3)
		return 2;
	b.held_poll = atoi(argv[1]);
	gpio_keys_testlog = atoi(argv[2]);
	b.held_timer.fn = gpio_keys_held_timer;
	b.debounce_timer.fn = debounce;
	while (scanf("%ld %15s", &at, word) == 2) {
		run(at);
		if (!strcmp(word, "press") || !strcmp(word, "sink"))
			pin = 1;
		else if (!strcmp(word, "release") || !strcmp(word, "rise"))
			pin = 0;
		if (!strcmp(word, "press") || !strcmp(word, "release")) { /* with its interrupt; sink and rise have none */
			b.by_poll = false;
			hrtimer_start(&b.debounce_timer, 5000, HRTIMER_MODE_REL);
		} else if (!strcmp(word, "open")) {
			dd.opened = true;
			gpio_keys_report(&b);
		} else if (!strcmp(word, "close")) {
			dd.opened = false;
			b.held_timer.queued = 0;
		} else if (!strcmp(word, "reads")) {
			printf("reads %d\n", reads);
			reads = 0;
		}
	}
	printf("timers %d\n", b.held_timer.queued + b.debounce_timer.queued);
	return 0;
}
"""


def compiler():
    return next((shutil.which(n) for n in ("cc", "gcc", "clang") if shutil.which(n)), None)


def driver_code():
    """gpio_keys_report() and gpio_keys_held_timer() as the patch leaves them."""
    with open(PATCH) as fh:
        after = "".join(line[1:] for line in fh if line[0] in "+ " and not line.startswith("+++"))
    out = []
    for head in ("static void gpio_keys_report(struct gpio_button_data", "static enum hrtimer_restart gpio_keys_held_timer("):
        start = after.index(head)
        out.append(after[start:after.index("\n}\n", start) + 3])
    return "\n".join(out)


@unittest.skipUnless(compiler(), "no C compiler")
class HeldKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-held-keys-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        src = os.path.join(cls.tmp, "held.c")
        with open(src, "w") as fh:
            fh.write("#include <stddef.h>\n" + HARNESS.replace("DRIVER", driver_code()))
        r = subprocess.run([compiler(), "-std=gnu11", "-O1", "-Wall", "-o", os.path.join(cls.tmp, "held"), src],
                           capture_output=True, text=True)
        if r.returncode:
            raise AssertionError(r.stderr)

    def play(self, *steps, poll=POLL // 1000, testlog=0):
        r = subprocess.run([os.path.join(self.tmp, "held"), str(poll), str(testlog)], capture_output=True, text=True,
                           input="".join(f"{at} {word}\n" for at, word in steps))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.splitlines()

    def test_a_press_and_a_release_with_their_interrupts_keep_their_delay(self):
        steps = [(0, "open"), (100000, "press"), (347000, "release"), (900000, "end")]
        want = ["105000 down", "352000 up", "timers 0"]
        self.assertEqual(self.play(*steps), want)
        self.assertEqual(self.play(*steps, poll=0), want)

    def test_a_release_without_an_interrupt_ends_the_key(self):
        for rise in range(200000, 200000 + POLL, 1700):
            out = self.play((0, "open"), (100000, "press"), (rise, "rise"), (900000, "end"))
            self.assertEqual([out[0], out[2:]], ["105000 down", ["timers 0"]])
            at, word = out[1].split()
            self.assertEqual(word, "up")
            self.assertIn(int(at), range(rise, rise + POLL + DEBOUNCE + 1))
        self.assertEqual(self.play((0, "open"), (100000, "press"), (200000, "rise"), (900000, "end"), poll=0),
                         ["105000 down", "timers 0"])

    def test_the_read_after_a_release_meeting_a_bounce_ends_too(self):
        """The interrupt of the release came, but the pin was low again for a moment at its one read."""
        out = self.play((0, "open"), (100000, "press"), (300000, "release"), (304999, "sink"), (305010, "rise"),
                        (900000, "end"))
        self.assertEqual(out, ["105000 down", f"{305000 + POLL + DEBOUNCE} up", "timers 0"])

    def test_a_bounce_while_held_does_not_let_the_key_go(self):
        # The second read, at 145 ms, meets the pin up for 1 ms.
        out = self.play((0, "open"), (100000, "press"), (144500, "rise"), (145500, "sink"), (600000, "release"),
                        (900000, "end"))
        self.assertEqual(out, ["105000 down", "605000 up", "timers 0"])

    def test_nothing_is_read_while_no_key_is_down(self):
        out = self.play((0, "open"), (1000, "reads"), (5000000, "reads"), (5100000, "press"), (5200000, "release"),
                        (5300000, "reads"), (9000000, "reads"))
        self.assertEqual((out[1], out[-2]), ("reads 0", "reads 0"))
        self.assertEqual(out[-1], "timers 0")

    def test_it_stops_when_closed_and_reads_the_key_at_the_next_open(self):
        out = self.play((0, "open"), (100000, "press"), (200000, "close"), (200001, "reads"), (260000, "rise"),
                        (500000, "reads"), (600000, "open"), (900000, "end"))
        self.assertEqual(out[0], "105000 down")
        self.assertEqual(out[2:], ["reads 0", "600000 up", "timers 0"])
        out = self.play((0, "open"), (100000, "press"), (200000, "close"), (600000, "open"), (700000, "rise"),
                        (900000, "end"))
        self.assertEqual(out[1].split()[1], "up")

    def test_only_a_test_boot_logs_and_only_a_release_without_an_interrupt(self):
        lost = ((0, "open"), (100000, "press"), (200000, "rise"), (300000, "press"), (400000, "rise"), (900000, "end"))
        self.assertFalse([x for x in self.play(*lost) if x.startswith("log")])
        logged = [x for x in self.play(*lost, testlog=1) if x.startswith("log")]
        self.assertEqual(logged, [f"log pp_keys: D-Pad Down: released without an interrupt, count={n}" for n in (1, 2)])
        # The held read saw the release first, then its interrupt came.
        seen = ((0, "open"), (100000, "press"), (164990, "rise"), (165010, "release"), (900000, "end"))
        self.assertEqual(self.play(*seen, testlog=1), ["105000 down", "170010 up", "timers 0"])


class Trees(unittest.TestCase):
    def test_the_board_tree_asks_for_it_on_the_buttons_and_the_volume_keys(self):
        with open(PATCH) as fh:
            text = fh.read()
        tree = text[text.index("+++ b/arch/arm64"):text.index("--- a/drivers")]
        for node in ("gpio_keys_gamepad: gpio-keys-gamepad", "gpio-keys-volume"):
            self.assertRegex(tree, rf"(?m)^ \t{node} {{\n \t\tcompatible = \"gpio-keys\";\n"
                                   rf"\+\t\tpaperplane,held-poll-ms = <{POLL // 1000}>;$")
        self.assertEqual(len(re.findall(r"(?m)^\+\t\tpaperplane,held-poll-ms", tree)), 2)


if __name__ == "__main__":
    unittest.main()
