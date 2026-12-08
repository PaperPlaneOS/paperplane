#!/usr/bin/env python3
"""Host tests for the soak test (system/lib/paperplane/soaktest) and its hooks: boot-record.sh's, and the calls the
image builder adds to boot.sh and shutdown.sh on a soak image only (image/common.py add_soak_hooks), under dash
against test_diag_shell's fixture tree.

Run with: python3 -I tests/behaviour/test_soak.py

One `soaktest boot` is one boot of the loop; between boots the test plays the device and the person at it: tmpfs is
emptied, BOOT (a plain folder here) keeps soak-state.txt and soak-log.txt, the RTC moves on by as many seconds as
the unit was off. The logger, shutdown.sh (but in ShutdownHook) and the kernel's log are stand-ins. What this can't
show: whether the RK817's alarm starts the unit, the real logger, evdev, or a hang.

Host only; writes only its fixture folders (removed afterwards); no bytecode.
"""

import os
import shutil
import subprocess
import sys
import unittest

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_diag_shell as ds  # noqa: E402  (its Fixture, stand-ins and helpers)
sys.path.insert(0, ds.ROOT)
from image import common  # noqa: E402  (add_soak_hooks)

SYSTEM = ds.SYSTEM
RTC_START = 1800000000
# The logger: each wake-up a save of this boot's record (boot number from the fixture), or a failure.
LOGGER_STUB = r'''
R="$PAPERPLANE_ROOT/run/paperplane"
n=$(cat "$PAPERPLANE_ROOT/boot_n" 2>/dev/null || echo 1)
[ "${1:-}" = once ] && { printf 'saved boot-%05d (%s)\n' "$n" "$2" >"$R/log_status"; exit 0; }
exec 5<>"$R/log.fifo"
printf '%s\n' "$n" >"$R/boot_no"
printf 'saved boot-%05d (initial)\n' "$n" >"$R/log_status"
while read -r why <&5; do
    if [ -n "${FAKE_RECORD_FAIL:-}" ]; then echo "FAILED: cannot mount /dev/mmcblk0p1" >"$R/log_status"; continue; fi
    printf 'saved boot-%05d (%s)\n' "$n" "$why" >"$R/log_status"
done
'''
# shutdown.sh's soak hook, as the real one has it, and nothing else.
SHUTDOWN_STUB = r'''
echo "shutdown.sh $*" >>"$PAPERPLANE_TEST_LOG"
[ "$1" = poweroff ] && [ -e "$PAPERPLANE_ROOT/run/paperplane/soaktest.alarm" ] && "$PAPERPLANE_LIB/soaktest" alarm
exit 0
'''
PREKERNEL = "[    0.001159] pp_boot: cntfrq=24000000 cnt_start_kernel=16254343 prekernel_ms=677 hidden_kernel_ms=84\n"
KEY_A = ds.event_bytes(1, 0, 1, 305, 1)


class Soak(unittest.TestCase):
    FAST = {"SOAKTEST_OFF_S": "4", "SOAKTEST_WINDOW": "2", "SOAKTEST_RECORD_WAIT": "100",
            "SOAKTEST_FRAME_WAIT": "100", "SOAKTEST_LOCK_WAIT": "20"}

    def fixture(self):
        fx = ds.Fixture(ds.DASH)
        self.addCleanup(fx.cleanup)
        with open(os.path.join(SYSTEM, "lib", "paperplane", "soaktest")) as fh:
            fx.install_script("soaktest", fh.read())
        fx.prepare_run_dir()
        for sub in ("mnt/games/PaperPlane", "sys/class/rtc/rtc0", "sys/kernel", "run/paperplane-boot"):
            os.makedirs(os.path.join(fx.root, sub), exist_ok=True)
        fx.write("sys/class/rtc/rtc0/since_epoch", f"{RTC_START}\n")
        fx.write("sys/class/rtc/rtc0/wakealarm", "")
        fx.write("sys/kernel/boot_mode", "coldboot\n")
        fx.write("sys/class/power_supply/rk817-charger/online", "1\n")
        fx.write("dmesg.txt", PREKERNEL)
        fx.write("boot_n", "1\n")
        fx.stub_script("logger.sh", LOGGER_STUB)
        fx.stub_script("shutdown.sh", SHUTDOWN_STUB)
        self.frame(fx)
        return fx

    def frame(self, fx, at="0.68"):
        fx.write("run/paperplane/menu_first_draw", at + "\n")

    def boot(self, fx, **env):
        e = dict(self.FAST, FAKE_DMESG=os.path.join(fx.root, "dmesg.txt"))
        e.update(env)
        return fx.call([os.path.join(fx.lib, "soaktest"), "boot"], env=fx.env(**e), timeout=ds.TIMEOUT,
                       stdin=subprocess.DEVNULL)

    def new_boot(self, fx, back_after_s, frame=True, warm=False):
        """The next power-on, back_after_s seconds of RTC time after the cycle's power-off."""
        off = int(self.state(fx).get("off_epoch") or RTC_START)
        fx.write("sys/class/rtc/rtc0/since_epoch", f"{off + back_after_s}\n")
        fx.write("sys/kernel/boot_mode", "normal\n" if warm else "coldboot\n")
        fx.write("boot_n", f"{int(fx.read('boot_n')) + 1}\n")
        shutil.rmtree(fx.run)
        fx.prepare_run_dir()
        open(fx.log, "w").close()
        if fx.exists("dev/kmsg"):
            os.unlink(os.path.join(fx.root, "dev/kmsg"))
        if frame:
            self.frame(fx)

    def state(self, fx):
        if not fx.exists("run/paperplane-boot/logs/soak-state.txt"):
            return {}
        text = fx.read("run/paperplane-boot/logs/soak-state.txt")
        return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)

    def log(self, fx):
        if not fx.exists("run/paperplane-boot/logs/soak-log.txt"):
            return []
        return fx.read("run/paperplane-boot/logs/soak-log.txt").splitlines()

    def shutdowns(self, fx):
        return [c for c in fx.commands() if c.startswith("shutdown.sh")]

    # ------------------------------------------------------------- the loop

    def test_first_boot_starts_the_run_counts_and_powers_off_with_the_alarm(self):
        fx = self.fixture()
        self.assertEqual(self.boot(fx).returncode, 0)
        st = self.state(fx)
        self.assertEqual((st["state"], st["cycle"], st["phase"], st["mode"], st["cycles"]),
                         ("running", "1", "off", "probe", "250"))
        self.assertEqual(st["off_epoch"], str(RTC_START))
        log = self.log(fx)
        self.assertEqual(log[0], f"run {RTC_START} started: 250 cycles, mode probe")
        self.assertEqual(log[1], "cycle=1 prekernel_ms=677 first_frame=0.68 record=boot-00001 how=new back_after_s=- "
                                 "boot_mode=coldboot charger=1 battery=89 mode=probe")
        self.assertEqual(self.shutdowns(fx), ["shutdown.sh poweroff"])
        # The alarm, set last: 4 s ahead plus the second it is set in, after clearing any.
        self.assertEqual(fx.read("sys/class/rtc/rtc0/wakealarm"), f"{RTC_START + 5}\n")
        self.assertIn(f"pp_soak: alarm at {RTC_START + 5}, now {RTC_START}", fx.read("dev/kmsg"))
        # Two short BOOT writes besides the record, each under the logger's lock, unmounted again.
        cmds = fx.commands()
        self.assertEqual(sum(c.startswith("mount -t vfat -o rw,noatime") for c in cmds), 3)
        self.assertEqual(sum(c.startswith("umount") for c in cmds), 3)
        self.assertFalse(fx.exists("run/paperplane/log.lock"))

    def test_alarm_power_ons_to_the_end_then_the_menu_stays(self):
        fx = self.fixture()
        env = {"SOAKTEST_CYCLES": "3"}
        self.boot(fx, **env)
        for _ in range(2):
            self.new_boot(fx, 9)
            self.boot(fx, **env)
            self.assertEqual(self.shutdowns(fx), ["shutdown.sh poweroff"])
        self.assertEqual(self.state(fx)["mode"], "alarm")
        self.new_boot(fx, 8)
        self.boot(fx, **env)
        self.assertEqual(self.shutdowns(fx), [], "the run is over: the menu stays")
        self.assertEqual(self.state(fx)["state"], "done")
        self.assertEqual(fx.read("sys/class/rtc/rtc0/wakealarm"), "0\n", "no alarm left set")
        log = self.log(fx)
        self.assertIn("the RTC alarm started the unit 9 s after the power-off: cold power-ons from now on", log)
        cycles = [l for l in log if l.startswith("cycle=")]
        self.assertEqual([l.split()[0] for l in cycles], ["cycle=1", "cycle=2", "cycle=3"])
        self.assertIn("record=boot-00003 how=alarm back_after_s=9", cycles[2])
        self.assertEqual(log[-1], "done: 3 cycles")
        # Later boots: nothing happens, nothing is written.
        self.new_boot(fx, 600)
        self.boot(fx, **env)
        self.assertEqual(self.shutdowns(fx), [])
        self.assertEqual(self.log(fx), log)

    def test_no_start_by_the_alarm_on_cycle_1_means_reboots(self):
        fx = self.fixture()
        self.boot(fx)
        self.new_boot(fx, 95)
        self.boot(fx, SOAKTEST_OFF_S="0")
        self.assertEqual(self.shutdowns(fx), ["shutdown.sh reboot"])
        self.assertFalse(fx.exists("run/paperplane/soaktest.alarm"))
        self.assertEqual(self.state(fx)["mode"], "reboot")
        self.assertIn("the unit did not start by its RTC alarm (back after 95 s): reboots from now on", self.log(fx))
        self.new_boot(fx, 6, warm=True)
        self.boot(fx, SOAKTEST_OFF_S="0")
        self.assertEqual(self.shutdowns(fx), ["shutdown.sh reboot"])
        self.assertIn("cycle=3", self.log(fx)[-1])
        self.assertIn("how=reboot back_after_s=6 boot_mode=normal", self.log(fx)[-1])
        # A reboot that hung, started by hand much later: the count stops there.
        self.new_boot(fx, 400)
        self.boot(fx, SOAKTEST_OFF_S="0")
        self.assertEqual(self.shutdowns(fx), [])
        self.assertEqual(self.log(fx)[-1], "stopped at cycle 3: the reboot after cycle 3 did not come back by itself "
                                           "(back after 400 s)")

    def test_a_late_start_after_the_alarm_worked_ends_the_run(self):
        fx = self.fixture()
        self.boot(fx)
        self.new_boot(fx, 9)
        self.boot(fx)
        self.new_boot(fx, 300)
        self.boot(fx)
        self.assertEqual(self.shutdowns(fx), [])
        st = self.state(fx)
        self.assertEqual((st["state"], st["cycle"]), ("stopped", "2"))
        self.assertEqual(self.log(fx)[-1], "stopped at cycle 2: the unit did not start by its RTC alarm after "
                                           "cycle 2 (back after 300 s)")

    def test_a_cycle_that_never_reached_its_power_off_ends_the_run(self):
        fx = self.fixture()
        self.boot(fx)
        # The boot of cycle 2 froze in its window; the unit was started again by hand.
        self.new_boot(fx, 9)
        text = fx.read("run/paperplane-boot/logs/soak-state.txt")
        fx.write("run/paperplane-boot/logs/soak-state.txt", text.replace("phase=off", "phase=window"))
        self.boot(fx)
        self.assertEqual(self.shutdowns(fx), [])
        self.assertEqual(self.state(fx)["state"], "stopped")
        self.assertIn("cycle 1 did not reach its power-off (it was at: window)", self.log(fx)[-1])

    def test_a_record_that_is_not_saved_ends_the_run(self):
        fx = self.fixture()
        self.boot(fx, FAKE_RECORD_FAIL="1")
        self.assertEqual(self.shutdowns(fx), [])
        self.assertEqual(self.state(fx)["state"], "stopped")
        self.assertIn("record=none", self.log(fx)[-2])
        self.assertEqual(self.log(fx)[-1], "stopped at cycle 1: the record: failed: FAILED: cannot mount /dev/mmcblk0p1")

    def test_no_first_frame_ends_the_run(self):
        fx = self.fixture()
        os.unlink(os.path.join(fx.run, "menu_first_draw"))
        self.boot(fx, SOAKTEST_FRAME_WAIT="3")
        self.assertEqual(self.shutdowns(fx), [])
        self.assertEqual(self.log(fx)[-1], "stopped at cycle 1: no first frame within 0 s")

    def test_soak_again_on_games_starts_a_new_run(self):
        fx = self.fixture()
        self.boot(fx, SOAKTEST_CYCLES="1")
        self.new_boot(fx, 9)
        self.boot(fx, SOAKTEST_CYCLES="1")
        self.assertEqual(self.state(fx)["state"], "done")
        self.new_boot(fx, 50)
        fx.write("mnt/games/PaperPlane/soak-again.txt", "")
        fx.write("sys/class/rtc/rtc0/since_epoch", f"{RTC_START + 1000}\n")
        self.boot(fx, SOAKTEST_CYCLES="1")
        self.assertFalse(fx.exists("mnt/games/PaperPlane/soak-again.txt"))
        st = self.state(fx)
        self.assertEqual((st["state"], st["cycle"], st["mode"], st["run"]), ("running", "1", "probe", str(RTC_START + 1000)))
        self.assertIn(f"run {RTC_START + 1000} started: 1 cycles, mode probe", self.log(fx))
        self.assertEqual(self.shutdowns(fx), ["shutdown.sh poweroff"])

    def test_without_an_rtc_alarm_the_run_reboots(self):
        fx = self.fixture()
        os.unlink(os.path.join(fx.root, "sys/class/rtc/rtc0/wakealarm"))
        self.boot(fx, SOAKTEST_OFF_S="0")
        self.assertEqual(self.state(fx)["mode"], "reboot")
        self.assertEqual(self.shutdowns(fx), ["shutdown.sh reboot"])

    def test_any_button_stops_the_run_and_the_menu_stays(self):
        fx = self.fixture()
        fx.write("proc/bus/input/devices", 'N: Name="GO-Super Gamepad"\nH: Handlers=event2 js0\n')
        os.mkfifo(os.path.join(fx.root, "dev/input/event2"))
        proc = subprocess.Popen([os.path.join(fx.lib, "soaktest"), "boot"],
                                env=fx.env(**dict(self.FAST, SOAKTEST_WINDOW="600",
                                                  FAKE_DMESG=os.path.join(fx.root, "dmesg.txt"))),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        fx.procs.append(proc)
        ds.wait_until(lambda: self.state(fx).get("phase") == "window", "the window")
        pad = os.open(os.path.join(fx.root, "dev/input/event2"), os.O_RDWR)
        self.addCleanup(os.close, pad)
        os.write(pad, ds.event_bytes(1, 0, 3, 0, 1200) + ds.event_bytes(1, 0, 1, 305, 0) + KEY_A)
        self.assertEqual(proc.wait(ds.TIMEOUT), 0)
        self.assertEqual(self.shutdowns(fx), [])
        self.assertEqual(self.state(fx)["state"], "stopped")
        self.assertEqual(self.log(fx)[-1], "stopped at cycle 1: a button (code=305 node=event2)")

    # ----------------------------------------------------------------- hooks

    def hooked(self, name):
        """system/'s script name with the soak image's calls added, as the builder adds them (add_soak_hooks)."""
        stage = self.enterContext(__import__("tempfile").TemporaryDirectory())
        for script in ("boot.sh", "shutdown.sh"):
            os.makedirs(os.path.join(stage, "lib", "paperplane"), exist_ok=True)
            shutil.copy(os.path.join(SYSTEM, "lib", "paperplane", script), os.path.join(stage, "lib", "paperplane"))
        self.assertEqual(common.add_soak_hooks(stage), ["/lib/paperplane/boot.sh", "/lib/paperplane/shutdown.sh"])
        with open(os.path.join(stage, "lib", "paperplane", name)) as fh:
            return fh.read()

    def test_a_plain_image_carries_no_soak_call(self):
        for name in ("boot.sh", "shutdown.sh"):
            with open(os.path.join(SYSTEM, "lib", "paperplane", name)) as fh:
                self.assertNotIn("soaktest", fh.read(), name)

    def test_boot_sh_starts_it_on_a_soak_image(self):
        text = self.hooked("boot.sh")
        line = '    "$LIB/soaktest" boot &\n'
        self.assertEqual(text.count(line), 1)
        self.assertLess(text.index("    reboot_test_early\n"), text.index(line))
        self.assertLess(text.index(line), text.index("    wifi_timer\n"))
        self.assertEqual(ds.subprocess.run(["sh", "-n"], input=text, text=True).returncode, 0)

    def test_a_slot_test_image_starts_slottest_beside_the_soak_test(self):
        """A kit's "slot_test": true: one call in boot.sh after the reboot test's early step (add_slot_test_hooks), with
        slottest on the root (a stand-in here); with the soak test too, both calls."""
        stage = self.enterContext(__import__("tempfile").TemporaryDirectory())
        lib = os.path.join(stage, "lib", "paperplane")
        os.makedirs(lib)
        for script in ("boot.sh", "shutdown.sh"):
            shutil.copy(os.path.join(SYSTEM, "lib", "paperplane", script), lib)
        with self.assertRaisesRegex(common.BuildError, "the slot test needs /lib/paperplane/slottest"):
            common.add_slot_test_hooks(stage)
        with open(os.path.join(lib, "slottest"), "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        self.assertEqual(common.add_slot_test_hooks(stage), ["/lib/paperplane/boot.sh"])
        self.assertEqual(common.add_soak_hooks(stage), ["/lib/paperplane/boot.sh", "/lib/paperplane/shutdown.sh"])
        with open(os.path.join(lib, "boot.sh")) as fh:
            text = fh.read()
        line = '    "$LIB/slottest" boot &\n'
        self.assertEqual(text.count(line), 1)
        self.assertEqual(text.count('    "$LIB/soaktest" boot &\n'), 1)
        self.assertLess(text.index("    reboot_test_early\n"), text.index(line))
        self.assertLess(text.index(line), text.index("    wifi_timer\n"))
        self.assertEqual(ds.subprocess.run(["sh", "-n"], input=text, text=True).returncode, 0)
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")) as fh:
            self.assertNotIn("slottest", fh.read(), "a plain image carries no slot test call")
        self.assertIn("lib/paperplane/slottest", common.root_skip({"text_menu": False, "reboot_test": False}))

    def test_an_anchor_that_is_not_there_once_is_refused(self):
        stage = self.enterContext(__import__("tempfile").TemporaryDirectory())
        os.makedirs(os.path.join(stage, "lib", "paperplane"))
        for script, text in (("boot.sh", "    reboot_test_early\n    reboot_test_early\n"), ("shutdown.sh", "x\n")):
            with open(os.path.join(stage, "lib", "paperplane", script), "w") as fh:
                fh.write(text)
        with self.assertRaisesRegex(common.BuildError, "anchor"):
            common.add_soak_hooks(stage)

    def test_boot_record_keeps_a_whole_run(self):
        fx = self.fixture()
        code = '. "$PAPERPLANE_LIB/boot-record.sh"; echo "keep=$ROTATE_KEEP"'
        self.assertIn("keep=300", fx.source_and_run(code).stdout)
        os.unlink(os.path.join(fx.lib, "soaktest"))
        self.assertIn("keep=100", fx.source_and_run(code).stdout)

    def test_shutdown_sets_the_alarm_last_and_only_when_asked(self):
        for asked in (True, False):
            with self.subTest(asked=asked):
                fx = self.fixture()
                fx.install_script("shutdown.sh", self.hooked("shutdown.sh"))
                if asked:
                    fx.write("run/paperplane/soaktest.alarm", "")
                fx.call([os.path.join(fx.lib, "shutdown.sh"), "poweroff"], stdin=subprocess.DEVNULL, text=False,
                        env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="60", SOAKTEST_OFF_S="4"))
                last = [c for c in fx.commands() if c.startswith("kmsg at poweroff")]
                self.assertEqual(len(last), 1)
                if asked:
                    self.assertEqual(last[0], f"kmsg at poweroff: pp_soak: alarm at {RTC_START + 5}, now {RTC_START}")
                    self.assertEqual(fx.read("sys/class/rtc/rtc0/wakealarm"), f"{RTC_START + 5}\n")
                else:
                    self.assertIn("pp_shutdown: poweroff -f now", last[0])
                    self.assertEqual(fx.read("sys/class/rtc/rtc0/wakealarm"), "")


if __name__ == "__main__":
    unittest.main()
