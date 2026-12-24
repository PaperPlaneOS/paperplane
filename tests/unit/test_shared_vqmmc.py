#!/usr/bin/env python3
"""Host tests for the RK3326's two card slots on one signal supply (chips/rk3326/kernel/patches/1024).

Run with: python3 -I tests/unit/test_shared_vqmmc.py

Takes the rule out of the patch and runs it with the host's C compiler against a stand-in for the MMC core: the boot
card's start-up in the core's order (mmc_power_up, mmc_sd_get_cid, mmc_sd_init_card), the second slot's scan and
requests, and a card that comes and goes at any point. Skipped without a C compiler.

Host only, standard library only. Writes only its scratch folder (removed afterwards); no bytecode.
"""

import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
KERNEL = os.path.join(ROOT, "chips", "rk3326", "kernel")
PATCH = os.path.join(KERNEL, "patches", "1024-mmc-dw_mmc-rockchip-two-slots-on-one-signal-supply.patch")

HARNESS = r"""
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define DEFINE_SPINLOCK(x) int x
#define spin_lock_irqsave(l, f) ((void)(l), (void)(f = 0))
#define spin_unlock_irqrestore(l, f) ((void)(l), (void)(f))
#define dev_info(dev, ...) printf(__VA_ARGS__)
#define DEVICE_ATTR_RO(name) struct attr_##name { int unused; }
#define read_poll_timeout(op, val, cond, sleep, timeout, before) \
	do { int n_ = 0; do { (val) = op(); if (cond) break; probe_step(); } while (++n_ < 100); } while (0)
enum { MMC_SIGNAL_VOLTAGE_330, MMC_SIGNAL_VOLTAGE_180, MMC_CAP2_NO_PRESCAN_POWERUP = 1, KOBJ_CHANGE, ENODEV = 19 };

struct device_node { bool shared, supply; };
struct device { struct device_node *of_node; int kobj; void *drvdata; };
struct device_attribute { int unused; };
struct mmc_host { int cd, caps2; };
struct mmc_ios { unsigned int clock; int signal_voltage; };
struct dw_mci { struct mmc_host *mmc; struct device *dev; };

static int card_in, cd_known = 1, events, kicks;
static int mmc_gpio_get_cd(struct mmc_host *m) { (void)m; return cd_known ? card_in : -38; }
static void mmc_detect_change(struct mmc_host *m, unsigned long d) { (void)m; (void)d; kicks++; }
static void kobject_uevent(int *k, int e) { (void)k; (void)e; events++; }
static bool of_property_read_bool(struct device_node *n, const char *p) { (void)p; return n->shared; }
static bool of_property_present(struct device_node *n, const char *p) { (void)p; return n->supply; }
static void *dev_get_drvdata(struct device *d) { return d->drvdata; }
static int devm_add_action_or_reset(struct device *d, void (*f)(void *), void *a) { (void)d; (void)f; (void)a; return 0; }
#define sysfs_emit(buf, ...) sprintf(buf, __VA_ARGS__)
static void probe_step(void);

RULE

static struct device_node boot_node = { true, true }, second_node = { true, false };
static struct mmc_host boot_mmc, second_mmc;
static struct dw_mci boot, second;
static struct device boot_dev = { &boot_node, 0, &boot }, second_dev = { &second_node, 0, &second };
static struct dw_mci boot = { &boot_mmc, &boot_dev }, second = { &second_mmc, &second_dev };
static int rail = 1800, second_late, used, high_speed;

static void probe_step(void)
{
	if (second_late && !--second_late) { cd_known = 1; pp_shared_parse_dt(&second); }
}

/* dw_mci_get_cd(): what the second slot's scan and each of its requests ask first. */
static bool second_request(void)
{
	bool ok = !pp_shared_card_held(&second) && mmc_gpio_get_cd(&second_mmc) > 0;

	if (ok && rail != 3000) { printf("BROKEN: a command to the second card at %d mV\n", rail); exit(1); }
	used |= ok;
	return ok;
}

static void set_rail(int mv)
{
	struct mmc_ios ios = { 400000, mv == 3000 ? MMC_SIGNAL_VOLTAGE_330 : MMC_SIGNAL_VOLTAGE_180 };

	rail = mv;
	pp_shared_voltage_switched(&boot, &ios);
	if (rail == 1800 && !pp_shared_card_held(&second)) { printf("BROKEN: 1.8 V, the second slot free\n"); exit(1); }
}

/* What a run of the fuzzer does between two steps of the boot card. */
static const char *fuzz;
static void meanwhile(void)
{
	if (!fuzz || !*fuzz) return;
	switch (*fuzz++) {
	case 'i': card_in = 1; pp_shared_card_event(&second); break;
	case 'o': card_in = 0; pp_shared_card_event(&second); break;
	}
	second_request();
}

static void boot_card(bool uhs)
{
	struct mmc_ios ios = { 400000, MMC_SIGNAL_VOLTAGE_330 };

	set_rail(3000); meanwhile();
	pp_shared_set_ios(&boot, &ios); meanwhile();
	bool v18 = pp_shared_v18_allowed(&boot); meanwhile();
	high_speed = !(v18 && uhs);
	if (!high_speed) {
		ios.clock = 0; pp_shared_set_ios(&boot, &ios); meanwhile();
		set_rail(1800); meanwhile();
		ios.signal_voltage = MMC_SIGNAL_VOLTAGE_180;
	}
	ios.clock = high_speed ? 50000000 : 150000000;
	pp_shared_set_ios(&boot, &ios); meanwhile();
}

int main(int argc, char **argv)
{
	char buf[16];

	pp_shared_parse_dt(&boot);
	for (int i = 1; i < argc; i++) {
		const char *w = argv[i];

		if (!strcmp(w, "second")) pp_shared_parse_dt(&second);
		else if (!strcmp(w, "late")) { cd_known = 0; second_late = 5; }
		else if (!strcmp(w, "never")) cd_known = 0;
		else if (!strcmp(w, "in") || !strcmp(w, "out")) { card_in = *w == 'i'; pp_shared_card_event(&second); }
		else if (!strcmp(w, "uhs") || !strcmp(w, "plain")) {
			boot_card(*w == 'u');
			printf("%s %d\n", high_speed ? "hs" : "uhs", rail);
		} else if (!strcmp(w, "use")) printf("%s\n", second_request() ? "used" : "no card");
		else if (!strcmp(w, "waiting")) { card_waiting_show(&second_dev, NULL, buf); printf("waiting %s", buf); }
		else if (!strcmp(w, "counts")) { printf("kicks %d events %d\n", kicks, events); kicks = events = 0; }
		else if (!strcmp(w, "unbind")) pp_shared_drop(&boot);
		else if (!strncmp(w, "fuzz=", 5)) fuzz = w + 5;
		else return 2;
	}
	(void)used;
	return 0;
}
"""


def compiler():
    return next((shutil.which(n) for n in ("cc", "gcc", "clang") if shutil.which(n)), None)


def rule():
    with open(PATCH) as fh:
        after = "".join(line[1:] for line in fh if line[0] in "+ " and not line.startswith("+++"))
    start = after.index("static DEFINE_SPINLOCK(pp_shared_lock);")
    return after[start:after.index("/*\n * Each fine delay", start)]


@unittest.skipUnless(compiler(), "no C compiler")
class SharedSupply(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-shared-vqmmc-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        src = os.path.join(cls.tmp, "rule.c")
        with open(src, "w") as fh:
            fh.write(HARNESS.replace("RULE", rule()))
        r = subprocess.run([compiler(), "-std=gnu11", "-O1", "-Wall", "-Wno-unused-variable", "-o",
                            os.path.join(cls.tmp, "rule"), src], capture_output=True, text=True)
        if r.returncode:
            raise AssertionError(r.stderr)

    def play(self, *words):
        r = subprocess.run([os.path.join(self.tmp, "rule"), *words], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return [x for x in r.stdout.splitlines() if not x.startswith("pp_sd2:")]

    def test_no_second_card_the_boot_card_is_as_fast_as_without_the_rule(self):
        self.assertEqual(self.play("second", "uhs", "use"), ["uhs 1800", "no card"])

    def test_a_card_there_at_the_start_keeps_the_supply_up(self):
        self.assertEqual(self.play("in", "second", "use", "uhs", "use", "uhs", "use"),
                         ["no card", "hs 3000", "used", "hs 3000", "used"])

    def test_the_second_slot_is_scanned_once_the_supply_is_up(self):
        self.assertEqual(self.play("in", "second", "uhs", "counts"), ["hs 3000", "kicks 1 events 0"])

    def test_a_card_put_in_at_1v8_waits_for_the_boot_cards_next_start(self):
        self.assertEqual(self.play("second", "uhs", "waiting", "counts", "in", "use", "waiting", "counts", "uhs", "use",
                                   "waiting", "counts"),
                         ["uhs 1800", "waiting 0", "kicks 0 events 0", "no card", "waiting 1", "kicks 0 events 1",
                          "hs 3000", "used", "waiting 0", "kicks 1 events 0"])

    def test_a_card_taken_out_gives_the_speed_back_at_the_next_start(self):
        self.assertEqual(self.play("in", "second", "uhs", "out", "use", "uhs"), ["hs 3000", "no card", "uhs 1800"])

    def test_a_boot_card_without_uhs_leaves_the_second_slot_usable(self):
        self.assertEqual(self.play("second", "plain", "in", "use", "counts"), ["hs 3000", "used", "kicks 0 events 0"])

    def test_the_second_slot_probed_later_is_waited_for(self):
        self.assertEqual(self.play("late", "uhs"), ["uhs 1800"])
        self.assertEqual(self.play("in", "late", "uhs", "use"), ["hs 3000", "used"])

    def test_an_unknown_second_slot_keeps_the_supply_up(self):
        self.assertEqual(self.play("never", "second", "uhs"), ["hs 3000"])

    def test_without_the_boot_slot_the_second_is_held(self):
        self.assertEqual(self.play("in", "second", "uhs", "use", "unbind", "use"), ["hs 3000", "used", "no card"])

    def test_a_card_that_comes_and_goes_at_any_step_is_never_driven_at_1v8(self):
        rnd = random.Random(1024)
        for _ in range(300):
            words = ["second"]
            for _ in range(6):
                words += ["fuzz=" + "".join(rnd.choice("io---") for _ in range(8)), rnd.choice(("uhs", "uhs", "plain")), "use"]
            self.play(*words)


class Trees(unittest.TestCase):
    def test_both_slots_carry_the_property_and_the_boot_slot_the_supply(self):
        """rk3326-pp-p3.dtsi makes the boot slot's node again, after rk3326-pp-common.dtsi."""
        def read(name):
            with open(os.path.join(KERNEL, "dts", name)) as fh:
                return fh.read()
        boot = read("rk3326-pp-p3.dtsi").split("sdmmc: dwmmc@ff370000 {")[1].split("};")[0]
        self.assertIn("paperplane,shared-vqmmc;", boot)
        self.assertIn("vqmmc-supply = <&vccio_sd>;", boot)
        second = read("rk3326-pp-common.dtsi").split("\n&sdio {")[1].split("};")[0]
        self.assertIn("paperplane,shared-vqmmc;", second)
        self.assertIn("/delete-property/ vqmmc-supply;", second)
        self.assertNotIn("\tsd-uhs", second)


if __name__ == "__main__":
    unittest.main()
