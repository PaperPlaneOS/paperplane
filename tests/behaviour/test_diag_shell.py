#!/usr/bin/env python3
"""Host tests for the image's shell scripts, using stand-ins.

Run with: python3 -I tests/behaviour/test_diag_shell.py

The scripts run under macOS dash and bash 3.2 (whose timed-out read returns 1, as BusyBox ash's does) against a
fixture tree: PAPERPLANE_ROOT replaces /proc, /sys, /dev and /run, stand-ins replace mount, stty, dmesg, BusyBox and
the like, and FIFOs stand in for /dev/input/eventN. Nothing here exercises the kernel or the hardware.
Class RealBusyBox runs the supervisor under the pinned aarch64 BusyBox in an arm64 Docker container (setsid,
process-group kill, ash's wait); it is skipped without Docker.
"""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import exec_cache  # noqa: E402  stand-ins written once, linked into each fixture (macOS's first-exec check)
from procgroup import end_group  # noqa: E402  a group killed until it is empty
import lifeline  # noqa: E402  (a container that ends with this process)
SYSTEM = os.path.join(ROOT, "system")
# The A10 Mini V4's /proc/bus/input as the device reports it (tests/fixtures/a10mini-v4-input/README.md).
EVIDENCE_INPUT = os.path.join(ROOT, "tests", "fixtures", "a10mini-v4-input", "input.txt")
DASH = "/bin/dash"
BASH = "/bin/bash"
SHELLS = (DASH, BASH)
BUILD_ID = "d1-testtest"
_V4_FACTS = []


def uboot_slot() -> str:
    """The uboot.img of variant T4, every RK3326 device's U-Boot: tools/build_loader_rk3326.sh's build in
    work/loader-build/rk3326/t4/, checked against its pin; the test is skipped without it."""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import locks
    variant = locks.read(ROOT, "chips/rk3326/chip.json")["u_boot"]["variants"]["T4"]
    path = os.path.join(ROOT, variant["default_dir"], variant["loader"], "uboot.img")
    if not os.path.isfile(path):
        raise unittest.SkipTest(f"no {path}: tools/build_loader_rk3326.sh {variant['loader']}")
    with open(path, "rb") as fh:
        if hashlib.sha256(fh.read()).hexdigest() != variant["sha256"]:
            raise unittest.SkipTest(f"{path} is not the pinned build: tools/build_loader_rk3326.sh {variant['loader']}")
    return path


def v4_facts():
    """The V4's facts file and hooks as tools/build_image.py writes them on the root: (facts text, hooks text). Every
    fixture holds both, as the V4 image does."""
    if not _V4_FACTS:
        spec = importlib.util.spec_from_file_location("bdi_facts", os.path.join(ROOT, "image", "boot", "rockchip.py"))
        bdi = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bdi)
        pins = bdi.load_pins()
        facts = sys.modules["image.common"].load_device_facts(os.path.join(ROOT, pins["device"]["path"]), pins)
        _V4_FACTS.extend([facts["text"], facts["hooks"]["text"]])
    return tuple(_V4_FACTS)
# Hang guards only, never a result's judge: a subprocess or a wait for an event fails only after TIMEOUT; the
# power-off tests' own waits are checked by the script's counts.
TIMEOUT = 120
HANG_GUARD_S = 60


STUBS = {
    "mount": """
echo "mount $*" >>"$PAPERPLANE_TEST_LOG"
case " $* " in *" -o rw,noatime "*) [ -z "${FAKE_MOUNT_RW_FAIL:-}" ] || exit 1 ;; esac
case " $* " in *"/run/paperplane-games "*) [ -z "${FAKE_MOUNT_GAMES_FAIL:-}" ] || exit 1 ;; esac
[ -z "${FAKE_MOUNT_FAIL:-}" ]
""",
    "umount": """
echo "umount $*" >>"$PAPERPLANE_TEST_LOG"
[ -z "${FAKE_UMOUNT_FAIL:-}" ] || [ "$1" = -l ]
""",
    "stty": """
echo "stty $*" >>"$PAPERPLANE_TEST_LOG"
""",
    "sync": """
echo "sync${*:+ $*}" >>"$PAPERPLANE_TEST_LOG"
""",
    "dmesg": """
[ -z "${FAKE_DMESG_FAIL:-}" ] || exit 4
echo "[    0.000000] fake kernel log"
[ -n "${FAKE_DMESG:-}" ] && [ -r "$FAKE_DMESG" ] && cat "$FAKE_DMESG"
# The RK817 debug file's answers (rk808.c rk8xx_dbg_store), after the kernel log lines.
if [ -n "${FAKE_RK8XX:-}" ]; then
    while IFS= read -r l; do echo "[    9.000000] $l"; done <"$PAPERPLANE_ROOT/dev/kmsg"
    for r in b3 f4; do echo "[    9.100000] cmd : r $r"; echo "[    9.100000] $r 1f"; done
fi
exit 0
""",
    "uname": """
echo "Linux fake 7.2.0-pp1-g7 aarch64"
""",
    "setsid": """
exec "$@"
""",
    "insmod": """
echo "insmod $*" >>"$PAPERPLANE_TEST_LOG"
[ -z "${FAKE_INSMOD_FAIL:-}" ]
""",
    "killall": """
echo "killall $*" >>"$PAPERPLANE_TEST_LOG"
""",
    "renice": """
echo "renice $*" >>"$PAPERPLANE_TEST_LOG"
""",
    "pidof": """
echo "pidof $*" >>"$PAPERPLANE_TEST_LOG"
exit 0
""",
    "amixer": """
echo "amixer $*" >>"$PAPERPLANE_TEST_LOG"
""",
    "fake-busybox": """
echo "busybox $*" >>"$PAPERPLANE_TEST_LOG"
case $1 in
    sync) exit 0 ;;
    devmem) echo "0x0000000${FAKE_DEVMEM_VALUE:-1}" ;;
    sh) shift; exec /bin/dash "$@" ;;
    sleep) shift; exec sleep "$@" ;;
    sed) shift; exec sed "$@" ;;
    reboot|poweroff) echo "kmsg at $1: $(tail -n 1 "$PAPERPLANE_ROOT/dev/kmsg" 2>/dev/null)" >>"$PAPERPLANE_TEST_LOG" ;;
esac
exit "${FAKE_BUSYBOX_RC:-0}"
""",
}


def event_bytes(sec, usec, ev_type, code, value):
    return struct.pack("<QQHHi", sec, usec, ev_type, code, value)


class Fixture:
    """A fake root plus a copy of system/ whose shebangs point at the shell under test."""

    def __init__(self, shell):
        self.shell = shell
        self.dir = tempfile.mkdtemp(prefix="paperplane-")
        self.root = os.path.join(self.dir, "root")
        self.lib = os.path.join(self.dir, "lib")
        self.stubs = os.path.join(self.dir, "stubs")
        self.log = os.path.join(self.dir, "commands.log")
        self.tty = os.path.join(self.root, "dev", "tty1")
        self.run = os.path.join(self.root, "run", "paperplane")
        self.procs = []
        for sub in ("proc/bus/input", "proc/device-tree", "sys/class/power_supply/battery",
                    "sys/class/power_supply/rk817-charger",
                    "sys/class/backlight/backlight", "dev/input", "run", "tmp", "etc"):
            os.makedirs(os.path.join(self.root, sub))
        os.makedirs(self.lib)
        os.makedirs(self.stubs)
        # The device's facts and hooks, as on the V4's root (/etc/paperplane-device, lib/device-hooks.sh).
        facts, hooks = v4_facts()
        self.write("etc/paperplane-device", facts)
        with open(os.path.join(self.lib, "device-hooks.sh"), "w") as fh:
            fh.write(hooks)

        for name in os.listdir(os.path.join(SYSTEM, "lib", "paperplane")):
            # The soak, slot and sleep tests and the Bluetooth audio measurement are only on their kits' images: their
            # own tests (test_soak.py, test_bootctl.py, test_sleeptest.py, test_btaudio.py) install them.
            if name in (".DS_Store", "soaktest", "slottest", "sleeptest", "btaudiolog"):
                continue
            with open(os.path.join(SYSTEM, "lib", "paperplane", name)) as fh:
                self.install_script(name, fh.read())
        for name, body in STUBS.items():
            self.write_exec(os.path.join(self.stubs, name), f"#!{DASH}\n{body}")

        self.write("proc/uptime", "3.50 3.00\n")
        # A test boot (pp_testlog=1): the boot record is written.
        # Class TestBootGate covers a plain boot.
        self.write("proc/cmdline", "root=/dev/mmcblk0p2 rootwait ro init=/init fbcon=rotate:2 pp_testlog=1\n")
        self.write("proc/mounts", "/dev/root / ext4 ro 0 0\ndevtmpfs /dev devtmpfs rw 0 0\n")
        self.write("proc/bus/input/devices", "")
        self.write("proc/device-tree/model", "YMC A10Mini V4\0")
        self.write("sys/class/power_supply/battery/capacity", "89\n")
        self.write("sys/class/power_supply/battery/status", "Discharging\n")
        # Linux 7.2's rk817 driver: the battery's voltage_avg, no voltage_now; the charger
        # rk817-charger (type USB) with online; no usb/ or ac/.
        self.write("sys/class/power_supply/battery/type", "Battery\n")
        self.write("sys/class/power_supply/battery/voltage_avg", "3783000\n")
        self.write("sys/class/power_supply/rk817-charger/type", "USB\n")
        self.write("sys/class/power_supply/rk817-charger/online", "0\n")
        self.write("sys/class/backlight/backlight/brightness", "80\n")
        self.write("sys/class/backlight/backlight/max_brightness", "160\n")
        self.write("sys/class/backlight/backlight/bl_power", "0\n")
        self.write("dev/tty1", "")
        self.build_id_file = os.path.join(self.dir, "build-id")
        with open(self.build_id_file, "w") as fh:
            fh.write(BUILD_ID + "\n")
        open(self.log, "w").close()

    def env(self, **extra):
        env = {
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "PAPERPLANE_PATH": f"{self.stubs}:/usr/bin:/bin",
            "PAPERPLANE_ROOT": self.root,
            "PAPERPLANE_LIB": self.lib,
            "PAPERPLANE_BUSYBOX": os.path.join(self.stubs, "fake-busybox"),
            "PAPERPLANE_BUILD_ID_FILE": self.build_id_file,
            "PAPERPLANE_TEST_LOG": self.log,
        }
        env.update(extra)
        return env

    def write(self, rel, text):
        with open(os.path.join(self.root, rel), "w") as fh:
            fh.write(text)

    def read(self, rel):
        with open(os.path.join(self.root, rel), "r", errors="replace") as fh:
            return fh.read()

    def exists(self, rel):
        return os.path.exists(os.path.join(self.root, rel))

    def write_exec(self, path, text):
        exec_cache.install(path, text)

    def install_script(self, name, text):
        lines = text.split("\n")
        if lines[0].startswith("#!"):
            lines[0] = f"#!{self.shell}"
        self.write_exec(os.path.join(self.lib, name), "\n".join(lines))

    def stub_script(self, name, body):
        """Replaces a script in the fixture's lib with a dash stand-in."""
        self.write_exec(os.path.join(self.lib, name), f"#!{DASH}\n{body}\n")

    def commands(self):
        with open(self.log) as fh:
            return fh.read().splitlines()

    def spawn(self, script, *args, stdout=None, **env):
        out = stdout if stdout is not None else subprocess.DEVNULL
        proc = subprocess.Popen([os.path.join(self.lib, script)] + list(args),
                                env=self.env(**env), stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        self.procs.append(proc)
        return proc

    def call(self, argv, input=None, timeout=TIMEOUT, env=None, stdin=None, text=True):
        """subprocess.run(capture_output=True, text=text) in a session of its own, kept in procs: whatever
        it leaves running in the background (the host's setsid stub starts nothing apart; shutdown.sh's
        watchdog) ends at cleanup."""
        proc = subprocess.Popen(argv, env=self.env() if env is None else env,
                                stdin=subprocess.PIPE if input is not None else stdin,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=text, start_new_session=True)
        self.procs.append(proc)
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            end_group(proc.pid)
            proc.communicate()
            raise
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)

    def source_and_run(self, code, stdin=None):
        script = f'. "$PAPERPLANE_LIB/common.sh"\n{code}\n'
        return self.call([self.shell, "-c", script], input=stdin)

    def prepare_run_dir(self):
        os.makedirs(self.run, exist_ok=True)
        for name in ("input.fifo", "log.fifo"):
            path = os.path.join(self.run, name)
            if not os.path.exists(path):
                os.mkfifo(path)

    def cleanup(self):
        # Each process's session: killed, its leader reaped, then killed again until empty (a child forked during
        # the first kill, such as boot.sh restarting a frontend or the text menu, can outlive it).
        for proc in self.procs:
            end_group(proc.pid)
            proc.wait()
            end_group(proc.pid)
        shutil.rmtree(self.dir, ignore_errors=True)


def wait_until(predicate, what, timeout=TIMEOUT):
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


GAMES_LINE = "/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n"


def games_mounted(fx, mode="rw"):
    """GAMES mounted at /mnt/games; returns its PaperPlane/logs."""
    os.makedirs(os.path.join(fx.root, "mnt", "games"), exist_ok=True)
    fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\ndevtmpfs /dev devtmpfs rw 0 0\n"
             + GAMES_LINE.replace(" rw ", f" {mode} "))
    return os.path.join(fx.root, "mnt", "games", "PaperPlane", "logs")


def games_partition(fx):
    """GAMES's partition present but not mounted; returns PaperPlane/logs where the logger mounts it."""
    fx.write("dev/mmcblk0p3", "")
    return os.path.join(fx.root, "run", "paperplane-games", "PaperPlane", "logs")


class CommonFunctions(unittest.TestCase):
    def setUp(self):
        self.fx = []

    def tearDown(self):
        for fx in self.fx:
            fx.cleanup()

    def fixture(self, shell):
        fx = Fixture(shell)
        self.fx.append(fx)
        return fx

    def test_device_facts_once_per_process_with_no_command(self):
        """common.sh device_facts: twice in one process with PATH=/nonexistent, the facts file read once and every key
        as written; a PP_FACTS_READ=1 from the environment (the kernel puts unknown command-line words there) does not
        stop the read; with no facts file and no hooks, no error and the keys unset."""
        code = ('PATH=/nonexistent\ndevice_facts; echo "rc=$?"; device_facts; echo "rc=$?"\n'
                'echo "title=${PP_TITLE-unset}"; command -v pp_dev_test_registers >/dev/null && echo hook; echo end\n')
        for shell in SHELLS:
            for env_flag in (False, True):
                with self.subTest(shell=shell, env_flag=env_flag):
                    fx = self.fixture(shell)
                    count = os.path.join(fx.dir, "count")
                    fx.write("etc/paperplane-device",
                             f"printf 'x\\n' >>'{count}'\n" + fx.read("etc/paperplane-device"))
                    env = fx.env(PP_FACTS_READ="1") if env_flag else None
                    r = fx.call([shell, "-c", f'. "$PAPERPLANE_LIB/common.sh"\n{code}'], env=env)
                    self.assertEqual((r.returncode, r.stderr), (0, ""))
                    title = re.search(r"(?m)^PP_TITLE='([^']*)'$", fx.read("etc/paperplane-device")).group(1)
                    self.assertEqual(r.stdout.splitlines(), ["rc=0", "rc=0", f"title={title}", "hook", "end"])
                    with open(count) as fh:
                        self.assertEqual(fh.read(), "x\n", "sourced once per process")
            fx = self.fixture(shell)
            os.remove(os.path.join(fx.root, "etc", "paperplane-device"))
            os.remove(os.path.join(fx.lib, "device-hooks.sh"))
            r = fx.call([shell, "-c", f'. "$PAPERPLANE_LIB/common.sh"\n{code}'])
            self.assertEqual((r.returncode, r.stderr, r.stdout.splitlines()), (0, "", ["rc=0", "rc=0", "title=unset", "end"]))

    def test_parse_input_devices_uses_names_not_numbers(self):
        text = """I: Bus=0000
N: Name="rk8xx_pwrkey"
P: Phys=rk8xx_pwrkey/input0
H: Handlers=kbd event7 dmcfreq cpufreq
B: EV=3

N: Name="GO-Super Gamepad"
H: Handlers=js0 event12 dmcfreq cpufreq

N: Name="no event handler"
H: Handlers=kbd
"""
        for shell in SHELLS:
            result = self.fixture(shell).source_and_run("parse_input_devices", stdin=text)
            self.assertEqual(result.stdout,
                             "event7\trk8xx_pwrkey\nevent12\tGO-Super Gamepad\n", shell)

    def test_parse_input_devices_on_the_real_evidence(self):
        with open(EVIDENCE_INPUT) as fh:
            text = fh.read().split("/proc/bus/input/handlers:")[0]
        for shell in SHELLS:
            result = self.fixture(shell).source_and_run("parse_input_devices", stdin=text)
            self.assertEqual(result.stdout.splitlines(), [
                "event0\trk8xx_pwrkey",
                "event1\trockchip,rk817-codec Headphones",
                "event2\tGO-Super Gamepad",
                "event3\todroidgo3-keys",
            ], shell)

    def test_parse_event_fields_and_negative_value(self):
        for shell in SHELLS:
            fx = self.fixture(shell)
            for fields in ((1794009600, 123456, 1, 305, 1), (5, 999999, 3, 16, -1),
                           (0, 0, 0, 0, 0), (7, 1, 1, 116, 0)):
                raw = " ".join(str(b) for b in event_bytes(*fields))
                result = fx.source_and_run(
                    f'parse_event {raw} && echo "$EV_SEC $EV_USEC $EV_TYPE $EV_CODE $EV_VALUE"')
                self.assertEqual(result.stdout.strip(), " ".join(map(str, fields)), shell)

    def test_parse_event_rejects_bad_input(self):
        for shell in SHELLS:
            fx = self.fixture(shell)
            self.assertEqual(fx.source_and_run("parse_event 1 2 3").returncode, 1, shell)
            self.assertEqual(fx.source_and_run("parse_event").returncode, 1, shell)
            bad = " ".join(["1"] * 23 + ["x"])
            self.assertEqual(fx.source_and_run(f"parse_event {bad}").returncode, 1, shell)

    def test_key_names_follow_device_tree(self):
        expected = {305: "A", 304: "B", 544: "DPAD-UP", 545: "DPAD-DOWN", 546: "DPAD-LEFT",
                    547: "DPAD-RIGHT", 116: "POWER", 704: "SELECT", 705: "START", 307: "X", 308: "Y", 708: "F",
                    316: "MENU", 9999: "other"}
        fx = self.fixture(DASH)
        for code, name in expected.items():
            self.assertEqual(fx.source_and_run(f'device_facts; key_name {code}; echo "$KEY_NAME"').stdout.strip(), name)
        # Select, Start, X and Y are the device's own codes (its facts): an H700's Select 314,
        # Start 315, X 308 and Y 307 (the buttons printed X and Y send each other's tree codes).
        fx.write("etc/paperplane-device", "PP_KEY_SELECT='314'\nPP_KEY_START='315'\nPP_KEY_X='308'\nPP_KEY_Y='307'\n")
        for code, name in ((314, "SELECT"), (315, "START"), (704, "other"), (705, "other"), (305, "A"),
                           (308, "X"), (307, "Y"), (316, "MENU")):
            self.assertEqual(fx.source_and_run(f'device_facts; key_name {code}; echo "$KEY_NAME"').stdout.strip(), name)
        # No facts: Select, Start, X and Y are not named (the codes differ by chip), the rest are.
        fx.write("etc/paperplane-device", "")
        for code, name in ((307, "other"), (308, "other"), (704, "other"), (305, "A")):
            self.assertEqual(fx.source_and_run(f'device_facts; key_name {code}; echo "$KEY_NAME"').stdout.strip(), name)

    def test_is_mounted(self):
        fx = self.fixture(DASH)
        self.assertEqual(fx.source_and_run("is_mounted /dev").returncode, 0)
        self.assertEqual(fx.source_and_run("is_mounted /run").returncode, 1)

    def test_mark_records_once(self):
        fx = self.fixture(DASH)
        fx.prepare_run_dir()
        fx.source_and_run("mark t3")
        self.assertEqual(fx.read("run/paperplane/t3"), "3.50\n")
        fx.write("proc/uptime", "9.00 1.00\n")
        fx.source_and_run("mark t3")
        self.assertEqual(fx.read("run/paperplane/t3"), "3.50\n")


class InputDaemon(unittest.TestCase):
    def run_case(self, shell):
        fx = Fixture(shell)
        try:
            fx.prepare_run_dir()
            fx.write("proc/bus/input/devices",
                     'N: Name="rk8xx_pwrkey"\nH: Handlers=kbd event0\n\n'
                     'N: Name="GO-Super Gamepad"\nH: Handlers=js0 event2\n')
            paths = {n: os.path.join(fx.root, "dev", "input", n) for n in ("event0", "event2")}
            writers = {}
            for name, path in paths.items():
                os.mkfifo(path)
                writers[name] = os.open(path, os.O_RDWR)
            fifo = os.open(os.path.join(fx.run, "input.fifo"), os.O_RDWR | os.O_NONBLOCK)

            fx.spawn("inputd.sh", PAPERPLANE_SCAN_COUNT="2", PAPERPLANE_SCAN_INTERVAL="0")
            wait_until(lambda: fx.exists("run/paperplane/readers/event2"), "reader start")

            # A press, then EV_SYN, which must not be forwarded.
            os.write(writers["event2"], event_bytes(100, 5, 1, 305, 1) + event_bytes(100, 5, 0, 0, 0))
            os.write(writers["event0"], event_bytes(101, 7, 1, 116, 1))
            os.write(writers["event2"], event_bytes(102, 9, 1, 544, 0))

            received = []

            def collect():
                try:
                    received.append(os.read(fifo, 4096))
                except BlockingIOError:
                    pass
                return b"".join(received).count(b"\n") >= 3

            wait_until(collect, "three forwarded events")
            lines = sorted(b"".join(received).decode().splitlines())
            self.assertEqual(lines, sorted([
                "E 100 5 1 305 1 event2 GO-Super Gamepad",
                "E 101 7 1 116 1 event0 rk8xx_pwrkey",
                "E 102 9 1 544 0 event2 GO-Super Gamepad",
            ]))
            self.assertIn("event2\tGO-Super Gamepad", fx.read("run/paperplane/input_devices"))

            # The device going away is reported, not silent.
            os.close(writers["event2"])
            received.clear()

            def collect_failure():
                try:
                    received.append(os.read(fifo, 4096))
                except BlockingIOError:
                    pass
                return b"F event2 read_ended" in b"".join(received)

            wait_until(collect_failure, "reader end report")
            os.close(writers["event0"])
            os.close(fifo)
        finally:
            fx.cleanup()

    def test_readers_under_dash(self):
        self.run_case(DASH)

    def test_readers_under_bash(self):
        self.run_case(BASH)


class Supervisor(unittest.TestCase):
    def boot(self, shell, menu_body, **env):
        fx = Fixture(shell)
        self.addCleanup(fx.cleanup)
        fx.stub_script("menu.sh", menu_body)
        fx.stub_script("inputd.sh", 'echo "inputd started" >>"$PAPERPLANE_TEST_LOG"')
        fx.stub_script("logger.sh", 'echo "logger started" >>"$PAPERPLANE_TEST_LOG"; exit 0')
        env.setdefault("PAPERPLANE_RESTART_DELAY", "0")
        env.setdefault("PAPERPLANE_T2", "3.48")
        return fx, fx.spawn("boot.sh", **env)

    def test_bounded_restart_then_visible_failure_then_idle(self):
        for shell in SHELLS:
            fx, proc = self.boot(shell, "exit 7")
            wait_until(lambda: fx.exists("run/paperplane/fatal"), "fatal record")
            wait_until(lambda: "PaperPlane could not start" in fx.read("dev/tty1"), "visible failure")
            self.assertEqual(len(fx.read("run/paperplane/menu_exits").splitlines()), 5, shell)
            self.assertIn("Menu failed 5 times", fx.read("run/paperplane/fatal"))
            self.assertIn(BUILD_ID, fx.read("dev/tty1"))
            self.assertIsNone(proc.poll(), "boot.sh must stay idle, not exit")
            time.sleep(0.3)
            self.assertEqual(len(fx.read("run/paperplane/menu_exits").splitlines()), 5,
                             "restarts must stop after the limit")

    def test_t2_and_t3_recorded_and_t3_before_menu(self):
        for shell in SHELLS:
            fx, _proc = self.boot(
                shell,
                '[ -e "$PAPERPLANE_ROOT/run/paperplane/t3" ] && echo "t3 before menu" >>"$PAPERPLANE_TEST_LOG"\nexit 1')
            wait_until(lambda: fx.exists("run/paperplane/fatal"), "fatal record")
            self.assertEqual(fx.read("run/paperplane/t2"), "3.48\n")
            self.assertEqual(fx.read("run/paperplane/t3"), "3.50\n")
            self.assertIn("t3 before menu", fx.commands())
            # Started in the background, through setsid: not necessarily before the menu.
            wait_until(lambda: "inputd started" in fx.commands(), "inputd")

    def test_long_runs_reset_the_failure_count(self):
        # Each of the first runs lasts 100 "seconds" of uptime.
        body = """
n=$(cat "$PAPERPLANE_ROOT/n" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" >"$PAPERPLANE_ROOT/n"
if [ "$n" -le 8 ]; then echo "$((n * 100)).00 1.00" >"$PAPERPLANE_ROOT/proc/uptime"; fi
exit 2
"""
        fx, _proc = self.boot(DASH, body)
        wait_until(lambda: fx.exists("run/paperplane/fatal"), "fatal record")
        self.assertGreater(len(fx.read("run/paperplane/menu_exits").splitlines()), 8)

    def test_only_expected_mounts_and_root_untouched(self):
        fx, _proc = self.boot(DASH, "exit 1")
        wait_until(lambda: fx.exists("run/paperplane/fatal"), "fatal record")
        mounts = [c for c in fx.commands() if c.startswith("mount")]
        self.assertEqual([m.split()[2] for m in mounts], ["tmpfs", "tmpfs", "sysfs", "tmpfs"])
        self.assertTrue(mounts[-1].endswith(os.path.join(fx.root, "dev", "shm")), mounts[-1])
        self.assertTrue(os.path.isdir(os.path.join(fx.root, "run", "user", "0")))
        self.assertTrue(all("remount" not in m for m in mounts))
        # devtmpfs is listed in the fixture's /proc/mounts, so it is left alone.
        self.assertIn("already mounted", fx.read("run/paperplane/notes"))

    def test_devtmpfs_mounted_when_missing(self):
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n")
        fx.stub_script("menu.sh", "exit 1")
        fx.stub_script("inputd.sh", "exit 0")
        fx.stub_script("logger.sh", "exit 0")
        fx.spawn("boot.sh", PAPERPLANE_RESTART_DELAY="0")
        wait_until(lambda: fx.exists("run/paperplane/fatal"), "fatal record")
        self.assertTrue(any("-t devtmpfs" in c for c in fx.commands()))

    def test_stty_disables_echo(self):
        fx, _proc = self.boot(DASH, "exit 1")
        wait_until(lambda: fx.exists("run/paperplane/fatal"), "fatal record")
        self.assertIn("stty -echo", fx.commands())


class FrontendSlot(unittest.TestCase):
    """frontend= on the command line, with stand-ins for the frontend and the menu."""

    def boot(self, shell, word, frontend=None, name=None, menu=None, inputd=None, **env):
        fx = Fixture(shell)
        self.addCleanup(fx.cleanup)
        extra = f" {word}" if word else ""
        fx.write("proc/cmdline", f"root=/dev/mmcblk0p2 rootwait ro init=/init{extra}\n")
        if frontend is not None:
            directory = os.path.join(fx.root, "frontend", name or "demo")
            os.makedirs(directory)
            fx.write_exec(os.path.join(directory, "start.sh"), f"#!{DASH}\n{frontend}\n")
        fx.stub_script("menu.sh", menu or 'echo "menu started" >>"$PAPERPLANE_TEST_LOG"; sleep 60')
        fx.stub_script("inputd.sh", inputd or 'echo "inputd started" >>"$PAPERPLANE_TEST_LOG"')
        fx.stub_script("logger.sh", 'echo "logger $*" >>"$PAPERPLANE_TEST_LOG"; exit 0')
        fx.stub_script("shutdown.sh", 'echo "shutdown $*" >>"$PAPERPLANE_TEST_LOG"; sleep 60')
        env.setdefault("PAPERPLANE_RESTART_DELAY", "0")
        env.setdefault("PAPERPLANE_T2", "1.20")
        env.setdefault("PAPERPLANE_FRONTENDS", os.path.join(fx.root, "frontend"))
        with open(os.path.join(fx.dir, "modules"), "w") as fh:
            fh.write("/lib/modules/7.2.0-pp1-g7/kernel/drivers/input/keyboard/gpio_keys.ko\n")
        env.setdefault("PAPERPLANE_MODULES_LIST", os.path.join(fx.dir, "modules"))
        return fx, fx.spawn("boot.sh", **env)

    LOG_RUN = 'echo "frontend ran" >>"$PAPERPLANE_TEST_LOG"'

    def test_a_panel_swap_starts_the_logger_before_the_settled_record(self):
        """After a boot that swapped the panel, the logger starts soon after the first frame (it writes the panel swap
        file), not at the settled record 10 s in."""
        fx, proc = self.boot(DASH, "frontend=demo pp_panel=high,detected=low,flag=0,swap=1", self.LOG_RUN + "\nsleep 60")
        wait_until(lambda: any(c.startswith("logger") for c in fx.commands()), "the logger")
        self.assertFalse(fx.exists("run/paperplane/t_settled"), "before the settled record")
        self.assertIsNone(proc.poll())

    def test_named_frontend_runs_instead_of_the_menu(self):
        for shell in SHELLS:
            fx, proc = self.boot(shell, "frontend=demo", self.LOG_RUN + "\nsleep 60")
            wait_until(lambda: "frontend ran" in fx.commands(), "frontend")
            self.assertNotIn("menu started", fx.commands())
            self.assertNotIn("inputd started", fx.commands(),
                             "readers would hold the devices and fill a FIFO nobody reads")
            self.assertEqual(fx.read("run/paperplane/frontend"), "demo\n")
            self.assertTrue(fx.exists("run/paperplane/t3"))
            self.assertIsNone(proc.poll())

    def test_no_start_line_on_screen_and_the_console_is_cleared(self):
        for shell in SHELLS:
            fx, _ = self.boot(shell, "frontend=demo", self.LOG_RUN + "\nsleep 60")
            wait_until(lambda: "frontend ran" in fx.commands(), "frontend")
            # The boot's first start leaves the console alone: any text here would have it take the panel, and the
            # start wait for it. Every later start blanks it.
            self.assertEqual(fx.read("dev/tty1"), "")

    def test_start_information_stays_in_the_log(self):
        fx, _ = self.boot(DASH, "frontend=demo", self.LOG_RUN + "\nsleep 60")
        wait_until(lambda: "frontend ran" in fx.commands(), "frontend")
        self.assertRegex(fx.read("run/paperplane/notes"),
                         rf"starting frontend demo \(build {BUILD_ID}\) at uptime \d")

    def test_restart_message_stays_on_screen(self):
        fx, _ = self.boot(DASH, "frontend=demo", "exit 7")
        wait_until(lambda: "menu started" in fx.commands(), "menu")
        screen = fx.read("dev/tty1")
        self.assertIn("\n PaperPlane: demo exited (rc=7). Restart 1 of 3...\n", screen)

    def test_console_log_level_is_lowered_before_anything_else_runs(self):
        for shell in SHELLS:
            fx = Fixture(shell)
            self.addCleanup(fx.cleanup)
            os.makedirs(os.path.join(fx.root, "proc", "sys", "kernel"))
            fx.write("proc/sys/kernel/printk", "4 4 1 7\n")
            # A stand-in mount sees the value the kernel holds at the first mount.
            fx.write_exec(os.path.join(fx.stubs, "mount"),
                          f'#!{DASH}\necho "mount printk=$(cat "$PAPERPLANE_ROOT/proc/sys/kernel/printk")" '
                          '>>"$PAPERPLANE_TEST_LOG"\n')
            fx.stub_script("menu.sh", 'echo "menu started" >>"$PAPERPLANE_TEST_LOG"\nsleep 60')
            fx.stub_script("inputd.sh", "exit 0")
            fx.stub_script("logger.sh", "exit 0")
            fx.spawn("boot.sh", PAPERPLANE_T2="1.20", PAPERPLANE_RESTART_DELAY="0",
                     PAPERPLANE_FRONTENDS=os.path.join(fx.root, "frontend"))
            wait_until(lambda: "menu started" in fx.commands(), "menu")
            self.assertEqual(fx.read("proc/sys/kernel/printk"), "1 4 1 7\n")
            self.assertTrue(fx.commands()[0].startswith("mount printk=1 4 1 7"), fx.commands())

    def test_missing_printk_file_does_not_stop_the_boot(self):
        fx, _ = self.boot(DASH, "frontend=demo", self.LOG_RUN + "\nsleep 60")
        wait_until(lambda: "frontend ran" in fx.commands(), "frontend")
        self.assertFalse(fx.exists("proc/sys/kernel/printk"))

    def test_modules_load_before_the_frontend_with_their_times(self):
        fx, _ = self.boot(DASH, "frontend=demo", self.LOG_RUN + "\nsleep 60")
        wait_until(lambda: "frontend ran" in fx.commands(), "frontend")
        commands = fx.commands()
        insmod = next(i for i, c in enumerate(commands) if c.startswith("insmod"))
        self.assertLess(insmod, commands.index("frontend ran"))
        self.assertTrue(commands[insmod].endswith("gpio_keys.ko"))
        self.assertEqual(fx.read("run/paperplane/modules").split()[2], "0")

    def test_failed_module_does_not_stop_the_frontend(self):
        fx, _ = self.boot(DASH, "frontend=demo", self.LOG_RUN + "\nsleep 60", FAKE_INSMOD_FAIL="1")
        wait_until(lambda: "frontend ran" in fx.commands(), "frontend")
        self.assertNotEqual(fx.read("run/paperplane/modules").split()[2], "0")

    def test_frontend_gets_the_documented_environment(self):
        body = ('{ echo "$PAPERPLANE_FRONTEND"; echo "$PAPERPLANE_REQUEST"; echo "$PAPERPLANE_GAMES"; echo "$PAPERPLANE_RUN"; '
                'echo "$PAPERPLANE_BUILD_ID"; echo "$HOME"; echo "$XDG_RUNTIME_DIR"; echo "$TMPDIR"; '
                '} >"$PAPERPLANE_ROOT/run/env"\nsleep 60')
        fx, _ = self.boot(DASH, "frontend=demo", body)
        wait_until(lambda: fx.exists("run/env") and fx.read("run/env").count("\n") == 8, "env")
        lines = fx.read("run/env").splitlines()
        self.assertEqual(lines[0], "demo")
        self.assertTrue(lines[1].endswith("run/paperplane/frontend_request"))
        self.assertTrue(lines[2].endswith("mnt/games"))
        self.assertEqual(lines[4], BUILD_ID)
        self.assertTrue(lines[6].endswith("run/user/0"))

    def test_no_word_or_diag_goes_straight_to_the_menu(self):
        for word in ("", "frontend=diag"):
            fx, _ = self.boot(DASH, word, self.LOG_RUN)
            wait_until(lambda: "menu started" in fx.commands(), "menu")
            wait_until(lambda: "inputd started" in fx.commands(), "inputd")
            self.assertNotIn("frontend ran", fx.commands())
            self.assertFalse(fx.exists("run/paperplane/frontend_status"), word)

    def test_modules_still_load_on_the_menu_route(self):
        fx, _ = self.boot(DASH, "")
        wait_until(lambda: "menu started" in fx.commands(), "menu")
        wait_until(lambda: any(c.startswith("insmod") for c in fx.commands()), "insmod")

    def test_missing_frontend_falls_back_visibly(self):
        fx, _ = self.boot(DASH, "frontend=nothere")
        wait_until(lambda: "menu started" in fx.commands(), "menu")
        self.assertIn("'nothere' not found", fx.read("run/paperplane/frontend_status"))

    def test_invalid_name_never_reaches_a_path(self):
        for bad in ("frontend=../../bin/sh", "frontend=Demo", "frontend=a/b"):
            fx, _ = self.boot(DASH, bad, self.LOG_RUN)
            wait_until(lambda: "menu started" in fx.commands(), "menu")
            self.assertIn("not valid", fx.read("run/paperplane/frontend_status"))
            self.assertNotIn("frontend ran", fx.commands())

    def test_last_word_wins(self):
        fx, _ = self.boot(DASH, "frontend=diag frontend=demo", self.LOG_RUN + "\nsleep 60")
        wait_until(lambda: "frontend ran" in fx.commands(), "frontend")

    def test_not_executable_falls_back(self):
        fx, _ = self.boot(DASH, "frontend=demo", self.LOG_RUN)
        wait_until(lambda: True, "nothing")
        fx2 = Fixture(DASH)
        self.addCleanup(fx2.cleanup)
        fx2.write("proc/cmdline", "root=/dev/mmcblk0p2 frontend=demo\n")
        directory = os.path.join(fx2.root, "frontend", "demo")
        os.makedirs(directory)
        with open(os.path.join(directory, "start.sh"), "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(os.path.join(directory, "start.sh"), 0o644)
        fx2.stub_script("menu.sh", 'echo "menu started" >>"$PAPERPLANE_TEST_LOG"; sleep 60')
        fx2.stub_script("inputd.sh", "exit 0")
        fx2.stub_script("logger.sh", "exit 0")
        fx2.spawn("boot.sh", PAPERPLANE_FRONTENDS=os.path.join(fx2.root, "frontend"))
        wait_until(lambda: "menu started" in fx2.commands(), "menu")

    def test_repeated_failure_stops_and_falls_back_to_the_menu(self):
        for shell in SHELLS:
            fx, proc = self.boot(shell, "frontend=demo", self.LOG_RUN + "\nexit 7")
            wait_until(lambda: "menu started" in fx.commands(), "menu")
            self.assertEqual(fx.commands().count("frontend ran"), 3)
            self.assertEqual(len(fx.read("run/paperplane/frontend_exits").splitlines()), 3)
            status = fx.read("run/paperplane/frontend_status")
            self.assertIn("failed 3 times", status)
            self.assertIn("rc=7", status)
            self.assertIn("logger frontend-exit", " ".join(fx.commands()) + " logger frontend-exit")
            self.assertIsNone(proc.poll())
            self.assertFalse(fx.exists("run/paperplane/fatal"), "the menu is the recovery, not a failure")

    def test_long_runs_reset_the_failure_count(self):
        body = """
n=$(cat "$PAPERPLANE_ROOT/n" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" >"$PAPERPLANE_ROOT/n"
if [ "$n" -le 6 ]; then echo "$((n * 100)).00 1.00" >"$PAPERPLANE_ROOT/proc/uptime"; fi
exit 2
"""
        fx, _ = self.boot(DASH, "frontend=demo", body)
        wait_until(lambda: "menu started" in fx.commands(), "menu")
        self.assertGreater(len(fx.read("run/paperplane/frontend_exits").splitlines()), 6)

    def test_cannot_start_goes_to_the_menu_at_once_with_the_reason(self):
        body = ('printf "no game partition\\n" >"$PAPERPLANE_RUN/frontend_reason"\n' + self.LOG_RUN + "\nexit 78")
        fx, _ = self.boot(DASH, "frontend=demo", body)
        wait_until(lambda: "menu started" in fx.commands(), "menu")
        self.assertEqual(fx.commands().count("frontend ran"), 1)
        self.assertIn("no game partition", fx.read("run/paperplane/frontend_status"))

    def test_requests(self):
        for request, expected in (("poweroff", "shutdown poweroff"), ("reboot", "shutdown reboot")):
            body = f'printf "{request}\\n" >"$PAPERPLANE_REQUEST"\nexit 0'
            fx, _ = self.boot(DASH, "frontend=demo", body)
            wait_until(lambda: expected in fx.commands(), expected)
            self.assertNotIn("menu started", fx.commands())

    def test_a_power_off_request_leaves_the_record_to_shutdown_sh(self):
        # A record started at the frontend's exit would race shutdown.sh's GAMES unmount.
        for request in ("poweroff", "reboot"):
            body = f'printf "{request}\\n" >"$PAPERPLANE_REQUEST"\nexit 0'
            fx, _ = self.boot(DASH, "frontend=demo pp_testlog=1", body)
            wait_until(lambda: f"shutdown {request}" in fx.commands(), request)
            self.assertFalse([c for c in fx.commands() if c.startswith("logger")], request)
        fx, _ = self.boot(DASH, "frontend=demo pp_testlog=1", self.LOG_RUN + "\nexit 0")
        wait_until(lambda: any(c.startswith("logger") for c in fx.commands()), "the record of any other exit")

    def test_menu_request_opens_the_menu_without_a_failure(self):
        fx, _ = self.boot(DASH, "frontend=demo", 'printf "menu\\n" >"$PAPERPLANE_REQUEST"\nexit 0')
        wait_until(lambda: "menu started" in fx.commands(), "menu")
        self.assertIn("Opened from frontend", fx.read("run/paperplane/frontend_status"))
        self.assertNotIn("failure", fx.read("run/paperplane/notes"))

    def test_without_the_text_menu_a_frontend_problem_shows_the_failure_screen(self):
        """An image without menu.sh: a menu request, or three failures, end on the failure
        screen with the reason; the frontend is not started again."""
        for body, reason in (('printf "menu\\n" >"$PAPERPLANE_REQUEST"\nexit 0',
                              "Frontend 'demo' asked for the text menu, which this image does not have."),
                             ("exit 3", "Frontend 'demo' failed 3 times, last rc=3.")):
            fx, proc = self.boot(DASH, "frontend=demo", body + '\necho "frontend ran" >>"$PAPERPLANE_TEST_LOG"',
                                 PAPERPLANE_TEXT_MENU="/nonexistent/menu.sh")
            wait_until(lambda: "PaperPlane could not start" in fx.read("dev/tty1"), "the failure screen")
            # The stand-in logger writes no record: no line says where one is.
            self.assertIn(f"\n\n {reason}\n\n It is safe to turn the device off.\n", fx.read("dev/tty1"))
            self.assertNotIn("inputd started", fx.commands())
            runs = fx.commands().count("frontend ran")
            time.sleep(0.3)
            self.assertEqual(fx.commands().count("frontend ran"), runs, "not started again")
            self.assertIsNone(proc.poll(), "boot.sh stays idle")

    # "Back to <frontend>" in the text menu (menu.sh, boot.sh supervise_menu).
    BACK_FRONTEND = """
n=$(cat "$PAPERPLANE_ROOT/n" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" >"$PAPERPLANE_ROOT/n"
echo "frontend ran $n" >>"$PAPERPLANE_TEST_LOG"
if [ "$n" -eq 1 ]; then printf "menu\\n" >"$PAPERPLANE_REQUEST"; exit 0; fi
%s
"""
    # Before Back, the stand-in waits (up to 10 s) until its inputd has written its line, as the
    # real menu runs alongside inputd: otherwise, on a loaded host, boot.sh's KILL of the group
    # can come before the inputd stand-in has run at all, and the count below would be 0.
    WAIT_INPUTD = """
i=0
while [ "$(grep -c '^inputd started' "$PAPERPLANE_TEST_LOG")" -lt "%s" ] && [ "$i" -lt 200 ]; do
    sleep 0.05; i=$((i + 1))
done
"""
    BACK_MENU = """
if [ -r "$PAPERPLANE_ROOT/run/paperplane/frontend_back" ]; then
""" + WAIT_INPUTD % "1" + """
    echo "menu back=$(cat "$PAPERPLANE_ROOT/run/paperplane/frontend_back")" >>"$PAPERPLANE_TEST_LOG"
    printf "frontend\\n" >"$PAPERPLANE_ROOT/run/paperplane/menu_request"
    exit 0
fi
echo "menu started" >>"$PAPERPLANE_TEST_LOG"
sleep 60
"""

    def back_boot(self, shell, later):
        return self.boot(shell, "frontend=demo", self.BACK_FRONTEND % later, menu=self.BACK_MENU,
                         inputd='echo "inputd started $$" >>"$PAPERPLANE_TEST_LOG"\nexec sleep 60')

    def test_back_to_the_frontend_from_the_text_menu(self):
        for shell in SHELLS:
            fx, proc = self.back_boot(shell, "sleep 60")
            wait_until(lambda: "frontend ran 2" in fx.commands(), "the frontend again")
            cmds = fx.commands()
            self.assertIn("menu back=demo", cmds)
            self.assertLess(cmds.index("menu back=demo"), cmds.index("frontend ran 2"))
            # The menu's readers are gone before the frontend starts again.
            started = [c for c in cmds if c.startswith("inputd started")]
            self.assertEqual(len(started), 1, cmds)
            pid = int(started[0].split()[-1])
            wait_until(lambda: not os.path.exists(f"/proc/{pid}") and subprocess.run(
                ["kill", "-0", str(pid)], capture_output=True).returncode != 0, "inputd gone")
            self.assertFalse(fx.exists("run/paperplane/readers"))
            # Logged, and not counted as a menu failure; the way back is used up.
            self.assertRegex(fx.read("run/paperplane/notes"), r"text menu: back to frontend demo at uptime \d")
            self.assertRegex(fx.read("run/paperplane/menu_back"), r"^\d+\.\d+ demo\n$")
            self.assertFalse(fx.exists("run/paperplane/menu_exits"))
            self.assertFalse(fx.exists("run/paperplane/frontend_back"))
            self.assertFalse(fx.exists("run/paperplane/menu_request"))
            self.assertIn("logger menu-back", " ".join(cmds) + " logger menu-back")
            # A normal start: tty1 blanked (not at the boot's first start),
            # the start in the notes, the supervisor's count.
            self.assertEqual(fx.read("run/paperplane/notes").count("starting frontend demo"), 2)
            self.assertGreaterEqual(fx.read("dev/tty1").count("\033[2J"), 1)
            self.assertEqual(fx.read("run/paperplane/frontend_exits").count("\n"), 1)
            self.assertIsNone(proc.poll())

    def test_back_then_the_menu_again_offers_back_again(self):
        # The frontend asks for the menu every time: each Back is a key press, never a loop.
        body = 'echo "frontend ran" >>"$PAPERPLANE_TEST_LOG"\nprintf "menu\\n" >"$PAPERPLANE_REQUEST"\nexit 0'
        fx, _ = self.boot(DASH, "frontend=demo", body, menu="""
n=$(cat "$PAPERPLANE_ROOT/m" 2>/dev/null || echo 0)
n=$((n + 1)); echo "$n" >"$PAPERPLANE_ROOT/m"
echo "menu $n back=$(cat "$PAPERPLANE_ROOT/run/paperplane/frontend_back" 2>/dev/null)" >>"$PAPERPLANE_TEST_LOG"
""" + self.WAIT_INPUTD % "$n" + """
if [ "$n" -lt 3 ]; then printf "frontend\\n" >"$PAPERPLANE_ROOT/run/paperplane/menu_request"; exit 0; fi
sleep 60
""")
        # The stand-in menu logs its line before it waits for its inputd.
        wait_until(lambda: any(c.startswith("menu 3") for c in fx.commands()) and
                   fx.commands().count("inputd started") >= 3, "third menu and its inputd")
        cmds = fx.commands()
        self.assertEqual(cmds.count("frontend ran"), 3)
        self.assertEqual([c for c in cmds if c.startswith("menu ")], ["menu 1 back=demo", "menu 2 back=demo",
                                                                     "menu 3 back=demo"])
        self.assertEqual(cmds.count("inputd started"), 3)
        self.assertEqual(fx.read("run/paperplane/menu_back").count("demo"), 2)

    def test_no_back_after_a_failed_frontend(self):
        for body in (self.LOG_RUN + "\nexit 7",
                     'printf "no game partition\\n" >"$PAPERPLANE_RUN/frontend_reason"\nexit 78'):
            fx, _ = self.boot(DASH, "frontend=demo", body, menu=self.BACK_MENU)
            wait_until(lambda: "menu started" in fx.commands(), "menu")
            self.assertFalse(fx.exists("run/paperplane/frontend_back"))
            self.assertFalse(any(c.startswith("menu back") for c in fx.commands()))

    def test_back_cannot_loop_into_a_frontend_that_fails(self):
        for shell in SHELLS:
            fx, _ = self.back_boot(shell, "exit 7")
            wait_until(lambda: "menu started" in fx.commands(), "menu after the failures")
            cmds = fx.commands()
            self.assertEqual(cmds.count("menu back=demo"), 1)
            self.assertEqual(sum(c.startswith("frontend ran") for c in cmds), 4)
            self.assertIn("failed 3 times", fx.read("run/paperplane/frontend_status"))
            self.assertFalse(fx.exists("run/paperplane/frontend_back"))
            time.sleep(0.3)
            self.assertEqual(sum(c.startswith("frontend ran") for c in fx.commands()), 4)

    def test_menu_request_without_a_frontend_is_a_failure(self):
        # No frontend in this image: a "frontend" request from the menu is not a way out.
        fx, _ = self.boot(DASH, "", None,
                          menu='printf "frontend\\n" >"$PAPERPLANE_ROOT/run/paperplane/menu_request"\nexit 0')
        wait_until(lambda: fx.exists("run/paperplane/fatal"), "fatal record")
        self.assertEqual(len(fx.read("run/paperplane/menu_exits").splitlines()), 5)
        self.assertFalse(fx.exists("run/paperplane/menu_back"))

    def test_clean_exit_without_a_request_counts_as_a_failure(self):
        fx, _ = self.boot(DASH, "frontend=demo", "exit 0")
        wait_until(lambda: "menu started" in fx.commands(), "menu")
        self.assertIn("failed 3 times", fx.read("run/paperplane/frontend_status"))

    def test_stale_request_does_not_act_on_the_next_run(self):
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        fx.write("run/paperplane/frontend_request", "poweroff\n")
        fx.write("proc/cmdline", "root=/dev/mmcblk0p2 frontend=demo\n")
        directory = os.path.join(fx.root, "frontend", "demo")
        os.makedirs(directory)
        fx.write_exec(os.path.join(directory, "start.sh"), f"#!{DASH}\n" + self.LOG_RUN + "\nsleep 60\n")
        os.remove(os.path.join(fx.root, "run", "paperplane", "input.fifo"))
        os.remove(os.path.join(fx.root, "run", "paperplane", "log.fifo"))
        fx.stub_script("inputd.sh", "exit 0")
        fx.stub_script("logger.sh", "exit 0")
        fx.stub_script("shutdown.sh", 'echo "shutdown $*" >>"$PAPERPLANE_TEST_LOG"; sleep 60')
        fx.spawn("boot.sh", PAPERPLANE_FRONTENDS=os.path.join(fx.root, "frontend"))
        wait_until(lambda: "frontend ran" in fx.commands(), "frontend")
        self.assertFalse(fx.exists("run/paperplane/frontend_request"))
        self.assertFalse(any(c.startswith("shutdown") for c in fx.commands()))


class GamePartition(unittest.TestCase):
    def test_mount_follows_root_and_is_idempotent(self):
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        result = fx.source_and_run("mount_games; echo rc=$?")
        self.assertIn("rc=0", result.stdout)
        mounts = [c for c in fx.commands() if c.startswith("mount")]
        self.assertEqual(len(mounts), 1)
        self.assertIn("-t vfat -o rw,noatime,utf8,iocharset=ascii ", mounts[0])
        self.assertIn("/dev/mmcblk0p3", mounts[0])
        self.assertTrue(mounts[0].endswith("mnt/games"), mounts[0])
        self.assertNotIn("flush", mounts[0])
        self.assertTrue(fx.exists("run/paperplane/t_games_end"))
        fx.write("proc/mounts", "/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n")
        fx.source_and_run("mount_games")
        self.assertEqual(len([c for c in fx.commands() if c.startswith("mount")]), 1)

    def test_first_boot_setup_mounts_with_the_same_options(self):
        with open(os.path.join(ROOT, "system", "lib", "paperplane", "gamessetup.sh")) as fh:
            setup = re.search(r"^SETUP_MOUNT_OPTS=(\S+)$", fh.read(), re.M).group(1)
        with open(os.path.join(ROOT, "system", "lib", "paperplane", "common.sh")) as fh:
            games = re.search(r'mount -t vfat -o (\S+) "\$PART_DEV" "\$GAMES_MNT"', fh.read()).group(1)
        self.assertEqual(setup, games)

    def test_failed_mount_is_reported_not_fatal(self):
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        script = f'. "$PAPERPLANE_LIB/common.sh"\nmount_games; echo rc=$?\n'
        result = subprocess.run([DASH, "-c", script], env=fx.env(FAKE_MOUNT_FAIL="1"),
                                capture_output=True, text=True, timeout=TIMEOUT)
        self.assertIn("rc=1", result.stdout)
        self.assertIn("failed", fx.read("run/paperplane/notes"))


class Backlight(unittest.TestCase):
    def run_boot(self, brightness="80", maximum="160", power="0", remove=False):
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        if remove:
            shutil.rmtree(os.path.join(fx.root, "sys/class/backlight/backlight"))
        else:
            fx.write("sys/class/backlight/backlight/brightness", brightness + "\n")
            fx.write("sys/class/backlight/backlight/max_brightness", maximum + "\n")
            fx.write("sys/class/backlight/backlight/bl_power", power + "\n")
        fx.stub_script("menu.sh", "exit 1")
        fx.stub_script("inputd.sh", "exit 0")
        fx.stub_script("logger.sh", "exit 0")
        fx.spawn("boot.sh", PAPERPLANE_RESTART_DELAY="0")
        wait_until(lambda: fx.exists("run/paperplane/fatal"), "fatal record")
        return fx

    def test_left_alone_when_kernel_set_it(self):
        fx = self.run_boot()
        self.assertEqual(fx.read("sys/class/backlight/backlight/brightness"), "80\n")
        record = fx.read("run/paperplane/backlight")
        self.assertIn("brightness=80 max=160 bl_power=0", record)
        self.assertNotIn("wrote", record)

    def test_never_lowered(self):
        fx = self.run_boot(brightness="10")
        self.assertEqual(fx.read("sys/class/backlight/backlight/brightness"), "10\n")

    def test_zero_is_raised_to_the_evidence_value(self):
        fx = self.run_boot(brightness="0")
        self.assertEqual(fx.read("sys/class/backlight/backlight/brightness"), "80\n")
        self.assertIn("wrote brightness=80", fx.read("run/paperplane/backlight"))

    def test_zero_without_a_facts_file_is_left_alone(self):
        """The level is the device's fact (PP_BACKLIGHT_FALLBACK); with no facts file none is written."""
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        os.remove(os.path.join(fx.root, "etc", "paperplane-device"))
        fx.write("sys/class/backlight/backlight/brightness", "0\n")
        fx.stub_script("menu.sh", "exit 1")
        fx.stub_script("inputd.sh", "exit 0")
        fx.stub_script("logger.sh", "exit 0")
        fx.spawn("boot.sh", PAPERPLANE_RESTART_DELAY="0")
        wait_until(lambda: fx.exists("run/paperplane/fatal"), "fatal record")
        self.assertEqual(fx.read("sys/class/backlight/backlight/brightness"), "0\n")
        self.assertNotIn("wrote brightness", fx.read("run/paperplane/backlight"))

    def test_clamped_to_max(self):
        fx = self.run_boot(brightness="0", maximum="50")
        self.assertEqual(fx.read("sys/class/backlight/backlight/brightness"), "50\n")

    def test_a_light_still_off_is_left_to_the_panel_driver(self):
        """The panel may still be waking: lit now, it would show before it is set up. The level is still seen to."""
        fx = self.run_boot(brightness="0", power="4")
        self.assertEqual(fx.read("sys/class/backlight/backlight/bl_power"), "4\n")
        self.assertIn("bl_power=4", fx.read("run/paperplane/backlight"))
        self.assertEqual(fx.read("sys/class/backlight/backlight/brightness"), "80\n")

    def test_missing_device_is_reported_and_not_fatal_to_the_menu(self):
        fx = self.run_boot(remove=True)
        self.assertIn("no backlight device", fx.read("run/paperplane/backlight"))
        self.assertEqual(len(fx.read("run/paperplane/menu_exits").splitlines()), 5)


# boot-record.sh mask_net: what a record copies as its programs wrote it, and what it holds after the mask. Each
# rule has a line only it masks (each shown to fail with its rule removed), and lines that look like an address but
# are not one stay. Stand-in values only.
MASK_CASES = (
    ("ssid=Fake Cafe 5G", "ssid=set"),                                       # ppwifi status: the name's own line
    ("bssid=0a:1b:2c:3d:4e:5f", "bssid=set"),
    ("connect=ok ms=900 lease_ms=10 ssid_hex=46616b65", "connect=ok ms=900 lease_ms=10 ssid_hex=set"),
    ("dns=198.51.100.53 192.0.2.1 203.0.113.7", "dns=set <ip> <ip>"),       # the third only by the second IPv4 pass
    ("udhcpc: dns 192.0.2.1 198.51.100.53", "udhcpc: dns <ip> <ip>"),       # the same, without key=
    ("wlan0: Trying to associate with SSID 'Bob's Net'", "wlan0: Trying to associate with SSID '<ssid>'"),
    ("wlan0: SME: Trying to authenticate with 02:00:00:aa:bb:01 (SSID='Fake Cafe 5G' freq=2437 MHz)",
     "wlan0: SME: Trying to authenticate with <mac> (SSID '<ssid>' freq=2437 MHz)"),
    ('CTRL-EVENT-SSID-TEMP-DISABLED id=0 ssid="Fake \\"Cafe\\" 5G" auth_failures=1 duration=10 reason=WRONG_KEY',
     'CTRL-EVENT-SSID-TEMP-DISABLED id=0 ssid="<ssid>" auth_failures=1 duration=10 reason=WRONG_KEY'),
    ("usb 1-1: RTL8188FU MAC: 0a:1b:2c:3d:4e:5f", "usb 1-1: RTL8188FU MAC: <mac>"),
    ("hci0: controller 10-22-33-44-55-66 found", "hci0: controller <mac> found"),
    ("bluealsad: /org/bluealsa/hci0/dev_10_22_33_44_55_66/a2dpsrc/sink",       # BlueZ's object path
     "bluealsad: /org/bluealsa/hci0/dev_<mac>/a2dpsrc/sink"),
    ("udhcpc: broadcasting select for 192.0.2.20...", "udhcpc: broadcasting select for <ip>..."),
    ("udhcpc: lease of 192.0.2.20 obtained from 192.0.2.1, lease time 600",
     "udhcpc: lease of <ip> obtained from <ip>, lease time 600"),
    ("wlan0: addr fe80::1234:5678:9abc:def0 and 2001:db8::1, also 2001:0db8:0000:0000:0000:ff00:0042:8329.",
     "wlan0: addr <ip> and <ip>, also <ip>."),
    ("dns6 fe80::1 fe80::2", "dns6 <ip> <ip>"),                              # the second only by the second IPv6 pass
    ("lo ::1 mapped ::ffff:192.0.2.9", "lo <ip> mapped ::ffff:<ip>"),
    # Not addresses: they stay.
    ("Wed Dec  2 10:12:13 UTC 2026", "Wed Dec  2 10:12:13 UTC 2026"),
    ("rtw88_8821cs mmc1:0001:1: Firmware version 24.11.0, H2C version 12",
     "rtw88_8821cs mmc1:0001:1: Firmware version 24.11.0, H2C version 12"),
    ("version 1.2.3.4.5 and 4.4.302 and 7.2.0-pp1", "version 1.2.3.4.5 and 4.4.302 and 7.2.0-pp1"),
    ("[   10.867855] NET: Unregistered PF_BLUETOOTH protocol family",
     "[   10.867855] NET: Unregistered PF_BLUETOOTH protocol family"),
    ("std::vector ssid=none ip=none router=-", "std::vector ssid=none ip=none router=-"),
    # The RK3326 SD tuning cache's word (the card's CID): /proc/cmdline, the kernel's and pstore's copies.
    ("console=ttyS2 pp_sdtune=5453505078000c00,1d00ffee5aa5c3d2,00000000fa6e5e71 quiet",
     "console=ttyS2 pp_sdtune=set quiet"),
    ("pp_sdtune=5453505078000c00,1d00ffee5aa5c3d2,00000000fa6e5e71", "pp_sdtune=set"),
    ("<5>[    0.000000] Kernel command line: root=/dev/mmcblk0p2 pp_sdtune=5453505078000c00,1d00ffee5aa5c3d2",
     "<5>[    0.000000] Kernel command line: root=/dev/mmcblk0p2 pp_sdtune=set"),
    # The kernel's own pp_sdtune lines (no value), an empty word, and another word ending in it: they stay.
    ("[    1.5] pp_sdtune: scan bad_ms=0 slow_bad=0 short=0 phases=12",
     "[    1.5] pp_sdtune: scan bad_ms=0 slow_bad=0 short=0 phases=12"),
    ("console=ttyS2 pp_sdtune= quiet", "console=ttyS2 pp_sdtune= quiet"),
    ("x_pp_sdtune=5a5a", "x_pp_sdtune=5a5a"),
    # A ScreenScraper request (the menu's scraper never logs one): its account details, the developer's ID too.
    ("GET /api2/jeuInfos.php?devid=FakeDevId&devpassword=FakeDevPw&softname=PaperPlane-1.0&output=json&ssid=FakeUser"
     "&sspassword=Fake%40Pw1&crc=1A2B3C4D",
     "GET /api2/jeuInfos.php?devid=set&devpassword=set&softname=PaperPlane-1.0&output=json&ssid=set"
     "&sspassword=set&crc=1A2B3C4D"),
    ("sspassword=FakePw2 kept", "sspassword=set kept"),
    ("mydevid=x sspassword= devid=&ssid=", "mydevid=x sspassword= devid=&ssid="),
    # Input devices a person can name (Bluetooth, USB, uinput), as the RG SP's kernel logs them; built-in ones stay.
    ("<6>[   58.131684] input: Fake Buds 2 (AVRCP) as /devices/virtual/input/input5",
     "<6>[   58.131684] input: <name> (AVRCP) as /devices/virtual/input/input5"),
    ("<6>[   92.863282] nintendo 0005:057E:2009.0001: : BLUETOOTH HID v80.01 Gamepad [Fake Pad (Blue)] on "
     "10:22:33:44:55:66",
     "<6>[   92.863282] nintendo 0005:057E:2009.0001: : BLUETOOTH HID v80.01 Gamepad [<name>] on <mac>"),
    ("<6>[   93.201251] input: Fake Pad (IMU) as /devices/platform/soc/5000400.serial/5000400.serial:0/"
     "5000400.serial:0.0/serial0/serial0-0/bluetooth/hci0/hci0:2/0005:057E:2009.0001/input/input7",
     "<6>[   93.201251] input: <name> (IMU) as /devices/platform/soc/5000400.serial/5000400.serial:0/"
     "5000400.serial:0.0/serial0/serial0-0/bluetooth/hci0/hci0:2/0005:057E:2009.0001/input/input7"),
    ("<6>[   93.201537] input: Fake Pad as /devices/platform/soc/5000400.serial/5000400.serial:0/5000400.serial:0.0/"
     "serial0/serial0-0/bluetooth/hci0/hci0:2/0005:057E:2009.0001/input/input6",
     "<6>[   93.201537] input: <name> as /devices/platform/soc/5000400.serial/5000400.serial:0/5000400.serial:0.0/"
     "serial0/serial0-0/bluetooth/hci0/hci0:2/0005:057E:2009.0001/input/input6"),
    ("<6>[  140.5] input: Fake USB Stick as /devices/platform/soc/5200000.usb/usb1/1-1/1-1:1.0/0003:1234:5678.0003/"
     "input/input9",
     "<6>[  140.5] input: <name> as /devices/platform/soc/5200000.usb/usb1/1-1/1-1:1.0/0003:1234:5678.0003/input/input9"),
    ("<6>[  140.5] hid-generic 0003:1234:5678.0003: input,hidraw0: USB HID v1.11 Gamepad [Fake USB Stick] on "
     "usb-5200000.usb-1/input0",
     "<6>[  140.5] hid-generic 0003:1234:5678.0003: input,hidraw0: USB HID v1.11 Gamepad [<name>] on "
     "usb-5200000.usb-1/input0"),
    ("<6>[    0.541948] input: gpio-keys-gamepad as /devices/platform/gpio-keys-gamepad/input/input2",
     "<6>[    0.541948] input: gpio-keys-gamepad as /devices/platform/gpio-keys-gamepad/input/input2"),
    ("<6>[    0.156893] input: H616 Audio Codec Headphone Jack as /devices/platform/soc/5096000.codec/sound/card0/input1",
     "<6>[    0.156893] input: H616 Audio Codec Headphone Jack as /devices/platform/soc/5096000.codec/sound/card0/input1"),
    # /proc/bus/input/devices: the name after a Bluetooth, USB or virtual bus line.
    ("I: Bus=0005 Vendor=057e Product=2009 Version=8001", "I: Bus=0005 Vendor=057e Product=2009 Version=8001"),
    ('N: Name="Fake Pad"', 'N: Name="<name>"'),
    ("I: Bus=0019 Vendor=0001 Product=0001 Version=0100", "I: Bus=0019 Vendor=0001 Product=0001 Version=0100"),
    ('N: Name="gpio-keys-gamepad"', 'N: Name="gpio-keys-gamepad"'),
)
MASK_SECRETS = ("Fake Cafe", "Bob", "46616b65", "0a:1b:2c", "02:00:00", "10-22-33", "192.0.2", "198.51.100",
                "203.0.113", "fe80", "2001", "5453505078", "1d00ffee", "fa6e5e71", "FakeDev", "FakeUser", "Fake%40Pw1",
                "FakePw2", "Fake Pad", "Fake Buds", "Fake USB")


# boot-record.sh mask_sync: Syncthing's warnings and errors as Syncthing writes them (time, level, message, then the
# attributes in parentheses), and what the record holds after it. Addresses stay here: mask_net masks them after it.
# Each rule has a line only it masks; the level, the message, the error text and other attributes stay. Stand-in
# values only.
SYNC_CASES = (
    ('2026-12-08 10:00:01 WRN Failed to connect (device=FAKEDV2 address=tcp://192.0.2.5:22000 '
     'error="dial tcp 192.0.2.5:22000: i/o timeout" log.pkg=connections)',
     '2026-12-08 10:00:01 WRN Failed to connect (device=<device> address=tcp://192.0.2.5:22000 '
     'error="dial tcp 192.0.2.5:22000: i/o timeout" log.pkg=connections)'),
    ("2026-12-08 10:00:02 WRN Device FAKEIDA-FAKEIDB-FAKEIDC-FAKEIDD-FAKEIDE-FAKEIDF-FAKEIDG-FAKEID2 sent an unknown "
     "folder (log.pkg=model)",
     "2026-12-08 10:00:02 WRN Device <device> sent an unknown folder (log.pkg=model)"),
    ('2026-12-08 10:00:03 ERR Failed initial scan (folder.label="Fake Saves (Mine)" folder.id=abcd2-wxyz7 '
     'folder.type=sendreceive error="lstat /mnt/games/Saves/Fake Game (USA).srm: input/output error" log.pkg=model)',
     '2026-12-08 10:00:03 ERR Failed initial scan (folder.label=set folder.id=set folder.type=sendreceive '
     'error="lstat <path>: input/output error" log.pkg=model)'),
    ('2026-12-08 10:00:04 WRN Failed to sync (folder.label=FakeGames folder=fake1-fake2 file.name=Roms/GBA/Fake.gba '
     'path=/mnt/games/Roms dir="Fake \\"Dir\\"" error="permission denied" log.pkg=model)',
     '2026-12-08 10:00:04 WRN Failed to sync (folder.label=set folder=set file.name=set path=set dir=set '
     'error="permission denied" log.pkg=model)'),
    ('2026-12-08 10:00:05 WRN Connection closed (device.id=FAKEDV3 device.name="Fake Phone" remote=192.0.2.7:22000 '
     'error="EOF" log.pkg=model)',
     '2026-12-08 10:00:05 WRN Connection closed (device.id=<device> device.name=set remote=192.0.2.7:22000 '
     'error="EOF" log.pkg=model)'),
    ('2026-12-08 10:00:06 WRN Unexpected folder "Fake Saves" (abcd2-wxyz7) sent from device "FAKEDV4"; ensure that '
     'the folder exists (log.pkg=model)',
     '2026-12-08 10:00:06 WRN Unexpected folder <folder> sent from device "<device>"; ensure that the folder exists '
     '(log.pkg=model)'),
    ('2026-12-08 10:00:07 ERR Puller: final (error="rename /mnt/games/Saves/.syncthing.Fake.srm.tmp '
     '/mnt/games/Saves/Fake.srm: permission denied" log.pkg=model)',
     '2026-12-08 10:00:07 ERR Puller: final (error="rename <path>: permission denied" log.pkg=model)'),
    # Not names: they stay (an empty value, a protocol, an upper-case word not after "device", a ratio, i/o).
    ("2026-12-08 10:00:08 WRN Listen (BEP/tcp): Accepting connection: context canceled (path= log.pkg=connections)",
     "2026-12-08 10:00:08 WRN Listen (BEP/tcp): Accepting connection: context canceled (path= log.pkg=connections)"),
    ('2026-12-08 10:00:09 ERR Failed to start (folder.type=sendreceive error="WARNING ABCDEFG i/o 1/40" log.pkg=main)',
     '2026-12-08 10:00:09 ERR Failed to start (folder.type=sendreceive error="WARNING ABCDEFG i/o 1/40" log.pkg=main)'),
)
SYNC_SECRETS = ("FAKEDV", "FAKEID", "Fake Saves", "Mine", "abcd2", "fake1", "/mnt/games", "Fake Game", "Fake.gba",
                "FakeGames", "Fake Phone", "Fake \\", "syncthing.Fake")

# mask_ts input and expected output. Stand-in values only.
TS_CASES = (
    ("magicsock: disco: node [AbCdE] d:0123456789abcdef now using 100.101.102.103:41641",
     "magicsock: disco: node [node] d:set now using 100.101.102.103:41641"),
    ("netmap: self: [AbCdE] auth=machine-authorized u=fake.person@mail.example fakebox.fake-tailnet.ts.net.",
     "netmap: self: [node] auth=machine-authorized u=<user> <tailnet>."),
    ("Failed to sign in as fakeperson@github (login:fakeperson@passkey)",
     "Failed to sign in as <user> (login:<user>)"),
    ("wgengine: nodekey:e5a1b2c3d4 machinekey:00aa discokey:ff01 nlpub:abcd privkey:1234 nlpriv:9f",
     "wgengine: nodekey:set machinekey:set discokey:set nlpub:set privkey:set nlpriv:set"),
    ("To authenticate, visit: https://login.tailscale.com/a/12ab and http://100.100.100.100/x",
     "To authenticate, visit: <url> and <url>"),
    ("dns: resolver fakebox.tail1234.ts.net and old.beta.tailscale.net",
     "dns: resolver <tailnet> and <tailnet>"),
    # Not names, keys or links: they stay.
    ("health(warnable=network-status): error: network down [timeout] d:12",
     "health(warnable=network-status): error: network down [timeout] d:12"),
    ("control: Failed to fetch netmap: 503 Service Unavailable", "control: Failed to fetch netmap: 503 Service Unavailable"),
)


def shell_function(name):
    """A function of boot-record.sh, as shell text to source."""
    with open(os.path.join(SYSTEM, "lib", "paperplane", "boot-record.sh")) as fh:
        text = fh.read()
    return text[text.index(f"{name}() {{"):text.index("\n}\n", text.index(f"{name}() {{")) + 3]


def mask_net_function():
    """boot-record.sh's mask_net, as shell text to source."""
    return shell_function("mask_net")


class Logger(unittest.TestCase):
    """The record's parts and BOOT's own work. With no GAMES partition here, every record falls back to BOOT."""

    def fixture(self, shell=DASH):
        fx = Fixture(shell)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        fx.write("run/paperplane/t2", "3.48\n")
        fx.write("run/paperplane/t3", "3.51\n")
        fx.write("run/paperplane/menu_first_draw", "3.55\n")
        fx.write("run/paperplane/stage", "menu\n")
        fx.write("proc/bus/input/devices", 'N: Name="GO-Super Gamepad"\nH: Handlers=event2\n')
        self.logs = os.path.join(fx.root, "run", "paperplane-boot", "logs")
        return fx

    def once(self, fx, why="test", **env):
        proc = subprocess.run([os.path.join(fx.lib, "logger.sh"), "once", why],
                              env=fx.env(**env), capture_output=True, text=True, timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL)
        return proc

    def csv(self, number=1):
        with open(os.path.join(self.logs, f"boot-{number:05d}.csv")) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 2)
        header, row = lines[0].split(","), lines[1].split(",")
        self.assertEqual(len(header), len(row), lines)
        return dict(zip(header, row))

    def test_record_keeps_dmesg_whatever_the_console_level(self):
        fx = self.fixture()
        os.makedirs(os.path.join(fx.root, "proc", "sys", "kernel"))
        fx.write("proc/sys/kernel/printk", "1 4 1 7\n")
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("fake kernel log", text, "dmesg reads the ring buffer, not the console")
        self.assertIn("1 4 1 7", text)
        # The record's code is boot-record.sh, which logger.sh sources for a record.
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot-record.sh")) as fh:
            self.assertRegex(fh.read(), r"section 'dmesg' dmesg\n")

    def test_record_has_the_games_setup_only_on_a_boot_that_ran_it(self):
        fx = self.fixture()
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            self.assertNotIn("games setup", fh.read())
        fx.write("run/paperplane/games_setup", "mode=setup start_uptime=1.20\nresult=done total_ms=840\n")
        fx.write("run/paperplane/games_setup.err", "")
        self.assertEqual(self.once(fx, "again").returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("\n== games setup (first boot) ==\nmode=setup start_uptime=1.20\nresult=done total_ms=840\n", text)
        self.assertNotIn("games setup errors", text, "empty: not shown")

    def dmesg_dir(self):
        d = tempfile.mkdtemp(prefix="paperplane-dmesg-")
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def test_record_says_which_card_partitions_were_dirty_at_mount(self):
        fx = self.fixture()
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            head = fh.read().split("\n== ")[0]
        self.assertIn("\nfat_dirty=none\n", head)
        self.assertEqual(fx.read("run/paperplane/boot_unmount"), "clean\n")
        dmesg = os.path.join(self.dmesg_dir(), "dmesg.txt")
        warn = "Volume was not properly unmounted. Some data may be corrupt. Please run fsck."
        with open(dmesg, "w") as fh:
            # fs/fat/inode.c fat_set_state, through fat_msg: "FAT-fs (<s_id>): ...". Twice for p3
            # (a remount), once for p1, and once for a card in slot 2, which is not the boot card.
            fh.write(f"[    1.200000] FAT-fs (mmcblk0p3): {warn}\n"
                     f"[    1.300000] FAT-fs (mmcblk0p1): {warn}\n"
                     f"[    9.000000] FAT-fs (mmcblk0p3): {warn}\n"
                     f"[   12.000000] FAT-fs (mmcblk1p1): {warn}\n"
                     "[   13.000000] FAT-fs (mmcblk0p3): utf8 is not a recommended IO charset\n")
        fx = self.fixture()
        self.assertEqual(self.once(fx, FAKE_DMESG=dmesg).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            head = fh.read().split("\n== ")[0]
        self.assertIn("\nfat_dirty=mmcblk0p3,mmcblk0p1\n", head)

    def test_a_busy_boot_partition_goes_read_only_before_the_lazy_unmount(self):
        fx = self.fixture()
        self.assertEqual(self.once(fx, FAKE_UMOUNT_FAIL="1").returncode, 0)
        commands = fx.commands()
        boot = os.path.join(fx.root, "run", "paperplane-boot")
        remount = commands.index(f"mount -o remount,ro {boot}")
        self.assertLess(commands.index(f"umount {boot}"), remount)
        self.assertLess(remount, commands.index(f"umount -l {boot}"))
        self.assertEqual(fx.read("run/paperplane/boot_unmount"), "busy, remount,ro rc=0, lazy unmount rc=0\n")

    def test_record_has_the_frontend_stop_line(self):
        fx = self.fixture()
        fx.write("run/paperplane/frontend_stop", "game=1 waited_tries=12 of 50 killed=0\n")
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("frontend stop at power-off", text)
        self.assertIn("game=1 waited_tries=12 of 50 killed=0", text)

    def test_record_says_when_wifi_files_are_absent_or_empty(self):
        def wifi_sections(text):
            part = text[text.index("== wifi log"):text.index("== cpu and gpu ==")]
            return part
        fx = self.fixture()
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            part = wifi_sections(fh.read())
        self.assertEqual(part.count("(absent: Wi-Fi was not used this boot)"), 2, part)
        self.assertIn("(absent: written at power-off, in images with Wi-Fi)", part)
        self.assertNotIn("failed, rc=", part)
        self.assertNotIn("can't open", part)
        fx = self.fixture()
        fx.write("run/paperplane/wifi.log", "")
        fx.write("run/paperplane/ppwifi.err", "udhcpc: started\n")
        fx.write("run/paperplane/wifi_stop", "rc=0\n")
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            part = wifi_sections(fh.read())
        self.assertIn("last 64 KiB ==\n(empty)\n", part)
        self.assertIn("udhcpc: started\n", part)
        self.assertIn("rc=0\n", part)
        self.assertNotIn("failed, rc=", part)

    def test_record_reads_the_parts_files_only_when_present(self):
        """No "cat: can't open" in a record: the text menu's, the input daemon's, boot.sh's module loading, a frontend
        stopped at power-off, a frontend's exit (boot.sh's frontend_exits) and a power-off's GAMES unmount
        (games_unmount) write their files only when they ran; their sections come only then."""
        files = {"menu_exits": "menu exits (uptime rc)", "menu.err": "menu errors", "inputd.err": "input daemon errors",
                 "modules": "modules (uptime before, after, rc, path)", "modules.err": "module errors",
                 "frontend_stop": "frontend stop at power-off", "input_devices": "input devices found",
                 "frontend_exits": "frontend exits (uptime rc)", "games_unmount": "game partition unmount",
                 "games_card": "games card"}
        fx = self.fixture()
        for name in files:
            self.assertFalse(fx.exists(f"run/paperplane/{name}"), name)
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertNotIn("can't open", text)
        for title in files.values():
            self.assertNotIn(f"== {title} ==", text)
        for name in files:
            fx.write(f"run/paperplane/{name}", f"{name} line\n")
        self.assertEqual(self.once(fx, "again").returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        for name, title in files.items():
            self.assertIn(f"== {title} ==\n{name} line\n", text)

    def test_record_has_the_bluetooth_stop_on_images_with_bluetooth(self):
        """ppbt's stop at power-off (shutdown.sh's bt_stop, bt.log's shutdown lines), as Wi-Fi's."""
        fx = self.fixture()
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            self.assertNotIn("bluetooth stop", fh.read(), "no Bluetooth in this image")
        os.makedirs(os.path.join(fx.root, "etc/ppbt"))
        fx.write("etc/ppbt/device.conf", "PPBT_CHIP=x\n")
        self.assertEqual(self.once(fx, "again").returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            self.assertIn("== bluetooth stop at power-off ==\n(absent: written at power-off when Bluetooth ran this "
                          "boot)\n", fh.read())
        fx.write("run/paperplane/bt_stop", "rc=0 budget_tenths=60\n")
        fx.write("run/paperplane/bt.log", "5000 on done ms=800 src=user\n9000 agent stop\n"
                                          "9700 off done ms=700 src=shutdown killed=none\n")
        self.assertEqual(self.once(fx, "third").returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            self.assertIn("== bluetooth stop at power-off ==\nrc=0 budget_tenths=60\n"
                          "9700 off done ms=700 src=shutdown killed=none\n\n", fh.read())

    def test_record_has_the_network_services_on_images_with_them(self):
        """Tailscale's and Syncthing's status and own lines (ppts, ppsync, ppnet) in the record of an image with either
        program; on a test boot also the probe's lines and Syncthing's warnings. Nothing of them without the programs."""
        fx = self.fixture()
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            self.assertNotIn("network services", fh.read(), "no network services in this image")
        os.makedirs(os.path.join(fx.root, "usr/sbin"), exist_ok=True)
        fx.write_exec(os.path.join(fx.root, "usr/sbin/syncthing"), "#!/bin/sh\nexit 0\n")
        fx.write("run/paperplane/sync.log", "5000 start pid=99 ms=310 db=games\n9000 stop why=shutdown ms=110 asked=1 "
                                            "killed=0\n")
        fx.write("run/paperplane/netapps.log", "6000 probe mem_available_kb=700000 sync_rss_kb=40000\n")
        os.makedirs(os.path.join(fx.root, "sys/class/net/lo"), exist_ok=True)
        fx.write("sys/class/net/lo/flags", "0x9\n")  # the loopback interface up (IFF_UP)
        self.assertEqual(self.once(fx, "again").returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("== network services status ==\nheld=0\nclock=0\npending=\nloopback=up\ntailscale: enabled=0 state=off\n"
                      "syncthing: enabled=0 state=off\n", text)
        self.assertIn("== syncthing log (uptime ms, event), last 16 KiB ==\n5000 start pid=99", text)
        self.assertIn("== tailscale log (uptime ms, event), last 16 KiB ==\n(absent: not used this boot)\n", text)
        self.assertIn("== network services probe (uptime ms), last 16 KiB ==\n6000 probe", text)
        self.assertIn("== syncthing warnings and errors, last 40 ==\n\n", text, "no Syncthing log this boot")
        # Syncthing's warnings and errors, the last 40 of its log and the one before: masked (mask_sync, then
        # mask_net's addresses); its other lines are not copied.
        os.makedirs(os.path.join(fx.root, "run/ppsync"), exist_ok=True)
        fx.write("run/ppsync/syncthing.log.0", "".join(i + "\n" for i, _ in SYNC_CASES[:4]))
        fx.write("run/ppsync/syncthing.log", "2026-12-08 10:00:10 INF Ready to synchronize (folder.label=FakeGames "
                 "folder.id=fake1-fake2 log.pkg=model)\n" + "".join(i + "\n" for i, _ in SYNC_CASES[4:]))
        self.assertEqual(self.once(fx, "third").returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        title = "== syncthing warnings and errors, last 40 ==\n"
        part = text[text.index(title) + len(title):]
        part = part[:part.index("\n== ")]
        self.assertEqual(part.splitlines(), [o.replace("192.0.2.5", "<ip>").replace("192.0.2.7", "<ip>")
                                             for _, o in SYNC_CASES])
        for secret in SYNC_SECRETS + ("192.0.2",):
            self.assertNotIn(secret, text, secret)

    # Known fake network details: none may reach a record, in any spelling.
    NET_NAME = "Fake Cafe 5G"
    NET_MACS = ("0a:1b:2c:3d:4e:5f", "02:00:00:aa:bb:01", "10:22:33:44:55:66")
    NET_IPS = ("192.0.2.20", "192.0.2.1", "198.51.100.53", "203.0.113.7", "203.0.113.99")

    def net_forms(self):
        forms = [self.NET_NAME, self.NET_NAME.encode().hex(), self.NET_NAME.encode().hex().upper()]
        for m in self.NET_MACS:
            forms += [m, m.upper(), m.replace(":", "-"), m.replace(":", "").lower(), m.replace(":", "_").upper()]
        return forms + list(self.NET_IPS)

    def test_mask_net_masks_each_form_and_leaves_the_rest(self):
        """mask_net line by line (MASK_CASES), with the host's sed here (RealBusyBox: the pinned BusyBox's)."""
        fx = self.fixture()
        fx.write("mask.sh", mask_net_function())
        fx.write("in.txt", "".join(i + "\n" for i, _ in MASK_CASES))
        out = subprocess.run([DASH, "-c", f'. {fx.root}/mask.sh; BUSYBOX=/usr/bin/env; mask_net <{fx.root}/in.txt'],
                             capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.splitlines(), [o for _, o in MASK_CASES])
        for secret in MASK_SECRETS:
            self.assertNotIn(secret, out.stdout, secret)

    def test_mask_ts_masks_each_form_and_leaves_the_rest(self):
        fx = self.fixture()
        fx.write("mask.sh", shell_function("mask_ts"))
        fx.write("in.txt", "".join(i + "\n" for i, _ in TS_CASES))
        out = subprocess.run([DASH, "-c", f'. {fx.root}/mask.sh; BUSYBOX=/usr/bin/env; mask_ts <{fx.root}/in.txt'],
                             capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.splitlines(), [o for _, o in TS_CASES])

    def test_mask_sync_masks_each_form_and_leaves_the_rest(self):
        """mask_sync line by line (SYNC_CASES), with the host's sed here (RealBusyBox: the pinned BusyBox's)."""
        fx = self.fixture()
        fx.write("mask.sh", shell_function("mask_sync"))
        fx.write("in.txt", "".join(i + "\n" for i, _ in SYNC_CASES))
        out = subprocess.run([DASH, "-c", f'. {fx.root}/mask.sh; BUSYBOX=/usr/bin/env; mask_sync <{fx.root}/in.txt'],
                             capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.splitlines(), [o for _, o in SYNC_CASES])
        for secret in SYNC_SECRETS:
            self.assertNotIn(secret, out.stdout, secret)

    def test_record_has_bluetooth_s_lines_without_names_or_addresses(self):
        lines = [f"{100 + i} on start src=user" for i in range(230)] + [
            "2000 start pid=55",
            '2010 connected id=d1 kind=pad bearer=br name="Fake Pad 0a:1b:2c:3d:4e:5f"',
            "2015 pair done id=d1 calls=3 name=\"Fake Pad\"",
            "2020 suspend off ms=1724 connected=1 was_on=1 result=stuck",
            "2030 off STUCK ms=640 src=suspend why=modules=bluetooth",
            "2040 off done ms=270 src=shutdown killed=none reloaded=bluetooth",
            "2050 host_unbind rc=0 unbound=yes", "2060 resume on", "2070 save paired=1 ms=80",
            "2080 lock stale holder=12 broken dir=ppbt/lock", "2090 choice saved=1", "2100 radio no_hci0 try=1 ms=1500",
            "2110 job gave up why=lock", "2120 restore failed why=unpack", "2130 host_bind ms=200 function=yes",
            "2140 agent RequestConfirmation accepted", "2150 scan done found=2 why=time"]
        ppbt_words = ("on", "off", "suspend", "resume", "host_bind", "host_unbind", "radio", "restore", "save", "choice",
                      "lock", "job", "audio")
        own = [l for l in lines if l.split()[1] in ppbt_words]
        agent = [l for l in lines if l.split()[1] not in ppbt_words]
        secrets = ("Fake Pad", "Fake Headphones", "46616b65", "0a:1b:2c:3d:4e:5f", "10_22_33_44_55_66",
                   "10:22:33:44:55:66", "AA:BB:CC:DD:EE:01")
        for test_word in (True, False):
            fx = self.fixture()
            if not test_word:
                # A plain boot's record (a failure's): no such section.
                fx.write("proc/cmdline", TestBootGate.PLAIN)
                fx.write("run/paperplane/failure", "frontend-failed\n")
            os.makedirs(os.path.join(fx.root, "etc/ppbt"), exist_ok=True)
            fx.write("etc/ppbt/device.conf", "PPBT_MODULES=bluetooth\n")
            fx.write("run/paperplane/bt.log", "".join(l + "\n" for l in lines))
            fx.write("run/paperplane/ppbt.err", "ppbt: bluetoothctl timed out name_hex=46616b65\n")
            for d in ("run/ppbt", "run/ppbt-audio"):
                os.makedirs(os.path.join(fx.root, d), exist_ok=True)
            fx.write("run/ppbt/bluetoothd.log", "bluetoothd[90]: Bluetooth daemon 5.82\n"
                     "bluetoothd[90]: src/device.c:device_set_name() Fake Headphones\n"
                     "bluetoothd[90]: Device AA:BB:CC:DD:EE:01 RSSI -40\n"
                     "bluetoothd[90]: profiles/audio/avdtp.c: connect to 10:22:33:44:55:66: Connection refused (111)\n")
            fx.write("run/ppbt/dbus.log", "dbus-daemon[80]: [system] Activating service name='org.bluez.Fake'\n"
                     "dbus-daemon[80]: [system] Successfully activated\n")
            fx.write("run/ppbt/bluealsad.log", "bluealsad: /org/bluealsa/hci0/dev_10_22_33_44_55_66/a2dpsrc/sink: "
                     "Couldn't release transport\nbluealsad: Device alias: Fake Headphones\n")
            fx.write("run/ppbt-audio/bluealsad.maps", "pid=70\naaaac0000000-aaaac0020000 r-xp 00000000 b3:02 1 "
                     "/usr/bin/bluealsad\n")
            self.assertEqual(self.once(fx).returncode, 0)
            text = read_text(os.path.join(self.logs, "boot-00001.txt"))
            self.assertIn("== bluetooth stop at power-off ==", text)
            for secret in secrets:
                self.assertNotIn(secret, text, (test_word, secret))
            if not test_word:
                self.assertIn("\ntestlog=off\nrecord_why=failure (frontend-failed)\n", text)
                self.assertNotIn("bluetooth log (", text)
                self.assertNotIn("agent's log", text)
                continue

            def part(title):
                body = text[text.index(f"== {title} ==\n") + len(title) + 7:]
                return body[:body.index("\n== ")].splitlines()
            self.assertEqual(part("bluetooth log (on, off, sleep, wake, power-off, audio), last 200 lines"), own[-200:])
            self.assertEqual(part("bluetooth agent's log, last 200 lines"),
                             [l.replace('name="Fake Pad 0a:1b:2c:3d:4e:5f"', "name=set").replace('name="Fake Pad"', "name=set")
                              for l in agent][-200:])
            self.assertEqual(part("bluetooth errors (ppbt.err), last 8 KiB"), ["ppbt: bluetoothctl timed out name_hex=set"])
            self.assertEqual(part("bluetoothd's log, last 16 KiB"),
                             ["bluetoothd[90]: Bluetooth daemon 5.82",
                              "bluetoothd[90]: profiles/audio/avdtp.c: connect to <mac>: Connection refused (111)"])
            self.assertEqual(part("D-Bus's log, last 8 KiB"), ["dbus-daemon[80]: [system] Successfully activated"])
            self.assertEqual(part("BlueALSA's log, last 8 KiB"),
                             ["bluealsad: /org/bluealsa/hci0/dev_<mac>/a2dpsrc/sink: Couldn't release transport"])
            self.assertEqual(part("BlueALSA's code (r-xp maps at its first stream)"),
                             ["pid=70", "aaaac0000000-aaaac0020000 r-xp 00000000 b3:02 1 /usr/bin/bluealsad"])

    # Stand-in details in Tailscale's log: none may reach a record.
    TS_SECRETS = ("fake.person@mail.example", "fakeperson@github", "e5a1b2c3d4", "AbCdE", "0123456789abcdef",
                  "fake-tailnet", "tail1234", "fakebox", "login.tailscale.com/a/12ab", "100.101.102.103", "fd7a:115c")

    def test_record_has_tailscale_s_problems_masked_and_its_log_trimmed(self):
        fx = self.fixture()
        os.makedirs(os.path.join(fx.root, "usr/sbin"), exist_ok=True)
        fx.write_exec(os.path.join(fx.root, "usr/sbin/tailscaled"), "#!/bin/sh\nexit 0\n")
        os.makedirs(os.path.join(fx.root, "run/ppts"), exist_ok=True)
        log = ("2026/12/18 10:00:00 magicsock: disco: node [AbCdE] d:0123456789abcdef now using 100.101.102.103:41641\n"
               "2026/12/18 10:00:01 control: RegisterReq: got response; nodeKeyExpired=false, machineAuthorized=true\n"
               "2026/12/18 10:00:02 health(warnable=login-state): error: You are logged out. Log in at: "
               "https://login.tailscale.com/a/12ab\n"
               "2026/12/18 10:00:03 netmap: self: [AbCdE] auth=machine-authorized u=fake.person@mail.example "
               "fakebox.fake-tailnet.ts.net. error: cannot reach\n"
               "2026/12/18 10:00:04 wgengine: Reconfig failed: nodekey:e5a1b2c3d4 discokey:e5a1b2c3d4 [fd7a:115c::1]\n"
               "2026/12/18 10:00:05 control: Failed to sign in as fakeperson@github on tail1234.ts.net\n")
        fx.write("run/ppts/tailscaled.log", log)
        self.assertEqual(self.once(fx).returncode, 0)
        text = read_text(os.path.join(self.logs, "boot-00001.txt"))
        title = "== tailscale's problems, last 40 ==\n"
        part = text[text.index(title) + len(title):]
        part = part[:part.index("\n== ")]
        self.assertEqual(part.splitlines(), [
            "2026/12/18 10:00:02 health(warnable=login-state): error: You are logged out. Log in at: <url>",
            "2026/12/18 10:00:03 netmap: self: [node] auth=machine-authorized u=<user> <tailnet>. error: cannot reach",
            "2026/12/18 10:00:04 wgengine: Reconfig failed: nodekey:set discokey:set [<ip>]",
            "2026/12/18 10:00:05 control: Failed to sign in as <user> on <tailnet>"])
        for secret in self.TS_SECRETS:
            self.assertNotIn(secret, text, secret)
        # Past 1 MiB: the last 256 KiB stay.
        fx.write("run/ppts/tailscaled.log", "x" * (1048576 + 10) + log)
        self.assertEqual(self.once(fx, "again").returncode, 0)
        kept = fx.read("run/ppts/tailscaled.log")
        self.assertEqual(len(kept), 262144)
        self.assertTrue(kept.endswith(log))
        self.assertFalse(fx.exists("run/ppts/tailscaled.log.tmp"))

    def test_record_has_the_load_memory_and_settings(self):
        fx = self.fixture()
        fx.write("proc/loadavg", "0.52 0.40 0.31 2/95 1234\n")
        fx.write("proc/stat", "cpu  100 0 50 900 10 0 2 0 0 0\ncpu0 25 0 12 225 2 0 0 0 0 0\n")
        fx.write("proc/meminfo", "MemTotal:        1000000 kB\nMemFree:          400000 kB\nMemAvailable:     600000 kB\n"
                 "Buffers:           10000 kB\nCached:           150000 kB\nCmaTotal:          65536 kB\n")
        for pid, comm, pages in ((120, "bluetoothd", 1024), (121, "kworker/0:1", 0), (122, "sh", 100)):
            os.makedirs(os.path.join(fx.root, "proc", str(pid)))
            fx.write(f"proc/{pid}/comm", comm + "\n")
            fx.write(f"proc/{pid}/statm", f"5000 {pages} 300 10 0 900 0\n")
        self.assertEqual(self.once(fx).returncode, 0)
        text = read_text(os.path.join(self.logs, "boot-00001.txt"))
        self.assertIn("== load and memory (processes over 1 MiB resident) ==\nloadavg=0.52 0.40 0.31 2/95 1234\n"
                      "stat=cpu  100 0 50 900 10 0 2 0 0 0\nMemTotal: 1000000 kB\nMemFree: 400000 kB\n"
                      "MemAvailable: 600000 kB\nCached: 150000 kB\nCmaTotal: 65536 kB\nrss_kib=4096 pid=120 bluetoothd\n\n",
                      text)
        self.assertIn("== settings (PaperPlane/settings.txt) ==\n(GAMES not mounted, or no settings yet)\n", text)
        logs = games_mounted(fx)
        os.makedirs(logs)
        with open(os.path.join(os.path.dirname(logs), "settings.txt"), "w") as fh:
            fh.write("volume=7\nupdate_channel=beta\n")
        self.assertEqual(self.once(fx, "again").returncode, 0)
        text = read_text(os.path.join(logs, "system-00001.txt"))
        self.assertIn("== settings (PaperPlane/settings.txt) ==\nvolume=7\nupdate_channel=beta\n", text)

    def test_record_has_no_network_name_mac_or_ip(self):
        """Every part of a record that copies what a program wrote (ppwifi's status, wifi.log, wpa_supplicant's and
        udhcpc's lines, the file transfer's and the time sync's lines and status, the frontend's log, the kernel's
        lines, /proc/bus/input/devices, the state before a power-off) holds stand-in network details; the record
        written to BOOT holds none of them, only presence words and masks."""
        name_hex = self.NET_NAME.encode().hex()
        mac, ap, pad = self.NET_MACS
        ip, router, dns, ntp, client = self.NET_IPS
        fx = self.fixture()
        os.makedirs(os.path.join(fx.root, "etc/ppwifi"))
        fx.write("etc/ppwifi/device.conf", "PPWIFI_IFACE=wlan0\n")
        fx.stub_script("ppwifi", f"""printf 'available=1\\nstate=on\\ninterface=wlan0\\nwpa_state=COMPLETED\\nssid={self.NET_NAME}\\n'
printf 'bssid={ap}\\nip={ip}/24\\nrouter={router}\\ndns={dns} {router}\\nconnect=ok ms=900 lease_ms=10 ssid_hex={name_hex}\\n'""")
        fx.stub_script("ppxfer", f"printf 'state=on\\nurl=http://{ip}/\\nclients=1\\n'")
        fx.stub_script("pptime", f"printf 'available=1\\nlast_ok_server=time.example addr={ntp}\\n'")
        fx.write("run/paperplane/wifi.log", f"100 connect start id=0 ssid_hex={name_hex} psk=set mode=psk new=1\n"
                                            f"200 dhcp bound ip={ip}/24 router={router} lease_s=600\n")
        fx.write("run/paperplane/ppwifi.err", f"wlan0: Trying to associate with SSID '{self.NET_NAME}'\n"
                                              f"wlan0: CTRL-EVENT-CONNECTED - Connection to {ap} completed\n"
                                              f"udhcpc: lease of {ip} obtained from {router}, lease time 600\n")
        fx.write("run/paperplane/xfer.log", f"300 start ip={ip} port=80 user=pp\n310 {client} GET / 200 bytes=5 ms=1\n")
        fx.write("run/paperplane/time.log", f"400 sync result=ok why=lease server=time.example addr={ntp} stratum=2\n")
        fx.write("run/paperplane/frontend.log", f"500 xfer_screen on url=http://{ip}/ token=1\n"
                                                "510 wifi_cmd word=connect_hex ssid=set psk=set\n")
        os.makedirs(os.path.join(fx.root, "run/ppwifi"), exist_ok=True)
        fx.write("run/ppwifi/summary", f"gen=1\nwifi=on\nlink=COMPLETED\nssid_hex={name_hex}\nip={ip}/24\n"
                                       f"connect=ok\nconnect_ssid_hex={name_hex}\n")
        fx.write("run/paperplane/prereboot", f"-- kernel log, last 20 lines\n[ 9.0] wlan0: authenticate with {ap}\n")
        fx.write("proc/bus/input/devices", f'N: Name="Pro Controller"\nP: Phys={mac}\nU: Uniq={pad.upper()}\n')
        dmesg = os.path.join(fx.dir, "dmesg.txt")
        with open(dmesg, "w") as fh:
            fh.write(f"[    5.0] usb 1-1: RTL8188FU MAC: {mac}\n[    6.0] wlan0: associate with {ap} (try 1/3)\n"
                     f"[    7.0] nintendo 0005:057E:2009.0001: controller MAC = {pad}\n")
        self.assertEqual(self.once(fx, FAKE_DMESG=dmesg).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        for form in self.net_forms():
            self.assertNotIn(form, text, form)
        for word in ("ssid=set", "bssid=set", "ip=set", "router=set", "dns=set", "ssid_hex=set", "SSID '<ssid>'",
                     "authenticate with <mac>", "lease of <ip> obtained from <ip>", "Uniq=<mac>", "addr=set"):
            self.assertIn(word, text, word)
        # What the record does not copy as it is stays readable: the device, the build, the times.
        self.assertIn("wpa_state=COMPLETED", text)
        self.assertIn("controller MAC = <mac>", text)
        self.assertIn("connect_ssid_hex=set", text)

    def test_record_has_the_time_sync_log_and_status(self):
        fx = self.fixture()
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        part = text[text.index("== time sync log"):text.index("== cpu and gpu ==")]
        self.assertEqual(part.count("(absent: no time sync this boot)"), 2, part)
        self.assertIn("== time status ==\navailable=0\nauto=1\nbusy=0\n", part)
        fx = self.fixture()
        fx.write("run/paperplane/time.log", "9873 sync result=ok why=lease server=time.cloudflare.com offset_ms=+45 rtc=ok ms=170\n")
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("== time sync log (uptime ms, event), last 16 KiB ==\n9873 sync result=ok why=lease", text)
        self.assertNotIn("failed, rc=", text[text.index("== time sync log"):text.index("== cpu and gpu ==")])

    def test_record_shows_address_randomisation_and_overcommit(self):
        fx = self.fixture()
        os.makedirs(os.path.join(fx.root, "proc", "sys", "kernel"))
        os.makedirs(os.path.join(fx.root, "proc", "sys", "vm"))
        fx.write("proc/sys/kernel/randomize_va_space", "2\n")
        fx.write("proc/sys/vm/overcommit_memory", "0\n")
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("== address space ==\nkernel/randomize_va_space=2\nvm/overcommit_memory=0\n", text)

    def test_record_shows_the_volume_control_and_cpu_ceiling(self):
        """The volume control of a device whose facts name a mixer (on Linux 7.2 the V4 names none)."""
        fx = self.fixture()
        with open(os.path.join(fx.root, "etc", "paperplane-device"), "a") as fh:
            fh.write("PP_RECORD_MIXER='0 Playback'\n")
        os.makedirs(os.path.join(fx.root, "usr", "bin"))
        fx.write_exec(os.path.join(fx.root, "usr", "bin", "amixer"),
                      f'#!{DASH}\necho "real amixer $*"\n')
        os.makedirs(os.path.join(fx.root, "sys/devices/system/cpu/cpufreq/policy0"))
        fx.write("sys/devices/system/cpu/cpufreq/policy0/cpuinfo_max_freq", "1296000\n")
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("real amixer -c 0 sget Playback", text)
        self.assertIn("cpuinfo_max_freq=1296000", text)

    def test_record_device_parts_come_from_the_facts(self):
        """The devfreq entries, the mixer, amixer's library folders, the device nodes and the U-Boot slot's sector are
        the V4's facts; the record says what it said. The V4 on Linux 7.2 names no mixer, no library folders and no
        device nodes of its own, so an amixer on the root is not run and only /dev/dri, snd and input are listed."""
        fx = self.fixture()
        os.makedirs(os.path.join(fx.root, "usr", "bin"))
        fx.write_exec(os.path.join(fx.root, "usr", "bin", "amixer"),
                      f'#!{DASH}\necho "real amixer $* lib=$LD_LIBRARY_PATH"\n')
        os.makedirs(os.path.join(fx.root, "sys/class/devfreq/ff400000.gpu"))
        fx.write("sys/class/devfreq/ff400000.gpu/governor", "simple_ondemand\n")
        self.assertEqual(self.once(fx).returncode, 0)
        text = read_text(os.path.join(self.logs, "boot-00001.txt"))
        cpu = text.split("== cpu and gpu ==\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual(cpu[4:], ["class/devfreq/dmc/governor=", "class/devfreq/dmc/cur_freq=",
                                   "class/devfreq/ff400000.gpu/governor=simple_ondemand",
                                   "class/devfreq/ff400000.gpu/cur_freq="])
        self.assertNotIn("real amixer", text)
        self.assertIn("== volume control ==\n\n", text)
        nodes = text.split("== device nodes ==\n", 1)[1].split("\n== ", 1)[0]
        for name in ("mali0", "rga"):
            self.assertNotIn(f"{fx.root}/dev/{name}", nodes)
        self.assertIn("u_boot_slot=unreadable (0 bytes)\n", text, "the slot was read")

    def test_record_without_a_facts_file(self):
        """No /etc/paperplane-device and no hooks (a neutral default for each): no error, no devfreq entry,
        no mixer, only /dev/dri, snd and input, and no slot read. The loader's line without a loader kind is
        loader=none on this device."""
        for shell in SHELLS:
            fx = self.fixture(shell)
            os.remove(os.path.join(fx.root, "etc", "paperplane-device"))
            os.remove(os.path.join(fx.lib, "device-hooks.sh"))
            os.makedirs(os.path.join(fx.root, "usr", "bin"))
            fx.write_exec(os.path.join(fx.root, "usr", "bin", "amixer"), f'#!{DASH}\necho "real amixer $*"\n')
            result = self.once(fx)
            self.assertEqual((result.returncode, result.stderr), (0, ""), shell)
            text = read_text(os.path.join(self.logs, "boot-00001.txt"))
            self.assertNotIn("class/devfreq/", text)
            self.assertNotIn("real amixer", text)
            nodes = text.split("== device nodes ==\n", 1)[1].split("\n== ", 1)[0]
            self.assertNotIn("mali0", nodes)
            self.assertNotIn("/dev/rga", nodes)
            self.assertIn("\nrecord=test\nloader=none on this device\n", text)
            self.assertNotIn("u_boot_slot", text)
            self.assertFalse(any(c.startswith("dd ") for c in fx.commands()), "no card read")
            self.assertFalse(any("devmem" in c or "sequence.sh" in c for c in fx.commands()), "nothing device-specific")
            shutil.rmtree(self.logs)

    def test_record_contents_and_csv_shape(self):
        for shell in SHELLS:
            fx = self.fixture(shell)
            self.assertEqual(self.once(fx).returncode, 0)
            row = self.csv()
            self.assertEqual(list(row)[:16], [
                "run_id", "build_id", "device_revision", "card_id", "boot_type", "usb_state",
                "battery_percent", "t0_reference", "t1_kernel", "t2_init", "t3_handoff",
                "t4_first_frame", "t5_responsive", "clock_basis", "boot_success", "notes"])
            self.assertEqual(row["run_id"], "1")
            self.assertEqual(row["build_id"], BUILD_ID)
            self.assertEqual(row["device_revision"], "YMC A10Mini V4")
            self.assertEqual(row["t1_kernel"], "0")
            self.assertEqual(row["t2_init"], "3.48")
            self.assertEqual(row["t3_handoff"], "3.51")
            self.assertEqual(row["menu_first_draw"], "3.55")
            self.assertEqual(row["battery_percent"], "89")
            self.assertEqual(row["usb_state"], "usb=0")
            # Unknown markers stay empty: never estimated.
            for empty in ("t0_reference", "t4_first_frame", "t5_responsive", "boot_success",
                          "card_id", "boot_type", "first_input"):
                self.assertEqual(row[empty], "", empty)

            with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
                text = fh.read()
            for wanted in ("boot_counter=1", f"build_id={BUILD_ID}", "t2_init=3.48",
                           "t3_handoff=3.51", "== /proc/cmdline ==", "root=/dev/mmcblk0p2",
                           "== dmesg ==", "fake kernel log", "GO-Super Gamepad",
                           "\nrecord_target=boot (no GAMES partition) log_no=none\n"):
                self.assertIn(wanted, text)
            self.assertEqual(fx.read("run/paperplane/log_status"),
                             "saved boot-00001 (test) on BOOT: no GAMES partition\n")
            self.assertEqual(fx.read("run/paperplane/record_where"), "boot boot-00001\n")

    def uboot_disk(self, fx, crc=None):
        """The card as a sparse file: U-Boot T4's first sector in the slot at sector 16384, its header's payload CRC
        field (offset 0x18) set to crc if given."""
        with open(uboot_slot(), "rb") as fh:
            header = fh.read(512)
        if crc is not None:
            header = header[:0x18] + struct.pack("<I", crc) + header[0x1c:]
        os.makedirs(os.path.join(fx.root, "dev"), exist_ok=True)
        with open(os.path.join(fx.root, "dev", "mmcblk0"), "wb") as fh:
            fh.seek(16384 * 512)
            fh.write(header)
            fh.truncate(24576 * 512)

    def test_record_names_the_u_boot_in_the_slot(self):
        # The loader header's payload CRC: T4 1f323b66 (its pinned uboot.img), and a changed field read as written.
        for shell in SHELLS:
            for field, crc in ((None, "1f323b66"), (0x0BADCAFE, "0badcafe")):
                fx = self.fixture(shell)
                self.uboot_disk(fx, field)
                self.assertEqual(self.once(fx).returncode, 0)
                with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
                    text = fh.read()
                self.assertIn(f"record=test\nu_boot_slot=crc32:{crc}\n", text, (shell, crc))

    def test_slot_is_read_once_per_boot_and_a_missing_disk_is_not_fatal(self):
        fx = self.fixture()
        self.assertEqual(self.once(fx).returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            self.assertIn("u_boot_slot=unreadable (0 bytes)\n", fh.read())
        self.uboot_disk(fx)
        self.once(fx, "second")
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            self.assertIn("u_boot_slot=unreadable (0 bytes)\n", fh.read(), "cached for the boot")
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot-record.sh")) as fh:
            source = fh.read()
        # One sector, read only: dd with count=1, no write to the disk anywhere.
        self.assertIn('dd if="$disk" bs=512 skip="$UBOOT_SLOT_SECTOR" count=1', source)
        self.assertNotRegex(source, r'of="?\$disk')
        self.assertIn("UBOOT_SLOT=$RUN_DIR/uboot_slot\n", source, "kept on tmpfs")

    def test_mount_write_sync_unmount_and_nothing_left_mounted(self):
        fx = self.fixture()
        self.once(fx)
        commands = fx.commands()
        mount = next(i for i, c in enumerate(commands) if c.startswith("mount -t vfat"))
        umount = next(i for i, c in enumerate(commands) if c.startswith("umount"))
        self.assertLess(mount, umount)
        self.assertIn("sync", commands[mount:umount])
        self.assertIn(f"{fx.root}/dev/mmcblk0p1", commands[mount])
        self.assertTrue(all("remount" not in c for c in commands))
        # The mountpoint is under tmpfs, and root is not an argument to anything.
        self.assertFalse(any(c.split()[-1] == "/" for c in commands))

    def test_counter_increments_across_boots(self):
        fx = self.fixture()
        self.once(fx)
        os.unlink(os.path.join(fx.run, "boot_no"))  # a new boot has a new tmpfs
        self.once(fx)
        self.assertEqual(self.csv(2)["run_id"], "2")
        self.assertTrue(os.path.exists(os.path.join(self.logs, "boot-00001.txt")))
        with open(os.path.join(self.logs, "boot_count.txt")) as fh:
            self.assertEqual(fh.read(), "2\n")

    def test_same_boot_rewrites_same_record(self):
        fx = self.fixture()
        self.once(fx, "first")
        self.once(fx, "second")
        names = sorted(os.listdir(self.logs))
        self.assertEqual(names, ["boot-00001.csv", "boot-00001.txt", "boot_count.txt"])

    def test_torn_counter_cannot_overwrite_an_earlier_record(self):
        fx = self.fixture()
        os.makedirs(self.logs)
        for name, text in (("boot_count.txt", "\xff\xfegarbage"), ("boot-00007.txt", "old")):
            with open(os.path.join(self.logs, name), "w") as fh:
                fh.write(text)
        self.once(fx)
        self.assertEqual(self.csv(8)["run_id"], "8")
        with open(os.path.join(self.logs, "boot-00007.txt")) as fh:
            self.assertEqual(fh.read(), "old")

    # ------------------------------------------------------------ rotation

    OTHERS = {"boot_count.txt": None, "boot-00007.tmp": "torn", "boot-00008.ctmp": "torn", "notes.txt": "mine",
              "boot-abc.txt": "x", "boot-00009.txt.bak": "x", "boot-.csv": "x", "boot-12345678901.txt": "x"}

    def old_records(self, numbers, counter=None, others=True):
        os.makedirs(self.logs, exist_ok=True)
        for n in numbers:
            for ext in ("txt", "csv"):
                with open(os.path.join(self.logs, f"boot-{n:05d}.{ext}"), "w") as fh:
                    fh.write(f"old {n}\n")
        if counter is not None:
            with open(os.path.join(self.logs, "boot_count.txt"), "w") as fh:
                fh.write(counter)
        if others:
            for name, text in self.OTHERS.items():
                if text is not None:
                    with open(os.path.join(self.logs, name), "w") as fh:
                        fh.write(text)

    def records(self):
        """The boots that have a .txt or .csv record, by number (up to 9 digits, as the logger reads)."""
        found = set()
        for name in os.listdir(self.logs):
            m = re.fullmatch(r"boot-(\d{1,9})\.(txt|csv)", name)
            if m:
                found.add(int(m.group(1)))
        return sorted(found)

    def new_boot(self, fx):
        """A new boot: tmpfs is empty again, and its settled timer has fired."""
        for name in ("boot_no", "log_rotation", "uboot_slot", "uboot_slot.time", "sdtune.done"):
            if os.path.exists(os.path.join(fx.run, name)):
                os.unlink(os.path.join(fx.run, name))
        fx.write("run/paperplane/t_settled", "10.88\n")

    def test_rotation_at_the_settled_write_keeps_the_newest_100(self):
        fx = self.fixture()
        self.old_records(range(1, 131), "130\n")
        self.new_boot(fx)
        self.assertEqual(self.once(fx, "settled").returncode, 0)
        recs = self.records()
        self.assertEqual(recs, list(range(32, 132)), "100 boots: 99 newest old ones and this one")
        for n in recs:
            for ext in ("txt", "csv"):
                self.assertTrue(os.path.exists(os.path.join(self.logs, f"boot-{n:05d}.{ext}")), (n, ext))
        for name, text in self.OTHERS.items():
            self.assertTrue(os.path.exists(os.path.join(self.logs, name)), name)
        with open(os.path.join(self.logs, "boot_count.txt")) as fh:
            self.assertEqual(fh.read(), "131\n")
        self.assertRegex(fx.read("run/paperplane/log_rotation"),
                         r"^removed=62 files of 31 boots, kept 100 boots, keep=100 ms=\d+\n$")
        # Once per boot; the next record says what it did.
        self.old_records([5], others=False)
        self.once(fx, "frontend-exit")
        self.assertIn(5, self.records())
        with open(os.path.join(self.logs, "boot-00131.txt")) as fh:
            head = fh.read().split("\n== ")[0]
        self.assertRegex(head, r"\nlog_rotation=removed=62 files of 31 boots, kept 100 boots, keep=100 ms=\d+\n")

    def test_no_rotation_before_the_settled_timer_or_during_a_shutdown(self):
        fx = self.fixture()
        self.old_records(range(1, 141), "140\n")
        # The logger's first record when something else started it early: no t_settled yet.
        self.assertEqual(self.once(fx, "frontend-exit").returncode, 0)
        self.assertEqual(len(self.records()), 141)
        with open(os.path.join(self.logs, "boot-00141.txt")) as fh:
            self.assertIn("\nlog_rotation=not yet\n", fh.read())
        # A power-off or reboot under way: never then, even after the settled timer.
        fx.write("run/paperplane/t_settled", "10.88\n")
        fx.write("run/paperplane/shutting_down", "poweroff\n")
        self.once(fx, "shutdown-poweroff")
        self.assertEqual(len(self.records()), 141)
        self.assertFalse(fx.exists("run/paperplane/log_rotation"))
        os.unlink(os.path.join(fx.run, "shutting_down"))
        self.once(fx, "settled")
        self.assertEqual(self.records(), list(range(42, 142)))

    def test_rotation_is_bounded_and_numbers_never_repeat(self):
        # A card with 300 boots from before: at most 50 boots go per boot, so it takes a few boots.
        # The counter is damaged now and then; numbers still only go up, and no record is reused.
        fx = self.fixture()
        self.old_records(range(1, 301), "300\n")
        seen = []
        counters = ["\xff\xfegarbage", "", "7\n", None, "0\n"]
        for i in range(5):
            self.new_boot(fx)
            if counters[i] is not None:
                with open(os.path.join(self.logs, "boot_count.txt"), "w") as fh:
                    fh.write(counters[i])
            self.assertEqual(self.once(fx, "settled").returncode, 0)
            no = int(fx.read("run/paperplane/boot_no"))
            seen.append(no)
            with open(os.path.join(self.logs, f"boot-{no:05d}.txt")) as fh:
                self.assertIn(f"boot_counter={no}\n", fh.read(), "a new record, not an old one")
            recs = self.records()
            self.assertIn(no, recs)
            self.assertEqual(recs[-1], no, "this boot's is the highest")
            removed = int(re.match(r"removed=(\d+) files of (\d+) boots", fx.read("run/paperplane/log_rotation")).group(2))
            self.assertLessEqual(removed, 50)
        self.assertEqual(seen, [301, 302, 303, 304, 305])
        self.assertEqual(self.records(), list(range(206, 306)), "after the backlog: 100")
        for name, text in self.OTHERS.items():
            self.assertTrue(os.path.exists(os.path.join(self.logs, name)), name)

    def test_rotation_never_takes_this_boot_s_record_and_counts_a_number_once(self):
        fx = self.fixture()
        self.old_records(range(10, 110), "109\n", others=False)
        # The same number under two names, and a .txt without its .csv.
        for name in ("boot-7.txt", "boot-00007.csv", "boot-00003.txt"):
            with open(os.path.join(self.logs, name), "w") as fh:
                fh.write("old\n")
        self.new_boot(fx)
        self.once(fx, "settled")
        # 102 old boots (3, 7, 10-109) and this one, 110: 3, 7 and 10 go, 5 files.
        self.assertEqual(self.records(), list(range(11, 111)))
        self.assertRegex(fx.read("run/paperplane/log_rotation"), r"^removed=5 files of 3 boots, kept 100 boots")
        self.assertEqual(sorted(os.listdir(self.logs))[-1], "boot_count.txt")

    def test_record_no_reads_whole_names_only(self):
        fx = self.fixture()
        code = ('. "$PAPERPLANE_LIB/common.sh"; eval "$(sed -n \'/^record_no() {/,/^}/p\' "$PAPERPLANE_LIB/boot-record.sh")"; '
                'for n in boot-00042.txt boot-7.csv boot-0.txt boot-000000000.csv boot-00042.tmp boot-abc.txt '
                'boot-1.txt.bak boot-.txt boot-1234567890.txt boot_count.txt xboot-1.txt boot-08.txt; do '
                'if record_no "$n"; then echo "$n $REC_NO"; else echo "$n no"; fi; done')
        out = subprocess.run([DASH, "-c", code], env=fx.env(), capture_output=True, text=True, timeout=TIMEOUT).stdout
        self.assertEqual(out.splitlines(), [
            "boot-00042.txt 42", "boot-7.csv 7", "boot-0.txt 0", "boot-000000000.csv 0", "boot-00042.tmp no",
            "boot-abc.txt no", "boot-1.txt.bak no", "boot-.txt no", "boot-1234567890.txt no", "boot_count.txt no",
            "xboot-1.txt no", "boot-08.txt 8"])

    def test_mount_failure_is_reported_on_screen_status_only(self):
        fx = self.fixture()
        self.assertEqual(self.once(fx, FAKE_MOUNT_FAIL="1").returncode, 1)
        self.assertFalse(os.path.exists(self.logs))
        self.assertIn("FAILED: cannot mount", fx.read("run/paperplane/log_status"))
        self.assertFalse(os.path.isdir(os.path.join(fx.run, "log.lock")))

    def test_partial_data_when_a_step_fails(self):
        fx = self.fixture()
        self.once(fx, FAKE_DMESG_FAIL="1")
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("[dmesg failed, rc=4]", text)
        self.assertIn("t2_init=3.48", text)
        self.assertIn("== /proc/cmdline ==", text)

    def test_unmount_failure_uses_lazy_unmount_and_warns(self):
        fx = self.fixture()
        self.once(fx, FAKE_UMOUNT_FAIL="1")
        self.assertTrue(any(c.startswith("umount -l") for c in fx.commands()))
        self.assertIn("WARNING", fx.read("run/paperplane/log_status"))

    def test_daemon_rewrites_after_first_input_wake(self):
        fx = self.fixture()
        fx.spawn("logger.sh")
        wait_until(lambda: os.path.exists(os.path.join(self.logs, "boot-00001.csv")), "first record")
        self.assertEqual(self.csv()["first_input"], "")
        fx.write("run/paperplane/first_input", "7.25\n")
        fx.write("run/paperplane/first_input_key", "event2 305 1\n")
        with open(os.path.join(fx.run, "log.fifo"), "w") as fh:
            fh.write("first-input\n")
        wait_until(lambda: self.csv()["first_input"] == "7.25", "rewritten record")
        wait_until(lambda: "first-input" in fx.read("run/paperplane/log_status"), "status update")
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            self.assertIn("first_input_key=event2 305 1", fh.read())

    # SD tuning cache (kernel patch 0012): the kernel's record for the root card's host,
    # found through the block device as on the device, copied to BOOT only when it changed.
    SDTUNE_RECORD = (b"PPST" + (240).to_bytes(2, "little") + (150).to_bytes(2, "little")
                     + bytes.fromhex("1b534d30" "30303030" "10a0b1c2" "d3e4f500"))

    def sdtune_fixture(self, record, shell=DASH):
        fx = self.fixture(shell)
        host = os.path.join(fx.root, "sys", "devices", "platform", "ff370000.dwmmc")
        card = os.path.join(host, "mmc_host", "mmc0", "mmc0:0001")
        os.makedirs(card)
        os.symlink("../..", os.path.join(host, "mmc_host", "mmc0", "device"))
        os.makedirs(os.path.join(fx.root, "sys", "block", "mmcblk0"))
        os.symlink(os.path.relpath(card, os.path.join(fx.root, "sys", "block", "mmcblk0")),
                   os.path.join(fx.root, "sys", "block", "mmcblk0", "device"))
        if record is not None:
            with open(os.path.join(host, "pp_sdtune"), "wb") as fh:
                fh.write(record)
        self.boot_dir = os.path.join(fx.root, "run", "paperplane-boot")
        return fx

    def boot_file(self, name="sdtune.bin"):
        path = os.path.join(self.boot_dir, name)
        if not os.path.exists(path):
            return None
        with open(path, "rb") as fh:
            return fh.read()

    def test_sdtune_record_is_saved_synced_and_renamed(self):
        for shell in SHELLS:
            fx = self.sdtune_fixture(self.SDTUNE_RECORD, shell)
            self.assertEqual(self.once(fx).returncode, 0)
            self.assertEqual(self.boot_file(), self.SDTUNE_RECORD)
            self.assertIsNone(self.boot_file("sdtune.tmp"))
            self.assertEqual(fx.read("run/paperplane/sdtune"), "saved\n")
            # Read-only first for the comparison, then read-write for the save.
            commands = fx.commands()
            mount = next(i for i, c in enumerate(commands) if c.startswith("mount -t vfat -o rw"))
            umount = next(i for i, c in enumerate(commands) if c.startswith("umount") and i > mount)
            synced = commands.index(f"sync {self.boot_dir}/sdtune.tmp")
            self.assertLess(mount, synced)
            self.assertLess(synced, umount)
            self.assertIn("sync", commands[synced + 1:umount], "a full sync after the rename")
            with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
                self.assertIn("== sd tuning cache ==\nsaved\n", fh.read())

    def test_sdtune_unchanged_record_is_not_rewritten(self):
        fx = self.sdtune_fixture(self.SDTUNE_RECORD)
        os.makedirs(self.boot_dir)
        path = os.path.join(self.boot_dir, "sdtune.bin")
        with open(path, "wb") as fh:
            fh.write(self.SDTUNE_RECORD)
        os.utime(path, (1000000000, 1000000000))
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertEqual(os.stat(path).st_mtime, 1000000000)
        self.assertEqual(fx.read("run/paperplane/sdtune"), "unchanged\n")
        self.assertNotIn(f"sync {self.boot_dir}/sdtune.tmp", fx.commands())

    def test_sdtune_changed_record_replaces_the_old_one(self):
        fx = self.sdtune_fixture(self.SDTUNE_RECORD)
        os.makedirs(self.boot_dir)
        with open(os.path.join(self.boot_dir, "sdtune.bin"), "wb") as fh:
            fh.write(self.SDTUNE_RECORD[:4] + b"\x35\x00" + self.SDTUNE_RECORD[6:])
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertEqual(self.boot_file(), self.SDTUNE_RECORD)
        self.assertEqual(fx.read("run/paperplane/sdtune"), "saved\n")

    def test_sdtune_once_per_boot(self):
        fx = self.sdtune_fixture(self.SDTUNE_RECORD)
        self.once(fx, "first")
        os.unlink(os.path.join(self.boot_dir, "sdtune.bin"))
        self.once(fx, "second")
        self.assertIsNone(self.boot_file())

    # The panel swap file of a model whose panel U-Boot reads at boot (common.sh panel_swap_due, logger.sh
    # save_panel_swap): U-Boot's pp_panel= word says whether it found extlinux/panel-swap on BOOT (flag) and the swap it
    # used; after a boot with Volume Down held the two differ and the file follows the swap, once. A device without the
    # SD tuning cache, so BOOT is mounted for the panel only.
    PANEL = "root=/dev/mmcblk0p2 rootwait ro init=/init pp_panel=low,detected=high,flag={flag},swap={swap}{extra}\n"

    def panel_fixture(self, flag, swap, present, testlog=False, shell=DASH):
        fx = self.fixture(shell)
        fx.write("etc/paperplane-device", fx.read("etc/paperplane-device") + "PP_CAP_SDTUNE=0\n")
        fx.write("proc/cmdline", self.PANEL.format(flag=flag, swap=swap, extra=" pp_testlog=1" if testlog else ""))
        self.boot_dir = os.path.join(fx.root, "run", "paperplane-boot")
        os.makedirs(os.path.join(self.boot_dir, "extlinux"))
        self.swap_file = os.path.join(self.boot_dir, "extlinux", "panel-swap")
        if present:
            open(self.swap_file, "w").close()
        return fx

    def test_panel_swap_file_follows_the_swap(self):
        for shell in SHELLS:
            for flag, swap, before, after, done in ((0, 1, False, True, "written"), (1, 0, True, False, "removed")):
                with self.subTest(shell=shell, swap=swap):
                    fx = self.panel_fixture(flag, swap, before, shell=shell)
                    self.assertEqual(self.once(fx).returncode, 0)
                    self.assertEqual(os.path.exists(self.swap_file), after)
                    self.assertEqual(fx.read("run/paperplane/panel_swap"), f"swap {swap}: extlinux/panel-swap {done}\n")
                    commands = fx.commands()
                    mount = next(i for i, c in enumerate(commands) if c.startswith("mount -t vfat"))
                    self.assertIn("rw,noatime", commands[mount])
                    self.assertTrue([c for c in commands[mount:] if c.startswith("umount")], "unmounted after")
                    self.assertFalse(os.path.exists(self.logs), "no record without pp_testlog=1")

    def test_panel_swap_file_as_found_mounts_nothing(self):
        for flag in (0, 1):
            fx = self.panel_fixture(flag, flag, bool(flag))
            self.assertEqual(self.once(fx).returncode, 0)
            self.assertEqual(os.path.exists(self.swap_file), bool(flag))
            self.assertFalse(fx.exists("run/paperplane/panel_swap"))
            self.assertFalse([c for c in fx.commands() if c.startswith("mount")], "BOOT is not mounted")
        # No pp_panel= word (a model with one panel): nothing either.
        fx = self.panel_fixture(0, 1, False)
        fx.write("proc/cmdline", "root=/dev/mmcblk0p2 rootwait ro init=/init\n")
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertFalse(os.path.exists(self.swap_file))
        self.assertFalse([c for c in fx.commands() if c.startswith("mount")])

    def test_panel_swap_file_once_per_boot(self):
        fx = self.panel_fixture(0, 1, False)
        self.once(fx, "first")
        self.assertTrue(os.path.exists(self.swap_file))
        os.unlink(self.swap_file)
        self.once(fx, "second")
        self.assertFalse(os.path.exists(self.swap_file), "written once per boot")

    def test_panel_swap_file_in_the_record(self):
        fx = self.panel_fixture(0, 1, False, testlog=True)
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertTrue(os.path.exists(self.swap_file))
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("== panel swap file ==\nswap 1: extlinux/panel-swap written\n", text)
        self.assertIn("pp_panel=low,detected=high,flag=0,swap=1", text)

    def test_sdtune_bad_or_missing_record_writes_nothing(self):
        for record, status in ((None, "no record"), (b"", "no usable record (0 bytes)"),
                               (b"XPST" + self.SDTUNE_RECORD[4:], "no usable record (24 bytes)"),
                               (self.SDTUNE_RECORD[:20], "no usable record (20 bytes)"),
                               (self.SDTUNE_RECORD + b"\0", "no usable record (25 bytes)")):
            fx = self.sdtune_fixture(record)
            self.assertEqual(self.once(fx).returncode, 0)
            self.assertIsNone(self.boot_file(), status)
            self.assertIsNone(self.boot_file("sdtune.tmp"), status)
            self.assertTrue(fx.read("run/paperplane/sdtune").startswith(status), status)

    def test_sdtune_write_failure_is_retried_with_the_next_record(self):
        fx = self.sdtune_fixture(self.SDTUNE_RECORD)
        os.makedirs(self.boot_dir)
        os.chmod(self.boot_dir, 0o555)
        self.addCleanup(os.chmod, self.boot_dir, 0o755)
        self.once(fx, "first")
        self.assertIn("FAILED", fx.read("run/paperplane/sdtune"))
        self.assertFalse(os.path.exists(os.path.join(fx.run, "sdtune.done")))
        os.chmod(self.boot_dir, 0o755)
        self.once(fx, "second")
        self.assertEqual(self.boot_file(), self.SDTUNE_RECORD)
        self.assertEqual(fx.read("run/paperplane/sdtune"), "saved\n")

    def test_sdtune_a_directory_in_the_way_is_left_alone(self):
        fx = self.sdtune_fixture(self.SDTUNE_RECORD)
        os.makedirs(os.path.join(self.boot_dir, "sdtune.bin"))
        self.once(fx)
        self.assertEqual(os.listdir(os.path.join(self.boot_dir, "sdtune.bin")), [])
        self.assertIsNone(self.boot_file("sdtune.tmp"))
        self.assertIn("FAILED", fx.read("run/paperplane/sdtune"))

    def test_stale_lock_times_out_instead_of_hanging(self):
        fx = self.fixture()
        os.mkdir(os.path.join(fx.run, "log.lock"))
        self.assertEqual(self.once(fx, PAPERPLANE_LOCK_TRIES="2").returncode, 1)
        self.assertIn("lock timed out", fx.read("run/paperplane/log_status"))


def read_text(path):
    with open(path, errors="replace") as fh:
        return fh.read()


class TestBootGate(unittest.TestCase):
    """pp_testlog=1 on the kernel command line makes a test boot (common.sh testlog_on). Only then do logger.sh and
    shutdown.sh read and write the boot record; a plain boot writes no record, csv or counter to BOOT and reads
    nothing for it. The SD tuning cache (sdtune.bin) is saved on either boot, once."""

    PLAIN = "root=/dev/mmcblk0p2 rootwait ro init=/init fbcon=rotate:2 frontend=demo pp_sdpw=1\n"
    WORDS = {
        "root=/dev/mmcblk0p2 pp_testlog=1": True,
        "pp_testlog=1 quiet": True,
        "pp_testlog=0 pp_testlog=1": True,
        "pp_testlog=1 pp_testlog=0": False,
        "pp_testlog=1 pp_testlog=": False,
        "pp_testlog=10": False,
        "pp_testlog=yes": False,
        "pp_testlog": False,
        "xpp_testlog=1": False,
        "pp_testlog=1x": False,
        "": False,
        "root=/dev/mmcblk0p2 quiet pp_sdpw=1": False,
    }

    def fixture(self, cmdline=None, shell=DASH):
        fx = Fixture(shell)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        fx.write("proc/cmdline", self.PLAIN if cmdline is None else cmdline)
        fx.write("run/paperplane/t3", "3.51\n")
        fx.write("run/paperplane/menu_first_draw", "3.55\n")
        self.boot_dir = os.path.join(fx.root, "run", "paperplane-boot")
        self.logs = os.path.join(self.boot_dir, "logs")
        return fx

    # Logger's helpers, on this class's fixture.
    sdtune_fixture = Logger.sdtune_fixture
    boot_file = Logger.boot_file
    uboot_disk = Logger.uboot_disk

    def once(self, fx, why="test"):
        return subprocess.run([os.path.join(fx.lib, "logger.sh"), "once", why], env=fx.env(),
                              capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)

    def ask(self, fx, shell, lib):
        """testlog_on twice in one process with no PATH, so a fork would fail: on or off, twice."""
        script = (f'. "$PAPERPLANE_LIB/common.sh"\n. "{lib}"\nPATH=/nonexistent\n'
                  'testlog_on && echo on || echo off\ntestlog_on && echo on || echo off\n')
        result = subprocess.run([shell, "-c", script], env=fx.env(), capture_output=True, text=True,
                                timeout=TIMEOUT)
        return result.stdout

    def test_the_last_pp_testlog_word_decides_and_only_1_is_on(self):
        for shell in SHELLS:
            fx = self.fixture(shell=shell)
            for line, on in self.WORDS.items():
                fx.write("proc/cmdline", line + "\n")
                self.assertEqual(self.ask(fx, shell, "/dev/null"), "on\non\n" if on else "off\noff\n",
                                 (shell, line))
            os.unlink(os.path.join(fx.root, "proc", "cmdline"))
            self.assertEqual(self.ask(fx, shell, "/dev/null"), "off\noff\n", "no cmdline: off")

    def test_read_once_per_process(self):
        fx = self.fixture("pp_testlog=1\n")
        script = ('. "$PAPERPLANE_LIB/common.sh"\ntestlog_on && echo on\n'
                  'printf "pp_testlog=0\\n" >"$PAPERPLANE_ROOT/proc/cmdline"\ntestlog_on && echo still on\n')
        result = subprocess.run([DASH, "-c", script], env=fx.env(), capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(result.stdout, "on\nstill on\n")

    def test_one_testlog_on_for_every_script(self):
        # common.sh's testlog_on is the one definition (test_the_last_pp_testlog_word_decides_and_only_1_is_on has
        # its answers): no other script under system/ defines its own, and no device overlay has a common.sh or ppwifi.
        for device in sorted(os.listdir(os.path.join(ROOT, "devices"))):
            overlay = os.path.join(ROOT, "devices", device, "overlay", "lib", "paperplane")
            for name in ("common.sh", "ppwifi"):
                self.assertFalse(os.path.exists(os.path.join(overlay, name)), (device, name))
        lib = os.path.join(SYSTEM, "lib", "paperplane")
        defines = [name for name in sorted(os.listdir(lib))
                   if re.search(r"^(testlog_on|word_on)\(\)", read_text(os.path.join(lib, name)), re.M)]
        self.assertEqual(defines, ["common.sh"])

    def test_only_logger_and_shutdown_ask_and_never_boot_or_the_menu(self):
        # The word is read only by scripts that run after the first frame: testlog_on itself, or record_on
        # (a test boot or a failure), which asks it.
        # Code lines only: system/ has the RG SP's startup-record.sh, whose comment names testlog_on (the V4 never
        # sources it).
        lib = os.path.join(SYSTEM, "lib", "paperplane")
        code = lambda name: "\n".join(l for l in read_text(os.path.join(lib, name)).splitlines()
                                      if not l.lstrip().startswith("#"))
        askers = sorted(name for name in os.listdir(lib) if re.search(r"\b(testlog_on|record_on)\b", code(name)))
        # Also boot-record.sh, the logger's record code (sourced by logger.sh for a record only), and ppwifi, one file
        # for both devices: dhcp_ask_start counts the discovers on a test boot, behind the device's
        # PP_WIFI_ASK_ADDRESS. And the network services (netapps.sh, ppsync, ppts), which start only after Wi-Fi has a
        # lease: their probe, their programs' logs and Tailscale's login link on GAMES, on a test boot. And the
        # btaudiolog, livelog.sh (started by the menu) and sleeptest run on test boots only; ppbt keeps BlueALSA's maps.
        self.assertEqual(askers, ["boot-record.sh", "btaudiolog", "common.sh", "livelog.sh", "logger.sh", "netapps.sh",
                                  "ppbt", "ppsync", "ppts", "ppwifi", "shutdown.sh", "sleeptest"])

    def test_a_plain_boot_writes_no_record_and_reads_no_slot(self):
        for shell in SHELLS:
            fx = self.fixture(shell=shell)
            self.uboot_disk(fx)
            self.assertEqual(self.once(fx).returncode, 0, shell)
            self.assertFalse(os.path.exists(self.logs), shell)
            for name in ("boot_no", "uboot_slot", "uboot_slot.time", "record.txt", "record.csv", "log_rotation"):
                self.assertFalse(os.path.exists(os.path.join(fx.run, name)), (shell, name))
            # One mount for the SD tuning cache (none in this fixture: "no record"), read-only, then none at all.
            self.assertEqual([c for c in fx.commands() if c.startswith("mount -t vfat")],
                             [f"mount -t vfat -o ro,noatime {fx.root}/dev/mmcblk0p1 {self.boot_dir}"], shell)
            self.assertTrue(os.path.exists(os.path.join(fx.run, "sdtune.done")), shell)
            self.once(fx, "second")
            self.assertEqual(sum(c.startswith("mount -t vfat") for c in fx.commands()), 1, shell)
            self.assertFalse(os.path.exists(self.logs), shell)

    def test_a_plain_boot_still_saves_the_sd_tuning_cache_once(self):
        fx = self.sdtune_fixture(Logger.SDTUNE_RECORD)
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertEqual(self.boot_file(), Logger.SDTUNE_RECORD)
        self.assertEqual(fx.read("run/paperplane/sdtune"), "saved\n")
        self.assertEqual(sorted(os.listdir(self.boot_dir)), ["sdtune.bin"], "nothing but the cache")
        # Read-only for the comparison; changed, so unmounted and mounted again read-write.
        boot = [c for c in fx.commands() if c.startswith(("mount", "umount", "sync"))]
        dev = os.path.join(fx.root, "dev", "mmcblk0p1")
        self.assertEqual(boot, [f"mount -t vfat -o ro,noatime {dev} {self.boot_dir}", f"umount {self.boot_dir}",
                                f"mount -t vfat -o rw,noatime {dev} {self.boot_dir}",
                                f"sync {self.boot_dir}/sdtune.tmp", "sync", f"umount {self.boot_dir}", "sync"])
        self.once(fx, "second")
        self.assertEqual(sum(c.startswith("mount -t vfat") for c in fx.commands()), 2)

    def test_a_plain_boot_with_the_cache_unchanged_never_mounts_boot_read_write(self):
        for shell in SHELLS:
            fx = self.sdtune_fixture(Logger.SDTUNE_RECORD, shell)
            os.makedirs(self.boot_dir, exist_ok=True)
            path = os.path.join(self.boot_dir, "sdtune.bin")
            with open(path, "wb") as fh:
                fh.write(Logger.SDTUNE_RECORD)
            os.utime(path, (1000000000, 1000000000))
            self.assertEqual(self.once(fx).returncode, 0, shell)
            self.once(fx, "second")
            mounts = [c for c in fx.commands() if c.startswith(("mount", "umount"))]
            self.assertEqual(mounts, [f"mount -t vfat -o ro,noatime {fx.root}/dev/mmcblk0p1 {self.boot_dir}",
                                      f"umount {self.boot_dir}"], shell)
            self.assertEqual(fx.read("run/paperplane/sdtune"), "unchanged\n", shell)
            self.assertEqual(os.stat(path).st_mtime, 1000000000, shell)
            self.assertEqual(sorted(os.listdir(self.boot_dir)), ["sdtune.bin"], shell)

    def test_a_failed_read_write_mount_leaves_the_cache_for_the_next_record(self):
        fx = self.sdtune_fixture(Logger.SDTUNE_RECORD)
        proc = subprocess.run([os.path.join(fx.lib, "logger.sh"), "once", "first"],
                              env=fx.env(FAKE_MOUNT_RW_FAIL="1"), capture_output=True, text=True, timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(fx.read("run/paperplane/sdtune"), "FAILED: cannot mount BOOT read-write\n")
        self.assertFalse(os.path.exists(os.path.join(fx.run, "sdtune.done")))
        self.assertIsNone(self.boot_file())
        # Unmounted once (the read-only mount), never again: nothing was left mounted.
        self.assertEqual(sum(c.startswith("umount") for c in fx.commands()), 1)
        self.assertEqual(fx.read("run/paperplane/boot_unmount"), "clean\n")
        self.assertEqual(self.once(fx, "second").returncode, 0)
        self.assertEqual(self.boot_file(), Logger.SDTUNE_RECORD)
        self.assertEqual(fx.read("run/paperplane/sdtune"), "saved\n")

    def test_a_test_boot_mounts_boot_only_for_the_cache_and_writes_its_record_to_games(self):
        fx = self.sdtune_fixture(Logger.SDTUNE_RECORD)
        fx.write("proc/cmdline", self.PLAIN.replace("\n", " pp_testlog=1\n"))
        logs = games_mounted(fx)
        self.assertEqual(self.once(fx).returncode, 0)
        # Read-only for the comparison, read-write only because the cache changed; GAMES is not mounted again.
        dev = os.path.join(fx.root, "dev", "mmcblk0p1")
        self.assertEqual([c for c in fx.commands() if c.startswith("mount")],
                         [f"mount -t vfat -o ro,noatime {dev} {self.boot_dir}",
                          f"mount -t vfat -o rw,noatime {dev} {self.boot_dir}"])
        self.assertEqual(self.boot_file(), Logger.SDTUNE_RECORD)
        self.assertEqual(sorted(os.listdir(self.boot_dir)), ["sdtune.bin"], "no record on BOOT")
        self.assertIn("== sd tuning cache ==\nsaved\n", read_text(os.path.join(logs, "system-00001.txt")))

    def test_a_plain_daemon_mounts_once_whatever_wakes_it(self):
        fx = self.fixture()
        fx.spawn("logger.sh")
        wait_until(lambda: os.path.exists(os.path.join(fx.run, "sdtune.done")), "the cache step")
        for why in ("settled", "wifi", "first-input"):
            with open(os.path.join(fx.run, "log.fifo"), "w") as fh:
                fh.write(why + "\n")
        time.sleep(0.5)  # window: a second mount would come in this time
        self.assertEqual(sum(c.startswith("mount -t vfat") for c in fx.commands()), 1)
        self.assertFalse(os.path.exists(self.logs))

    def test_the_logger_runs_at_the_lowest_priority_off_a_test_boot(self):
        for cmdline, niced in ((self.PLAIN, True), (self.PLAIN.replace("\n", " pp_testlog=1\n"), False)):
            fx = self.fixture(cmdline)
            fx.write("run/paperplane/sdtune.done", "")
            fx.write("run/paperplane/failure", "frontend-failed\n")
            fx.spawn("logger.sh")
            wait_until(lambda: fx.exists("run/paperplane/record_where"), "the first record")
            renice = [c for c in fx.commands() if c.startswith("renice")]
            self.assertEqual(len(renice), 1 if niced else 0, (cmdline, renice))
            if niced:
                self.assertRegex(renice[0], r"^renice -n 19 -p \d+$")
        # "once" serves power-off and init, which must not be slowed: not niced.
        fx = self.fixture()
        fx.write("run/paperplane/failure", "frontend-failed\n")
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertFalse([c for c in fx.commands() if c.startswith("renice")])

    def test_a_test_boot_writes_the_record_with_testlog_on(self):
        fx = self.fixture(self.PLAIN.replace("\n", " pp_testlog=1\n"))
        self.uboot_disk(fx)
        logs = games_mounted(fx)
        self.assertEqual(self.once(fx).returncode, 0)
        text = read_text(os.path.join(logs, "system-00001.txt"))
        # A test boot's header also has the loader's boot stages (none in the V4's device tree), the card's entry and
        # its sequence (none on this device).
        self.assertRegex(text, r"\nu_boot_slot=crc32:1f323b66\nu_boot_slot_read=[^\n]*\n"
                               r"bootstage=absent \(no /proc/device-tree/bootstage: a loader without stamps\)\n"
                               r"bootstage_read=[^\n]*\npp_entry=none\ntestlog=on\nrecord_why=testlog\n"
                               r"sequence=none on this device\nfat_dirty=none\nlog_rotation=not yet\n"
                               r"record_target=games\nclock=")
        self.assertTrue(os.path.exists(os.path.join(logs, "system-00001.csv")))
        self.assertEqual(read_text(os.path.join(logs, "boot_count.txt")), "1\n")
        self.assertEqual(fx.read("run/paperplane/log_no"), "1\n")
        self.assertFalse(os.path.exists(self.logs))

    def shutdown(self, fx, action):
        return fx.call([os.path.join(fx.lib, "shutdown.sh"), action], env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="60"),
                       stdin=subprocess.DEVNULL, text=False)

    def test_a_plain_power_off_and_restart_work_and_leave_boot_alone(self):
        for action in ("poweroff", "reboot"):
            fx = self.fixture()
            fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n")
            self.assertEqual(self.shutdown(fx, action).returncode, 0, action)
            commands = fx.commands()
            self.assertIn(f"busybox {action} -f", commands, action)
            self.assertIn(f"umount {fx.root}/mnt/games", commands, "GAMES still flushed and unmounted")
            self.assertFalse(os.path.exists(self.logs), action)
            for name in ("prereboot", "prereboot.start", "prereboot.tmp", "prereboot.start.tmp", "boot_no"):
                self.assertFalse(os.path.exists(os.path.join(fx.run, name)), (action, name))
            # No cache saved yet this boot: one mount for it, read-only (no record here), at the record's place.
            self.assertEqual([c for c in commands if c.startswith("mount -t vfat")],
                             [f"mount -t vfat -o ro,noatime {fx.root}/dev/mmcblk0p1 {self.boot_dir}"], action)
            kmsg = fx.read("dev/kmsg")
            self.assertIn(f"pp_shutdown: {action} -f now", kmsg)
            self.assertIn("record=none", kmsg)
            # The step's word alone: the help for a stuck screen is for test boots.
            screen = fx.read("dev/tty1")
            self.assertRegex(screen, r"\033\[H\n [^\n]*\.\.\.\n", action)
            if action == "poweroff":
                self.assertIn("\033[H\n Powering off...\n", screen)
            self.assertNotIn("20 seconds", screen, action)
            self.assertNotIn("film the screen", screen, action)

    def test_a_plain_power_off_after_the_cache_runs_no_logger(self):
        fx = self.fixture()
        fx.write("run/paperplane/sdtune.done", "")
        self.assertEqual(self.shutdown(fx, "poweroff").returncode, 0)
        commands = fx.commands()
        self.assertIn("busybox poweroff -f", commands)
        self.assertFalse(any(c.startswith("mount -t vfat") for c in commands))
        self.assertFalse(os.path.exists(os.path.join(fx.run, "log_status")))

    def test_a_test_power_off_keeps_the_captures_and_the_record(self):
        fx = self.fixture(self.PLAIN.replace("\n", " pp_testlog=1\n"))
        self.assertEqual(self.shutdown(fx, "poweroff").returncode, 0)
        with open(os.path.join(self.logs, "boot-00001.txt")) as fh:
            text = fh.read()
        self.assertIn("record=shutdown-poweroff\n", text)
        self.assertIn("testlog=on\n", text)
        self.assertIn("== state before the power-off or reboot ==", text)
        self.assertIn("\033[H\n Powering off...\n\n If nothing changes within 20 seconds this step failed.\n"
                      " Please film the screen, then hold POWER or wait for the battery.\n", fx.read("dev/tty1"))
        self.assertIn("busybox poweroff -f", fx.commands())


class FailureRecord(unittest.TestCase):
    """A failure writes the boot record on any boot, after the failure's text is on the screen; it is the plain record
    (testlog=off) with a record_why= line, and the boot's later records, the power-off one included, follow. A healthy
    plain boot still writes nothing (TestBootGate)."""

    PLAIN = TestBootGate.PLAIN

    def fixture(self, shell=DASH, cmdline=None, run_dir=True):
        fx = Fixture(shell)
        self.addCleanup(fx.cleanup)
        if run_dir:
            fx.prepare_run_dir()
        fx.write("proc/cmdline", cmdline or self.PLAIN)
        self.logs = os.path.join(fx.root, "run", "paperplane-boot", "logs")
        return fx

    def record(self, number=1):
        path = os.path.join(self.logs, f"boot-{number:05d}.txt")
        return read_text(path) if os.path.exists(path) else ""

    # Stays running like the real logger and reports whether the failure screen was already drawn when it ran.
    LOGGER = ('record() {\n'
              '    s=no; grep -q "PaperPlane could not start" "$PAPERPLANE_ROOT/dev/tty1" && s=yes\n'
              '    echo "logger $1 screen=$s failure=$(tr "\\n" " " <"$PAPERPLANE_ROOT/run/paperplane/failure")" '
              '>>"$PAPERPLANE_TEST_LOG"\n'
              '    printf "WHERE\\n" >"$PAPERPLANE_ROOT/run/paperplane/record_where"\n'
              '}\n'
              'exec 5<>"$PAPERPLANE_ROOT/run/paperplane/log.fifo"\n'
              ': >"$PAPERPLANE_ROOT/run/paperplane/logger-open"\n'
              'record initial\n'
              'while read -r why <&5; do record "$why"; done')
    SCREEN = (f"\033[0m\033[r\033[2J\033[H\n PaperPlane could not start\n Build: {BUILD_ID}\n\n %s\n\n%s "
              "It is safe to turn the device off.\n")

    def test_the_failure_screen_first_then_the_record_in_the_background(self):
        for shell in SHELLS:
            fx = self.fixture(shell, run_dir=False)
            # Each menu run ends once the logger has its FIFO open (a wake sent before that is dropped) and has written
            # the last run's record, so the fatal wake finds it idle and its record comes within boot.sh's wait.
            fx.stub_script("menu.sh", 'n=$(cat "$PAPERPLANE_ROOT/m" 2>/dev/null || echo 0); echo $((n + 1)) >"$PAPERPLANE_ROOT/m"\n'
                                      'i=0; while { [ ! -e "$PAPERPLANE_ROOT/run/paperplane/logger-open" ] || '
                                      '[ "$(grep -c "^logger menu-exit" "$PAPERPLANE_TEST_LOG")" -lt "$n" ]; } && '
                                      '[ $i -lt 600 ]; do sleep 0.05; i=$((i + 1)); done\nexit 7')
            fx.stub_script("inputd.sh", "exit 0")
            fx.stub_script("logger.sh", self.LOGGER.replace("WHERE", "games system-00012"))
            proc = fx.spawn("boot.sh", PAPERPLANE_RESTART_DELAY="0.2", PAPERPLANE_T2="3.48")
            wait_until(lambda: any(c.startswith("logger fatal") for c in fx.commands()), "the fatal record")
            fatal = [c for c in fx.commands() if c.startswith("logger fatal")]
            # frontend=demo with no such frontend in the image: noted at once, the record follows with the next.
            self.assertEqual(fatal, ["logger fatal screen=yes failure=frontend-not-found menu-exit menu-exit menu-exit "
                                     "menu-exit fatal "], shell)
            # The screen without where the record is, then, once it is written, again with it.
            text = "Menu failed 5 times in a row, last rc=7. Not restarting."
            wanted = (self.SCREEN % (text, "") + self.SCREEN % (text, " Logs: GAMES, PaperPlane/logs\n"))
            wait_until(lambda: fx.read("dev/tty1").endswith(wanted), "the screen again")
            self.assertNotIn("A10 DIAG FAILURE", fx.read("dev/tty1"))
            self.assertIsNone(proc.poll(), "boot.sh stays idle")

    def test_the_failure_screen_names_boot_or_nothing(self):
        # The fixture's FIFOs already exist, so start_services' mkfifo fails: a fatal stop before the first frame.
        text = "mkfifo failed under "
        for where, line in (("boot boot-00003", " Logs: BOOT, logs\n"), ("none", None)):
            fx = self.fixture()
            fx.stub_script("menu.sh", "sleep 60")
            fx.stub_script("inputd.sh", "exit 0")
            fx.stub_script("logger.sh", self.LOGGER.replace("WHERE", where))
            fx.spawn("boot.sh", PAPERPLANE_RESTART_DELAY="0", PAPERPLANE_T2="3.48")
            wait_until(lambda: any(c.startswith("logger ") for c in fx.commands()), "the record")
            first = self.SCREEN % (text + fx.run, "")
            if line:
                wait_until(lambda: fx.read("dev/tty1").endswith(first + self.SCREEN % (text + fx.run, line)),
                           "the screen again")
            else:
                time.sleep(0.3)  # window: a redraw after the record would come in this time
                self.assertTrue(fx.read("dev/tty1").endswith(first), where)
                self.assertNotIn("Logs:", fx.read("dev/tty1"))

    def test_without_the_text_menu_the_failure_screen_shows_the_reason(self):
        """An image without menu.sh and inputd.sh (every image but the diagnostic image and a test
        kit that asks for them) shows the failure screen where the text menu would have opened, with the reason the
        menu's status line would have shown, records it and stays idle; nothing restarts."""
        for shell in SHELLS:
            fx = self.fixture(shell, run_dir=False)
            for name in ("menu.sh", "inputd.sh", "reboottest"):
                os.remove(os.path.join(fx.lib, name))
            proc = fx.spawn("boot.sh", PAPERPLANE_RESTART_DELAY="0", PAPERPLANE_T2="3.48")
            wait_until(lambda: "record_why=failure (frontend-not-found,no-text-menu)\n" in self.record(), "the record")
            # No GAMES partition in this fixture: the record is on BOOT, and the screen says so once it is written.
            wait_until(lambda: "Logs: BOOT" in fx.read("dev/tty1"), "the screen again")
            screen = fx.read("dev/tty1")
            self.assertIn(f"\n PaperPlane could not start\n Build: {BUILD_ID}\n\n Frontend 'demo' not found in this "
                          "image.\n\n Logs: BOOT, logs\n It is safe to turn the device off.\n", screen, shell)
            self.assertNotIn("Showing this menu", screen)
            self.assertNotIn("Restart", screen)
            self.assertIsNone(proc.poll(), "boot.sh stays idle")

    def test_with_the_text_menu_its_status_line_says_it_shows(self):
        for shell in SHELLS:
            fx = self.fixture(shell, run_dir=False)
            fx.stub_script("menu.sh", "sleep 60")
            fx.stub_script("inputd.sh", "exit 0")
            fx.spawn("boot.sh", PAPERPLANE_RESTART_DELAY="0", PAPERPLANE_T2="3.48")
            wait_until(lambda: os.path.exists(os.path.join(fx.run, "frontend_status")), "the status line")
            self.assertEqual(fx.read("run/paperplane/frontend_status"),
                             "Frontend 'demo' not found in this image. Showing this menu.\n", shell)

    def test_a_fatal_stop_without_the_word_writes_the_plain_record(self):
        for shell in SHELLS:
            fx = self.fixture(shell, run_dir=False)
            fx.stub_script("menu.sh", "exit 7")
            fx.stub_script("inputd.sh", "exit 0")
            Logger.uboot_disk(self, fx)
            fx.spawn("boot.sh", PAPERPLANE_RESTART_DELAY="0", PAPERPLANE_T2="3.48")
            why = "failure (frontend-not-found,menu-exit,fatal)"
            wait_until(lambda: f"\nrecord_why={why}\n" in self.record(), "the fatal record")
            text = self.record()
            # No GAMES partition in this fixture: the record is BOOT's.
            self.assertIn("\nrecord_target=boot (no GAMES partition) log_no=none\n", text)
            self.assertRegex(text, r"\nu_boot_slot=crc32:1f323b66\nu_boot_slot_read=[^\n]*\ntestlog=off\n"
                                   + re.escape(f"record_why={why}\n") + "fat_dirty=")
            self.assertIn("\nfatal=Menu failed 5 times in a row, last rc=7. Not restarting.\n", text)
            # The .csv follows the .txt in the same write.
            wait_until(lambda: os.path.exists(os.path.join(self.logs, "boot-00001.csv")), "the csv")
            # BOOT read-only for the SD tuning cache's comparison, read-write for the record.
            vfat = [c.split()[4] for c in fx.commands() if c.startswith("mount -t vfat")]
            self.assertEqual(vfat[:2], ["ro,noatime", "rw,noatime"], shell)

    def test_a_fatal_stop_before_the_first_frame_writes_the_record_too(self):
        # start_services' mkfifo fails (the FIFOs are there already): fatal before any menu or frontend.
        for shell in SHELLS:
            fx = self.fixture(shell)
            fx.stub_script("menu.sh", 'echo "menu started" >>"$PAPERPLANE_TEST_LOG"; sleep 60')
            fx.stub_script("inputd.sh", "exit 0")
            fx.spawn("boot.sh", PAPERPLANE_RESTART_DELAY="0", PAPERPLANE_T2="3.48")
            wait_until(lambda: "\nrecord_why=failure (fatal)\n" in self.record(), "the record")
            self.assertIn("\n PaperPlane could not start\n", fx.read("dev/tty1"))
            self.assertIn("mkfifo failed under", fx.read("run/paperplane/fatal"))
            self.assertIn("\ntestlog=off\n", self.record())
            self.assertNotIn("menu started", fx.commands())

    def test_a_noted_failure_turns_a_plain_daemon_into_a_recording_one(self):
        fx = self.fixture()
        # The mark start_logger_once makes on the device: record_failure then wakes this logger, not a second.
        os.mkdir(os.path.join(fx.run, "logger.started"))
        fx.spawn("logger.sh")
        wait_until(lambda: os.path.exists(os.path.join(fx.run, "sdtune.done")), "the cache step")
        time.sleep(0.2)  # window: a plain daemon that wrote logs would have begun in this time
        self.assertFalse(os.path.exists(self.logs))
        result = fx.source_and_run("record_failure frontend-failed")
        self.assertEqual(result.returncode, 0, result.stderr)
        wait_until(lambda: "\nrecord=frontend-failed\n" in self.record(), "the record")
        self.assertIn("\ntestlog=off\nrecord_why=failure (frontend-failed)\n", self.record())
        self.assertEqual(fx.read("run/paperplane/failure"), "frontend-failed\n")
        # Then each wake writes it again, as on a test boot.
        with open(os.path.join(fx.run, "log.fifo"), "w") as fh:
            fh.write("settled\n")
        wait_until(lambda: "\nrecord=settled\n" in self.record(), "the next record")
        mounts = [c.split()[4] for c in fx.commands() if c.startswith("mount -t vfat")]
        self.assertEqual(mounts[0], "ro,noatime", "the cache step, before the failure")
        self.assertEqual(set(mounts[1:]), {"rw,noatime"})

    def test_the_power_off_after_a_failure_writes_its_record_with_the_captures(self):
        fx = self.fixture()
        fx.write("run/paperplane/failure", "frontend-failed\n")
        fx.write("run/paperplane/sdtune.done", "")
        result = fx.call([os.path.join(fx.lib, "shutdown.sh"), "poweroff"], env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="60"),
                         stdin=subprocess.DEVNULL, text=False)
        self.assertEqual(result.returncode, 0)
        text = self.record()
        self.assertIn("\nrecord=shutdown-poweroff\n", text)
        self.assertIn("\ntestlog=off\nrecord_why=failure (frontend-failed)\n", text)
        self.assertIn("== state before the power-off or reboot ==", text)
        self.assertIn("record=boot-00001", fx.read("dev/kmsg"))

    def test_a_failed_power_off_or_restart_writes_the_record_after_its_text(self):
        for action, word in (("poweroff", "Powering off"), ("reboot", "Rebooting")):
            fx = self.fixture()
            fx.write("run/paperplane/sdtune.done", "")
            result = fx.call([os.path.join(fx.lib, "shutdown.sh"), action],
                             env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="60", FAKE_BUSYBOX_RC="1"),
                             stdin=subprocess.DEVNULL, text=False)
            self.assertEqual(result.returncode, 1, action)
            self.assertIn(f"\n {word} failed, rc=1. It is safe to remove power.\n", fx.read("dev/tty1"))
            commands = fx.commands()
            vfat = [i for i, c in enumerate(commands) if c.startswith("mount -t vfat")]
            self.assertEqual(len(vfat), 1, (action, commands))
            self.assertLess(commands.index(f"busybox {action} -f"), vfat[0], "the record after the failed -f")
            self.assertIn(" -o rw,noatime ", commands[vfat[0]])
            text = self.record()
            self.assertIn(f"\nrecord={action}-failed\n", text)
            self.assertIn(f"\ntestlog=off\nrecord_why=failure ({action}-failed)\n", text)
            self.assertFalse(fx.exists("run/paperplane/shutting_down"))

    def test_a_test_boot_says_why_and_a_failure_is_added(self):
        fx = self.fixture(cmdline=self.PLAIN.replace("\n", " pp_testlog=1\n"))
        result = subprocess.run([os.path.join(fx.lib, "logger.sh"), "once", "settled"], env=fx.env(),
                                capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0)
        self.assertIn("\ntestlog=on\nrecord_why=testlog\n", self.record())
        fx.write("run/paperplane/failure", "frontend-exit\nfrontend-exit\n")
        subprocess.run([os.path.join(fx.lib, "logger.sh"), "once", "frontend-exit"], env=fx.env(),
                       capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
        self.assertIn("\ntestlog=on\nrecord_why=testlog, failure (frontend-exit)\n", self.record())

    def test_every_failure_path_notes_what_failed(self):
        """Each failure text of boot.sh is followed by its failure word (the record follows); shutdown.sh's own."""
        boot = read_text(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh"))
        self.assertIn('    show_failure "$1"\n    record_failure "$2"\n', boot)
        for text, word in (("fatal() {\n", 'failure_stop "$*" fatal'),
                           ("is not valid. Showing this menu.\"\n", "failure_mark frontend-not-valid"),
                           ("not found in this image. Showing this menu.\"\n", "failure_mark frontend-not-found"),
                           ("LINE=${LINE% Showing this menu.}\n",
                            'failure_stop "${LINE:-No frontend set.}" no-text-menu'),
                           ("could not start: ${LINE:-no reason given}\"\n", "record_failure frontend-cannot-start"),
                           ("last rc=$frontend_rc.\" logs\n", "record_failure frontend-failed"),
                           ("Restart %s of %s...\\n' \\\n            \"$FRONTEND\"", "record_failure frontend-exit"),
                           ("\"$menu_rc\" \"$menu_fails\" \"$MENU_MAX_FAILS\"\n", "record_failure menu-exit")):
            at = boot.index(text)
            self.assertIn(word, boot[at:at + 250], text)
        shutdown = read_text(os.path.join(SYSTEM, "lib", "paperplane", "shutdown.sh"))
        self.assertIn('    failure_mark "$action-failed"\n    "$LIB/logger.sh" once "$action-failed"', shutdown)
        init = read_text(os.path.join(SYSTEM, "init"))
        self.assertIn("printf 'boot-script-ended\\n' >>/run/paperplane/failure", init)
        self.assertIn("/lib/paperplane/logger.sh once boot-script-ended </dev/null >/dev/null 2>&1 &", init)

    def test_no_record_and_no_new_text_when_run_is_missing(self):
        # tmpfs on /run failed: the failure screen as before, no record attempted (no /run for the logger to use).
        boot = read_text(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh"))
        at = boot.index('show_failure "tmpfs on /run failed')
        self.assertEqual(boot[at:boot.index("\n    fi\n", at)].count("record_failure"), 0)


class DiagnosticLogs(unittest.TestCase):

    PLAIN = TestBootGate.PLAIN
    GAMES_LINE = GAMES_LINE

    def fixture(self, cmdline=None, number="42", mounted=True, shell=DASH, diag=True):
        fx = Fixture(shell)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        fx.write("proc/cmdline", cmdline or self.PLAIN)
        fx.write("run/paperplane/t3", "3.51\n")
        fx.write("run/paperplane/menu_first_draw", "3.55\n")
        if mounted:
            fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n" + self.GAMES_LINE)
        else:
            fx.write("dev/mmcblk0p3", "")
        os.makedirs(os.path.join(fx.root, "mnt", "games"))
        if diag:
            fx.write("run/paperplane/diag", (number or "1") + "\n")
        if number is not None:
            fx.write("run/paperplane/log_no", number + "\n")
        self.games_logs = os.path.join(fx.root, "mnt", "games", "PaperPlane", "logs")
        self.private_logs = os.path.join(fx.root, "run", "paperplane-games", "PaperPlane", "logs")
        self.boot_logs = os.path.join(fx.root, "run", "paperplane-boot", "logs")
        return fx

    def once(self, fx, why="settled", **env):
        return subprocess.run([os.path.join(fx.lib, "logger.sh"), "once", why], env=fx.env(**env),
                              capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)

    def record(self, n=42, ext="txt", logs=None):
        return read_text(os.path.join(logs or self.games_logs, f"system-{n:05d}.{ext}"))

    def test_off_writes_nothing_to_games_and_reads_nothing_for_a_record(self):
        for shell in SHELLS:
            fx = self.fixture(number=None, shell=shell, diag=False)
            self.assertEqual(self.once(fx).returncode, 0, shell)
            self.assertFalse(os.path.exists(os.path.join(fx.root, "mnt", "games", "PaperPlane")), shell)
            self.assertFalse(os.path.exists(self.boot_logs), shell)
            for name in ("record.txt", "record.csv", "games_rotation", "uboot_slot", "clock_mark", "log_no",
                         "record_where"):
                self.assertFalse(os.path.exists(os.path.join(fx.run, name)), (shell, name))
            # BOOT only for the SD tuning cache, read-only, as on any plain boot; GAMES never mounted.
            self.assertEqual([c for c in fx.commands() if c.startswith("mount")],
                             [f"mount -t vfat -o ro,noatime {fx.root}/dev/mmcblk0p1 {fx.root}/run/paperplane-boot"],
                             shell)

    def test_on_the_full_record_goes_to_games_beside_the_menu_s_log(self):
        for shell in SHELLS:
            fx = self.fixture(shell=shell)
            Logger.uboot_disk(self, fx)
            self.assertEqual(self.once(fx).returncode, 0, shell)
            self.assertEqual(sorted(os.listdir(self.games_logs)), ["system-00042.csv", "system-00042.txt"], shell)
            text = self.record()
            self.assertIn("\nboot_counter=42\n", text)
            self.assertIn("\ntestlog=off\nrecord_why=diagnostic-logs\n", text)
            self.assertIn("\nrecord_target=games\n", text)
            # A test boot's parts: the loader's, its stages, the LEDs, the test sections and the power state.
            for part in ("\nu_boot_slot=crc32:", "\nbootstage=absent", "== leds (/sys/class/leds, read only) ==",
                         "== clocks: display, video PLL, SD ==", "== power supplies (uevent) ==",
                         "== power state (/sys/class/power_supply, read only) ==", "== dmesg =="):
                self.assertIn(part, text, (shell, part))
            self.assertEqual(self.record(ext="csv").splitlines()[1].split(",")[0], "42")
            # Nothing on BOOT but the device's own step; the files synced in place (GAMES stays mounted).
            self.assertFalse(os.path.exists(self.boot_logs), shell)
            commands = fx.commands()
            self.assertFalse(any(c.startswith(("mount", "umount")) and "games" in c for c in commands), shell)
            self.assertFalse(any(c.startswith("mount -t vfat -o rw") for c in commands), shell)
            self.assertIn(f"sync {self.games_logs}/system-00042.tmp", commands, shell)
            self.assertIn(f"sync {self.games_logs}/system-00042.ctmp", commands, shell)
            self.assertIn(f"sync {self.games_logs}", commands, shell)
            self.assertEqual(fx.read("run/paperplane/log_status"), "saved system-00042 (settled)\n")
            self.assertEqual(fx.read("run/paperplane/record_where"), "games system-00042\n")

    def test_the_record_is_masked(self):
        fx = self.fixture(self.PLAIN.replace("\n", " pp_sdtune=5453505078000c00,1d00ffee5aa5c3d2,00000000fa6e5e71\n"))
        dmesg = os.path.join(fx.dir, "dmesg.txt")
        with open(dmesg, "w") as fh:
            fh.write("[    5.0] wlan0: authenticate with 0a:1b:2c:3d:4e:5f\n[    6.0] ppwifi: ip=192.0.2.15 router=192.0.2.1\n"
                     "[    7.0] Kernel command line: root=/dev/mmcblk0p2 pp_sdtune=5453505078000c00,1d00ffee5aa5c3d2\n")
        self.assertEqual(self.once(fx, FAKE_DMESG=dmesg).returncode, 0)
        text = self.record()
        for secret in ("0a:1b:2c", "192.0.2", "5453505078", "1d00ffee", "fa6e5e71"):
            self.assertNotIn(secret, text)
        self.assertIn("pp_sdtune=set", text)
        self.assertIn("<mac>", text)

    def test_a_test_boot_s_record_goes_to_games_too_whatever_the_file_says(self):
        for diag in (True, False):
            fx = self.fixture(self.PLAIN.replace("\n", " pp_testlog=1\n"), diag=diag)
            self.assertEqual(self.once(fx).returncode, 0)
            self.assertIn("\ntestlog=on\nrecord_why=testlog\n", self.record())
            self.assertFalse(os.path.exists(self.boot_logs), diag)

    def test_a_failure_with_the_setting_on_is_one_record_on_games(self):
        fx = self.fixture()
        fx.write("run/paperplane/failure", "frontend-failed\n")
        self.assertEqual(self.once(fx, "frontend-exit").returncode, 0)
        self.assertIn("\nrecord_why=diagnostic-logs, failure (frontend-failed)\n", self.record())
        self.assertFalse(os.path.exists(self.boot_logs))

    def test_without_games_mounted_it_is_mounted_apart_for_the_write_and_unmounted(self):
        # shutdown.sh unmounts GAMES before the power-off record.
        fx = self.fixture(mounted=False)
        self.assertEqual(self.once(fx, "shutdown-poweroff").returncode, 0)
        self.assertIn("record=shutdown-poweroff\n", self.record(logs=self.private_logs))
        commands = fx.commands()
        private = f"{fx.root}/run/paperplane-games"
        mount = commands.index(f"mount -t vfat -o rw,noatime,utf8,iocharset=ascii {fx.root}/dev/mmcblk0p3 {private}")
        umount = commands.index(f"umount {private}")
        self.assertLess(mount, umount)
        self.assertIn("sync", commands[mount:umount])
        self.assertFalse(any("/mnt/games" in c for c in commands if c.startswith(("mount", "umount"))))
        self.assertEqual(fx.read("run/paperplane/games_record_unmount"), "clean\n")
        self.assertFalse(os.path.isdir(os.path.join(fx.run, "log.lock")))
        self.assertEqual(fx.read("run/paperplane/record_where"), "games system-00042\n")

    def test_rotation_keeps_the_newest_20_boots_and_nothing_else_is_touched(self):
        fx = self.fixture(number="130")
        os.makedirs(self.games_logs)
        others = ("boot-00003.txt", "boot-00129.txt", "boot_count.txt", "retroarch-last.txt", "retroarch-00120-1.txt",
                  "system-00125.tmp", "system-abc.txt", "kernel-after-game.txt")
        for name in others:
            with open(os.path.join(self.games_logs, name), "w") as fh:
                fh.write("x\n")
        for n in range(1, 130):
            for ext in ("txt", "csv"):
                with open(os.path.join(self.games_logs, f"system-{n:05d}.{ext}"), "w") as fh:
                    fh.write(f"old {n}\n")
        fx.write("run/paperplane/t_settled", "10.88\n")
        self.assertEqual(self.once(fx).returncode, 0)
        kept = sorted({int(m.group(1)) for m in (re.fullmatch(r"system-(\d+)\.(txt|csv)", n)
                                                   for n in os.listdir(self.games_logs)) if m})
        # At most 50 boots' records go in one boot (as on BOOT): 129 old ones and this one, so 50 go now.
        self.assertEqual(kept, list(range(51, 131)))
        self.assertRegex(fx.read("run/paperplane/games_rotation"),
                         r"^removed=100 files of 50 boots, kept 80 boots, keep=20 ms=\d+\n$")
        for name in others:
            self.assertTrue(os.path.exists(os.path.join(self.games_logs, name)), name)
        # The next boots finish it: 20 boots, this one among them.
        for n in (131, 132):
            fx.write("run/paperplane/log_no", f"{n}\n")
            os.unlink(os.path.join(fx.run, "games_rotation"))
            self.assertEqual(self.once(fx).returncode, 0)
        kept = sorted({int(m.group(1)) for m in (re.fullmatch(r"system-(\d+)\.(txt|csv)", n)
                                                   for n in os.listdir(self.games_logs)) if m})
        self.assertEqual(kept, list(range(113, 133)))
        # Its result is in the boot's next record.
        self.assertIn("\nlog_rotation=not yet\n", self.record(132))
        self.assertEqual(self.once(fx, "wifi").returncode, 0)
        self.assertRegex(self.record(132), r"\nlog_rotation=removed=24 files of 12 boots, kept 20 boots, keep=20 ms=\d+\n")
        # BOOT's rotation is its own: not run for a GAMES record.
        self.assertFalse(os.path.exists(os.path.join(fx.run, "log_rotation")))

    def test_power_off_writes_the_captures_and_the_record_to_games(self):
        fx = self.fixture()
        fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n" + self.GAMES_LINE)
        proc = fx.call([os.path.join(fx.lib, "shutdown.sh"), "poweroff"],
                       env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="60"), stdin=subprocess.DEVNULL, text=False)
        self.assertEqual(proc.returncode, 0)
        text = self.record()
        self.assertIn("record=shutdown-poweroff\n", text)
        self.assertIn("== state before the power-off or reboot ==", text)
        self.assertFalse(os.path.exists(self.boot_logs))
        # The plain step's word only: the stuck-screen help is a test boot's.
        self.assertNotIn("20 seconds", fx.read("dev/tty1"))
        self.assertIn("busybox poweroff -f", fx.commands())

    def test_wake_starts_the_logger_once_in_its_own_session_then_wakes_it(self):
        fx = self.fixture()
        # The script as installed, behind a stand-in for the daemon it starts (logger.sh with no argument).
        fx.write_exec(os.path.join(fx.lib, "logger-real.sh"), read_text(os.path.join(fx.lib, "logger.sh")))
        fx.write_exec(os.path.join(fx.lib, "logger.sh"),
                      f'#!{DASH}\n[ $# -eq 0 ] && {{ echo "daemon started" >>"$PAPERPLANE_TEST_LOG"; exit 0; }}\n'
                      f'exec "{fx.lib}/logger-real.sh" "$@"\n')
        run = lambda: subprocess.run([os.path.join(fx.lib, "logger.sh"), "wake", "diag"], env=fx.env(),
                                     capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
        self.assertEqual(run().returncode, 0)
        wait_until(lambda: "daemon started" in fx.commands(), "the daemon")
        self.assertTrue(os.path.isdir(os.path.join(fx.run, "logger.started")))
        # Started: the second asks the running one (the FIFO), and starts nothing.
        reader = subprocess.Popen([DASH, "-c", 'read -r w <"$0"; echo "$w"', os.path.join(fx.run, "log.fifo")],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(reader.kill)
        self.assertEqual(run().returncode, 0)
        self.assertEqual(reader.communicate(timeout=TIMEOUT)[0], "diag\n")
        self.assertEqual(fx.commands().count("daemon started"), 1)

    def test_wake_without_the_setting_starts_nothing(self):
        fx = self.fixture(number=None, diag=False)
        proc = subprocess.run([os.path.join(fx.lib, "logger.sh"), "wake", "diag"], env=fx.env(),
                              capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(fx.run, "logger.started")))

    def test_the_off_path_on_the_boot_side_is_one_stat_of_tmpfs(self):
        # boot.sh and the scripts it runs before the first frame never name the file; common.sh's record_on asks it
        # (after testlog_on and the failure file), and record_on runs only after the first frame (start_logger_once at
        # the settled timer or a frontend's exit, shutdown.sh). The menu writes it (src/features/diag_logs.c).
        lib = os.path.join(SYSTEM, "lib", "paperplane")
        users = sorted(n for n in os.listdir(lib) if re.search(r"DIAG_FILE|/diag\b", read_text(os.path.join(lib, n))))
        self.assertEqual(users, ["boot-record.sh", "common.sh", "logger.sh"])
        common = read_text(os.path.join(lib, "common.sh"))
        self.assertIn('record_on() {\n    testlog_on || [ -e "$FAILURE_FILE" ] || [ -e "$RUN_DIR/diag" ]\n}\n', common)
        self.assertIn("\nDIAG_FILE=$RUN_DIR/diag\n", read_text(os.path.join(lib, "logger.sh")))
        # The logger starts the daemon for the menu in a session of its own.
        self.assertIn('setsid "$LIB/logger.sh" </dev/null', read_text(os.path.join(lib, "logger.sh")))


class LogFolder(unittest.TestCase):
    """Records on GAMES, the fallback to BOOT, and the log number shared with the menu."""

    TEST = TestBootGate.PLAIN.replace("\n", " pp_testlog=1\n")

    def fixture(self, shell=DASH):
        fx = Fixture(shell)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        fx.write("proc/cmdline", self.TEST)
        fx.write("run/paperplane/menu_first_draw", "3.55\n")
        self.boot_logs = os.path.join(fx.root, "run", "paperplane-boot", "logs")
        return fx

    def once(self, fx, why="settled", **env):
        return subprocess.run([os.path.join(fx.lib, "logger.sh"), "once", why], env=fx.env(**env),
                              capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)

    def fallback(self, fx, why, **env):
        self.assertEqual(self.once(fx, **env).returncode, 0, why)
        text = read_text(os.path.join(self.boot_logs, "boot-00001.txt"))
        self.assertIn(f"\nrecord_target=boot ({why}) log_no=none\n", text)
        self.assertTrue(os.path.exists(os.path.join(self.boot_logs, "boot-00001.csv")))
        self.assertEqual(fx.read("run/paperplane/record_where"), "boot boot-00001\n")
        self.assertEqual(fx.read("run/paperplane/log_status"), f"saved boot-00001 (settled) on BOOT: {why}\n")
        for games in ("mnt/games/PaperPlane", "run/paperplane-games/PaperPlane"):
            self.assertFalse(fx.exists(games), (why, games))
        return text

    def test_no_games_partition(self):
        fx = self.fixture()
        self.fallback(fx, "no GAMES partition")
        self.assertFalse(any("mmcblk0p3" in c for c in fx.commands()))

    def test_a_games_mount_that_fails(self):
        fx = self.fixture()
        games_partition(fx)
        self.fallback(fx, "cannot mount GAMES", FAKE_MOUNT_GAMES_FAIL="1")
        self.assertFalse(any(c.startswith("umount") and "paperplane-games" in c for c in fx.commands()))

    def test_games_mounted_read_only(self):
        # errors=remount-ro after a FAT error, or a power-off's remount: the record is not attempted there.
        fx = self.fixture()
        games_mounted(fx, "ro")
        os.makedirs(os.path.join(fx.root, "mnt", "games", "PaperPlane"))
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertIn("\nrecord_target=boot (GAMES is read-only) log_no=none\n",
                      read_text(os.path.join(self.boot_logs, "boot-00001.txt")))
        self.assertEqual(os.listdir(os.path.join(fx.root, "mnt", "games", "PaperPlane")), [])
        self.assertFalse(any("games" in c for c in fx.commands() if c.startswith(("mount", "umount"))))

    def test_a_games_setup_not_finished_is_left_alone(self):
        # gamessetup.sh's marker: a p3 of odd size is its unfinished setup, never mounted here.
        fx = self.fixture()
        games_partition(fx)
        os.makedirs(os.path.join(fx.root, "sys", "class", "block", "mmcblk0p3"))
        fx.write("sys/class/block/mmcblk0p3/size", "1000001\n")
        self.fallback(fx, "GAMES setup not finished")
        self.assertFalse(any("mmcblk0p3" in c for c in fx.commands()))

    def test_a_write_that_fails_leaves_no_temporary_file_and_goes_to_boot(self):
        # A full or failing card: cp writes part of the file and fails (ENOSPC, EIO).
        for name, ext in (("system-00001.txt", "tmp"), ("system-00001.csv", "ctmp")):
            fx = self.fixture()
            logs = games_mounted(fx)
            fx.write_exec(os.path.join(fx.stubs, "cp"),
                          f'#!{DASH}\ncase $2 in */PaperPlane/logs/*.{ext}) printf partial >"$2"; exit 1 ;; esac\n'
                          'exec /bin/cp "$@"\n')
            self.assertEqual(self.once(fx).returncode, 0, name)
            self.assertFalse([n for n in os.listdir(logs) if n.endswith(("tmp", "ctmp"))], name)
            self.assertIn(f"\nrecord_target=boot (cannot write {name}) log_no=1\n",
                          read_text(os.path.join(self.boot_logs, "boot-00001.txt")))
            self.assertEqual(fx.read("run/paperplane/record_where"), "boot boot-00001\n", name)

    def test_games_mounted_in_place_and_boot_only_for_its_own_work(self):
        for shell in SHELLS:
            fx = self.fixture(shell)
            logs = games_mounted(fx)
            fx.write("run/paperplane/sdtune.done", "")
            self.assertEqual(self.once(fx).returncode, 0, shell)
            self.assertEqual(sorted(os.listdir(logs)), ["boot_count.txt", "system-00001.csv", "system-00001.txt"])
            self.assertFalse(any(c.startswith(("mount", "umount")) for c in fx.commands()), shell)
            self.assertEqual(fx.read("run/paperplane/record_where"), "games system-00001\n")
            self.assertFalse(os.path.exists(self.boot_logs), shell)
            self.assertRegex(fx.read("run/paperplane/record_times"),
                             r"^why=settled where=games system-00001 start=3\.50 ms=\d+\n$")
            self.assertEqual(self.once(fx, "wifi").returncode, 0, shell)
            self.assertRegex(read_text(os.path.join(logs, "system-00001.txt")),
                             r"\n== records so far this boot ==\nwhy=settled where=games system-00001 start=3\.50 ms=\d+\n\n")

    def test_one_log_number_for_the_boot_shared_with_the_menu(self):
        # Taken: the menu's (or an earlier record's) number, the counter left alone.
        fx = self.fixture()
        logs = games_mounted(fx)
        os.makedirs(logs)
        fx.write("run/paperplane/log_no", "7\n")
        with open(os.path.join(logs, "boot_count.txt"), "w") as fh:
            fh.write("7\n")
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(logs, "system-00007.txt")))
        self.assertEqual(read_text(os.path.join(logs, "boot_count.txt")), "7\n")
        # Not taken yet: parsed as the menu's next_boot_no parses it.
        for counter, number in (("41\n", 42), ("007\n", 8), ("x9\n", 1), ("", 1), ("99999\n", 1), (None, 1)):
            fx = self.fixture()
            logs = games_mounted(fx)
            os.makedirs(logs)
            if counter is not None:
                with open(os.path.join(logs, "boot_count.txt"), "w") as fh:
                    fh.write(counter)
            self.assertEqual(self.once(fx).returncode, 0, counter)
            self.assertEqual(fx.read("run/paperplane/log_no"), f"{number}\n", counter)
            self.assertEqual(read_text(os.path.join(logs, "boot_count.txt")), f"{number}\n", counter)
            self.assertEqual(self.once(fx, "wifi").returncode, 0, counter)
            self.assertEqual(read_text(os.path.join(logs, "boot_count.txt")), f"{number}\n", "once a boot")
            self.assertEqual(sorted(n for n in os.listdir(logs) if n.startswith("system-")),
                             [f"system-{number:05d}.csv", f"system-{number:05d}.txt"], counter)
            self.assertFalse(os.path.exists(os.path.join(fx.run, "log_no.lock")), counter)

    def test_the_number_s_lock(self):
        # Held by the menu while it takes the number.
        fx = self.fixture()
        logs = games_mounted(fx)
        os.mkdir(os.path.join(fx.run, "log_no.lock"))
        fx.write("run/paperplane/log_no", "5\n")
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(logs, "system-00005.txt")))
        # Left by a process that died: passed after LOCK_TRIES, and not removed.
        fx = self.fixture()
        logs = games_mounted(fx)
        os.mkdir(os.path.join(fx.run, "log_no.lock"))
        self.assertEqual(self.once(fx, PAPERPLANE_LOCK_TRIES="2").returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(logs, "system-00001.txt")))
        self.assertEqual(fx.read("run/paperplane/log_no"), "1\n")
        self.assertTrue(os.path.isdir(os.path.join(fx.run, "log_no.lock")))

    def test_a_test_boot_keeps_100_boots_on_games(self):
        fx = self.fixture()
        logs = games_mounted(fx)
        os.makedirs(logs)
        for n in range(1, 131):
            with open(os.path.join(logs, f"system-{n:05d}.txt"), "w") as fh:
                fh.write("old\n")
        fx.write("run/paperplane/log_no", "131\n")
        fx.write("run/paperplane/t_settled", "10.88\n")
        self.assertEqual(self.once(fx).returncode, 0)
        self.assertRegex(fx.read("run/paperplane/games_rotation"),
                         r"^removed=31 files of 31 boots, kept 100 boots, keep=100 ms=\d+\n$")

    def test_the_menu_s_kernel_files_go_with_the_records(self):
        fx = self.fixture()
        logs = games_mounted(fx)
        os.makedirs(logs)
        for n in range(1, 131):
            for name in (f"system-{n:05d}.txt", f"kernel-{n:05d}.txt"):
                with open(os.path.join(logs, name), "w") as fh:
                    fh.write("old\n")
        with open(os.path.join(logs, "kernel-after-game.txt"), "w") as fh:
            fh.write("keep\n")
        fx.write("run/paperplane/log_no", "131\n")
        fx.write("run/paperplane/t_settled", "10.88\n")
        self.assertEqual(self.once(fx).returncode, 0)
        names = os.listdir(logs)
        for prefix in ("system", "kernel"):
            kept = sorted(int(n[len(prefix) + 1:-4]) for n in names if re.fullmatch(prefix + r"-\d{5}\.txt", n))
            self.assertEqual(kept, list(range(32, 131 if prefix == "kernel" else 132)), prefix)
        self.assertIn("kernel-after-game.txt", names)
        self.assertRegex(fx.read("run/paperplane/kernel_rotation"),
                         r"^removed=31 files of 31 boots, kept 100 boots, keep=100 ms=\d+\n$")

    def test_the_power_off_record_after_games_is_unmounted(self):
        fx = self.fixture()
        games_partition(fx)
        result = fx.call([os.path.join(fx.lib, "shutdown.sh"), "poweroff"],
                         env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="60"), stdin=subprocess.DEVNULL, text=False)
        self.assertEqual(result.returncode, 0)
        logs = os.path.join(fx.root, "run", "paperplane-games", "PaperPlane", "logs")
        self.assertIn("\nrecord=shutdown-poweroff\n", read_text(os.path.join(logs, "system-00001.txt")))
        self.assertIn(" record=system-00001", fx.read("dev/kmsg"))
        commands = fx.commands()
        self.assertLess(commands.index(f"umount {fx.root}/run/paperplane-games"), commands.index("busybox poweroff -f"))

    def test_a_record_in_flight_is_not_cut_by_the_power_off_unmount(self):
        fx = self.fixture()
        logs = games_mounted(fx)
        lock = os.path.join(fx.run, "log.lock")
        os.mkdir(lock)  # a record the logger daemon is writing to /mnt/games
        proc = subprocess.Popen([os.path.join(fx.lib, "shutdown.sh"), "poweroff"],
                                env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="60"), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        fx.procs.append(proc)
        wait_until(lambda: fx.exists("dev/kmsg") and "waiting for a record in flight" in fx.read("dev/kmsg"), "the wait")
        with open(fx.log, "a") as fh:
            fh.write("record done\n")
        os.rmdir(lock)
        self.assertEqual(proc.wait(timeout=TIMEOUT), 0)
        commands = fx.commands()
        self.assertLess(commands.index("record done"), commands.index(f"umount {fx.root}/mnt/games"))
        self.assertIn("record in flight done after", fx.read("dev/kmsg"))
        self.assertEqual(fx.read("run/paperplane/record_where"), "games system-00001\n")
        self.assertIn("\nrecord=shutdown-poweroff\n", read_text(os.path.join(logs, "system-00001.txt")))
        self.assertFalse(os.path.exists(lock))

    def test_a_record_that_never_ends_does_not_hold_the_power_off(self):
        fx = self.fixture()
        games_mounted(fx)
        os.mkdir(os.path.join(fx.run, "log.lock"))
        result = fx.call([os.path.join(fx.lib, "shutdown.sh"), "poweroff"],
                         env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="60", PAPERPLANE_RECORD_WAIT_TRIES="2",
                                    PAPERPLANE_LOCK_TRIES="2"), stdin=subprocess.DEVNULL, text=False)
        self.assertEqual(result.returncode, 0)
        self.assertIn("unmounting anyway", fx.read("dev/kmsg"))
        self.assertIn(f"umount {fx.root}/mnt/games", fx.commands())
        self.assertIn("busybox poweroff -f", fx.commands())

    def test_init_s_stop_screen_says_where_the_record_is(self):
        """init's own lines, run with the fixture's paths and a stand-in logger."""
        init = read_text(os.path.join(SYSTEM, "init"))
        stop = init[init.index("PAPERPLANE_RECORD=1\n"):]
        for where, line in (("games system-00004", " Logs: GAMES, PaperPlane/logs\n"),
                            ("boot boot-00002", " Logs: BOOT, logs\n")):
            fx = self.fixture()
            fx.stub_script("logger.sh", f'echo "logger $*" >>"$PAPERPLANE_TEST_LOG"\nprintf "{where}\\n" '
                                        f'>"{fx.run}/record_where"')
            code = (stop.replace("/run/paperplane", fx.run).replace("/dev/tty1", fx.tty)
                    .replace("/lib/paperplane/logger.sh", os.path.join(fx.lib, "logger.sh"))
                    .replace("/bin/busybox ", ""))
            proc = subprocess.Popen([DASH, "-c", "PAPERPLANE_RC=3\n" + code], env=fx.env(), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            fx.procs.append(proc)
            screen = "\033[0m\033[r\033[2J\033[H\n PaperPlane stopped (rc=3).\n%s It is safe to turn the device off.\n"
            wait_until(lambda: fx.read("dev/tty1") == screen % "" + screen % line, "the screen again")
            self.assertEqual(fx.read("run/paperplane/failure"), "boot-script-ended\n")
            self.assertIn("logger once boot-script-ended", fx.commands())


class Shutdown(unittest.TestCase):
    def fixture(self):
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        return fx

    def run_action(self, fx, *args, **env):
        env.setdefault("PAPERPLANE_SHUTDOWN_WATCHDOG", "60")
        proc = fx.call([os.path.join(fx.lib, "shutdown.sh")] + list(args), env=fx.env(**env),
                       stdin=subprocess.DEVNULL, text=False)
        # The watchdog subshell is still sleeping; only its shell-level parent exited. Cleanup ends it.
        return proc

    def test_poweroff_order(self):
        fx = self.fixture()
        self.assertEqual(self.run_action(fx, "poweroff").returncode, 0)
        commands = fx.commands()
        self.assertIn("busybox poweroff -f", commands)
        self.assertLess(commands.index("busybox sync"), commands.index("busybox poweroff -f"))
        vfat = next(i for i, c in enumerate(commands) if c.startswith("mount -t vfat"))
        self.assertLess(vfat, commands.index("busybox sync"))
        self.assertIn("Powering off", fx.read("dev/tty1"))
        self.assertIn("shutdown-poweroff", fx.read("run/paperplane/log_status"))

    def test_a_panel_swap_is_kept_at_a_power_off(self):
        """A boot that swapped the panel (Volume Down held) and is powered off before its logger ran: the power-off
        writes the panel swap file (logger.sh once); with nothing to keep, BOOT is not mounted at all."""
        for word, mounted in (("pp_panel=high,detected=low,flag=0,swap=1", True),
                              ("pp_panel=low,detected=low,flag=0,swap=0", False)):
            with self.subTest(word=word):
                fx = self.fixture()
                fx.write("etc/paperplane-device", fx.read("etc/paperplane-device") + "PP_CAP_SDTUNE=0\n")
                fx.write("proc/cmdline", f"root=/dev/mmcblk0p2 rootwait ro init=/init {word}\n")
                os.makedirs(os.path.join(fx.root, "run", "paperplane-boot", "extlinux"))
                self.assertEqual(self.run_action(fx, "poweroff").returncode, 0)
                self.assertIn("busybox poweroff -f", fx.commands())
                self.assertEqual(fx.exists("run/paperplane-boot/extlinux/panel-swap"), mounted)
                self.assertEqual(bool([c for c in fx.commands() if c.startswith("mount -t vfat")]), mounted)

    def test_reboot_path(self):
        fx = self.fixture()
        self.run_action(fx, "reboot")
        self.assertIn("busybox reboot -f", fx.commands())
        self.assertNotIn("busybox poweroff -f", fx.commands())

    def test_mounted_p1_is_unmounted_first(self):
        fx = self.fixture()
        fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n/dev/mmcblk0p1 /run/paperplane-boot vfat rw 0 0\n")
        self.run_action(fx, "poweroff")
        commands = fx.commands()
        last_umount = max(i for i, c in enumerate(commands) if c.startswith("umount"))
        self.assertLess(last_umount, commands.index("busybox poweroff -f"))

    def test_game_partition_is_flushed_and_unmounted_before_power_off(self):
        fx = self.fixture()
        fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n")
        self.run_action(fx, "poweroff")
        commands = fx.commands()
        umount = next(i for i, c in enumerate(commands) if c.startswith("umount") and c.endswith("mnt/games"))
        first_sync = commands.index("sync")
        self.assertLess(first_sync, umount)
        vfat = next(i for i, c in enumerate(commands) if c.startswith("mount -t vfat"))
        self.assertLess(umount, vfat, "the log records how the unmount went")
        self.assertLess(umount, commands.index("busybox poweroff -f"))
        self.assertEqual(fx.read("run/paperplane/games_unmount"), "clean\n")

    def test_busy_game_partition_uses_lazy_unmount_and_still_powers_off(self):
        fx = self.fixture()
        fx.write("proc/mounts", "/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n")
        self.run_action(fx, "poweroff", FAKE_UMOUNT_FAIL="1")
        self.assertTrue(any(c.startswith("umount -l") for c in fx.commands()))
        self.assertIn("busybox poweroff -f", fx.commands())
        self.assertIn("lazy", fx.read("run/paperplane/games_unmount"))

    def test_ports_mounts_on_games_go_newest_first_before_games(self):
        """A port's mounts (PortMaster's squashfs on a loop device, a bind of GAMES, mounts below GAMES) go before
        GAMES, newest first, and the loop devices whose files are on GAMES are freed; nothing else is touched."""
        fx = self.fixture()
        for loop, backing in (("loop0", "/mnt/games/Roms/ports/PortMaster/libs/frt_3.5.2.squashfs\n"),
                              ("loop1", "/mnt/games/Roms/ports/PortMaster/libs/mono-6.12.squashfs\n"),
                              ("loop2", "/tmp/elsewhere.img\n")):
            os.makedirs(os.path.join(fx.root, "sys/block", loop, "loop"))
            fx.write(f"sys/block/{loop}/loop/backing_file", backing)
        os.makedirs(os.path.join(fx.root, "sys/block/mmcblk0"))
        fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n"
                                "/dev/loop0 /run/user/0/godot squashfs ro 0 0\n"
                                "/dev/mmcblk0p3 /run/user/0/mono vfat rw 0 0\n"
                                "/dev/loop1 /mnt/games/Roms/ports/celeste/mono squashfs ro 0 0\n"
                                "/dev/loop2 /run/other squashfs ro 0 0\n"
                                "tmpfs /mnt/games/Roms/ports/x\\040y tmpfs rw 0 0\n")
        self.run_action(fx, "poweroff")
        c = fx.commands()
        r = fx.root
        order = [f"umount {r}/mnt/games/Roms/ports/x y", f"umount {r}/mnt/games/Roms/ports/celeste/mono",
                 f"umount {r}/run/user/0/mono", f"umount {r}/run/user/0/godot"]
        self.assertEqual([x for x in c if x in order], order)
        self.assertNotIn(f"umount {r}/run/other", c)
        self.assertLess(c.index(order[-1]), c.index(f"umount {r}/mnt/games"))
        self.assertIn(f"busybox losetup -d {r}/dev/loop0", c)
        self.assertIn(f"busybox losetup -d {r}/dev/loop1", c)
        self.assertNotIn(f"busybox losetup -d {r}/dev/loop2", c)
        self.assertLess(c.index(f"busybox losetup -d {r}/dev/loop1"), c.index(f"umount {r}/mnt/games"))
        self.assertEqual(fx.read("run/paperplane/games_mounts"), "left=4 lazy=0 failed=0 loops=2\n")
        self.assertIn("pp_shutdown: GAMES mounts: left=4 lazy=0 failed=0 loops=2", fx.read("dev/kmsg"))

    CARD_MOUNTS = ("/dev/root / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n"
                   "/dev/mmcblk1p1 /run/paperplane-gamescard exfat rw 0 0\n"
                   "/dev/mmcblk1p1 /mnt/games/Roms exfat rw 0 0\n/dev/mmcblk1p1 /mnt/games/Saves exfat rw 0 0\n")

    def test_the_games_card_goes_between_its_folders_and_games(self):
        fx = self.fixture()
        fx.write("proc/mounts", self.CARD_MOUNTS + "/dev/mmcblk1p1 /run/user/0/mono exfat rw 0 0\n")
        self.run_action(fx, "poweroff")
        c, r = fx.commands(), fx.root
        order = [f"umount {r}/run/user/0/mono", f"umount {r}/mnt/games/Saves", f"umount {r}/mnt/games/Roms",
                 f"umount {r}/run/paperplane-gamescard", f"umount {r}/mnt/games"]
        self.assertEqual([x for x in c if x in order], order)
        self.assertLess(c.index("sync"), c.index(order[3]), "written before it is let go")
        self.assertIn("pp_shutdown: games card unmount: clean", fx.read("dev/kmsg"))

    def test_a_card_put_back_in_a_game_leaves_nothing_mounted(self):
        """The mounts of the disk that went, under those of the same card once it was back."""
        fx = self.fixture()
        fx.write("proc/mounts", self.CARD_MOUNTS + self.CARD_MOUNTS.split("\n", 2)[2])
        self.run_action(fx, "poweroff")
        c, r = fx.commands(), fx.root
        for folder in ("Roms", "Saves"):
            self.assertEqual(c.count(f"umount {r}/mnt/games/{folder}"), 2)
        first = c.index(f"umount {r}/run/paperplane-gamescard")
        self.assertLess(first, c.index(f"umount -l {r}/run/paperplane-gamescard"))
        self.assertLess(c.index(f"umount -l {r}/run/paperplane-gamescard"), c.index(f"umount {r}/mnt/games"))

    def test_a_busy_games_card_is_made_read_only_and_the_power_goes_off(self):
        fx = self.fixture()
        fx.write("proc/mounts", self.CARD_MOUNTS)
        self.run_action(fx, "poweroff", FAKE_UMOUNT_FAIL="1")
        c, r = fx.commands(), fx.root
        self.assertLess(c.index(f"mount -o remount,ro {r}/run/paperplane-gamescard"),
                        c.index(f"umount -l {r}/run/paperplane-gamescard"))
        self.assertIn(f"umount -l {r}/mnt/games", c)
        self.assertIn("busybox poweroff -f", c)

    def test_a_busy_ports_mount_is_unmounted_lazily(self):
        fx = self.fixture()
        fx.write("proc/mounts", "/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n/dev/mmcblk0p3 /run/user/0/mono vfat rw 0 0\n")
        self.run_action(fx, "poweroff", FAKE_UMOUNT_FAIL="1")
        self.assertIn(f"umount -l {fx.root}/run/user/0/mono", fx.commands())
        self.assertEqual(fx.read("run/paperplane/games_mounts"), "left=1 lazy=1 failed=0 loops=0\n")
        self.assertIn("busybox poweroff -f", fx.commands())

    def test_no_ports_mounts_runs_nothing_and_writes_nothing(self):
        fx = self.fixture()
        fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n")
        self.run_action(fx, "poweroff")
        self.assertFalse(fx.exists("run/paperplane/games_mounts"))
        self.assertEqual([x for x in fx.commands() if x.startswith(("umount", "busybox losetup"))
                          and "paperplane-boot" not in x], [f"umount {fx.root}/mnt/games"])

    def test_bluetooth_stops_beside_wifi_only_when_it_ran(self):
        """ppbt shutdown (Bluetooth's processes stopped) beside ppwifi's, both done before GAMES's unmount, on an image
        with Bluetooth (/etc/ppbt/device.conf) where ppbt ran this boot (/run/ppbt); nothing otherwise. Each stand-in
        waits for the other's start (a hang guard of 30 s): they run at the same time, and GAMES's unmount waits for
        both."""
        for conf, ran, called in ((True, True, True), (True, False, False), (False, True, False)):
            with self.subTest(conf=conf, ran=ran):
                fx = self.fixture()
                os.makedirs(os.path.join(fx.root, "etc/ppwifi"))
                fx.write("etc/ppwifi/device.conf", "PPWIFI_IFACE=wlan0\n")
                if conf:
                    os.makedirs(os.path.join(fx.root, "etc/ppbt"))
                    fx.write("etc/ppbt/device.conf", "PPBT_CHIP=x\n")
                if ran:
                    os.makedirs(os.path.join(fx.root, "run/ppbt"))
                fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n")
                started = os.path.join(fx.root, "run", "started")
                os.makedirs(started)
                # Each stand-in, when both run, waits for the other's start. hang guard: 600 looks, 30 s.
                both = ('n=0; while [ ! -e "{s}/{other}" ] && [ "$n" -lt 600 ]; do sleep 0.05; n=$((n + 1)); done; '
                        '[ -e "{s}/{other}" ] && echo "{me} saw {other}" >>"$PAPERPLANE_TEST_LOG"; ')
                for me, other in (("ppbt", "ppwifi"), ("ppwifi", "ppbt")):
                    wait = both.format(s=started, me=me, other=other) if called else ""
                    fx.stub_script(me, f': >"{started}/{me}"; echo "{me} $*" >>"$PAPERPLANE_TEST_LOG"; {wait}'
                                       f'echo "{me} end" >>"$PAPERPLANE_TEST_LOG"; exit 0')
                self.run_action(fx, "poweroff")
                c = fx.commands()
                self.assertEqual("ppbt shutdown" in c, called, c)
                games = next(i for i, x in enumerate(c) if x.startswith("umount") and "mnt/games" in x)
                if called:
                    self.assertIn("ppbt saw ppwifi", c)
                    self.assertIn("ppwifi saw ppbt", c)
                    self.assertLess(c.index("ppbt end"), games, c)
                    self.assertLess(c.index("ppwifi end"), games, c)
                    self.assertEqual(fx.read("run/paperplane/bt_stop"), "rc=0 budget_tenths=60\n")
                else:
                    self.assertFalse(fx.exists("run/paperplane/bt_stop"))

    def test_network_services_stop_with_what_is_left_before_games(self):
        """ppnet stop shutdown (Tailscale, Syncthing) after SSH and before Bluetooth and Wi-Fi, only when one of them
        runs; Syncthing's wait for unsent changes gets what is left until GAMES_BY_MS less NET_RESERVE (5.5 s), at most
        5 s, none when nothing is left. The fixture's uptime stands still: left = GAMES_BY_MS."""
        for watchdog, drain in (("60", "50"), ("15", "50"), ("10", "5"), ("8", "0")):
            with self.subTest(watchdog=watchdog):
                fx = self.fixture()
                os.makedirs(os.path.join(fx.root, "etc/ppwifi"))
                fx.write("etc/ppwifi/device.conf", "PPWIFI_IFACE=wlan0\n")
                os.makedirs(os.path.join(fx.root, "run/ppsync"))
                fx.write("run/ppsync/pid", "1\n")
                os.makedirs(os.path.join(fx.root, "run/ppssh"))
                fx.write("run/ppssh/pid", "1\n")
                fx.stub_script("ppnet", 'echo "ppnet $* drain=${PPNET_DRAIN_TENTHS:-}" >>"$PAPERPLANE_TEST_LOG"')
                fx.stub_script("ppssh", 'echo "ppssh $*" >>"$PAPERPLANE_TEST_LOG"')
                fx.stub_script("ppwifi", 'echo "ppwifi $*" >>"$PAPERPLANE_TEST_LOG"')
                self.run_action(fx, "poweroff", PAPERPLANE_SHUTDOWN_WATCHDOG=watchdog)
                c = fx.commands()
                self.assertIn(f"ppnet stop shutdown drain={drain}", c)
                self.assertLess(c.index("ppssh stop shutdown"), c.index(f"ppnet stop shutdown drain={drain}"))
                self.assertLess(c.index(f"ppnet stop shutdown drain={drain}"), c.index("ppwifi shutdown"))
                self.assertEqual(fx.read("run/paperplane/netapps_stop"), f"drain_tenths={drain}\n")
        fx = self.fixture()
        fx.stub_script("ppnet", 'echo "ppnet $*" >>"$PAPERPLANE_TEST_LOG"')
        self.run_action(fx, "poweroff")
        self.assertFalse([x for x in fx.commands() if x.startswith("ppnet")])
        self.assertFalse(fx.exists("run/paperplane/netapps_stop"))

    def test_the_radios_get_only_the_time_left_before_games(self):
        """The steps' own limits sum past the watchdog: Bluetooth's and Wi-Fi's stops, side by side, each get what is
        left until GAMES_BY_MS (the watchdog less 4 s) after the watchdog's start less its 0.5 s slack; never more than
        their own budgets (60 and 50 tenths), never less than 1 s. The fixture's uptime stands still: left =
        GAMES_BY_MS."""
        for watchdog, bt, wifi in (("60", "60", "50"), ("15", "60", "50"), ("12", "60", "50"), ("6", "15", "15")):
            with self.subTest(watchdog=watchdog):
                fx = self.fixture()
                os.makedirs(os.path.join(fx.root, "etc/ppwifi"))
                fx.write("etc/ppwifi/device.conf", "PPWIFI_IFACE=wlan0\n")
                os.makedirs(os.path.join(fx.root, "etc/ppbt"))
                fx.write("etc/ppbt/device.conf", "PPBT_CHIP=x\n")
                os.makedirs(os.path.join(fx.root, "run/ppbt"))
                fx.stub_script("ppbt", 'echo "ppbt $* budget=${PPBT_SHUTDOWN_BUDGET:-}" >>"$PAPERPLANE_TEST_LOG"')
                fx.stub_script("ppwifi", 'echo "ppwifi $* budget=${PPWIFI_SHUTDOWN_BUDGET:-}" >>"$PAPERPLANE_TEST_LOG"')
                self.run_action(fx, "poweroff", PAPERPLANE_SHUTDOWN_WATCHDOG=watchdog)
                c = fx.commands()
                self.assertIn(f"ppbt shutdown budget={bt}", c)
                self.assertIn(f"ppwifi shutdown budget={wifi}", c)
                self.assertEqual(fx.read("run/paperplane/wifi_stop"), f"rc=0 budget_tenths={wifi}\n")

    def test_no_game_partition_is_not_an_error(self):
        fx = self.fixture()
        self.assertEqual(self.run_action(fx, "poweroff").returncode, 0)
        self.assertFalse(fx.exists("run/paperplane/games_unmount"))

    def test_running_frontend_group_is_signalled_first(self):
        fx = self.fixture()
        victim = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: (victim.poll() is None and victim.kill(), victim.wait()))
        threading.Thread(target=victim.wait, daemon=True).start()  # reaped at its end (session(), above)
        fx.write("run/paperplane/frontend.pid", f"{victim.pid}\n")
        self.run_action(fx, "poweroff")
        victim.wait(timeout=TIMEOUT)
        self.assertLess(victim.returncode, 0)

    # A frontend session that ignores SIGTERM, as a hung game would. Ignored signals
    # survive exec, so the sleep in it ignores SIGTERM too. READY: the file each writes once its trap or handler is
    # set (session() waits for it: a fixed wait was too short under load).
    READY = "{ready}"
    STUBBORN = ["/bin/sh", "-c", "trap '' TERM; : >\"$0\"; exec sleep 60", READY]
    # One that takes about 1 s to close after SIGTERM, as RetroArch writing a save.
    LOG = "{log}"
    SLOW_CLOSE = [sys.executable, "-I", "-c",
                  "import signal, sys, time\n"
                  "signal.signal(signal.SIGTERM, lambda *a: (time.sleep(1), open(sys.argv[2], 'a').write('game closed\\n'),"
                  " sys.exit(0)))\n"
                  "open(sys.argv[1], 'w').close()\n"
                  "time.sleep(60)\n", READY, LOG]

    def stat(self, fx, pid, text):
        os.makedirs(os.path.join(fx.root, "proc", str(pid)), exist_ok=True)
        fx.write(f"proc/{pid}/stat", text)

    def session(self, fx, argv, game=None, game_pgrp=None):
        ready = os.path.join(fx.dir, "victim-ready")
        argv = [ready if a == self.READY else fx.log if a == self.LOG else a for a in argv]
        victim = subprocess.Popen(argv, start_new_session=True)
        self.addCleanup(lambda: (victim.poll() is None and victim.kill(), victim.wait()))
        # Reaped as soon as it ends, as boot.sh waits for its frontend: on Linux a child that has ended but is not
        # reaped still answers kill -0, so the shutdown waited its full time for it (on macOS it does not).
        threading.Thread(target=victim.wait, daemon=True).start()
        fx.write("run/paperplane/frontend.pid", f"{victim.pid}\n")
        # The fake /proc: the session leader, and a game process in a group.
        self.stat(fx, victim.pid, f"{victim.pid} (start.sh) S 1 {victim.pid} {victim.pid} 0 -1\n")
        if game:
            gpid = victim.pid + 100000
            self.stat(fx, gpid,
                      f"{gpid} ({game}) S {victim.pid} {game_pgrp or victim.pid} {victim.pid} 0 -1\n")
        if ready in argv:  # its trap or handler is set
            wait_until(lambda: os.path.exists(ready), "the stand-in's trap or handler")
        return victim

    # The waits are checked by the script's own count (frontend_stop's waited_tries); the host's
    # clock only guards against a hang, as a loaded host makes every step slower.
    def timed_poweroff(self, fx, **env):
        start = time.monotonic()
        self.run_action(fx, "poweroff", **env)
        return time.monotonic() - start

    def test_no_game_keeps_the_2_s_wait(self):
        fx = self.fixture()
        victim = self.session(fx, self.STUBBORN)
        took = self.timed_poweroff(fx)
        victim.wait(timeout=TIMEOUT)
        self.assertEqual(victim.returncode, -signal.SIGKILL)
        self.assertGreater(took, 1.9)
        self.assertLess(took, HANG_GUARD_S)
        self.assertEqual(fx.read("run/paperplane/frontend_stop"), "game=0 waited_tries=20 of 20 killed=1\n")

    def test_retroarch_running_gets_up_to_5_s(self):
        fx = self.fixture()
        victim = self.session(fx, self.STUBBORN, game="retroarch")
        took = self.timed_poweroff(fx)
        victim.wait(timeout=TIMEOUT)
        self.assertEqual(victim.returncode, -signal.SIGKILL, "bounded: a hung game is killed")
        self.assertGreater(took, 4.9)
        self.assertLess(took, 5 + HANG_GUARD_S)
        self.assertEqual(fx.read("run/paperplane/frontend_stop"), "game=1 waited_tries=50 of 50 killed=1\n")
        self.assertIn("busybox poweroff -f", fx.commands())

    def test_game_that_closes_ends_the_wait_at_once(self):
        fx = self.fixture()
        victim = self.session(fx, self.SLOW_CLOSE, game="retroarch")
        took = self.timed_poweroff(fx)
        self.assertEqual(victim.wait(timeout=TIMEOUT), 0, "closed by itself, not killed")
        self.assertLess(took, HANG_GUARD_S)
        line = fx.read("run/paperplane/frontend_stop")
        self.assertTrue(line.startswith("game=1 waited_tries=") and line.endswith(" of 50 killed=0\n"), line)
        cmds = fx.commands()
        # Shutdown waited for it to close.
        self.assertLess(cmds.index("game closed"), cmds.index("busybox poweroff -f"), cmds)

    def test_a_session_that_closes_at_once_waits_nothing_extra(self):
        fx = self.fixture()
        victim = self.session(fx, ["sleep", "60"], game="retroarch")
        took = self.timed_poweroff(fx)
        victim.wait(timeout=TIMEOUT)
        # The script's own count, not the host's clock: a loaded host made the whole power-off
        # take over 1.9 s with no wait in it. Under 1 s of waiting, and nothing killed.
        stop = fx.read("run/paperplane/frontend_stop")
        self.assertIn("killed=0", stop)
        tries = int(re.search(r"waited_tries=(\d+) ", stop).group(1))
        self.assertLess(tries, 10, "no 2 s or 5 s wait")
        self.assertLess(took, HANG_GUARD_S)

    def test_only_a_game_in_the_frontend_group_counts(self):
        fx = self.fixture()
        self.session(fx, self.STUBBORN, game="retroarch", game_pgrp=1)
        took = self.timed_poweroff(fx)
        self.assertLess(took, HANG_GUARD_S)
        self.assertEqual(fx.read("run/paperplane/frontend_stop"), "game=0 waited_tries=20 of 20 killed=1\n")

    def test_other_names_and_odd_stat_lines_are_not_games(self):
        fx = self.fixture()
        victim = self.session(fx, self.STUBBORN, game="pp-menu")
        self.stat(fx, victim.pid + 200000,
                  f"{victim.pid + 200000} (retro arch) x) S 1 {victim.pid} {victim.pid} 0\n")
        self.stat(fx, victim.pid + 300000, "")
        self.stat(fx, victim.pid + 400000, "garbage\n")
        self.timed_poweroff(fx)
        self.assertTrue(fx.read("run/paperplane/frontend_stop").startswith("game=0 "))
        # The pgrp is read after the last ")", so a name holding ") " can't shift it.
        self.assertNotIn("killed=0", fx.read("run/paperplane/frontend_stop"))

    def test_failed_poweroff_is_visible_and_returns(self):
        fx = self.fixture()
        result = self.run_action(fx, "poweroff", FAKE_BUSYBOX_RC="5")
        self.assertEqual(result.returncode, 5)
        self.assertIn("failed, rc=5", fx.read("dev/tty1"))
        self.assertFalse(fx.exists("run/paperplane/shutting_down"))

    def test_watchdog_acts_when_logging_hangs(self):
        fx = self.fixture()
        fx.stub_script("logger.sh", "sleep 30")
        proc = fx.spawn("shutdown.sh", "poweroff", PAPERPLANE_SHUTDOWN_WATCHDOG="1")
        wait_until(lambda: "busybox poweroff -f" in fx.commands(), "watchdog poweroff")
        self.assertIsNone(proc.poll())


class Captures(unittest.TestCase):
    """shutdown.sh's state captures before the record, against a fake sysfs. The paths are the
    ones this kernel and DTB give; nothing here ran on one."""

    SDTUNE = struct.pack("<4sHH4I", b"PPST", 270, 150, 0x03534453, 0x47323053, 0x80aabbcc, 0x0118dd00)

    def fixture(self):
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        host = "sys/devices/platform/ff370000.dwmmc"
        card = f"{host}/mmc_host/mmc0/mmc0:aaaa"
        for d in (f"{host}/power", f"{card}/power", "sys/bus/platform/drivers/dwmmc_rockchip/ff370000.dwmmc",
                  "sys/bus/platform/drivers/rockchip-usb2phy/ff2c0000.syscon:usb2-phy@100",
                  "sys/bus/platform/devices/ff300000.usb/power",
                  "sys/bus/platform/devices/ff2c0000.syscon:usb2-phy@100/power",
                  "sys/class/regulator/regulator.7", "sys/class/regulator/regulator.12", "sys/bus/usb/devices/usb1",
                  "sys/class/udc/ff300000.usb", "dev"):
            os.makedirs(os.path.join(fx.root, d), exist_ok=True)
        with open(os.path.join(fx.root, host, "pp_sdtune"), "wb") as fh:
            fh.write(self.SDTUNE)
        fx.write(f"{host}/power/runtime_status", "active\n")
        for name, value in (("type", "SD"), ("name", "SD32G"), ("manfid", "0x000003"), ("oemid", "0x5344"),
                            ("date", "09/2024")):
            fx.write(f"{card}/{name}", value + "\n")
        fx.write(f"{card}/power/runtime_status", "active\n")
        fx.write("sys/class/regulator/regulator.7/min_microvolts", "1800000\n")
        fx.write("sys/class/regulator/regulator.7/max_microvolts", "1800000\n")
        os.makedirs(os.path.join(fx.root, "sys/bus/mmc/devices/mmc0:aaaa/power"))
        fx.write("sys/bus/mmc/devices/mmc0:aaaa/power/runtime_status", "active\n")
        for reg, name, state, uv, users in (("regulator.7", "vccio_sd", "enabled", "1800000", "2"),
                                            ("regulator.12", "vcc_wifi", "enabled", "3300000", "0")):
            fx.write(f"sys/class/regulator/{reg}/name", name + "\n")
            fx.write(f"sys/class/regulator/{reg}/state", state + "\n")
            fx.write(f"sys/class/regulator/{reg}/microvolts", uv + "\n")
            fx.write(f"sys/class/regulator/{reg}/num_users", users + "\n")
        fx.write("sys/bus/platform/devices/ff300000.usb/power/runtime_status", "suspended\n")
        fx.write("sys/bus/platform/devices/ff2c0000.syscon:usb2-phy@100/power/runtime_status", "active\n")
        fx.write("sys/bus/usb/devices/usb1/idVendor", "1d6b\n")
        fx.write("sys/bus/usb/devices/usb1/idProduct", "0002\n")
        fx.write("sys/class/udc/ff300000.usb/state", "not attached\n")
        fx.write("proc/modules", "dwc2 200704 0 - Live 0xffffff8000f00000\nusbcore 225280 1 dwc2, Live 0x0\n")
        self.dmesg = os.path.join(fx.dir, "dmesg.txt")
        with open(self.dmesg, "w") as fh:
            fh.write("[    0.900000] mmc0: new ultra high speed SDR104 SDHC card at address aaaa\n"
                     "[    0.910000] FAT-fs (mmcblk0p1): utf8 is not a recommended IO charset\n"
                     "[   20.000000] last line before the capture\n")
        return fx

    def run_action(self, fx, action, **env):
        env.setdefault("PAPERPLANE_SHUTDOWN_WATCHDOG", "60")
        proc = subprocess.Popen([os.path.join(fx.lib, "shutdown.sh"), action], env=fx.env(FAKE_DMESG=self.dmesg, **env),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        fx.procs.append(proc)
        start = time.monotonic()
        proc.wait(TIMEOUT)
        return time.monotonic() - start

    def record(self, fx):
        with open(os.path.join(fx.root, "run", "paperplane-boot", "logs", "boot-00001.txt")) as fh:
            text = fh.read()
        head = "== state before the power-off or reboot =="
        self.assertIn(head, text)
        return text[text.index(head):text.index("\n== ", text.index(head) + 1)]

    def test_captures_against_a_fake_sysfs(self):
        fx = self.fixture()
        self.run_action(fx, "reboot")
        part = self.record(fx)
        for line in ("action=reboot uptime=3.50",
                     "ff370000.dwmmc driver=dwmmc_rockchip runtime=active",
                     "  pp_sdtune last tuning: phase=270 clock_mhz=150",
                     "  card mmc0:aaaa type=SD name=SD32G manfid=0x000003 oemid=0x5344 date=09/2024 runtime=active",
                     "mmc0: new ultra high speed SDR104 SDHC card at address aaaa",
                     "regulator.12 vcc_wifi enabled 3300000 0 - -",
                     "regulator.7 vccio_sd enabled 1800000 2 1800000 1800000",
                     "driver dwc2=absent", "bus/mmc mmc0:aaaa runtime=active", "settled_subshell=sleeping",
                     "ff300000.usb driver=none runtime=suspended",
                     "ff2c0000.syscon:usb2-phy@100 driver=rockchip-usb2phy runtime=active",
                     "usb usb1 id=1d6b:0002",
                     "udc ff300000.usb state=not attached",
                     "dwc2 200704 0 - Live 0xffffff8000f00000",
                     "[   20.000000] last line before the capture",
                     "capture_ms=0"):
            self.assertIn(line, part)
        self.assertNotIn("FAT-fs", part.split("-- regulators")[0], "only the mmc lines of the kernel log")
        self.assertIn("no debugfs", part)
        self.assertNotIn("-- registers", part, "register reads are for the reboot test only")
        self.assertFalse(any("devmem" in c for c in fx.commands()))

    def test_no_hook_no_register_reads(self):
        """The reads are the device's hook (pp_dev_test_registers); a device without one reads no register and says
        so."""
        fx = self.fixture()
        os.remove(os.path.join(fx.lib, "device-hooks.sh"))
        os.makedirs(os.path.join(fx.root, "sys/rk8xx"))
        fx.write("sys/rk8xx/rk8xx_dbg", "")
        fx.write("run/paperplane/reboottest.active", "")
        self.run_action(fx, "reboot", FAKE_RK8XX="1")
        part = self.record(fx)
        self.assertIn("-- registers (reboot test)\nnone on this device: no register reads\n", part)
        self.assertEqual(fx.read("sys/rk8xx/rk8xx_dbg"), "")
        self.assertFalse(any("devmem" in c for c in fx.commands()))

    def test_register_reads_in_test_mode_only_and_never_dwc2(self):
        # No register reads: an RK817 debug file, were it there, is not touched.
        fx = self.fixture()
        os.makedirs(os.path.join(fx.root, "sys/rk8xx"))
        fx.write("sys/rk8xx/rk8xx_dbg", "")
        fx.write("run/paperplane/reboottest.active", "")
        self.run_action(fx, "reboot", FAKE_RK8XX="1")
        part = self.record(fx)
        self.assertIn("-- registers (reboot test)\ntest mode only\n"
                      "rk817: not read on Linux 7.2 (no debug file)\n", part)
        self.assertNotIn("cmd : r", part.split("-- registers")[1])
        self.assertEqual(fx.read("sys/rk8xx/rk8xx_dbg"), "", "never written")
        for a in ("0xff140180", "0xff010000", "0xff050000", "0xff2b00c0", "0xff000020"):
            self.assertIn(f"devmem {a}=0x00000001 rc=0", part)
            self.assertIn(f"busybox devmem {a} 32", fx.commands())
        self.assertFalse(any("0xff30" in c or "0xff37" in c or "0xff38" in c for c in fx.commands()))

    def test_the_hook_writes_nothing_and_never_reads_dwc2(self):
        # The V4's hook (devices/a10mini-v4/hooks.sh pp_dev_test_registers); on Linux 7.2 SoC reads only.
        with open(os.path.join(ROOT, "devices", "a10mini-v4", "hooks.sh")) as fh:
            text = fh.read()
        body = text[text.index("pp_dev_test_registers() {"):text.index("\n}\n", text.index("pp_dev_test_registers() {"))]
        self.assertNotIn(">\"", body, "no file is written")
        self.assertNotIn("rk8xx_dbg", body.split("\n", 1)[1])
        regs = re.search(r"^ *SOC_REGS='([^']*)'", text, re.M).group(1).split()
        self.assertFalse([r for r in regs if r.startswith("0xff30")], "never the dwc2 block")
        self.assertIn("0xff30[0-3]*) printf 'devmem %s refused (dwc2)", text)
        # Nor an SD host: idle, its bus clock is off on Linux 7.2, and such a read can hang the bus.
        self.assertFalse([r for r in regs if r.startswith(("0xff37", "0xff38"))], "never an SD host")
        self.assertIn("0xff3[78][0-3]*) printf 'devmem %s refused (SD host)", text)

    def test_the_last_kernel_log_line_comes_just_before_reboot_f(self):
        fx = self.fixture()
        self.run_action(fx, "reboot")
        kmsg = fx.read("dev/kmsg").splitlines()
        self.assertEqual(kmsg[0], "pp_shutdown: reboot start uptime=3.50 settled=not_yet")
        self.assertEqual(kmsg[-1], "pp_shutdown: reboot -f now uptime=3.50 record_end=3.50 record_to_now_ms=0 "
                                   "settled=not_yet record=boot-00001")
        commands = fx.commands()
        at = commands.index("busybox reboot -f")
        self.assertEqual(commands[at + 1], "kmsg at reboot: " + kmsg[-1])
        self.assertLess(max(i for i, c in enumerate(commands) if c.startswith("umount")), at)

    def test_the_request_snapshot_and_a_settled_timer_during_the_shutdown(self):
        fx = self.fixture()
        fx.write("run/paperplane/t3", "0.89\n")
        fx.write("run/paperplane/stage", "frontend\n")
        os.makedirs(os.path.join(fx.root, "etc/ppwifi"))
        fx.write("etc/ppwifi/device.conf", "PPWIFI_IFACE=wlan0\n")
        # ppwifi as an "on" in progress at the request; the settled timer fires during the stop.
        fx.stub_script("ppwifi", f"""
case $1 in
    activity) echo "state=starting want=on requested_by=boot"; echo "process=insmod pid=812 args=dwc2.ko" ;;
    shutdown) echo "{fx.run}/t_settled" >/dev/null; printf '10.00\\n' >"{fx.run}/t_settled" ;;
esac""")
        leader = subprocess.Popen(["sleep", "60"], start_new_session=True)
        fx.procs.append(leader)
        fx.write("run/paperplane/frontend.pid", f"{leader.pid}\n")
        for pid, comm in ((leader.pid, "start.sh"), (leader.pid + 1, "pp-menu"), (leader.pid + 2, "pp-media")):
            os.makedirs(os.path.join(fx.root, f"proc/{pid}"), exist_ok=True)
            fx.write(f"proc/{pid}/stat", f"{pid} ({comm}) S 1 {leader.pid} {leader.pid} 0 -1\n")
        self.run_action(fx, "reboot", PAPERPLANE_STOP_TRIES="1")
        part = self.record(fx)
        for line in ("-- at the request", "requested_at_uptime=3.50 stage=frontend", "t3_frontend_start=0.89",
                     "settled_timer=not_yet", f"frontend={leader.pid} processes={leader.pid}:start.sh",
                     f"{leader.pid + 1}:pp-menu", "state=starting want=on requested_by=boot",
                     "process=insmod pid=812 args=dwc2.ko", "settled_timer_now=10.00 (during)"):
            self.assertIn(line, part)
        kmsg = fx.read("dev/kmsg").splitlines()
        self.assertTrue(kmsg[-1].endswith(" settled=during record=boot-00001"), kmsg[-1])
        fx.write("run/paperplane/t_settled", "10.00\n")
        self.run_action(fx, "reboot")
        starts = [l for l in fx.read("dev/kmsg").splitlines() if l.startswith("pp_shutdown: reboot start")]
        self.assertEqual(starts[-1], "pp_shutdown: reboot start uptime=3.50 settled=before")

    def test_power_off_gets_the_same_captures(self):
        fx = self.fixture()
        self.run_action(fx, "poweroff")
        self.assertIn("action=poweroff", self.record(fx))
        self.assertTrue(fx.read("dev/kmsg").splitlines()[-1].startswith("pp_shutdown: poweroff -f now "))

    def test_a_capture_that_never_returns_cannot_stop_the_record(self):
        fx = self.fixture()
        path = os.path.join(fx.root, "sys/class/regulator/regulator.7/microvolts")
        os.unlink(path)
        os.mkfifo(path)  # opening it blocks for ever, as a stuck sysfs read would
        took = self.run_action(fx, "reboot", PAPERPLANE_CAPTURE_TRIES="10")
        self.assertLess(took, HANG_GUARD_S, "the read never returns: any end is the script's own bound")
        part = self.record(fx)
        self.assertIn("pp_sdtune last tuning", part)
        self.assertIn("[capture still running after 10 looks 0.05 s apart", part)
        self.assertIn("busybox reboot -f", fx.commands())

    def test_capture_cost_is_small_on_the_host(self):
        # A host measurement, not the device's: the device prints its own capture_ms.
        fx = self.fixture()
        for i in range(25):
            d = f"sys/class/regulator/regulator.{100 + i}"
            os.makedirs(os.path.join(fx.root, d))
            for name in ("name", "state", "microvolts", "num_users"):
                fx.write(f"{d}/{name}", "x\n")
        code = (f'action=reboot; eval "$(sed -n \'/^platform_driver() {{/,/^}}/p;/^prereboot_state() {{/,/^}}/p\' '
                f'"$PAPERPLANE_LIB/shutdown.sh")"; prereboot_state >/dev/null')
        start = time.monotonic()
        result = fx.source_and_run(code)
        took = time.monotonic() - start
        self.assertEqual(result.returncode, 0, result.stderr)
        # Printed only: a host figure decides nothing (the device logs its own capture_ms).
        print(f"\n  [host] prereboot_state with 27 regulators: {took * 1000:.0f} ms", file=sys.stderr)


    # ---------------------------------------------------------------- SD power cut

    # The V4's record, as the builder writes it (sd_powercut_conf).
    SDCUT_CONF = ("# Written by tools/build_image.py from chips/rk3326/chip.json "
                  "device_defaults.boot.reboot_sd_powercut.\n"
                  "# shutdown.sh reboot unbinds host from driver, waits ms, then reboot -f (powercut.sh).\n"
                  "host=ff370000.dwmmc\ndriver=dwmmc_rockchip\nms=300\nregulator=vcc_sd\n")

    def powercut_fixture(self, users="1", hang=False, test_cut="100", conf=SDCUT_CONF):
        """Test mode asking for test_cut ms (None: not in test mode), on an image with conf."""
        fx = self.fixture()
        drv = "sys/bus/platform/drivers/dwmmc_rockchip"
        for host in ("ff370000.dwmmc", "ff380000.mmc"):
            os.makedirs(os.path.join(fx.root, drv, host), exist_ok=True)
        if hang:
            os.mkfifo(os.path.join(fx.root, drv, "unbind"))
        else:
            fx.write(f"{drv}/unbind", "")
        d = "sys/class/regulator/regulator.8"
        os.makedirs(os.path.join(fx.root, d))
        for name, value in (("name", "vcc_sd"), ("state", "enabled"), ("microvolts", "3300000"), ("num_users", users)):
            fx.write(f"{d}/{name}", value + "\n")
        if conf is not None:
            os.makedirs(os.path.join(fx.root, "etc"), exist_ok=True)
            fx.write("etc/paperplane-sd-powercut", conf)
        if test_cut is not None:
            fx.write("run/paperplane/reboottest.active", "")
            fx.write("run/paperplane/reboottest.powercut", test_cut + "\n")
        return fx

    def cut_command(self, fx, ms, second=""):
        bb = os.path.join(fx.root, "run/paperplane/bb/busybox")
        return (f"busybox sh {fx.run}/bb/powercut.sh {bb} {ms} {fx.root}/sys {fx.root}/dev/kmsg {fx.run} "
                f"ff370000.dwmmc dwmmc_rockchip vcc_sd {second}")

    def assert_plain_reboot(self, fx):
        commands = fx.commands()
        self.assertFalse(any(c.startswith("busybox sh") for c in commands), commands)
        self.assertEqual(fx.read("sys/bus/platform/drivers/dwmmc_rockchip/unbind"), "")
        at = commands.index("busybox reboot -f")
        self.assertTrue(commands[at + 1].startswith("kmsg at reboot: pp_shutdown: reboot -f now "), commands[at + 1])
        self.assertNotIn("powercut_ms=", fx.read("dev/kmsg"))

    def test_power_cut_runs_from_tmpfs_after_the_record_and_unbinds_the_sd_host(self):
        fx = self.powercut_fixture()
        self.run_action(fx, "reboot")
        bb = os.path.join(fx.root, "run/paperplane/bb/busybox")
        self.assertTrue(os.path.exists(bb) and os.path.exists(os.path.join(fx.root, "run/paperplane/bb/powercut.sh")))
        commands = fx.commands()
        self.assertIn(self.cut_command(fx, 100), commands)
        self.assertTrue(any(c.startswith("busybox sh -c ") for c in commands), "the watchdog runs from the copy")
        self.assertIn("busybox sleep 0.100", commands)
        last_umount = max(i for i, c in enumerate(commands) if c.startswith("umount"))
        self.assertLess(last_umount, commands.index(self.cut_command(fx, 100)), "the card is done with first")
        self.assertEqual(fx.read("sys/bus/platform/drivers/dwmmc_rockchip/unbind"), "ff370000.dwmmc\n")
        kmsg = fx.read("dev/kmsg").splitlines()
        tail = kmsg[-4:]
        self.assertTrue(tail[0].startswith("pp_shutdown: reboot -f now ") and tail[0].endswith(" powercut_ms=100"), tail[0])
        self.assertEqual(tail[1], "pp_powercut: before unbind ms=100 vcc_sd state=enabled microvolts=3300000 users=1")
        self.assertRegex(tail[2], r"^pp_powercut: unbind rc=0 waited_ms=\d+ vcc_sd state=enabled")
        self.assertEqual(tail[3], "pp_powercut: after ms=100 vcc_sd state=enabled microvolts=3300000 users=1; reboot -f now")
        self.assertIn("kmsg at reboot: " + tail[3], commands)
        self.assertNotIn("busybox reboot -f\nkmsg at reboot: pp_shutdown", "\n".join(commands))
        self.assertIn("sd power cut planned: ms=100 vcc_sd state=enabled users=1", self.record(fx))

    def test_every_reboot_cuts_for_the_device_default_and_a_power_off_never_does(self):
        fx = self.powercut_fixture(test_cut=None)
        self.run_action(fx, "reboot")
        commands = fx.commands()
        self.assertIn(self.cut_command(fx, 300), commands)
        self.assertIn("busybox sleep 0.300", commands)
        self.assertNotIn("busybox reboot -f", commands[:commands.index(self.cut_command(fx, 300))])
        self.assertEqual(fx.read("sys/bus/platform/drivers/dwmmc_rockchip/unbind"), "ff370000.dwmmc\n")
        self.assertTrue(fx.read("dev/kmsg").splitlines()[-1].startswith("pp_powercut: after ms=300 "))
        # In test mode without reboottest's file: the device default too.
        fx = self.powercut_fixture(test_cut=None)
        fx.write("run/paperplane/reboottest.active", "")
        self.run_action(fx, "reboot")
        self.assertIn(self.cut_command(fx, 300), fx.commands())
        for test_cut in (None, "100"):
            fx = self.powercut_fixture(test_cut=test_cut)
            self.run_action(fx, "poweroff")
            self.assertFalse(any(c.startswith("busybox sh") for c in fx.commands()))
            self.assertFalse(fx.exists("run/paperplane/bb"), "nothing copied for a power-off")
            self.assertEqual(fx.read("sys/bus/platform/drivers/dwmmc_rockchip/unbind"), "")
            self.assertIn("busybox poweroff -f", fx.commands())

    def test_without_the_device_file_a_reboot_is_as_before(self):
        for test_cut in (None, "100"):
            fx = self.powercut_fixture(conf=None, test_cut=test_cut)
            self.run_action(fx, "reboot")
            self.assert_plain_reboot(fx)
            self.assertFalse(fx.exists("run/paperplane/bb"))
            self.assertNotIn("no power cut", fx.read("dev/kmsg"), "nothing to say on a device without the cut")

    def test_a_bad_device_file_is_logged_and_the_reboot_goes_ahead_without_the_cut(self):
        for conf, why in ((self.SDCUT_CONF.replace("ms=300", "ms=0300"), "bad ms '0300'"),
                          (self.SDCUT_CONF.replace("ms=300", "ms=5001"), "bad ms '5001'"),
                          (self.SDCUT_CONF.replace("host=ff370000.dwmmc", "host=../../x"), "bad host '../../x'"),
                          (self.SDCUT_CONF.replace("driver=dwmmc_rockchip\n", ""), "bad driver ''")):
            with self.subTest(why=why):
                fx = self.powercut_fixture(conf=conf, test_cut=None)
                self.run_action(fx, "reboot")
                self.assert_plain_reboot(fx)
                self.assertIn(f"pp_shutdown: no power cut: {fx.root}/etc/paperplane-sd-powercut not used ({why})",
                              fx.read("dev/kmsg"))

    def test_a_test_mode_control_reboot_has_no_cut(self):
        fx = self.powercut_fixture(test_cut="0")
        self.run_action(fx, "reboot")
        self.assert_plain_reboot(fx)
        self.assertIn("pp_shutdown: no power cut: a reboot test control reboot", fx.read("dev/kmsg"))
        # A value it can't use: the device's length, said so.
        fx = self.powercut_fixture(test_cut="09")
        self.run_action(fx, "reboot")
        self.assertIn(self.cut_command(fx, 300), fx.commands())
        self.assertIn("pp_shutdown: reboot test cut '09' not used; the device's 300 ms", fx.read("dev/kmsg"))

    def test_a_failed_copy_to_tmpfs_is_logged_and_the_reboot_goes_ahead(self):
        fx = self.powercut_fixture(test_cut=None)
        fx.write("run/paperplane/bb", "a file where the folder should be\n")
        self.run_action(fx, "reboot")
        self.assert_plain_reboot(fx)
        self.assertIn("pp_shutdown: no power cut: copy to tmpfs failed", fx.read("dev/kmsg"))

    def test_a_failed_unbind_is_logged_and_still_reboots(self):
        fx = self.powercut_fixture(test_cut=None)
        unbind = os.path.join(fx.root, "sys/bus/platform/drivers/dwmmc_rockchip/unbind")
        os.unlink(unbind)
        os.makedirs(unbind)  # writing to it fails, as a refused unbind would
        self.run_action(fx, "reboot")
        kmsg = fx.read("dev/kmsg")
        self.assertRegex(kmsg, r"pp_powercut: unbind rc=[1-9]\d* waited_ms=")
        self.assertTrue(fx.commands()[-1].startswith("kmsg at reboot: pp_powercut: after ms=300"))
        # And a host that isn't bound: said, then the same wait and reboot.
        fx = self.powercut_fixture(test_cut=None)
        os.rmdir(os.path.join(fx.root, "sys/bus/platform/drivers/dwmmc_rockchip/ff370000.dwmmc"))
        self.run_action(fx, "reboot")
        self.assertIn("pp_powercut: unbind rc=not_bound waited_ms=0", fx.read("dev/kmsg"))
        self.assertTrue(fx.commands()[-1].startswith("kmsg at reboot: pp_powercut: after ms=300"))

    def test_power_cut_says_when_the_card_keeps_power_and_goes_ahead(self):
        fx = self.powercut_fixture(users="2")
        self.run_action(fx, "reboot")
        self.assertIn("vcc_sd users=2, not 1: the card may keep its power; going ahead anyway", self.record(fx))
        self.assertEqual(fx.read("sys/bus/platform/drivers/dwmmc_rockchip/unbind"), "ff370000.dwmmc\n")

    def test_a_card_in_the_second_slot_loses_its_power_first(self):
        fx = self.powercut_fixture(users="2", conf=self.SDCUT_CONF + "second=ff380000.mmc\n", test_cut=None)
        fx.write("run/paperplane/reboottest.active", "")
        drv = os.path.join(fx.root, "sys/bus/platform/drivers/dwmmc_rockchip")
        # Each write to a sysfs file is a call of its own: a FIFO shows both, in order.
        os.unlink(os.path.join(drv, "unbind"))
        os.mkfifo(os.path.join(drv, "unbind"))
        got = []
        reader = threading.Thread(target=lambda: got.extend(self.unbinds(os.path.join(drv, "unbind"), 2)), daemon=True)
        reader.start()
        self.run_action(fx, "reboot")
        reader.join(HANG_GUARD_S)
        self.assertEqual(got, ["ff380000.mmc", "ff370000.dwmmc"])
        self.assertIn(self.cut_command(fx, 300, "ff380000.mmc"), fx.commands())
        kmsg = fx.read("dev/kmsg")
        self.assertRegex(kmsg, r"pp_powercut: second slot ff380000\.mmc rc=0 waited_ms=\d+\npp_powercut: unbind rc=0")
        self.assertNotIn("the card may keep its power", self.record(fx))

    @staticmethod
    def unbinds(fifo, n):
        hosts = []
        while len(hosts) < n:
            with open(fifo) as fh:
                hosts += fh.read().split()
        return hosts

    def test_an_unbind_that_never_returns_still_reboots(self):
        fx = self.powercut_fixture(hang=True)
        took = self.run_action(fx, "reboot")
        # The wait is the script's own count (60 looks 0.05 s apart, waited_ms=3000); the host's clock only catches a
        # hang, as a loaded host makes every step slower (8.28 s once at load ~54 against an old 8 s limit).
        self.assertLess(took, 3 + HANG_GUARD_S)
        self.assertIn("pp_powercut: unbind rc=timeout waited_ms=3000", fx.read("dev/kmsg"))
        self.assertTrue(fx.commands()[-1].startswith("kmsg at reboot: pp_powercut: after ms=100"))

    # ------------------------------------------------- the card check before -f (FAT dirty bit)

    def test_whole_mount_options_only(self):
        fx = self.fixture()
        code = (f'eval "$(sed -n \'/^opt_has() {{/,/^}}/p\' "$PAPERPLANE_LIB/shutdown.sh")"; '
                'for t in "rw,errors=remount-ro ro" "ro,relatime ro" "rw,relatime,errors=remount-ro rw" '
                '"rw,dirsync sync" "rw,sync sync" "rw,dirsync,errors=remount-ro ro" "rw rw" "rwx r" ", ro"; do '
                'set -- $t; if opt_has "$1" "$2"; then echo "$1 $2 yes"; else echo "$1 $2 no"; fi; done')
        result = fx.source_and_run(code)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "rw,errors=remount-ro ro no", "ro,relatime ro yes", "rw,relatime,errors=remount-ro rw yes",
            "rw,dirsync sync no", "rw,sync sync yes", "rw,dirsync,errors=remount-ro ro no", "rw rw yes",
            "rwx r no", ", ro no"])

    MOUNTS = ("/dev/root / ext4 ro,relatime 0 0\n"
              "devtmpfs /dev devtmpfs rw,relatime 0 0\n"
              "/dev/mmcblk1p1 /mnt/slot2 vfat rw,relatime 0 0\n")

    def test_a_clean_shutdown_says_so_and_costs_no_wait(self):
        fx = self.fixture()
        fx.write("proc/mounts", self.MOUNTS)
        took = self.run_action(fx, "poweroff")
        kmsg = fx.read("dev/kmsg").splitlines()
        self.assertIn("pp_shutdown: card check: nothing mounted but the read-only root", kmsg)
        self.assertIn("pp_shutdown: boot partition unmount: clean (logger)", kmsg)
        self.assertLess(kmsg.index("pp_shutdown: card check: nothing mounted but the read-only root"), len(kmsg) - 1)
        self.assertTrue(kmsg[-1].startswith("pp_shutdown: poweroff -f now "))
        self.assertFalse(any("remount" in c for c in fx.commands()), "a slot 2 card is not the boot card")
        # No wait: the card check's bounded steps (remount, its own sync) never ran, by the script's own record: one
        # sync only, the one before the BOOT unmount. The host's clock only catches a hang (a 3 s limit failed at
        # 3.59 s under load with nothing waited).
        self.assertEqual(fx.commands().count("busybox sync"), 1, fx.commands())
        self.assertFalse(any("card check: sync" in line or "card check: remount" in line for line in kmsg), kmsg)
        self.assertLess(took, HANG_GUARD_S)

    def test_a_writable_card_partition_is_made_read_only_before_poweroff_and_reboot(self):
        for action in ("poweroff", "reboot"):
            with self.subTest(action=action):
                fx = self.fixture()
                # Left mounted (here the stand-in umount fails and /proc/mounts never changes), with
                # errors=remount-ro, which must not read as ro. BOOT ro is only listed.
                fx.write("proc/mounts", self.MOUNTS +
                         "/dev/mmcblk0p3 /mnt/games vfat rw,relatime,errors=remount-ro 0 0\n"
                         "/dev/mmcblk0p1 /mnt/boot-ro vfat ro,relatime 0 0\n")
                self.run_action(fx, action, FAKE_UMOUNT_FAIL="1")
                kmsg = fx.read("dev/kmsg").splitlines()
                games = os.path.join(fx.root, "mnt/games")
                commands = fx.commands()
                # The game partition's own fallback: read-only, then the lazy unmount.
                first = commands.index(f"mount -o remount,ro {games}")
                self.assertLess(first, commands.index(f"umount -l {games}"))
                self.assertIn("pp_shutdown: game partition unmount: busy, remount,ro rc=0, lazy unmount rc=0", kmsg)
                self.assertIn("pp_shutdown: card check: still mounted: /dev/mmcblk0p3:/mnt/games:rw "
                              "/dev/mmcblk0p1:/mnt/boot-ro:ro", kmsg)
                self.assertIn("pp_shutdown: card check: remount,ro /dev/mmcblk0p3 /mnt/games rc=0", kmsg)
                self.assertIn("pp_shutdown: card check: sync rc=0", kmsg)
                self.assertIn("pp_shutdown: card check: after: /dev/mmcblk0p3:/mnt/games:rw /dev/mmcblk0p1:/mnt/boot-ro:ro",
                              kmsg, "the stand-in /proc/mounts doesn't change: logged as it is")
                self.assertFalse(any("boot-ro" in c and "remount" in c for c in commands), "ro is left alone")
                self.assertTrue(kmsg[-1].startswith(f"pp_shutdown: {action} -f now ")
                                or kmsg[-1].startswith("pp_powercut:"), kmsg[-1])
                self.assertIn(f"busybox {action} -f", commands)
                self.assertLess(commands.index(f"mount -o remount,ro {games}", first + 1),
                                commands.index(f"busybox {action} -f"))

    def test_the_card_check_is_bounded_and_never_touches_the_root(self):
        fx = self.fixture()
        fx.write("proc/mounts", "/dev/root / ext4 rw,relatime 0 0\n"
                                "/dev/mmcblk0p3 /mnt/games vfat rw,relatime 0 0\n"
                                "/dev/mmcblk0p1 /run/x vfat rw,relatime 0 0\n")
        # A remount that never returns: the check gives up in about 2 s and the reboot goes ahead.
        fx.stub_script("mount", 'echo "mount $*" >>"$PAPERPLANE_TEST_LOG"; case $* in *remount*/mnt/games) sleep 30 ;; esac')
        os.replace(os.path.join(fx.lib, "mount"), os.path.join(fx.stubs, "mount"))
        took = self.run_action(fx, "reboot", FAKE_UMOUNT_FAIL="1", PAPERPLANE_GUARD_STEPS="20")
        kmsg = fx.read("dev/kmsg").splitlines()
        self.assertIn("pp_shutdown: card check: the root is writable, not touched", kmsg)
        self.assertIn("pp_shutdown: card check: remount,ro /dev/mmcblk0p3 /mnt/games rc=timeout", kmsg)
        self.assertIn("pp_shutdown: card check: no time left for /run/x", kmsg)
        self.assertFalse(any(c.startswith("mount -o remount,ro") and c.rstrip().endswith(" /")
                             or c == f"mount -o remount,ro {fx.root}/" for c in fx.commands()))
        self.assertIn("busybox reboot -f", fx.commands())
        # Bounded by the script's own steps (PAPERPLANE_GUARD_STEPS): back before the hung remount (30 s) could end.
        self.assertLess(took, 30, "the check did not wait for the hung remount")  # bound: the hung remount's 30 s, which the check must not wait for


PPWIFI_STUB = r'''
s=$PAPERPLANE_ROOT/run/ppwifi/summary
mkdir -p "$PAPERPLANE_ROOT/run/ppwifi"
case $1 in
    boot)
        echo "ppwifi boot${2:+ $2}" >>"$PAPERPLANE_TEST_LOG"
        if [ "${2:-}" = on ]; then
            if [ -n "${FAKE_NO_LEASE:-}" ] || [ -n "${FAKE_LEASE_ON_CONNECT:-}" ]; then
                printf 'wifi=on\nlink=SCANNING\nconnected=0\n' >"$s"
            else
                printf 'wifi=on\nlink=COMPLETED\nip=192.0.2.20/24\nconnected=1\n' >"$s"
            fi
        fi ;;
    list) echo "ppwifi list" >>"$PAPERPLANE_TEST_LOG"; [ -n "${FAKE_SAVED:-}" ] && echo "ssid=\"$FAKE_SAVED\"" ;;
    connect)
        echo "ppwifi connect $2 psk=$([ -n "${3:-}" ] && echo set || echo none)" >>"$PAPERPLANE_TEST_LOG"
        [ -n "${FAKE_LEASE_ON_CONNECT:-}" ] && printf 'wifi=on\nlink=COMPLETED\nconnected=1\n' >"$s" ;;
    *) echo "ppwifi $*" >>"$PAPERPLANE_TEST_LOG" ;;
esac
exit 0
'''


class RebootTest(unittest.TestCase):
    """reboottest under dash. One `reboottest boot` is one boot of the loop; between them the
    test plays the kernel and the person at the device: tmpfs is emptied, and pstore holds the previous boot's
    console (a warm reboot) or nothing (a cold power-on). ppwifi and shutdown.sh are stand-ins.
    What this can't show: real pstore, evdev, the custom menu's exit, or the hang itself."""

    PSK = "correct-horse-battery-7"
    FAST = {"REBOOTTEST_RECORD_WAIT": "0", "REBOOTTEST_SYNC_WAIT": "20", "REBOOTTEST_WIFI_WAIT": "20",
            "REBOOTTEST_SWITCH_WAIT": "5", "REBOOTTEST_FINISH_WAIT": "5"}

    def fixture(self, text=None, wifi=True, device_cut=None):
        """device_cut: the image's own SD power cut in ms (etc/paperplane-sd-powercut), or None for an
        image without one."""
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        for sub in ("mnt/games/PaperPlane", "sys/fs/pstore", "etc/ppwifi", "dev/input"):
            os.makedirs(os.path.join(fx.root, sub), exist_ok=True)
        if device_cut is not None:
            fx.write("etc/paperplane-sd-powercut", f"host=ff370000.dwmmc\ndriver=dwmmc_rockchip\nms={device_cut}\n")
        fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n"
                                "pstore /sys/fs/pstore pstore rw 0 0\n")
        os.makedirs(os.path.join(fx.root, "proc/sys/kernel"), exist_ok=True)
        fx.write("proc/sys/kernel/printk", "1 4 1 7\n")   # as boot.sh leaves it (quiet_kernel_console)
        if wifi:
            fx.write("etc/ppwifi/device.conf", "PPWIFI_IFACE=wlan0\n")
        fx.stub_script("ppwifi", PPWIFI_STUB)
        fx.stub_script("shutdown.sh", 'echo "shutdown.sh $*" >>"$PAPERPLANE_TEST_LOG"; exit 0')
        if text is not None:
            fx.write("mnt/games/PaperPlane/reboot-test.txt", text)
        return fx

    def boot(self, fx, **env):
        e = dict(self.FAST)
        e.update(env)
        return fx.call([os.path.join(fx.lib, "reboottest"), "boot"], env=fx.env(**e), timeout=TIMEOUT * 2,
                       stdin=subprocess.DEVNULL)

    def games(self, fx, rel):
        path = os.path.join(fx.root, "mnt/games/PaperPlane", rel)
        if not os.path.exists(path):
            return None
        with open(path) as fh:
            return fh.read()

    def state(self, fx):
        text = self.games(fx, "reboot-test/state") or ""
        return dict(l.split("=", 1) for l in text.splitlines() if "=" in l)

    def attempts(self, fx):
        return [l for l in (self.games(fx, "reboot-test/attempts.txt") or "").splitlines() if l.startswith("attempt=")]

    def new_boot(self, fx, warm, restart=True, token=True):
        """The reboot: tmpfs is gone; pstore keeps the previous console after a warm one.

        What that console holds is the kernel's choice. Linux 7.2 (the V4's default kernel) gives every console,
        pstore's too, only the lines below the console level (kernel/printk/printk.c, printk_get_next_message:
        suppress_message_printing). A /dev/kmsg line has its own <N> level, or else the default level, the second
        field of /proc/sys/kernel/printk (devkmsg_write). boot.sh sets "1 4 1 7": only KERN_EMERG lands, such as
        kernel_restart's "reboot: Restarting system" (kernel/reboot.c, pr_emerg). The level is the one in force
        at the reboot; the next boot's boot.sh sets it again."""
        kmsg = fx.read("dev/kmsg") if fx.exists("dev/kmsg") else ""
        levels = fx.read("proc/sys/kernel/printk").split() if fx.exists("proc/sys/kernel/printk") else []
        console, default = int(levels[0]), int(levels[1])

        def lands(level):
            return level < console

        def from_kmsg(line):
            m = re.match(r"<(\d+)>", line)
            return (int(m.group(1)) & 7, line[m.end():]) if m else (default, line)

        pstore = os.path.join(fx.root, "sys/fs/pstore")
        for name in os.listdir(pstore):
            os.unlink(os.path.join(pstore, name))
        if warm:
            lines = []
            if lands(6):   # pr_info
                lines.append("[    0.000000] Booting Linux on physical CPU 0x0")
            if token:
                for line in kmsg.splitlines():
                    level, text = from_kmsg(line)
                    if lands(level):
                        lines.append(f"[   25.100000] {text}")
            # The stand-in shutdown.sh's lines: kmsg in shutdown.sh, at the default level.
            if lands(default):
                lines += ["[   25.200000] pp_shutdown: reboot start uptime=25.20",
                          "[   25.900000] pp_shutdown: reboot -f now uptime=25.90 record_end=25.80 record_to_now_ms=100 "
                          "settled=during record=boot-00007"]
            if restart and lands(0):
                lines.append("[   26.000000] reboot: Restarting system")
            if lines:   # ramoops makes no file for an empty console
                with open(os.path.join(pstore, "console-ramoops-0"), "w") as fh:
                    fh.write("\n".join(lines) + "\n")
        fx.write("proc/sys/kernel/printk", "1 4 1 7\n")
        if fx.exists("dev/kmsg"):
            os.unlink(os.path.join(fx.root, "dev/kmsg"))
        os.makedirs(os.path.join(fx.root, "sys/kernel"), exist_ok=True)
        fx.write("sys/kernel/boot_mode", "normal\n" if warm else "coldboot\n")
        shutil.rmtree(fx.run)
        shutil.rmtree(os.path.join(fx.root, "run", "ppwifi"), ignore_errors=True)
        fx.prepare_run_dir()
        open(fx.log, "w").close()

    def assert_no_password_anywhere(self, fx):
        for top, _dirs, files in os.walk(fx.dir):
            for name in files:
                path = os.path.join(top, name)
                if os.path.islink(path) or not os.path.isfile(path):
                    continue
                with open(path, "rb") as fh:
                    self.assertNotIn(self.PSK.encode(), fh.read(), path)

    def cmds(self, fx):
        return [c for c in fx.commands() if c != "sync" and not c.startswith("busybox devmem")]

    def source(self, fx, code):
        return fx.source_and_run(f'REBOOTTEST_SOURCE_ONLY=1; . "$PAPERPLANE_LIB/reboottest"; {code}')

    # ---------------------------------------------------------------- the file

    def test_no_file_means_nothing_at_all(self):
        fx = self.fixture()
        hook = (f'eval "$(sed -n \'/^reboot_test_after_first_frame() {{/,/^}}/p\' {fx.lib}/boot.sh)"; '
                'reboot_test_after_first_frame; echo rc=$?')
        result = fx.source_and_run(hook)
        self.assertIn("rc=1", result.stdout)
        self.assertEqual(self.boot(fx).returncode, 1)
        self.assertEqual(self.cmds(fx), [])
        self.assertEqual(os.listdir(os.path.join(fx.root, "mnt/games/PaperPlane")), [])
        for name in ("reboot_test", "reboot_test_status", "reboottest.active"):
            self.assertFalse(fx.exists(f"run/paperplane/{name}"), name)

    def test_the_settled_hook_runs_the_test_before_the_usual_wifi_start(self):
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")) as fh:
            text = fh.read()
        self.assertRegex(text, r"wake_logger settled\n(\s+#[^\n]*\n)*\s+reboot_test_after_first_frame \|\| "
                               r"\{ \[ -e \"\$RUN_DIR/wifi_deferred\" \] && wifi_after_first_frame; \}\n"
                               r"\s+mark t_settled_done\n\}")
        body = re.search(r"^reboot_test_after_first_frame\(\) \{\n(.*?)^\}", text, re.M | re.S).group(1)
        self.assertIn('reboot_test_here || return 1', body)

    def test_parse_good_lines_and_defaults(self):
        fx = self.fixture("")
        out = self.source(fx, 'parse_file; echo "rc=$? $RT_CYCLES $RT_MODE $RT_SETTLE [$RT_SSID] $RT_PSK_STATE"').stdout
        self.assertEqual(out.strip(), "rc=0 30 alternate 20 [] none")
        fx.write("mnt/games/PaperPlane/reboot-test.txt",
                 "# a comment\r\ncycles=5\r\nmode=wifi_off\r\n\r\nsettle_s=0\r\nssid=Example Net\r\n"
                 f"psk={self.PSK}")
        out = self.source(fx, 'parse_file; echo "rc=$? $RT_CYCLES $RT_MODE $RT_SETTLE [$RT_SSID] $RT_PSK_STATE"').stdout
        self.assertEqual(out.strip(), "rc=0 5 wifi_off 0 [Example Net] set")
        fx.write("mnt/games/PaperPlane/reboot-test.txt", "cycles=100\nmode=wifi_on\nsettle_s=600\npsk=\n")
        out = self.source(fx, 'parse_file; echo "rc=$? $RT_CYCLES $RT_MODE $RT_SETTLE $RT_PSK_STATE"').stdout
        self.assertEqual(out.strip(), "rc=0 100 wifi_on 600 none")

    def test_broken_files_mean_no_test_mode(self):
        for text, why in (("cycles=0\n", "cycles must be 1 to 100"), ("cycles=101\n", "cycles must be"),
                          ("cycles=abc\n", "cycles must be"), ("cycles=0010000\n", "cycles must be"),
                          ("mode=sometimes\n", "mode must be"), ("settle_s=601\n", "settle_s must be"),
                          ("settle_s=-1\n", "settle_s must be"), ("cylces=5\n", "unknown key on line 1"),
                          ("cycles 5\n", "line 1 is not key=value"), ("psk=short\n", "8 to 63"),
                          ("ssid=" + "x" * 33 + "\n", "longer than 32"), ("x\n" * 70, "line 1 is not"),
                          ("#\n" * 70, "more than 64 lines")):
            with self.subTest(text=text[:20]):
                fx = self.fixture(text)
                self.assertEqual(self.boot(fx).returncode, 1)
                self.assertEqual(self.cmds(fx), [], "no Wi-Fi, no reboot")
                self.assertIn(why, fx.read("run/paperplane/reboot_test"))
                self.assertIn("Reboot test file not used", fx.read("run/paperplane/reboot_test_status"))
                self.assertFalse(os.path.exists(os.path.join(fx.root, "mnt/games/PaperPlane/reboot-test")))
                self.assertEqual(self.games(fx, "reboot-test.txt"), text, "a broken file is left as it is")

    # ------------------------------------------------------------------ cycles

    def test_first_boot_wifi_on_connects_from_the_file_and_reboots_the_text_menu_way(self):
        fx = self.fixture(f"cycles=3\nsettle_s=0\nssid=ExampleNet\npsk={self.PSK}\n")
        # A frontend as the custom menu's: start.sh (the session leader) waits for its program.
        child_file = os.path.join(fx.dir, "child")
        leader = subprocess.Popen(["/bin/sh", "-c", f'trap "echo leaderTERM >>{fx.log}; exit 1" TERM; '
                                   f'sleep 60 & echo $! >{child_file}; wait'], start_new_session=True)
        fx.procs.append(leader)
        reaped = []
        threading.Thread(target=lambda: reaped.append(leader.wait()), daemon=True).start()  # boot.sh reaps it
        child = int(wait_until(lambda: os.path.exists(child_file) and open(child_file).read().strip(), "child"))
        os.makedirs(os.path.join(fx.root, f"proc/{child}"))
        fx.write(f"proc/{child}/stat", f"{child} (pp-menu) S {leader.pid} {leader.pid} {leader.pid} 0 -1\n")
        fx.write("run/paperplane/frontend.pid", f"{leader.pid}\n")
        result = self.boot(fx, FAKE_LEASE_ON_CONNECT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.cmds(fx)
        self.assertEqual(commands, ["ppwifi boot on", "ppwifi list", "ppwifi connect ExampleNet psk=set",
                                    "shutdown.sh reboot"])
        self.assertEqual(wait_until(lambda: reaped, "the leader"), [0], "start.sh ended by itself once its program had gone")
        self.assertEqual(fx.read("run/paperplane/frontend_request"), "menu\n")
        st = self.state(fx)
        self.assertEqual((st["cycle"], st["phase"], st["kind"], st["next_kind"]), ("1", "rebooting", "on", "off"))
        self.assertRegex(st["wifi"], r"^connected/\d+ms$")
        self.assertRegex(fx.read("dev/kmsg"), rf"pp_reboot_test: attempt=1 token={re.escape(st['token'])} kind=on")
        self.assertIn("psk=(removed after reading)\n", self.games(fx, "reboot-test.txt"))
        self.assertIn("ssid=ExampleNet\n", self.games(fx, "reboot-test.txt"))
        self.assertIn("rebooting now", fx.read("run/paperplane/reboot_test_status"))
        self.assertIn("text menu: the frontend left", fx.read("run/paperplane/reboot_test"))
        self.assert_no_password_anywhere(fx)

    def test_the_late_reboot_through_the_real_shutdown_reads_no_sd_host_register(self):
        """A hang on the V4's late path: the late timing's reboot runs the real shutdown.sh, whose test-mode capture
        called the V4's hook pp_dev_test_registers after GAMES was unmounted. The hook read three SD host registers
        (0xff370074, 0xff370004, 0xff370018). On Linux 7.2 that host is runtime-suspended 50 ms after its last request,
        its bus clock hclk_sdmmc then off (dw_mmc-rockchip.c, dw_mci_runtime_suspend), and a read of a block whose
        clock is off can hang the bus: no record, no watchdog, no reboot. No register of either SD host window
        (px30.dtsi: mmc@ff370000 and mmc@ff380000, 0x4000 each) is read; the reboot goes on to reboot -f."""
        fx = self.fixture("cycles=3\nsettle_s=0\n", device_cut=300)
        with open(os.path.join(SYSTEM, "lib", "paperplane", "shutdown.sh")) as fh:
            fx.install_script("shutdown.sh", fh.read())
        result = self.boot(fx, PAPERPLANE_SHUTDOWN_WATCHDOG="60")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("shutdown.sh reboot returned rc=0", fx.read("run/paperplane/reboot_test"), "the stand-in -f returns")
        commands = fx.commands()
        self.assertIn("busybox reboot -f", commands, "the power cut's reboot -f, from the tmpfs copy")
        reads = [c.split()[2] for c in commands if c.startswith("busybox devmem ")]
        self.assertTrue(reads, "the test-mode register reads ran")
        in_sd_host = [a for a in reads if 0xff370000 <= int(a, 16) < 0xff374000 or 0xff380000 <= int(a, 16) < 0xff384000]
        self.assertEqual(in_sd_host, [], "never an SD host register: its clock is off while it is idle")
        # The record where the logger put it (run/paperplane/record_where): GAMES, mounted in this fixture.
        where, name = fx.read("run/paperplane/record_where").split()
        self.assertEqual(where, "games")
        record = read_text(os.path.join(fx.root, "mnt", "games", "PaperPlane", "logs", name + ".txt"))
        self.assertIn("-- registers (reboot test)\n", record)
        # The real shutdown.sh's and powercut.sh's lines reach Linux 7.2's pstore (new_boot's model) with the token.
        self.new_boot(fx, warm=True)
        with open(os.path.join(fx.root, "sys/fs/pstore/console-ramoops-0")) as fh:
            console = fh.read()
        for word in ("pp_reboot_test: attempt=1 token=", "pp_shutdown: reboot start ", "pp_shutdown: reboot -f now ",
                     "pp_powercut: before unbind ms=300 ", "pp_powercut: after ms=300 "):
            self.assertIn(word, console)
        self.boot(fx)
        attempt = self.attempts(fx)[0]
        self.assertRegex(attempt, r" result=ok how=warm ")
        for word in ("unbind_rc=", "cut_vcc_sd_after="):
            self.assertIn(word, attempt)

    def test_alternation_warm_reboots_and_the_done_summary(self):
        fx = self.fixture("cycles=4\nsettle_s=0\n")
        kinds, wifi_calls = [], []
        for n in range(4):
            if n:
                self.new_boot(fx, warm=True)
            self.assertEqual(self.boot(fx).returncode, 0)
            st = self.state(fx)
            kinds.append((st["cycle"], st["kind"], st["next_kind"]))
            wifi_calls.append([c for c in self.cmds(fx) if c.startswith("ppwifi")])
            self.assertEqual(self.cmds(fx)[-1], "shutdown.sh reboot")
        self.assertEqual(kinds, [("1", "on", "off"), ("2", "off", "on"), ("3", "on", "off"), ("4", "off", "on")])
        self.assertEqual(wifi_calls, [["ppwifi boot on"], [], ["ppwifi boot on"], []],
                         "no Wi-Fi work at all on an off cycle")
        attempts = self.attempts(fx)
        self.assertEqual(len(attempts), 3)
        self.assertRegex(attempts[0], r"^attempt=1 kind=on cut_ms=0 wifi=connected/\d+ms prev_kind=none prev_wifi=none "
                                      r"result=ok how=warm ")
        self.assertRegex(attempts[1], r"^attempt=2 kind=off cut_ms=0 wifi=off prev_kind=on prev_wifi=connected/\d+ms result=ok")
        for word in ("boot_mode=normal glb_rst_st=0x00000001", "record_to_reboot_f_ms=100", "settled_in_shutdown=during", "record=boot-00007", "shutdown_ms=700", "reboot_f_to_restart_ms=100",
                     "token_to_restart_ms=900", "pstore=console-ramoops-0", "gap_s="):
            self.assertIn(word, attempts[0])
        self.new_boot(fx, warm=True)
        self.assertEqual(self.boot(fx).returncode, 1, "done: the usual Wi-Fi start for this boot")
        self.assertEqual(self.cmds(fx), [])
        self.assertIsNone(self.games(fx, "reboot-test.txt"))
        self.assertFalse(os.path.exists(os.path.join(fx.root, "mnt/games/PaperPlane/reboot-test")))
        done = self.games(fx, "reboot-test-done.txt")
        self.assertIn(": done after 4 cycles\n", done)
        self.assertIn("# summary: attempts=4 ok=4 hung=0 wifi_on_attempts=2 wifi_on_hung=0 "
                      "wifi_off_attempts=2 wifi_off_hung=0 interrupted=0 cut_attempts=0 cut_hung=0 "
                      "nocut_attempts=4 nocut_hung=0 by_cut_ms(ms:attempts:hung)=none\n", done)
        self.assertIn("\ncycles=4\nsettle_s=0\n", done)
        self.assertEqual(len(re.findall(r"^# attempt=\d", done, re.M)), 4)
        self.assertIn("ended why=\"done after 4 cycles\" attempts=4 ok=4 hung=0", fx.read("run/paperplane/reboot_test"),
                      "the summary also goes into the boot record")
        self.assertIn("Reboot test done: 4 reboots, 0 hung.", fx.read("run/paperplane/reboot_test_status"))
        self.assertFalse(fx.exists("run/paperplane/reboottest.active"))
        # Renamed back, it is the same test again.
        os.rename(os.path.join(fx.root, "mnt/games/PaperPlane/reboot-test-done.txt"),
                  os.path.join(fx.root, "mnt/games/PaperPlane/reboot-test.txt"))
        out = self.source(fx, 'parse_file; echo "rc=$? $RT_CYCLES $RT_SETTLE"').stdout
        self.assertEqual(out.strip(), "rc=0 4 0")

    def test_modes_wifi_on_and_wifi_off(self):
        fx = self.fixture("cycles=2\nmode=wifi_off\nsettle_s=0\n")
        self.boot(fx)
        self.assertEqual((self.state(fx)["kind"], self.state(fx)["next_kind"]), ("off", "off"))
        self.assertEqual(self.cmds(fx), ["shutdown.sh reboot"])
        fx = self.fixture("cycles=2\nmode=wifi_on\nsettle_s=0\n")
        self.boot(fx)
        self.new_boot(fx, warm=True)
        self.boot(fx)
        self.assertEqual((self.state(fx)["kind"], self.state(fx)["next_kind"]), ("on", "on"))
        self.assertEqual(self.cmds(fx), ["ppwifi boot on", "shutdown.sh reboot"])

    def test_no_lease_is_recorded_and_the_reboot_goes_ahead(self):
        fx = self.fixture("cycles=2\nsettle_s=0\nssid=ExampleNet\npsk=(removed after reading)\n")
        start = time.monotonic()
        self.boot(fx, FAKE_NO_LEASE="1")
        # Bounded by reboottest's own count of looks (REBOOTTEST_WIFI_WAIT); the host's clock only catches a hang.
        self.assertLess(time.monotonic() - start, HANG_GUARD_S, "bounded by REBOOTTEST_WIFI_WAIT")
        self.assertEqual(self.state(fx)["wifi"], "not_connected/wifi=on,link=SCANNING")
        self.assertEqual(self.cmds(fx), ["ppwifi boot on", "shutdown.sh reboot"],
                         "no connect: the password was removed and nothing was given")

    def test_a_saved_network_is_used_as_it_is(self):
        fx = self.fixture(f"cycles=2\nsettle_s=0\nssid=ExampleNet\npsk={self.PSK}\n")
        self.boot(fx, FAKE_LEASE_ON_CONNECT="1", FAKE_SAVED="Home", FAKE_NO_LEASE="")
        self.assertNotIn("ppwifi connect ExampleNet psk=set", self.cmds(fx))
        self.assertIn("ppwifi list", self.cmds(fx))


    # ------------------------------------------------------------ reboot_after_s

    def clock(self, fx, start=1.0):
        """A /proc/uptime that runs, 0.05 s per 0.05 s."""
        state = {"run": True}

        def run():
            now = start
            while state["run"]:
                fx.write("proc/uptime", f"{now:.2f} 1.00\n")
                now += 0.05
                time.sleep(0.05)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(lambda: (state.update(run=False), t.join(1)))

    def early(self, fx, **env):
        e = dict(self.FAST)
        e.update(env)
        return fx.call([os.path.join(fx.lib, "reboottest"), "early"], env=fx.env(**e), timeout=TIMEOUT * 2,
                       stdin=subprocess.DEVNULL)

    def test_parse_reboot_after_s_and_mode_normal(self):
        fx = self.fixture("reboot_after_s=2\n")
        out = self.source(fx, 'parse_file; echo "rc=$? $RT_AFTER $RT_MODE $RT_SETTLE"').stdout
        self.assertEqual(out.strip(), "rc=0 2 normal 20", "the boot's own Wi-Fi unless mode= says otherwise")
        fx.write("mnt/games/PaperPlane/reboot-test.txt", "reboot_after_s=0\nmode=alternate\n")
        out = self.source(fx, 'parse_file; echo "rc=$? $RT_AFTER $RT_MODE"').stdout
        self.assertEqual(out.strip(), "rc=0 0 alternate")
        for bad in ("reboot_after_s=601\n", "reboot_after_s=1.5\n", "reboot_after_s=\n"):
            fx.write("mnt/games/PaperPlane/reboot-test.txt", bad)
            self.assertIn("rc=1", self.source(fx, 'parse_file; echo "rc=$?"').stdout, bad)

    def test_the_early_hook_is_one_builtin_test_without_the_file(self):
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")) as fh:
            text = fh.read()
        # Only an image with reboottest (a test kit's) runs it; two builtin tests.
        self.assertIn('reboot_test_here() { [ -x "$LIB/reboottest" ] && [ -e "$GAMES_MNT/PaperPlane/reboot-test.txt" ]; }',
                      text)
        body = re.search(r"^reboot_test_early\(\) \{\n(.*?)^\}", text, re.M | re.S).group(1)
        self.assertIn('reboot_test_here || return 0', body)
        self.assertIn('"$LIB/reboottest" early &', body, "in the background: the settled timer keeps its time")
        self.assertRegex(text, r'\n    sleep "\$REBOOT_TEST_EARLY_SECS"\n    reboot_test_early\n')
        self.assertIn("REBOOT_TEST_EARLY_SECS=0.5\n", text)
        self.assertNotIn("LOGGER_FALLBACK_SECS", text)

    def test_reboot_after_s_reboots_on_time_and_leaves_the_rest_of_the_boot_alone(self):
        fx = self.fixture("cycles=2\nreboot_after_s=2\n")
        fx.write("run/paperplane/t3", "0.90\n")
        self.clock(fx, start=1.40)
        result = self.early(fx)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cmds(fx), ["shutdown.sh reboot"], "no Wi-Fi work, no text menu: only the reboot")
        st = self.state(fx)
        self.assertEqual((st["cycle"], st["phase"], st["wifi"], st["settled_timer"]),
                         ("1", "rebooting", "settled_timer:normal", "not_yet"))
        # Not before its time; how late depends on the host (reboottest's 0.1 s look is its own design, no device goal).
        self.assertGreaterEqual(int(st["at_ms"]), 2000)
        self.assertIn("at_ms=", fx.read("dev/kmsg"))
        self.assertEqual(fx.read("run/paperplane/reboottest.early"), "wifi=normal\n")
        self.assertFalse(fx.exists("run/paperplane/frontend_request"), "the frontend is left running")
        # The settled timer of that boot, if it comes during the shutdown: the usual Wi-Fi start.
        self.assertEqual(self.boot(fx).returncode, 1)
        self.assertEqual(self.cmds(fx), ["shutdown.sh reboot"])
        self.assertIn("settled timer at uptime", fx.read("run/paperplane/reboot_test"))
        self.assertEqual(self.early(fx).returncode, 0)
        self.assertEqual(self.cmds(fx), ["shutdown.sh reboot"], "once per boot")
        # Next boot: the attempt, with the time after T3.
        self.new_boot(fx, warm=True)
        fx.write("run/paperplane/t3", "0.90\n")
        self.early(fx)
        self.assertRegex(self.attempts(fx)[0], r"^attempt=1 kind=off cut_ms=0 wifi=settled_timer:normal .*result=ok how=warm "
                                               r"at_ms_after_t3=2\d\d\d ")
        self.assertIn("settled_in_shutdown=during", self.attempts(fx)[0])

    def test_reboot_after_s_with_alternate_plans_wifi_for_the_settled_timer(self):
        fx = self.fixture("cycles=2\nreboot_after_s=15\nmode=alternate\n")
        fx.write("run/paperplane/t3", "0.90\n")
        self.clock(fx, start=1.40)
        early = subprocess.Popen([os.path.join(fx.lib, "reboottest"), "early"], env=fx.env(**self.FAST),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        fx.procs.append(early)
        wait_until(lambda: fx.exists("run/paperplane/reboottest.early"), "the plan")
        self.assertEqual(fx.read("run/paperplane/reboottest.early"), "wifi=on\n")
        fx.write("run/paperplane/t_settled", "10.00\n")
        self.assertEqual(self.boot(fx).returncode, 0)
        self.assertEqual(self.cmds(fx), ["ppwifi boot on"])
        self.assertIsNone(early.poll(), "still waiting for its time")

    def test_the_settled_timer_starts_the_early_run_if_the_hook_missed_it(self):
        fx = self.fixture("cycles=2\nreboot_after_s=2\n")
        fx.write("run/paperplane/t3", "0.90\n")
        self.clock(fx, start=10.0)
        self.assertEqual(self.boot(fx).returncode, 1)
        wait_until(lambda: "shutdown.sh reboot" in self.cmds(fx), "the overdue reboot")
        self.assertIn("no early run yet", fx.read("run/paperplane/reboot_test"))

    # ------------------------------------------------------------ hang detection

    def test_a_cold_power_on_after_a_reboot_is_a_hang_and_the_loop_goes_on(self):
        fx = self.fixture("cycles=3\nsettle_s=0\n")
        self.boot(fx)
        self.new_boot(fx, warm=False)
        self.assertEqual(self.boot(fx).returncode, 0)
        attempts = self.attempts(fx)
        self.assertEqual(len(attempts), 1)
        self.assertRegex(attempts[0], r"^attempt=1 kind=on .* result=hung how=cold .*boot_mode=coldboot .*pstore=none")
        self.assertNotIn("sources_disagree", attempts[0])
        st = self.state(fx)
        self.assertEqual((st["cycle"], st["kind"], st["phase"]), ("2", "off", "rebooting"))
        self.assertEqual(self.cmds(fx), ["shutdown.sh reboot"], "the next cycle runs")
        self.new_boot(fx, warm=True)
        self.boot(fx)
        self.assertRegex(self.attempts(fx)[1], r"^attempt=2 kind=off .*prev_kind=on .*result=ok how=warm")

    def test_a_log_without_the_restart_line_or_without_the_token_is_a_hang(self):
        fx = self.fixture("cycles=3\nsettle_s=0\n")
        self.boot(fx)
        self.new_boot(fx, warm=True, restart=False)
        self.boot(fx)
        self.assertIn("result=hung how=no_restart", self.attempts(fx)[0])
        self.new_boot(fx, warm=True, token=False)
        self.boot(fx)
        self.assertIn("result=hung how=other_log", self.attempts(fx)[1])

    def test_on_linux_7_2_the_token_reaches_pstore_and_a_good_restart_is_ok(self):
        """On Linux 7.2 pstore's console gets only the lines below the console level, 1 from boot.sh, and the token went to
        /dev/kmsg at the default level 4 (new_boot's model), so a restart that came back by itself was judged hung,
        how=other_log. For the test's own reboots reboottest
        raises the console level to one above the default level just before its token, so the token, shutdown.sh's
        pp_shutdown and powercut.sh's pp_powercut lines land. Only there: the level stays 1 until the
        reboot. A real hang is still a hang."""
        fx = self.fixture("cycles=5\nsettle_s=0\n")
        pstore_console = os.path.join(fx.root, "sys/fs/pstore/console-ramoops-0")
        self.assertEqual(self.boot(fx).returncode, 0)
        level_at_reboot = fx.read("proc/sys/kernel/printk")
        token = self.state(fx)["token"]
        self.new_boot(fx, warm=True)
        with open(pstore_console) as fh:
            console = fh.read().splitlines()
        self.assertEqual(fx.read("proc/sys/kernel/printk"), "1 4 1 7\n", "the next boot's own level")
        self.assertEqual(self.boot(fx).returncode, 0)
        attempts = self.attempts(fx)
        self.assertRegex(attempts[0], r"^attempt=1 kind=on .* result=ok how=warm ")
        self.assertEqual(level_at_reboot, "5 4 1 7\n", "raised for the reboot")
        self.assertEqual(len([l for l in console if f"pp_reboot_test: attempt=1 token={token} " in l]), 1, console)
        self.assertEqual(console[-1], "[   26.000000] reboot: Restarting system")
        for word in ("shutdown_ms=700", "record_to_reboot_f_ms=100", "token_to_restart_ms=900"):
            self.assertIn(word, attempts[0])
        # A restart that never came: the token and no restart line.
        self.new_boot(fx, warm=True, restart=False)
        self.boot(fx)
        self.assertIn("result=hung how=no_restart", self.attempts(fx)[1])
        # Held Power: nothing kept.
        self.new_boot(fx, warm=False)
        self.boot(fx)
        self.assertIn("result=hung how=cold", self.attempts(fx)[2])

    def test_the_console_level_is_raised_only_at_the_test_s_own_reboot(self):
        """One call, in do_reboot just before the token: before it the screen keeps boot.sh's level 1. A level
        already above the default one is kept."""
        fx = self.fixture("cycles=3\nsettle_s=0\n")
        fx.write("proc/sys/kernel/printk", "1\t4\t1\t7\n")   # as the kernel prints it
        out = self.source(fx, 'console_to_pstore; cat "$PROC/sys/kernel/printk"').stdout
        self.assertEqual(out, "5 4 1 7\n")
        self.assertRegex(fx.read("run/paperplane/reboot_test"), r"(?m)^\S+ console level for pstore: 1 4 1 7 -> 5 4 1 7$",
                         "read back and logged: the boot record's reboot test section shows it")
        fx.write("proc/sys/kernel/printk", "7 4 1 7\n")
        out = self.source(fx, 'console_to_pstore; cat "$PROC/sys/kernel/printk"').stdout
        self.assertEqual(out, "7 4 1 7\n", "never lowered")
        os.unlink(os.path.join(fx.root, "proc/sys/kernel/printk"))
        self.source(fx, 'console_to_pstore')
        self.assertIn("console level for pstore: unreadable -> unreadable", fx.read("run/paperplane/reboot_test"))
        fx.write("proc/sys/kernel/printk", "1 4 1 7\n")
        # A sysctl file answers only a read at offset 0 (kernel/sysctl.c), and the read builtin reads a byte at a
        # time (class RealBusyBox shows both): no script on the reboot path reads /proc/sys with it.
        for name in ("reboottest", "shutdown.sh", "powercut.sh", "sdcut.sh"):
            with open(os.path.join(SYSTEM, "lib", "paperplane", name)) as fh:
                for line in fh:
                    if line.lstrip().startswith("#"):
                        continue
                    self.assertNotRegex(line, r"(\bread\b|read_first_line)[^|;]*PROC/sys/", f"{name}: {line}")
        with open(os.path.join(SYSTEM, "lib", "paperplane", "reboottest")) as fh:
            text = fh.read()
        self.assertEqual(text.count("console_to_pstore"), 2, "defined once, called once")
        body = re.search(r"^do_reboot\(\) \{\n(.*?)^\}", text, re.M | re.S).group(1)
        self.assertRegex(body, r"\n    console_to_pstore\n    kmsg \"pp_reboot_test: attempt=", "just before the token")

    def test_pmic_source_and_records_are_noted(self):
        fx = self.fixture("cycles=2\nsettle_s=0\n")
        fx.write("run/paperplane/record_where", "games system-00011\n")
        self.boot(fx)
        self.assertEqual(self.state(fx)["record"], "system-00011")
        self.new_boot(fx, warm=True)
        fx.write("run/paperplane/record_where", "boot boot-00012\n")
        dmesg = os.path.join(fx.dir, "dmesg.txt")
        with open(dmesg, "w") as fh:
            fh.write("[    0.206959] rk808 0-0020: source: on=0x80, off=0x04\n")
        self.boot(fx, FAKE_DMESG=dmesg)
        self.assertIn("pmic=on=0x80,off=0x04 record=boot-00007 next_record=boot-00012", self.attempts(fx)[0],
                      "the record named in the last kernel line wins")

    def test_without_the_device_s_hooks_no_device_reads(self):
        """The reset reason and the PMIC's source line are the device's hooks
        (devices/a10mini-v4/hooks.sh pp_dev_reset_reason, pp_dev_pmic_source). A device with the capability and no
        hooks reads neither: no devmem, no kernel log, no /sys/kernel/boot_mode; the attempt says ? for each."""
        for hooks in (True, False):
            with self.subTest(hooks=hooks):
                fx = self.fixture("cycles=2\nsettle_s=0\n")
                if not hooks:
                    os.remove(os.path.join(fx.lib, "device-hooks.sh"))
                self.boot(fx)
                self.new_boot(fx, warm=True)
                dmesg = os.path.join(fx.dir, "dmesg.txt")
                with open(dmesg, "w") as fh:
                    fh.write("[    0.206959] rk808 0-0020: source: on=0x80, off=0x04\n")
                self.boot(fx, FAKE_DMESG=dmesg)
                attempt = self.attempts(fx)[0]
                # The stand-ins log devmem (dmesg, grep and tr are not logged here: the kernel log above holds the
                # PMIC's line, so a pmic=? shows that nothing read it).
                reads = [c for c in fx.commands() if "devmem" in c]
                if hooks:
                    self.assertIn(" boot_mode=normal glb_rst_st=0x00000001 ", attempt)
                    self.assertIn(" pmic=on=0x80,off=0x04 ", attempt)
                    self.assertEqual(reads, ["busybox devmem 0xff2b00b4 32"])
                else:
                    self.assertIn(" boot_mode=? glb_rst_st=? ", attempt)
                    self.assertIn(" pmic=? ", attempt)
                    self.assertEqual(reads, [])

    def test_an_interrupted_test_boot_runs_its_cycle_again_then_the_test_gives_up(self):
        fx = self.fixture("cycles=5\nsettle_s=0\n")
        self.boot(fx)
        self.new_boot(fx, warm=True)
        self.boot(fx)  # cycle 2 planned; now say it never reached its reboot
        for n in (1, 2):
            text = self.games(fx, "reboot-test/state").replace("phase=rebooting", "phase=running")
            fx.write("mnt/games/PaperPlane/reboot-test/state", text)
            self.new_boot(fx, warm=False)
            self.assertEqual(self.boot(fx).returncode, 0)
            st = self.state(fx)
            self.assertEqual((st["cycle"], st["kind"], st["interrupts"]), ("2", "off", str(n)))
        lines = self.games(fx, "reboot-test/attempts.txt")
        self.assertEqual(lines.count("interrupted cycle=2 kind=off"), 2)
        self.assertEqual(len(self.attempts(fx)), 1, "an interruption is not an attempt")
        text = self.games(fx, "reboot-test/state").replace("phase=rebooting", "phase=running")
        fx.write("mnt/games/PaperPlane/reboot-test/state", text)
        self.new_boot(fx, warm=False)
        self.assertEqual(self.boot(fx).returncode, 1)
        self.assertIn("stopped: 3 test boots in a row ended before their reboot",
                      self.games(fx, "reboot-test-done.txt"))
        self.assertIn("interrupted=3", self.games(fx, "reboot-test-done.txt"))

    def test_an_unreadable_state_starts_again(self):
        fx = self.fixture("cycles=3\nsettle_s=0\n")
        self.boot(fx)
        fx.write("mnt/games/PaperPlane/reboot-test/state", "cycle=$((1/0))\nphase=rebooting\nkind=on\n")
        self.new_boot(fx, warm=True)
        self.assertEqual(self.boot(fx).returncode, 0)
        self.assertEqual(self.state(fx)["cycle"], "1")
        self.assertIn("state unreadable", self.games(fx, "reboot-test/attempts.txt"))

    # --------------------------------------------------------------- stopping

    def test_any_button_stops_the_test_and_a_release_or_a_stick_does_not(self):
        fx = self.fixture(f"cycles=3\nsettle_s=6\nssid=ExampleNet\npsk={self.PSK}\n")
        fx.write("proc/bus/input/devices", 'N: Name="GO-Super Gamepad"\nH: Handlers=event2 js0\n'
                                           'N: Name="rk8xx_pwrkey"\nH: Handlers=kbd event0\n')
        for node in ("event0", "event2"):
            os.mkfifo(os.path.join(fx.root, "dev/input", node))
        proc = subprocess.Popen([os.path.join(fx.lib, "reboottest"), "boot"], env=fx.env(**self.FAST),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        fx.procs.append(proc)
        wait_until(lambda: fx.exists("run/paperplane/reboot_test_status")
                   and "Reboot in" in fx.read("run/paperplane/reboot_test_status"), "the countdown")
        pad = os.open(os.path.join(fx.root, "dev/input/event2"), os.O_RDWR)
        self.addCleanup(os.close, pad)
        os.write(pad, event_bytes(1, 0, 3, 0, 1200) + event_bytes(1, 0, 0, 0, 0) + event_bytes(1, 0, 1, 305, 0))
        time.sleep(1.5)  # window: a stop by the stick or the release would come in this time
        self.assertIsNone(proc.poll(), "a stick or a release does not stop it")
        pwr = os.open(os.path.join(fx.root, "dev/input/event0"), os.O_RDWR)
        self.addCleanup(os.close, pwr)
        os.write(pwr, event_bytes(2, 0, 1, 116, 1))
        self.assertEqual(proc.wait(TIMEOUT), 0)
        self.assertEqual(fx.read("run/paperplane/reboottest.stop"), "code=116 node=event0\n")
        self.assertNotIn("shutdown.sh reboot", self.cmds(fx))
        self.assertEqual(self.cmds(fx)[-1], "ppwifi off", "this boot gets the saved choice (off) back")
        done = self.games(fx, "reboot-test-done.txt")
        self.assertIn("stopped by a button at cycle 1", done)
        self.assertIn("attempts=0", done)
        self.assertIsNone(self.games(fx, "reboot-test.txt"))
        self.assertIn("Reboot test stopped: 0 reboots, 0 hung.", fx.read("run/paperplane/reboot_test_status"))
        self.assert_no_password_anywhere(fx)

    def test_saved_wifi_comes_back_when_stopped_on_an_off_cycle(self):
        fx = self.fixture("cycles=3\nsettle_s=6\n")
        os.makedirs(os.path.join(fx.root, "mnt/games/PaperPlane/wifi"))
        fx.write("mnt/games/PaperPlane/wifi/enabled", "1\n")
        fx.write("proc/bus/input/devices", 'N: Name="GO-Super Gamepad"\nH: Handlers=event2\n')
        os.mkfifo(os.path.join(fx.root, "dev/input/event2"))
        self.boot(fx)
        self.new_boot(fx, warm=True)
        proc = subprocess.Popen([os.path.join(fx.lib, "reboottest"), "boot"], env=fx.env(**self.FAST),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        fx.procs.append(proc)
        wait_until(lambda: fx.exists("run/paperplane/reboot_test_status")
                   and "Reboot in" in fx.read("run/paperplane/reboot_test_status"), "the countdown")
        self.assertEqual(self.cmds(fx), [], "an off cycle, even with Wi-Fi saved on")
        pad = os.open(os.path.join(fx.root, "dev/input/event2"), os.O_RDWR)
        self.addCleanup(os.close, pad)
        os.write(pad, event_bytes(1, 0, 1, 304, 1))
        self.assertEqual(proc.wait(TIMEOUT), 0)
        self.assertEqual(self.cmds(fx), ["ppwifi boot"])
        self.assertEqual(fx.read("mnt/games/PaperPlane/wifi/enabled"), "1\n")

    def test_a_power_off_ends_the_test(self):
        fx = self.fixture("cycles=3\nsettle_s=0\n")
        self.boot(fx)
        self.new_boot(fx, warm=True)
        fx.write("run/paperplane/reboottest.active", "")
        fx.install_script("shutdown.sh", open(os.path.join(SYSTEM, "lib", "paperplane", "shutdown.sh")).read())
        fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n")
        fx.call([os.path.join(fx.lib, "shutdown.sh"), "poweroff"], stdin=subprocess.DEVNULL, text=False,
                env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="60", **self.FAST))
        done = self.games(fx, "reboot-test-done.txt")
        self.assertIn("stopped by a power-off at cycle 1", done)
        self.assertIsNone(self.games(fx, "reboot-test.txt"))
        commands = self.cmds(fx)
        self.assertIn("busybox poweroff -f", commands)
        self.assertTrue(any(c.startswith("umount") and c.endswith("mnt/games") for c in commands))

    def test_no_hook_at_a_power_off_without_the_test(self):
        with open(os.path.join(SYSTEM, "lib", "paperplane", "shutdown.sh")) as fh:
            text = fh.read()
        self.assertIn('if [ "$action" = poweroff ] && [ -e "$RUN_DIR/reboottest.active" ]; then', text)
        self.assertLess(text.index("reboottest\" poweroff"), text.index("\nunmount_games\n"))

    def test_summary_counts_hangs_by_kind(self):
        fx = self.fixture("")
        os.makedirs(os.path.join(fx.root, "mnt/games/PaperPlane/reboot-test"))
        fx.write("mnt/games/PaperPlane/reboot-test/attempts.txt",
                 "run=x cycles=6\n"
                 "attempt=1 kind=on wifi=connected/10ms result=ok how=warm\n"
                 "attempt=2 kind=off wifi=off result=hung how=cold\n"
                 "interrupted cycle=3 kind=on\n"
                 "attempt=3 kind=on wifi=connected/10ms result=hung how=cold\n"
                 "attempt=4 kind=off wifi=off result=ok how=warm\n"
                 "attempt=5 kind=on wifi=not_connected/wifi=on,link=SCANNING result=hung how=no_restart\n")
        out = self.source(fx, 'summarise; echo "$SUMMARY"').stdout.strip()
        self.assertEqual(out, "attempts=5 ok=2 hung=3 wifi_on_attempts=3 wifi_on_hung=2 "
                              "wifi_off_attempts=2 wifi_off_hung=1 interrupted=1 cut_attempts=0 cut_hung=0 "
                              "nocut_attempts=5 nocut_hung=3 by_cut_ms(ms:attempts:hung)=none")

    def test_summary_splits_power_cut_and_control_reboots(self):
        fx = self.fixture("")
        os.makedirs(os.path.join(fx.root, "mnt/games/PaperPlane/reboot-test"))
        fx.write("mnt/games/PaperPlane/reboot-test/attempts.txt",
                 "run=x\n"
                 "attempt=1 kind=off cut_ms=3000 result=ok how=warm\n"
                 "attempt=2 kind=off cut_ms=3000 result=hung how=cold\n"
                 "attempt=3 kind=off cut_ms=0 result=hung how=cold\n"
                 "attempt=4 kind=off cut_ms=1000 result=ok how=warm\n"
                 "attempt=5 kind=off cut_ms=3000 result=ok how=warm\n"
                 "attempt=6 kind=off cut_ms=0 result=ok how=warm\n")
        out = self.source(fx, 'summarise; echo "$SUMMARY"').stdout.strip()
        self.assertTrue(out.endswith("cut_attempts=4 cut_hung=1 nocut_attempts=2 nocut_hung=1 "
                                     "by_cut_ms(ms:attempts:hung)=3000:3:1,1000:1:0"), out)
        self.assertIn("wifi_off_attempts=6 wifi_off_hung=2", out)

    # ---------------------------------------------------------------- SD power cut

    PARSE = 'parse_file; echo "rc=$? cut=$RT_CUT from=$RT_CUT_FROM control=${RT_CONTROL:-none} $RT_BAD"'

    def test_parse_power_cut_keys(self):
        fx = self.fixture("sd_powercut_ms=3000\ncontrol_every=6\nmode=wifi_off\n", device_cut=300)
        self.assertEqual(self.source(fx, self.PARSE).stdout.strip(), "rc=0 cut=3000 from=file control=6")
        for text, want in (("mode=wifi_off\n", "rc=0 cut=300 from=device control=none"),
                           ("control_every=0\n", "rc=0 cut=300 from=device control=none"),
                           ("control_every=4\n", "rc=0 cut=300 from=device control=4"),
                           ("sd_powercut_ms=0\n", "rc=0 cut=0 from=file control=none"),
                           ("sd_powercut_ms=0\ncontrol_every=0\n", "rc=0 cut=0 from=file control=none")):
            fx.write("mnt/games/PaperPlane/reboot-test.txt", text)
            self.assertEqual(self.source(fx, self.PARSE).stdout.strip(), want, text)
        for bad, why in (("sd_powercut_ms=5001\n", "0 to 5000"), ("sd_powercut_ms=-1\n", "0 to 5000"),
                         ("sd_powercut_ms=0300\n", "0 to 5000"), ("control_every=08\n", "control_every must be"),
                         ("control_every=101\n", "control_every must be"),
                         ("sd_powercut_ms=0\ncontrol_every=6\n", "control_every needs a power cut")):
            fx.write("mnt/games/PaperPlane/reboot-test.txt", bad)
            out = self.source(fx, self.PARSE).stdout
            self.assertIn("rc=1", out, bad)
            self.assertIn(why, out, bad)

    def test_parse_on_an_image_without_the_cut(self):
        fx = self.fixture("mode=wifi_off\n")
        self.assertEqual(self.source(fx, self.PARSE).stdout.strip(), "rc=0 cut=0 from=none control=none")
        for text, want in (("sd_powercut_ms=0\n", "rc=0 cut=0 from=file control=none"),
                           ("control_every=0\n", "rc=0 cut=0 from=none control=none")):
            fx.write("mnt/games/PaperPlane/reboot-test.txt", text)
            self.assertEqual(self.source(fx, self.PARSE).stdout.strip(), want, text)
        for bad, why in (("sd_powercut_ms=300\n", "sd_powercut_ms needs an image with the SD power cut, and this one has none"),
                         ("control_every=2\n", "control_every needs a power cut")):
            fx.write("mnt/games/PaperPlane/reboot-test.txt", bad)
            out = self.source(fx, self.PARSE).stdout
            self.assertIn("rc=1", out, bad)
            self.assertIn(why, out, bad)

    def run_cycles(self, fx, n):
        """n warm test boots; per boot the state's (cut_ms, next_cut_ms) and what shutdown.sh was asked."""
        cuts, requests = [], []
        for i in range(n):
            if i:
                self.new_boot(fx, warm=True)
            self.boot(fx)
            st = self.state(fx)
            cuts.append((st["cut_ms"], st["next_cut_ms"]))
            requests.append(fx.read("run/paperplane/reboottest.powercut").strip()
                            if fx.exists("run/paperplane/reboottest.powercut") else None)
            self.assertEqual(self.cmds(fx), ["shutdown.sh reboot"], "Wi-Fi off: no ppwifi at all")
        return cuts, requests

    def test_control_every_plans_few_control_reboots_and_asks_shutdown_for_the_cut(self):
        fx = self.fixture("cycles=6\nsd_powercut_ms=3000\ncontrol_every=3\nmode=wifi_off\nsettle_s=0\n", device_cut=300)
        cuts, requests = self.run_cycles(fx, 6)
        self.assertEqual(cuts, [("3000", "3000"), ("3000", "0"), ("0", "3000"), ("3000", "3000"),
                                ("3000", "0"), ("0", "3000")])
        self.assertEqual(requests, ["3000", "3000", "0", "3000", "3000", "0"], "0 said, or shutdown.sh would cut")
        self.assertRegex(self.attempts(fx)[0], r"^attempt=1 kind=off cut_ms=3000 ")
        self.assertRegex(self.attempts(fx)[2], r"^attempt=3 kind=off cut_ms=0 ")

    def test_without_a_cut_key_every_reboot_has_the_device_default(self):
        # The plain case: no cut key, no controls.
        fx = self.fixture("cycles=3\nmode=wifi_off\nsettle_s=0\n", device_cut=300)
        cuts, requests = self.run_cycles(fx, 3)
        self.assertEqual(cuts, [("300", "300")] * 3)
        self.assertEqual(requests, ["300"] * 3)
        self.new_boot(fx, warm=True)
        self.assertEqual(self.boot(fx).returncode, 1, "done")
        done = self.games(fx, "reboot-test-done.txt")
        self.assertIn("sd_powercut_ms=300 cut_from=device control_every=none", done)
        self.assertIn("cut_attempts=3 cut_hung=0 nocut_attempts=0 nocut_hung=0 by_cut_ms(ms:attempts:hung)=300:3:0", done)

    def test_cut_zero_makes_every_reboot_a_control(self):
        fx = self.fixture("cycles=2\nsd_powercut_ms=0\nmode=wifi_off\nsettle_s=0\n", device_cut=300)
        cuts, requests = self.run_cycles(fx, 2)
        self.assertEqual(cuts, [("0", "0")] * 2)
        self.assertEqual(requests, ["0", "0"])
        # control_every with the device default: the A/B split, by cut length in the summary.
        fx = self.fixture("cycles=4\ncontrol_every=2\nmode=wifi_off\nsettle_s=0\n", device_cut=300)
        cuts, requests = self.run_cycles(fx, 4)
        self.assertEqual(requests, ["300", "0", "300", "0"])
        self.new_boot(fx, warm=False)
        self.boot(fx)
        done = self.games(fx, "reboot-test-done.txt")
        self.assertIn("cut_attempts=2 cut_hung=0 nocut_attempts=2 nocut_hung=1 by_cut_ms(ms:attempts:hung)=300:2:0", done)

    def test_two_power_cut_hangs_in_a_row_stop_the_test(self):
        fx = self.fixture("cycles=12\nsd_powercut_ms=3000\ncontrol_every=3\nmode=wifi_off\nsettle_s=0\n", device_cut=300)
        self.boot(fx)                       # cycle 1, cut
        self.new_boot(fx, warm=False)       # it hangs
        self.assertEqual(self.boot(fx).returncode, 0)  # cycle 2, cut
        self.assertEqual(self.state(fx)["cut_hung_streak"], "1")
        self.new_boot(fx, warm=True)        # fine: the streak ends
        self.boot(fx)                       # cycle 3, the control
        self.assertEqual(self.state(fx)["cut_hung_streak"], "0")
        self.new_boot(fx, warm=False)       # the control hangs: doesn't count either way
        self.boot(fx)                       # cycle 4, cut
        self.new_boot(fx, warm=False)       # hangs
        self.boot(fx)                       # cycle 5, cut
        self.assertEqual(self.state(fx)["cut_hung_streak"], "1")
        self.new_boot(fx, warm=False)       # hangs: two in a row
        self.assertEqual(self.boot(fx).returncode, 1)
        self.assertEqual(self.cmds(fx), [], "no reboot: no more restarts")
        done = self.games(fx, "reboot-test-done.txt")
        self.assertIn("stopped: 2 power-cut reboots in a row hung", done)
        self.assertIn("cut_attempts=4 cut_hung=3 nocut_attempts=1 nocut_hung=1 by_cut_ms(ms:attempts:hung)=3000:4:3", done)

    def test_kernel_log_times_without_octal_trouble(self):
        fx = self.fixture("")
        out = self.source(fx, 'line_ts_ms "[  273.080816] x"; a=$TS_MS; line_ts_ms "[    0.009000] y"; '
                              'b=$TS_MS; to_ms 12.5; c=$MS; to_ms 3.08; d=$MS; to_ms bad; echo "$a $b $c $d [$MS]"').stdout
        self.assertEqual(out.strip(), "273080 9 12500 3080 []")


# The stand-in sleep of ServicesTimer.clock: /proc/uptime on by the time asked, whole by rename, and back at once.
FAKE_SLEEP = f"""#!{DASH}
f="$PAPERPLANE_ROOT/proc/uptime"
/usr/bin/awk -v a="$1" '{{ printf "%.2f %s\\n", $1 + a, $2 }}' "$f" >"$f.tmp" && mv -f "$f.tmp" "$f"
"""


class ServicesTimer(unittest.TestCase):
    """boot.sh's services timer under dash, from its own functions (the main part of boot.sh left
    out), with a /proc/uptime that moves only at the timer's own sleeps (a stand-in sleep moves it on by the time
    asked, at once), and stand-ins for ppwifi, reboottest and the logger. Each stand-in logs the uptime it ran at.
    The times are the script's arithmetic, whatever the host's load. The real Wi-Fi start is tested in
    test_wifi.py."""

    def setUp(self):
        fx = Fixture(DASH)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        for sub in ("mnt/games/PaperPlane/wifi", "etc/ppwifi"):
            os.makedirs(os.path.join(fx.root, sub), exist_ok=True)
        fx.write("etc/ppwifi/device.conf", "PPWIFI_IFACE=wlan0\n")
        fx.write("mnt/games/PaperPlane/wifi/enabled", "1\n")
        up = 'u=; read -r u _ <"$PAPERPLANE_ROOT/proc/uptime"'
        fx.stub_script("ppwifi", f'{up}; echo "ppwifi $* at=$u" >>"$PAPERPLANE_TEST_LOG"')
        fx.stub_script("logger.sh", f'{up}; echo "logger.sh start at=$u" >>"$PAPERPLANE_TEST_LOG"')
        fx.stub_script("reboottest", f'{up}; echo "reboottest $* at=$u" >>"$PAPERPLANE_TEST_LOG"; exit "${{FAKE_RT_RC:-0}}"')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")) as fh:
            text = fh.read()
        # The functions and settings only: everything before the main part.
        fx.write_exec(os.path.join(fx.lib, "boot-functions.sh"), text[:text.index("\nquiet_kernel_console\n")] + "\n")
        self.fx = fx
        self.clock_state = None

    def clock(self, start):
        """/proc/uptime at START, moved on only by the stand-in sleep (in the stubs, first on PATH): each sleep adds the
        time it is asked for and returns at once."""
        self.fx.write("proc/uptime", f"{start:.2f} 1.00\n")
        self.fx.write_exec(os.path.join(self.fx.stubs, "sleep"), FAKE_SLEEP)

    # How far the running clock (running_clock) runs ahead of the time it is written at. The kernel's uptime is never
    # behind when read; a file rewritten every few ms is, by up to the writer's gap, and under load by more. Ahead by
    # LEAD, a reader sees less only when the writer is held up longer than that.
    LEAD = 0.02

    def running_clock(self, start):
        """A /proc/uptime that runs on the host's clock, 0.01 s per 0.01 s, never behind (LEAD): for ShutdownWorstCase,
        whose stand-ins wait at once (their sleeps overlap)."""
        state = {"run": True}
        fx = self.fx

        def put(value):
            # Whole, by rename: a reader never sees the file empty.
            fx.write("proc/uptime.tmp", f"{value:.2f} 1.00\n")
            os.replace(os.path.join(fx.root, "proc/uptime.tmp"), os.path.join(fx.root, "proc/uptime"))

        t0 = time.time()

        def run():
            while state["run"]:
                put(start + time.time() - t0 + self.LEAD)
                time.sleep(0.005)
        put(start + self.LEAD)
        th = threading.Thread(target=run, daemon=True)
        th.start()
        self.addCleanup(lambda: (state.update(run=False), th.join(1)))

    def run_timer(self, settings="", timeout=TIMEOUT, **env):
        code = f'. "$PAPERPLANE_LIB/boot-functions.sh"; {settings} services_timer; echo done'
        r = subprocess.run([DASH, "-c", code], env=self.fx.env(**env), capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
        # The logger starts in the background.
        wait_until(lambda: any(c.startswith("logger.sh start") for c in self.fx.commands()), "the logger")
        return r

    def cmds(self):
        """The commands in the order they ran (the logger's line can come late)."""
        lines = sorted(self.fx.commands(), key=lambda c: float(c.rsplit("at=", 1)[1]))
        return [c.split(" at=")[0] for c in lines]

    def marker(self, name):
        return float(self.fx.read(f"run/paperplane/{name}").strip())

    def at(self, prefix):
        """The uptime each logged command starting with prefix ran at."""
        return [float(c.rsplit("at=", 1)[1]) for c in self.fx.commands() if c.startswith(prefix)]

    def test_the_settings(self):
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")) as fh:
            text = fh.read()
        for line in ("REBOOT_TEST_EARLY_SECS=0.5", "FIRST_FRAME_AFTER_T3_MS=40", "WIFI_AFTER_FRAME_MS=2000",
                     "SETTLED_MS=10000"):
            self.assertIn(f"\n{line}\n", text)
        # Before its first sleep the subshell runs builtins only: nothing new before the first frame.
        body = re.search(r"^services_timer\(\) \{\n(.*?)^\}", text, re.M | re.S).group(1)
        before = body[:body.index('sleep "$REBOOT_TEST_EARLY_SECS"')]
        self.assertEqual([l.strip() for l in before.strip().splitlines()],
                         ["local start due", "uptime_now", 'to_ms "$UPTIME_NOW"', "start=$MS"])
        start = re.search(r"^start_services\(\) \{\n(.*?)^\}", text, re.M | re.S).group(1)
        self.assertEqual(len(re.findall(r" &$", start, re.M)), 1, "one fork, as before")

    def test_wifi_2_s_after_the_first_frame_and_the_record_at_10_s_as_two_steps(self):
        # The device's times: the timer starts at 0.87 s, T3 0.90 s, the first frame about 0.94 s.
        self.fx.write("run/paperplane/t3", "0.90\n")
        self.clock(0.87)
        r = self.run_timer(timeout=20)
        self.assertEqual(r.stdout.strip(), "done", r.stderr)
        wifi, settled = self.marker("t_wifi_timer"), self.marker("t_settled")
        self.assertGreaterEqual(wifi, 2.94)
        self.assertLess(wifi, 3.25, "2 s after the first frame, not at the settled timer")
        self.assertGreaterEqual(self.at("ppwifi boot")[0], wifi)
        self.assertGreaterEqual(settled, 10.87)
        self.assertLess(settled, 11.2, "the settled record stays at 10 s, not 10 s after Wi-Fi")
        self.assertGreaterEqual(self.at("logger.sh start")[0], settled)
        self.assertEqual(self.cmds(), ["ppwifi boot", "logger.sh start"], "Wi-Fi once, at its own time")
        for name in ("t_wifi_timer", "t_settled", "t_settled_done"):
            self.assertTrue(self.fx.exists(f"run/paperplane/{name}"), name)
        self.assertFalse(self.fx.exists("run/paperplane/wifi_deferred"))

    # The rest with shorter times, through the same variables.
    SHORT = "SETTLED_MS=2500; REBOOT_TEST_EARLY_SECS=0.2; WIFI_AFTER_FRAME_MS=600;"

    def test_without_t3_the_wifi_step_counts_from_half_a_second_in(self):
        self.clock(5.00)
        self.run_timer(self.SHORT)
        self.assertEqual(len(self.at("ppwifi boot")), 1)
        self.assertGreaterEqual(self.marker("t_wifi_timer"), 5.84)
        self.assertLess(self.marker("t_wifi_timer"), 6.1)

    def test_a_late_t3_never_delays_the_settled_record_past_wifi(self):
        self.fx.write("run/paperplane/t3", "5.10\n")
        self.clock(5.00)
        self.run_timer(self.SHORT)
        self.assertEqual(len(self.at("ppwifi boot")), 1)
        self.assertGreaterEqual(self.marker("t_wifi_timer"), 5.74)
        self.assertGreaterEqual(self.marker("t_settled"), 7.5)
        self.assertLess(self.marker("t_settled"), 7.8)

    def bt_case(self, conf, choice):
        """boot.sh runs "ppbt boot" at the timer's Wi-Fi step, before Wi-Fi's, only with Bluetooth in the image
        (/etc/ppbt/device.conf) and the person's last choice on (GAMES/PaperPlane/bluetooth/enabled 1)."""
        up = 'u=; read -r u _ <"$PAPERPLANE_ROOT/proc/uptime"'
        self.fx.stub_script("ppbt", f'{up}; echo "ppbt $* at=$u" >>"$PAPERPLANE_TEST_LOG"')
        os.makedirs(os.path.join(self.fx.root, "mnt/games/PaperPlane/bluetooth"))
        if conf:
            os.makedirs(os.path.join(self.fx.root, "etc/ppbt"))
            self.fx.write("etc/ppbt/device.conf", "PPBT_CHIP=x\n")
        if choice is not None:
            self.fx.write("mnt/games/PaperPlane/bluetooth/enabled", choice)
        self.clock(5.00)
        self.run_timer(self.SHORT)
        return self.cmds()

    def test_bluetooth_left_on_starts_at_the_wifi_step_before_wifi(self):
        self.assertEqual(self.bt_case(True, "1\n"), ["ppbt boot", "ppwifi boot", "logger.sh start"])
        self.assertGreaterEqual(self.at("ppbt boot")[0], self.marker("t_wifi_timer"))

    def test_bluetooth_saved_off_or_never_on_runs_nothing(self):
        self.assertEqual(self.bt_case(True, "0\n"), ["ppwifi boot", "logger.sh start"])

    def test_bluetooth_with_no_saved_choice_runs_nothing(self):
        self.assertEqual(self.bt_case(True, None), ["ppwifi boot", "logger.sh start"])

    def test_no_bluetooth_in_the_image_runs_nothing(self):
        self.assertEqual(self.bt_case(False, "1\n"), ["ppwifi boot", "logger.sh start"])

    def test_nothing_when_wifi_is_saved_off(self):
        self.fx.write("mnt/games/PaperPlane/wifi/enabled", "0\n")
        self.clock(5.00)
        self.run_timer(self.SHORT)
        self.assertEqual(self.cmds(), ["logger.sh start"])

    def test_the_selftest_file_starts_wifi_at_the_same_step(self):
        self.fx.write("mnt/games/PaperPlane/wifi/enabled", "0\n")
        self.fx.write("mnt/games/PaperPlane/wifi-test.txt", "ssid=x\n")
        self.fx.write("run/paperplane/t3", "5.00\n")
        self.clock(5.00)
        self.run_timer(self.SHORT)
        self.assertEqual(len(self.at("ppwifi boot")), 1)
        self.assertLess(self.marker("t_wifi_timer"), 5.9)

    def test_the_reboot_test_decides_wifi_at_the_settled_timer(self):
        self.fx.write("mnt/games/PaperPlane/reboot-test.txt", "cycles=2\nmode=wifi_off\n")
        self.fx.write("run/paperplane/t3", "5.00\n")
        self.clock(5.00)
        # Exit 0: the test decided (a Wi-Fi-off cycle): nothing loads at all.
        self.run_timer(self.SHORT)
        cmds = self.cmds()
        # "early" runs in the background: its line can come at the uptime of "boot" (the clock moves at once).
        self.assertEqual(sorted(c for c in cmds if c != "logger.sh start"), ["reboottest boot", "reboottest early"])
        self.assertLessEqual(self.at("reboottest early")[0], self.at("reboottest boot")[0])
        self.assertEqual(cmds.count("logger.sh start"), 1)
        self.assertTrue(self.fx.exists("run/paperplane/wifi_deferred"))
        self.assertTrue(self.fx.exists("run/paperplane/t_wifi_timer"))

    def test_the_usual_start_at_the_settled_timer_when_the_test_does_not_decide(self):
        self.fx.write("mnt/games/PaperPlane/reboot-test.txt", "broken\n")
        self.fx.write("run/paperplane/t3", "5.00\n")
        self.clock(5.00)
        self.run_timer(self.SHORT, FAKE_RT_RC="1")
        cmds = self.cmds()
        self.assertEqual([c for c in cmds if c not in ("logger.sh start", "reboottest early")], ["reboottest boot", "ppwifi boot"])
        self.assertLessEqual(self.at("reboottest early")[0], self.at("reboottest boot")[0])
        self.assertEqual(cmds.count("logger.sh start"), 1)
        wifi, = self.at("ppwifi boot")
        self.assertGreaterEqual(wifi, self.marker("t_settled"), "at the settled timer, as before")
        self.assertGreaterEqual(self.marker("t_settled"), 7.5)

    def test_no_wifi_start_once_a_power_off_is_under_way(self):
        self.fx.write("run/paperplane/shutting_down", "poweroff\n")
        self.fx.write("run/paperplane/t3", "5.00\n")
        self.clock(5.00)
        self.run_timer(self.SHORT)
        self.assertEqual(self.cmds(), ["logger.sh start"])
        notes = self.fx.read("run/paperplane/notes")
        self.assertRegex(notes, r"Wi-Fi timer at uptime [\d.]+: a power-off or reboot was under way; Wi-Fi not started")

    def test_no_wifi_without_games_or_without_wifi_in_the_image(self):
        shutil.rmtree(os.path.join(self.fx.root, "mnt/games/PaperPlane"))
        self.clock(5.00)
        self.run_timer(self.SHORT)
        os.makedirs(os.path.join(self.fx.root, "mnt/games/PaperPlane/wifi"))
        self.fx.write("mnt/games/PaperPlane/wifi/enabled", "1\n")
        os.unlink(os.path.join(self.fx.root, "etc/ppwifi/device.conf"))
        for name in ("t_wifi_timer", "t_settled", "t_settled_done", "logger.started"):
            p = os.path.join(self.fx.run, name)
            shutil.rmtree(p) if os.path.isdir(p) else os.unlink(p)
        self.run_timer(self.SHORT)
        wait_until(lambda: len(self.fx.commands()) == 2, "the second logger")
        self.assertEqual(self.cmds(), ["logger.sh start", "logger.sh start"])

    def test_the_request_snapshot_shows_the_wifi_step(self):
        with open(os.path.join(SYSTEM, "lib", "paperplane", "shutdown.sh")) as fh:
            text = fh.read()
        self.assertIn('read_first_line "$RUN_DIR/t_wifi_timer"; printf \'wifi_timer=%s\\n\' "${LINE:-not_yet}"', text)


class GamesSetupCheck(unittest.TestCase):
    """boot.sh's games_setup_check, from its own functions, under dash and
    bash, with a fake sysfs and gamessetup.sh replaced by a stand-in that logs how it was called.
    gamessetup.sh and ppgrow themselves run in tests/behaviour/test_games_setup.py, on loop devices."""

    def run_check(self, shell, files):
        fx = Fixture(shell)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        for rel, text in files.items():
            os.makedirs(os.path.dirname(os.path.join(fx.root, rel)), exist_ok=True)
            fx.write(rel, text)
        fx.stub_script("gamessetup.sh", 'echo "gamessetup.sh $* stage=$(cat "$PAPERPLANE_ROOT/run/paperplane/stage")" '
                                        '>>"$PAPERPLANE_TEST_LOG"; echo "stderr line" >&2; echo "stdout line"')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")) as fh:
            text = fh.read()
        fx.write_exec(os.path.join(fx.lib, "boot-functions.sh"), text[:text.index("\nquiet_kernel_console\n")] + "\n")
        result = fx.source_and_run('. "$PAPERPLANE_LIB/boot-functions.sh"; games_setup_check; echo "rc=$?"')
        return fx, result

    def calls(self, fx):
        return [c for c in fx.commands() if c.startswith("gamessetup.sh")]

    def test_no_p3_runs_the_setup(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                fx, result = self.run_check(shell, {"sys/class/block/mmcblk0/size": "62333952\n"})
                self.assertIn("rc=0", result.stdout)
                self.assertNotIn("stdout line", result.stdout + result.stderr)
                self.assertEqual(self.calls(fx), ["gamessetup.sh setup stage=games-setup"])
                self.assertEqual(fx.read("run/paperplane/games_setup.err"), "stderr line\n")

    def test_odd_p3_runs_the_resume(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                fx, _result = self.run_check(shell, {"sys/class/block/mmcblk0/size": "62333952\n",
                                                     "sys/class/block/mmcblk0p3/size": "61250559\n"})
                self.assertEqual(self.calls(fx), ["gamessetup.sh resume stage=games-setup"])

    def test_even_p3_or_no_disk_runs_nothing(self):
        cases = ({"sys/class/block/mmcblk0/size": "62333952\n", "sys/class/block/mmcblk0p3/size": "61250560\n"},
                 {},
                 {"sys/class/block/mmcblk1/size": "62333952\n"})
        for shell in SHELLS:
            for files in cases:
                with self.subTest(shell=shell, files=files):
                    fx, result = self.run_check(shell, files)
                    self.assertIn("rc=0", result.stdout)
                    self.assertEqual(self.calls(fx), [])
                    self.assertFalse(fx.exists("run/paperplane/stage"))

    def test_the_card_follows_root(self):
        fx, _result = self.run_check(DASH, {"sys/class/block/mmcblk1/size": "62333952\n",
                                            "proc/cmdline": "root=/dev/mmcblk1p2 rootwait\n"})
        self.assertEqual(self.calls(fx), ["gamessetup.sh setup stage=games-setup"])

    def test_runs_after_the_backlight_and_before_services_and_the_frontend(self):
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")) as fh:
            text = fh.read()
        main = text[text.index("\nquiet_kernel_console\n"):]
        order = [main.index(w) for w in ("\nsetup_backlight", "\ngames_setup_check\n", "\nstart_services\n",
                                         "\nfrontend_from_cmdline\n")]
        self.assertEqual(order, sorted(order))

    def test_the_check_itself_uses_builtins_only(self):
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")) as fh:
            text = fh.read()
        body = text[text.index("games_setup_check() {"):]
        body = body[:body.index("\n}\n")]
        # The only commands: the shell's own, the shared no-fork helpers, and the setup script.
        for word in re.findall(r"(?m)^\s+([a-z_]+)\b", body):
            self.assertIn(word, {"local", "card_partition", "name", "read_first_line", "case", "esac",
                                 "set_stage", "return"}, word)
        self.assertEqual(body.count('"$LIB/gamessetup.sh"'), 2)


class MenuCase(unittest.TestCase):
    """Runs the real menu.sh under bash, which has `read -t` as ash does."""

    BACK = None  # MenuBack: the frontend boot.sh says the menu may return to
    FACTS = True  # False: no /etc/paperplane-device on the root (MenuWithoutFacts)
    MENU_ENV = {}  # MenuNoTick: bash functions from the environment

    def setUp(self):
        fx = Fixture(BASH)
        self.fx = fx
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        fx.write("run/paperplane/t2", "3.48\n")
        fx.write("run/paperplane/t3", "3.51\n")
        fx.write("run/paperplane/input_devices",
                 "event0\trk805 pwrkey\nevent2\tGO-Super Gamepad\n")
        fx.stub_script("logger.sh", f"""
if [ -e "{fx.run}/menu_first_draw" ] && [ -s "{fx.tty}" ]; then
    echo "logger started after first draw" >>"$PAPERPLANE_TEST_LOG"
else
    echo "logger started too early" >>"$PAPERPLANE_TEST_LOG"
fi""")
        fx.stub_script("shutdown.sh", 'echo "shutdown.sh $1" >>"$PAPERPLANE_TEST_LOG"; exit 9')
        self.keep_time = True
        self.ticker = threading.Thread(target=self.tick, daemon=True)
        self.ticker.start()
        self.addCleanup(self.stop_ticker)
        self.out = open(fx.tty, "ab")
        self.addCleanup(self.out.close)
        self.fifo = os.open(os.path.join(fx.run, "input.fifo"), os.O_RDWR)
        self.addCleanup(os.close, self.fifo)
        self.logfifo = os.open(os.path.join(fx.run, "log.fifo"), os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, self.logfifo)
        if self.BACK is not None:
            fx.write("run/paperplane/frontend_back", self.BACK + "\n")
        if getattr(self, "STATUS", None):
            fx.write("run/paperplane/frontend_status", self.STATUS + "\n")
            fx.write("run/paperplane/frontend_status_logs", "logs\n")
        if not self.FACTS:
            os.remove(os.path.join(fx.root, "etc", "paperplane-device"))
        elif getattr(self, "edit_facts", None):
            fx.write("etc/paperplane-device", self.edit_facts)
        self.proc = fx.spawn("menu.sh", stdout=self.out, **self.MENU_ENV)
        self.offset = 0
        self.clock = 1000

    def tick(self):
        now = 10
        while self.keep_time:
            self.fx.write("proc/uptime", f"{now}.25 1.00\n")
            now += 1
            time.sleep(0.25)

    def stop_ticker(self):
        self.keep_time = False
        self.ticker.join(2)

    def see(self, text, timeout=TIMEOUT):
        """Waits for text in output produced since the previous see()."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            data = self.fx.read("dev/tty1")
            at = data.find(text, self.offset)
            if at >= 0:
                self.offset = at
                return
            if self.proc.poll() is not None:
                # Its last words may have come between the read and the poll.
                at = self.fx.read("dev/tty1").find(text, self.offset)
                self.assertGreaterEqual(at, 0, f"menu exited while waiting for {text!r}")
                self.offset = at
                return
            time.sleep(0.02)
        tail = self.fx.read("dev/tty1")[self.offset:][-400:]
        raise AssertionError(f"did not see {text!r}; recent output: {tail!r}")

    def key(self, code, value, sec=None, usec=0, ev_type=1, node="event2", name="GO-Super Gamepad"):
        if sec is None:
            self.clock += 10
            sec = self.clock
        line = f"E {sec} {usec} {ev_type} {code} {value} {node} {name}\n"
        os.write(self.fifo, line.encode())

    def press(self, code):
        self.key(code, 1)
        self.key(code, 0)

    def power(self, held_ms):
        self.clock += 10
        sec = self.clock
        self.key(116, 1, sec, 0, node="event0", name="rk8xx_pwrkey")
        self.key(116, 0, sec + held_ms // 1000, (held_ms % 1000) * 1000, node="event0", name="rk8xx_pwrkey")


class MenuFacts(MenuCase):
    """The title, the input names and the Select and Start codes are the device's facts, read once before the first
    frame (the title is on it), with no fork."""

    def test_the_first_frame_has_the_devices_title_and_names(self):
        self.see("A10 MINI V4 DIAGNOSTIC IMAGE")
        self.see("Joypad: ")
        wait_until(lambda: self.fx.exists("run/paperplane/menu_first_draw"), "first draw mark")
        first = self.fx.read("dev/tty1")
        self.assertIn("event2", first.split("Joypad: ", 1)[1].split("\n", 1)[0])

    def test_read_once_before_the_first_draw(self):
        with open(os.path.join(SYSTEM, "lib", "paperplane", "menu.sh")) as fh:
            text = fh.read()
        self.assertEqual(re.findall(r"(?m)^device_facts$", text), ["device_facts"])
        self.assertLess(text.index("\ndevice_facts\n"), text.index("\ndraw_main\nmark menu_first_draw\n"))
        self.assertNotRegex(text, r"\b(JOYPAD_NAME|PWRKEY_NAME)\b|A10 MINI V4|\b70[45]\b")


class MenuH700Keys(MenuCase):
    """An H700 device's facts: its gamepad's Select and Start, BTN_SELECT 314 and BTN_START 315
    (chips/h700/chip.json input), leave the input test; the V4's 704 and 705 are other keys there."""

    def setUp(self):
        facts, _hooks = v4_facts()
        self.edit_facts = facts.replace("PP_KEY_SELECT='704'", "PP_KEY_SELECT='314'").replace(
            "PP_KEY_START='705'", "PP_KEY_START='315'").replace("PP_KEY_X='307'", "PP_KEY_X='308'").replace(
            "PP_KEY_Y='308'", "PP_KEY_Y='307'")
        super().setUp()

    def test_select_and_start_leave_the_input_test(self):
        self.assertIn("PP_KEY_SELECT='314'", self.fx.read("etc/paperplane-device"))
        self.see("> Input test")
        self.key(305, 1)
        self.see("INPUT TEST")
        self.key(305, 0)
        self.offset = len(self.fx.read("dev/tty1"))
        self.key(704, 1)
        self.key(705, 1)
        self.see(" 705 other")
        self.key(704, 0)
        self.key(705, 0)
        # The button printed X sends 308, the one printed Y 307 (chips/h700/chip.json input).
        self.key(308, 1)
        self.see(" 308 X ")
        self.key(308, 0)
        self.key(307, 1)
        self.see(" 307 Y ")
        self.key(307, 0)
        self.key(316, 1)
        self.see(" 316 MENU ")
        self.key(316, 0)
        self.offset = len(self.fx.read("dev/tty1"))
        self.key(314, 1)
        self.see("SELECT")
        self.key(315, 1)
        self.see("> Input test")
        self.see("Left the input test")


class MenuWithoutFacts(MenuCase):
    """No facts file: a title without the device's name, no input matched, and no error."""
    FACTS = False

    def test_neutral_title_and_inputs(self):
        self.see("  DIAGNOSTIC IMAGE  ")
        self.see("NOT FOUND")
        self.assertNotIn("A10 MINI V4", self.fx.read("dev/tty1"))
        time.sleep(0.3)  # window: an error or an exit would come in this time
        self.assertIsNone(self.proc.poll())
        self.assertEqual(self.fx.read("run/paperplane/menu.err"), "")


class Menu(MenuCase):
    def test_no_back_item_without_a_frontend(self):
        # menu.sh writes each frame in one printf: its last row seen, the whole item list is there.
        self.see("> Input test")
        self.see("A tap of POWER never turns the device off.")
        self.assertNotIn("Back to", self.fx.read("dev/tty1"))

    def test_first_frame_shows_build_id_and_markers_before_logging(self):
        self.see(f"BUILD: {BUILD_ID}")
        self.see("3.48")
        self.see("3.51")
        wait_until(lambda: "logger started after first draw" in self.fx.commands(), "logger start")
        self.assertNotIn("logger started too early", self.fx.commands())
        wait_until(lambda: self.fx.exists("run/paperplane/menu_first_draw"), "first draw mark")
        self.see("event2")
        self.see("event0")

    def test_screen_explains_navigation(self):
        for text in ("D-pad: move", "A or START: select", "tap POWER = next item",
                     "hold POWER for over 1 second",
                     "A tap of POWER never turns the device off"):
            self.see(text)
            self.offset = 0

    def test_dpad_moves_and_wraps(self):
        self.see("> Input test")
        self.key(545, 1)
        self.see("> System info")
        self.key(545, 0)
        self.key(544, 1)
        self.see("> Input test")
        self.key(544, 1)
        self.see("> Wi-Fi")
        self.key(545, 1)
        self.see("> Input test")

    def test_power_tap_is_next_item_and_never_powers_off(self):
        self.see("> Input test")
        for expected in ("System info", "Reboot", "Power off", "Wi-Fi", "Input test", "System info"):
            self.power(100)
            self.see(f"> {expected}")
        self.assertFalse(any(c.startswith("shutdown.sh") for c in self.fx.commands()))

    def test_power_off_needs_a_confirmation_and_tap_cancels(self):
        self.see("> Input test")
        for _ in range(3):
            self.power(100)
        self.see("> Power off")
        self.power(1500)
        self.see("POWER OFF the device?")
        self.power(100)
        self.see("> Power off")
        self.see("Cancelled.")
        self.assertFalse(any(c.startswith("shutdown.sh") for c in self.fx.commands()))

    def test_power_off_confirmed_with_power_hold(self):
        for _ in range(3):
            self.power(100)
        self.see("> Power off")
        self.power(1500)
        self.see("POWER OFF the device?")
        self.power(1200)
        wait_until(lambda: "shutdown.sh poweroff" in self.fx.commands(), "shutdown call")
        # The stand-in returned 9, as a failed power-off would. The menu must carry on.
        self.see("poweroff failed (rc=9)")
        self.power(100)
        self.see("> Wi-Fi")

    def test_a_failed_power_off_says_where_the_record_is(self):
        for _ in range(3):
            self.power(100)
        self.see("> Power off")
        for where, end in (("games system-00003", " See PaperPlane/logs on GAMES."),
                           ("boot boot-00002", " See logs on BOOT."), ("none", "")):
            self.fx.stub_script("shutdown.sh", f'printf "{where}\\n" >"$PAPERPLANE_ROOT/run/paperplane/record_where"\n'
                                               'echo "shutdown.sh $1" >>"$PAPERPLANE_TEST_LOG"; exit 9')
            self.power(1500)
            self.see("POWER OFF the device?")
            self.power(1200)
            self.see(f"poweroff failed (rc=9).{end}\x1b")

    def test_reboot_confirmed_with_a_button(self):
        self.key(545, 1)
        self.key(545, 1)
        self.see("> Reboot")
        self.key(305, 1)
        self.see("REBOOT the device?")
        self.key(305, 0)
        self.key(305, 1)
        wait_until(lambda: "shutdown.sh reboot" in self.fx.commands(), "shutdown call")

    def test_other_button_cancels_confirmation(self):
        self.key(545, 1)
        self.key(545, 1)
        self.key(305, 1)
        self.see("REBOOT the device?")
        self.key(304, 1)
        self.see("Cancelled.")
        self.assertFalse(any(c.startswith("shutdown.sh") for c in self.fx.commands()))

    def test_input_test_lists_every_event_and_exits(self):
        self.see("> Input test")
        self.key(305, 1)
        self.see("INPUT TEST")
        self.see("Exit: hold POWER")
        self.key(305, 0)
        self.see("value")
        self.offset = len(self.fx.read("dev/tty1"))
        self.key(544, 1)
        self.see("DPAD-UP")
        self.key(9999, 1)
        self.see("9999")
        # B and a POWER tap are data on this screen, so they do not leave it.
        self.press(304)
        self.see(" 304 B")
        self.power(100)
        self.see(" 116 POWER")
        self.offset = len(self.fx.read("dev/tty1"))
        self.key(704, 1)
        self.see("SELECT")
        self.key(705, 1)
        self.see("> Input test")
        self.see("Left the input test")

    def test_input_test_exits_with_power_hold(self):
        self.key(305, 1)
        self.see("INPUT TEST")
        self.power(1500)
        self.see("Left the input test")

    def test_system_info_any_key_returns(self):
        self.key(545, 1)
        self.key(305, 1)
        self.see("SYSTEM INFO")
        self.see("Battery: 89%")
        self.see("Press any button")
        self.key(704, 1)
        self.see("A10 MINI V4 DIAGNOSTIC")

    def test_unknown_key_shows_code_and_does_not_crash(self):
        self.key(9999, 1)
        self.see("code 9999")
        self.see("That key does nothing")
        self.assertIsNone(self.proc.poll())

    def test_garbage_lines_are_ignored(self):
        os.write(self.fifo, b"E not numbers at all here x y\nX\nE 1 2\n")
        self.key(545, 1)
        self.see("> System info")
        self.assertIsNone(self.proc.poll())

    def test_first_input_marker_and_log_wake(self):
        self.see("BUILD:")
        wait_until(lambda: self.fx.exists("run/paperplane/menu_first_draw"), "first draw mark")
        self.assertFalse(self.fx.exists("run/paperplane/first_input"))
        self.key(305, 0)  # a release does not count
        time.sleep(0.2)  # window: a release that counted would mark it in this time
        self.assertFalse(self.fx.exists("run/paperplane/first_input"))
        self.key(545, 1)
        wait_until(lambda: self.fx.exists("run/paperplane/first_input"), "first input mark")
        # menu.sh writes the key file on the line after the mark: wait for the file and its content.
        key = "run/paperplane/first_input_key"
        written = wait_until(lambda: self.fx.exists(key) and self.fx.read(key), "first input key")
        self.assertEqual(written, "event2 545 1\n")
        data = wait_until(lambda: self._read_logfifo(), "log wake")
        self.assertEqual(data, b"first-input\n")

    def _read_logfifo(self):
        try:
            return os.read(self.logfifo, 100)
        except BlockingIOError:
            return b""


    def test_reader_failure_is_shown(self):
        os.write(self.fifo, b"F event2 read_ended\n")
        self.see("Input reader for event2 stopped")

    def test_uptime_updates_on_timeout(self):
        self.see("uptime")
        before = self.fx.read("dev/tty1")
        wait_until(lambda: len(self.fx.read("dev/tty1")) > len(before), "tick redraw")


class MenuFailureStatus(MenuCase):

    STATUS = "Frontend 'demo' failed 3 times, last rc=3."

    def test_the_status_line_says_where_the_record_is(self):
        self.see(self.STATUS + "\x1b")
        self.fx.write("run/paperplane/record_where", "games system-00008\n")
        self.see(self.STATUS + " See PaperPlane/logs on GAMES.\x1b")
        self.fx.write("run/paperplane/record_where", "boot boot-00002\n")
        self.see(self.STATUS + " See logs on BOOT.\x1b")
        # A status without the word (boot.sh frontend_status TEXT): as it is.
        self.fx.write("run/paperplane/frontend_status_logs", "\n")
        self.see(self.STATUS + "\x1b")


class MenuNoTick(MenuCase):
    """menu.sh with its loop's one-second input wait made ten minutes (a bash function "read" from the environment,
    for the loop's "read -r -t 1" only): no tick comes while the test runs, so a key acted on only at the next tick
    is never acted on. An event check, not the host's clock."""

    MENU_ENV = {"BASH_FUNC_read%%": '() { if [ "$1 $2 $3" = "-r -t 1" ]; then shift 3; builtin read -r -t 600 "$@"; '
                                    'else builtin read "$@"; fi; }'}

    def test_response_does_not_wait_for_the_tick(self):
        # The loop's one wait is the input read itself ("read -t 1" returns at a key), with nothing else in the loop
        # that sleeps.
        self.see("> Input test")
        self.key(545, 1)
        self.see("> System info")
        text = read_text(os.path.join(SYSTEM, "lib", "paperplane", "menu.sh"))
        loop = text[text.index('exec 4<>"$INPUT_FIFO"\n'):]
        self.assertIn("    if read -r -t 1 ev_kind ", loop)
        self.assertNotRegex(loop, r"(?m)^[^#\n]*\bsleep\b")


class MenuBack(MenuCase):
    """The real menu.sh opened from a frontend that ran and asked for it: "Back to demo"."""

    BACK = "demo"

    def test_back_is_the_first_item_and_selected(self):
        self.see("> Back to demo")
        self.see("Input test")
        self.key(545, 1)
        self.see("> Input test")
        self.key(544, 1)
        self.see("> Back to demo")
        self.key(544, 1)
        self.see("> Wi-Fi")

    def test_a_returns_to_the_frontend(self):
        self.see("> Back to demo")
        self.press(305)
        self.see("Back to demo...")
        self.assertEqual(self.proc.wait(TIMEOUT), 0)
        self.assertEqual(self.fx.read("run/paperplane/menu_request"), "frontend\n")
        self.assertFalse(any(c.startswith("shutdown.sh") for c in self.fx.commands()))

    def test_power_hold_also_selects_it(self):
        self.see("> Back to demo")
        self.power(1500)
        self.assertEqual(self.proc.wait(TIMEOUT), 0)
        self.assertEqual(self.fx.read("run/paperplane/menu_request"), "frontend\n")

    def test_every_other_item_still_works(self):
        self.see("> Back to demo")
        for expected in ("Input test", "System info", "Reboot", "Power off", "Wi-Fi", "Back to demo"):
            self.power(100)
            self.see(f"> {expected}")
        self.press(545)
        self.press(545)
        self.press(305)
        self.see("SYSTEM INFO")
        self.assertIsNone(self.proc.poll())
        self.assertFalse(self.fx.exists("run/paperplane/menu_request"))


class MenuRebootTestLine(MenuCase):
    def test_the_status_line_shows_the_countdown(self):
        self.see("> Input test")
        self.fx.write("run/paperplane/reboot_test_status", "Reboot test 3/30, Wi-Fi off. Reboot in 14 s. Any button stops it.\n")
        self.see("\x1b[8;1H\x1b[K \x1b[1;33mReboot test 3/30, Wi-Fi off. Reboot in 14 s. Any button stops it.")


class MenuBackIgnoresABadName(MenuCase):
    BACK = "../bin/sh"

    def test_no_back_item(self):
        # menu.sh writes each frame in one printf: its last row seen, the whole item list is there.
        self.see("> Input test")
        self.see("A tap of POWER never turns the device off.")
        self.assertNotIn("Back to", self.fx.read("dev/tty1"))


class MenuStuckRead(unittest.TestCase):
    def test_read_failing_at_once_ends_the_menu_rather_than_spinning(self):
        fx = Fixture(BASH)
        self.addCleanup(fx.cleanup)
        fx.prepare_run_dir()
        fx.stub_script("logger.sh", "exit 0")
        # Make the FIFO a closed-at-once regular file: read hits EOF immediately.
        os.unlink(os.path.join(fx.run, "input.fifo"))
        open(os.path.join(fx.run, "input.fifo"), "w").close()
        with open(fx.tty, "ab") as out:
            proc = fx.spawn("menu.sh", stdout=out)
            self.assertEqual(proc.wait(TIMEOUT), 3)
        self.assertIn("input read is failing", fx.read("run/paperplane/menu.err"))


class StaticScriptRules(unittest.TestCase):
    def scripts(self):
        out = [os.path.join(SYSTEM, "init"), os.path.join(SYSTEM, "sbin", "poweroff")]
        base = os.path.join(SYSTEM, "lib", "paperplane")
        out += [os.path.join(base, name) for name in sorted(os.listdir(base)) if name != ".DS_Store"]
        # The V4's hooks run as part of shutdown.sh and reboottest (/lib/paperplane/device-hooks.sh).
        out.append(os.path.join(ROOT, "devices", "a10mini-v4", "hooks.sh"))
        return out

    def code_lines(self, path):
        with open(path) as fh:
            for line in fh:
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    yield stripped

    def test_every_script_parses_under_dash_and_bash(self):
        for path in self.scripts():
            for shell in SHELLS:
                result = subprocess.run([shell, "-n", path], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, f"{shell} -n {path}: {result.stderr}")

    def test_init_avoids_everything_that_ends_the_shell(self):
        lines = list(self.code_lines(os.path.join(SYSTEM, "init")))
        for line in lines:
            self.assertNotRegex(line, r"\bexec\b", line)
            self.assertNotRegex(line, r"\$\(\(", line)
            self.assertNotRegex(line, r"^\. ", line)
            self.assertNotRegex(line, r"^set ", line)
            self.assertNotRegex(line, r"^: ", line)
            self.assertNotRegex(line, r"\bexit\b", line)

    def test_init_mounts_proc_with_an_absolute_busybox_path_first(self):
        """After the start-up stamps' definition and its first two stamps (builtins only, writing nothing without the
        test word), the proc mount by the start-up interpreter's absolute path."""
        lines = [l for l in self.code_lines(os.path.join(SYSTEM, "init"))
                 if not l.startswith(("PATH=", "export"))]
        self.assertEqual(lines[:7], ['if [ "${pp_testlog:-}" = 1 ]; then',
                                     "stamp() { printf '<6>pp_start: %s\\n' \"$1\" 2>/dev/null >>/dev/kmsg; }",
                                     "else", "stamp() { :; }", "fi", "stamp init", "stamp init_again"])
        self.assertEqual(lines[7], "/bin/busybox-boot mount -t proc proc /proc")
        self.assertEqual(lines[8], "stamp init_proc")
        self.assertEqual(lines[9], "T2=")
        self.assertEqual(lines[10], "read -r T2 _ </proc/uptime")

    def test_init_screen_when_the_boot_script_ends(self):
        init = read_text(os.path.join(SYSTEM, "init"))
        self.assertIn("printf '\\033[0m\\033[r\\033[2J\\033[H\\n PaperPlane stopped (rc=%s).\\n%s It is safe to turn "
                      "the device off.\\n' \\\n        \"$PAPERPLANE_RC\" \"$PAPERPLANE_LOGS\" >>/dev/tty1 2>/dev/null\n",
                      init)

    def test_no_script_remounts_or_writes_root(self):
        # The only remount is to read-only, of a card partition other than the root: the FAT
        # dirty-bit guard in shutdown.sh and the logger's own BOOT and GAMES mounts (Shutdown and Captures
        # tests show the root is never named).
        allowed = {"shutdown.sh": ['bounded "${2:-40}" mount -o remount,ro "$1"',
                                   'bounded "$left" mount -o remount,ro "$PAPERPLANE_ROOT$path"'],
                   "logger.sh": ['mount -o remount,ro "$GAMES_PRIVATE"', 'mount -o remount,ro "$BOOT_MNT"'],
                   "soaktest": ['umount "$BOOT_MNT" || { mount -o remount,ro "$BOOT_MNT"; umount -l "$BOOT_MNT"; }'],
                   "slottest": ['umount "$BOOT_MNT" || { mount -o remount,ro "$BOOT_MNT"; umount -l "$BOOT_MNT"; }'],
                   "sleeptest": ['umount "$BOOT_MNT" || { mount -o remount,ro "$BOOT_MNT"; umount -l "$BOOT_MNT"; }']}
        for path in self.scripts():
            found = []
            for line in self.code_lines(path):
                self.assertNotRegex(line, r"mount .*\s/\s*$", path)
                if "remount" in line and not line.startswith(("kmsg ", "printf ", "UNMOUNT_RESULT=")):
                    found.append(line)
                    self.assertNotIn("rw", line.replace("remount,ro", ""), path)
            self.assertEqual(found, allowed.get(os.path.basename(path), []), path)

    def test_input_devices_file_is_never_given_to_the_shell_read(self):
        # ash polls before each byte and this file's poll blocks
        # until the device list changes, so a redirect into `read` hangs for ever.
        # Host shells and fixture files cannot reproduce that, so check the source.
        for path in self.scripts():
            for line in self.code_lines(path):
                self.assertNotRegex(line, r'<\s*"?\$?(PROC|/proc)[^ ]*/bus/input/devices', path)

    def test_console_step_costs_no_fork_and_console_tty0_stays_in_the_builder(self):
        with open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")) as fh:
            text = fh.read()
        body = re.search(r"^quiet_kernel_console\(\) \{\n(.*?)^\}", text, re.M | re.S).group(1)
        self.assertIn("1 4 1 7", body)
        self.assertIn('"$PROC/sys/kernel/printk"', body)
        self.assertNotIn("$(", body)
        main = text[text.rindex("\nquiet_kernel_console\n"):]
        self.assertLess(main.index("quiet_kernel_console"), main.index("mount_early"))
        with open(os.path.join(ROOT, "image", "boot", "rockchip.py")) as fh:
            self.assertIn("console=tty0", fh.read())

    def test_no_set_e_anywhere(self):
        for path in self.scripts():
            for line in self.code_lines(path):
                self.assertNotRegex(line, r"^set -[a-z]*e", path)

    def test_no_fixed_event_numbers(self):
        for path in self.scripts():
            for line in self.code_lines(path):
                self.assertNotRegex(line, r"/dev/input/event[0-9]", path)
                self.assertNotRegex(line, r"input/event[0-9]", path)

    def test_no_out_of_scope_services(self):
        # Wi-Fi's daemons belong to ppwifi and its two scripts alone.
        # pptime's: its tmpfs folder and log, and on GAMES only put()'s rewrite of
        # "Set time automatically" (put "$AUTO_FILE"). Checked below to be where they say.
        time_allowed = re.compile(r'^"?(\$LOCK/pid"|\$LOG"|\$ERR"|\$1\.tmp\.)')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "pptime")) as fh:
            pptime = fh.read()
        for name, where in (("R", r"\$\{PPTIME_RUN:-\$PAPERPLANE_ROOT/run/pptime\}"), ("LOG", r"\$RUN_DIR/time\.log"),
                            ("ERR", r"\$RUN_DIR/pptime\.err"), ("LOCK", r"\$R/lock"),
                            ("TIME_DIR", r"\$GAMES_MNT/PaperPlane/time"), ("AUTO_FILE", r"\$TIME_DIR/auto")):
            self.assertRegex(pptime, rf"(?m)^{name}={where}$", name)
        self.assertEqual(sorted(set(re.findall(r'(?m)^\s*.*\bput "([^"]+)"', pptime))),
                         ["$AUTO_FILE", "$R/last", "$R/ok_ms"])
        for path in self.scripts():
            wifi = os.path.basename(path).startswith("ppwifi")
            clock = os.path.basename(path) == "pptime"
            # The SSH server is ppssh's alone, as Wi-Fi's daemons are ppwifi's; Tailscale's TUN driver is ppts's.
            ssh = os.path.basename(path) == "ppssh"
            tun = os.path.basename(path) == "ppts"
            for line in self.code_lines(path):
                if tun:
                    line = line.replace('"$BUSYBOX" modprobe tun ', "")
                self.assertNotRegex(line, r"\b(sshd|modprobe)\b" if ssh else r"\b(dropbear|sshd|modprobe)\b", path)
                if not wifi:
                    self.assertNotRegex(line, r"\b(wpa_supplicant|wpa_cli|udhcpc)\b", path)

    def test_only_boot_ppbt_and_ppwifi_load_modules(self):
        users = [p for p in self.scripts()
                 if any(re.search(r"\binsmod\b", l) for l in self.code_lines(p))]
        # ppbt: Bluetooth's modules and the loopback sound card of Bluetooth audio.
        self.assertEqual(sorted(os.path.basename(p) for p in users), ["boot.sh", "ppbt", "ppwifi"])

    def test_every_write_target_is_on_tmpfs_sysfs_or_the_game_partition(self):
        # A read-only root makes any other write fail at run time, on the device only.
        allowed = re.compile(
            r"^\"?(\$RUN_DIR|\$\{?TTY|\$PAPERPLANE_REQUEST|\$REQUEST_FILE|\$FRONTEND_|\$EXEC_PATH|\$CPUFREQ"
            r"|\$devfreq|\$bl/|\$BOOT_MNT|\$RECORD_|\$BOOT_NO_FILE|\$LOGS_PATH|\$PROC/sys/kernel/printk|\$PAPERPLANE_ROOT/run|\$LOG_FIFO"
            r"|\$\{?BOOT_NO_FILE|&|/dev/|\$INPUT_FIFO|\$TTY|\$SDTUNE_STATUS|\$SDTUNE_DONE|\$PANEL_SWAP_STATUS|\$UBOOT_SLOT"
            r"|\$KMSG\"|\$UNBIND\"|\$FAILURE_FILE\"|/run/paperplane/failure$|\$LOG_NO_FILE)")
        # The boot's log number, on tmpfs (logger.sh).
        self.assertRegex(read_text(os.path.join(SYSTEM, "lib", "paperplane", "logger.sh")),
                         r"(?m)^LOG_NO_FILE=\$RUN_DIR/log_no$")
        # What failed, on tmpfs (common.sh; init spells the path out, as it sources nothing).
        with open(os.path.join(SYSTEM, "lib", "paperplane", "common.sh")) as fh:
            common = fh.read()
        self.assertRegex(common, r"(?m)^FAILURE_FILE=\$RUN_DIR/failure$")
        self.assertRegex(common, r"(?m)^PANEL_SWAP_STATUS=\$RUN_DIR/panel_swap$")
        with open(os.path.join(SYSTEM, "lib", "paperplane", "powercut.sh")) as fh:
            self.assertRegex(fh.read(), r"(?m)^UNBIND=\$SYS/bus/platform/drivers/\$DRIVER/unbind$")
        # reboottest's own names on GAMES (checked below to be there).
        reboot_allowed = re.compile(r'^"?(\$RT_TEST\.tmp"|\$RT_DONE\.tmp"|\$RT_STATE\.tmp"|\$RT_ATTEMPTS")')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "reboottest")) as fh:
            reboottest = fh.read()
        for name, where in (("RT_TEST", r"\$GAMES_MNT/PaperPlane/reboot-test\.txt"),
                            ("RT_DONE", r"\$GAMES_MNT/PaperPlane/reboot-test-done\.txt"),
                            ("RT_DIR", r"\$GAMES_MNT/PaperPlane/reboot-test"), ("RT_STATE", r"\$RT_DIR/state"),
                            ("RT_ATTEMPTS", r"\$RT_DIR/attempts\.txt")):
            self.assertRegex(reboottest, rf"(?m)^{name}={where}$", name)
        # soaktest's own names: its notes and markers on tmpfs, its two files in BOOT's logs/ (mounted by it under
        # the logger's lock), and the RTC's alarm in sysfs.
        soak_allowed = re.compile(r'^"?(\$SOAK_NOTES"|\$SOAK_STOP"|\$SOAK_ALARM"|\$SOAK_STATE\.tmp"|\$SOAK_LOG"|'
                                  r'\$RTC/wakealarm")')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "soaktest")) as fh:
            soaktest = fh.read()
        for name, where in (("SOAK_NOTES", r"\$RUN_DIR/soaktest\.log"), ("SOAK_STOP", r"\$RUN_DIR/soaktest\.stop"),
                            ("SOAK_ALARM", r"\$RUN_DIR/soaktest\.alarm"),
                            ("SOAK_STATE", r"\$BOOT_MNT/logs/soak-state\.txt"),
                            ("SOAK_LOG", r"\$BOOT_MNT/logs/soak-log\.txt"),
                            ("RTC", r"\$\{SOAKTEST_RTC:-\$SYS/class/rtc/rtc0\}")):
            self.assertRegex(soaktest, rf"(?m)^{name}={where}$", name)
        # btaudiolog's own names: the relay's tmpfs folder (its pid file there) and its log.
        bta_allowed = re.compile(r'^"?(\$AR/|\$LOG")')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "btaudiolog")) as fh:
            btaudiolog = fh.read()
        for name, where in (("AR", r"\$\{PPBT_AUDIO_RUN:-\$PAPERPLANE_ROOT/run/ppbt-audio\}"),
                            ("LOG", r"\$RUN_DIR/btaudio\.log")):
            self.assertRegex(btaudiolog, rf"(?m)^{name}={where}$", name)
        # slottest's own names: its notes on tmpfs, its two files in BOOT's logs/ (mounted by it under the logger's
        # lock).
        slot_allowed = re.compile(r'^"?(\$NOTES"|\$STATE\.tmp"|\$LOG")')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "slottest")) as fh:
            slottest = fh.read()
        for name, where in (("NOTES", r"\$RUN_DIR/slottest\.log"), ("STATE", r"\$BOOT_MNT/logs/slottest-state\.txt"),
                            ("LOG", r"\$BOOT_MNT/logs/slottest-log\.txt")):
            self.assertRegex(slottest, rf"(?m)^{name}={where}$", name)
        # sleeptest's own names, as slottest's, and the two sysfs files of a sleep: the RTC's wake alarm and the
        # power state.
        sleep_allowed = re.compile(r'^"?(\$NOTES"|\$STATE\.tmp"|\$LOG"|\$SYS/class/rtc/\$RTC/wakealarm"|'
                                   r'\$SYS/power/state")')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "sleeptest")) as fh:
            sleeptest = fh.read()
        for name, where in (("NOTES", r"\$RUN_DIR/sleeptest\.log"), ("STATE", r"\$BOOT_MNT/logs/sleeptest-state\.txt"),
                            ("LOG", r"\$BOOT_MNT/logs/sleeptest-log\.txt")):
            self.assertRegex(sleeptest, rf"(?m)^{name}={where}$", name)
        with open(os.path.join(SYSTEM, "lib", "paperplane", "common.sh")) as fh:
            self.assertRegex(fh.read(), r"(?m)^KMSG=\$DEV/kmsg$")
        with open(os.path.join(ROOT, "devices", "a10mini-v4", "hooks.sh")) as fh:
            self.assertNotIn("RK8XX_DBG=", fh.read(), "Linux 7.2: the V4's hooks write no RK817 debug file")
        # ppwifi's own names: its tmpfs folder and log (checked below to be on run/), the locks' pid (lock_dir "$1": its
        # lock or the chip lock, both in that folder), and on GAMES the network list's rewrite and the retired test file.
        # put() is given only those.
        wifi_allowed = re.compile(r'^"?(\$R/|\$LOCK/|\$1/pid"|\$LOG"|\$ERR"|\$out"|\$tmp"|\$TEST_DONE\.tmp"|\$1\.tmp\.|'
                                  r'\$f\.trim")')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "ppwifi")) as fh:
            ppwifi = fh.read()
        for name, where in (("R", r"\$\{PPWIFI_RUN:-\$PAPERPLANE_ROOT/run/ppwifi\}"), ("LOG", r"\$RUN_DIR/wifi\.log"),
                            ("ERR", r"\$RUN_DIR/ppwifi\.err"), ("LOCK", r"\$R/lock"), ("CHIP_LOCK", r"\$R/chip"),
                            ("GAMES_DIR", r"\$GAMES_MNT/PaperPlane/wifi"), ("CONF", r"\$GAMES_DIR/wpa_supplicant\.conf"),
                            ("TEST_DONE", r"\$GAMES_MNT/PaperPlane/wifi-test-done\.txt")):
            self.assertRegex(ppwifi, rf"(?m)^{name}={where}$", name)
        # ppbt's (on every root): its tmpfs folder, lock and log, the lock's pid
        # (take_lock "$1"), put()'s temporary names, on GAMES only the person's choice and the last audio device, each
        # through a temporary name, the kernel's GPIO files under $SYS, and the strings sh -c writes (sysfs and the
        # agent's FIFO, as $1 and $2).
        bt_allowed = re.compile(r'^"?(\$R/|\$AR/|\$LOG"|\$AUDIO_LOG"|\$ERR"|\$1/pid"|\$1\.tmp\.|\$CHOICE\.tmp"|'
                                r'\$LAST_AUDIO\.tmp"|\$SYS/class/gpio/|\$1"\'$|\$2"\'$)')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "ppbt")) as fh:
            ppbt = fh.read()
        for name, where in (("R", r"\$\{PPBT_RUN:-\$PAPERPLANE_ROOT/run/ppbt\}"), ("LOG", r"\$RUN_DIR/bt\.log"),
                            ("ERR", r"\$RUN_DIR/ppbt\.err"), ("GAMES_DIR", r"\$GAMES_MNT/PaperPlane/bluetooth"),
                            ("CHOICE", r"\$GAMES_DIR/enabled"), ("LAST_AUDIO", r"\$GAMES_DIR/last_audio"),
                            ("AR", r"\$\{PPBT_AUDIO_RUN:-\$PAPERPLANE_ROOT/run/ppbt-audio\}"),
                            ("AUDIO_LOG", r"\$RUN_DIR/bt-audio\.log")):
            self.assertRegex(ppbt, rf"(?m)^{name}={where}$", name)
        # pptime's: its tmpfs folder and log, and on GAMES only put()'s rewrite of
        # "Set time automatically" (put "$AUTO_FILE"). Checked below to be where they say.
        time_allowed = re.compile(r'^"?(\$LOCK/pid"|\$LOG"|\$ERR"|\$1\.tmp\.)')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "pptime")) as fh:
            pptime = fh.read()
        for name, where in (("R", r"\$\{PPTIME_RUN:-\$PAPERPLANE_ROOT/run/pptime\}"), ("LOG", r"\$RUN_DIR/time\.log"),
                            ("ERR", r"\$RUN_DIR/pptime\.err"), ("LOCK", r"\$R/lock"),
                            ("TIME_DIR", r"\$GAMES_MNT/PaperPlane/time"), ("AUTO_FILE", r"\$TIME_DIR/auto")):
            self.assertRegex(pptime, rf"(?m)^{name}={where}$", name)
        self.assertEqual(sorted(set(re.findall(r'(?m)^\s*.*\bput "([^"]+)"', pptime))),
                         ["$AUTO_FILE", "$R/last", "$R/ok_ms"])
        # ppxfer's: its tmpfs folder (the pid, password, address, summary) and log.
        xfer_allowed = re.compile(r'^"?(\$R/|\$LOG"|\$ERR"|\$1\.tmp\.)')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "ppxfer")) as fh:
            ppxfer = fh.read()
        for name, where in (("R", r"\$\{PPXFER_RUN:-\$PAPERPLANE_ROOT/run/ppxfer\}"), ("LOG", r"\$RUN_DIR/xfer\.log"),
                            ("ERR", r"\$RUN_DIR/ppxfer\.err")):
            self.assertRegex(ppxfer, rf"(?m)^{name}={where}$", name)
        self.assertNotIn("/sys/module", ppxfer)
        self.assertNotIn("GAMES_MNT/", ppxfer.replace("--root \"$GAMES_MNT\"", ""))
        # ppssh's: its tmpfs folder and log, and on GAMES only the saved switch and the
        # host key, both through a temporary name (put, cp then mv). Checked below to be where they say.
        ssh_allowed = re.compile(r'^"?(\$R/|\$LOG"|\$ERR"|\$1\.tmp\.)')
        with open(os.path.join(SYSTEM, "lib", "paperplane", "ppssh")) as fh:
            ppssh = fh.read()
        for name, where in (("R", r"\$\{PPSSH_RUN:-\$PAPERPLANE_ROOT/run/ppssh\}"), ("LOG", r"\$RUN_DIR/ssh\.log"),
                            ("ERR", r"\$RUN_DIR/ppssh\.err"), ("GAMES_DIR", r"\$GAMES_MNT/PaperPlane/ssh"),
                            ("HOME_DIR", r"\$\{PPSSH_HOME:-\$PAPERPLANE_ROOT/run/user/0\}")):
            self.assertRegex(ppssh, rf"(?m)^{name}={where}$", name)
        # The network services' (netapps.sh, ppnet, ppts, ppsync): their tmpfs folders and logs, a log line's file
        # (na_log, given only their logs), the spawned program's output (/dev/null or a log in its folder), the first
        # start's configuration made in Syncthing's folder; on GAMES only through a temporary name (na_put: the switch,
        # Tailscale's login link) or cp then mv (Syncthing's keys and configuration).
        net_allowed = re.compile(r'^"?(\$R/|\$LOG"|\$ERR"|\$1\.tmp\.|\$f"|\$out"|\$gen/|\$CLOCK"|\$PENDING/)')
        net_text = {n: read_text(os.path.join(SYSTEM, "lib", "paperplane", n))
                    for n in ("netapps.sh", "ppnet", "ppts", "ppsync")}
        for name, where in (("NET_RUN", r"\$\{PPNET_RUN:-\$PAPERPLANE_ROOT/run/ppnet\}"), ("CLOCK", r"\$NET_RUN/clock"),
                            ("PENDING", r"\$NET_RUN/pending")):
            self.assertRegex(net_text["netapps.sh"], rf"(?m)^{name}={where}$", name)
        for script, run, log in (("ppts", "PPTS_RUN:-\\$PAPERPLANE_ROOT/run/ppts", "tailscale"),
                                 ("ppsync", "PPSYNC_RUN:-\\$PAPERPLANE_ROOT/run/ppsync", "sync")):
            self.assertRegex(net_text[script], rf"(?m)^R=\$\{{{run}\}}$", script)
            self.assertRegex(net_text[script], rf"(?m)^LOG=\$RUN_DIR/{log}\.log$", script)
        self.assertRegex(net_text["ppsync"], r"(?m)^\s+gen=\$R/gen$")
        self.assertRegex(net_text["ppnet"], r"(?m)^LOG=\$RUN_DIR/netapps\.log$")
        for path in self.scripts():
            wifi = os.path.basename(path).startswith("ppwifi")
            clock = os.path.basename(path) == "pptime"
            xfer = os.path.basename(path) == "ppxfer"
            net = os.path.basename(path) in net_text
            ssh = os.path.basename(path) == "ppssh"
            bt = os.path.basename(path) == "ppbt"
            for line in self.code_lines(path):
                code = re.sub(r"'[^']*'", "''", line)
                code = re.sub(r'(?<!>)(?<!> )"(?:[^"\\]|\\.)*"', '""', code)
                for target in re.findall(r"(?<![0-9&<])>>?\s*(\"?[^\s;|&)]+)", code):
                    if target in ("&2", "&1", "&4", "/dev/null", "/dev/tty1"):
                        continue
                    if wifi and wifi_allowed.match(target):
                        continue
                    if clock and time_allowed.match(target):
                        continue
                    if xfer and xfer_allowed.match(target):
                        continue
                    if ssh and ssh_allowed.match(target):
                        continue
                    if bt and bt_allowed.match(target):
                        continue
                    if net and net_allowed.match(target):
                        continue
                    if os.path.basename(path) == "reboottest" and reboot_allowed.match(target):
                        continue
                    if os.path.basename(path) == "soaktest" and soak_allowed.match(target):
                        continue
                    if os.path.basename(path) == "slottest" and slot_allowed.match(target):
                        continue
                    if os.path.basename(path) == "sleeptest" and sleep_allowed.match(target):
                        continue
                    if os.path.basename(path) == "btaudiolog" and bta_allowed.match(target):
                        continue
                    # system/'s sequence.sh (the RG SP's test images; the V4 never runs it) writes only its state
                    # file in the folder the logger passes, under $BOOT_MNT
                    # (tests/integration/test_h700_image.py test_sequence_script_writes_only_in_its_folder).
                    if os.path.basename(path) == "sequence.sh" and target == '"$STATE.tmp"':
                        continue
                    # boot.sh's start-up stamps (a test boot only) write the kernel log, as init's do (/dev/kmsg),
                    # under the fixture's root.
                    if os.path.basename(path) == "boot.sh" and target == '"${PAPERPLANE_ROOT:-}/dev/kmsg"':
                        continue
                    # The record files (sourced by the RG SP's logger only): their run files, each
                    # defined under $RUN_DIR in the file itself.
                    name = target.strip('"$')
                    if os.path.basename(path) in ("startup-record.sh", "sleep-record.sh") and \
                            name in ("CLOCK_MARK_DONE", "POWER_FIRST", "SLEEP_FIRST", "STUB_RECORD"):
                        self.assertRegex(read_text(path), rf"(?m)^{name}=\$RUN_DIR/[a-z_.]+$", name)
                        continue
                    # boot-record.sh (the logger's record code) keeps the RG SP logger's run files for the loader,
                    # the sequence and the boot stages, each defined under $RUN_DIR.
                    m = re.match(r'^"\$(LOADER_STATUS|SEQUENCE_STATUS|SEQUENCE_DONE|BOOTSTAGE_STATUS|BOOTSTAGE_RECORDS)\b'
                                 r'(?:\.time)?"(?:"\$RUN_DIR/[a-z_.]+")?$', target)
                    if os.path.basename(path) == "boot-record.sh" and m:
                        self.assertRegex(read_text(path), rf"(?m)^{m.group(1)}=\$RUN_DIR/[a-z_.]+$", m.group(1))
                        continue
                    # ts_problems trims Tailscale's log on tmpfs.
                    if os.path.basename(path) == "boot-record.sh" and target in ('"$TS_LOG.tmp"', '"$TS_LOG"'):
                        self.assertRegex(read_text(path),
                                         r"(?m)^TS_LOG=\$\{PPTS_RUN:-\$PAPERPLANE_ROOT/run/ppts\}/tailscaled\.log$")
                        continue
                    # livelog.sh (pp_livelog=1 test images only): its scratch file on tmpfs and its log on GAMES.
                    if os.path.basename(path) == "livelog.sh" and target in ('"$TMP"', '"$FILE"'):
                        self.assertRegex(read_text(path), r"(?m)^TMP=\$RUN_DIR/livelog$")
                        self.assertRegex(read_text(path), r"(?m)^DIR=\$GAMES_MNT/PaperPlane/logs$")
                        continue
                    # log_number's counter, on GAMES (test_the_log_number_s_counter_is_only_games_logs).
                    if os.path.basename(path) == "logger.sh" and target == '"$1/boot_count.txt"':
                        continue
                    self.assertRegex(target, allowed, f"{path}: {line}")

    def test_the_log_number_s_counter_is_only_games_logs(self):
        lib = os.path.join(SYSTEM, "lib", "paperplane")
        code = "\n".join(l for n in ("logger.sh", "boot-record.sh")
                         for l in read_text(os.path.join(lib, n)).splitlines() if not l.lstrip().startswith("#"))
        calls = sorted(set(re.findall(r"\blog_number [^\n]*", code)))
        self.assertEqual(calls, ['log_number "$REC_DIR"'])
        self.assertIn('REC_DIR=$GAMES_DIR/PaperPlane/logs REC_PREFIX=system',
                      read_text(os.path.join(lib, "boot-record.sh")))


class RealBusyBox(unittest.TestCase):
    """The pinned aarch64 BusyBox in an arm64 container. No display, GPU or kernel behaviour
    is shown. This BusyBox's ash runs its own applets ahead of PATH, so PATH stand-ins for
    mount and umount are ignored: those run for real and fail unprivileged. Only "$BUSYBOX
    poweroff" stands in, because it has a path. So this checks process handling, and the
    order of unmounting is checked by class Shutdown under the macOS shells."""

    SCENARIO = r'''
set -u
BB=/x/bb
mkdir -p $BB /x/root/proc/bus/input /x/root/sys /x/root/dev /x/root/run /x/root/tmp /x/root/mnt/games \
    /x/lib /x/root/frontend/demo /x/stubs
cp /in/busybox $BB/busybox
for a in sh cat cp date dd dmesg head kill ls mkdir mkfifo mv od pidof ps rm rmdir setsid sleep \
    sync tail tr uname touch wc grep chmod cut sed; do ln -s busybox $BB/$a; done
for s in /in/lib/*; do sed "1s|.*|#!$BB/sh|" "$s" >/x/lib/${s##*/}; chmod +x /x/lib/${s##*/}; done
cat >/x/stubs/mount <<EOF
#!$BB/sh
echo "mount \$*" >>/x/log
EOF
cat >/x/stubs/umount <<EOF
#!$BB/sh
echo "umount \$*" >>/x/log
EOF
cat >/x/stubs/stty <<EOF
#!$BB/sh
exit 0
EOF
cat >/x/stubs/insmod <<EOF
#!$BB/sh
echo "insmod \$*" >>/x/log
EOF
cat >/x/stubs/fake-busybox <<EOF
#!$BB/sh
echo "busybox \$*" >>/x/log
EOF
cat >/x/lib/menu.sh <<EOF
#!$BB/sh
echo "menu started" >>/x/log
$BB/sleep 60
EOF
cat >/x/lib/inputd.sh <<EOF
#!$BB/sh
exit 0
EOF
chmod +x /x/stubs/* /x/lib/*
echo "5.00 1.00" >/x/root/proc/uptime
echo "/dev/root / ext4 ro 0 0" >/x/root/proc/mounts
: >/x/root/dev/tty1
: >/x/log
echo "b1" >/x/build-id
echo "/lib/modules/x.ko" >/x/modules
export PAPERPLANE_ROOT=/x/root PAPERPLANE_LIB=/x/lib PAPERPLANE_PATH=/x/stubs:$BB PAPERPLANE_BUSYBOX=/x/stubs/fake-busybox
export PAPERPLANE_BUILD_ID_FILE=/x/build-id PAPERPLANE_MODULES_LIST=/x/modules PAPERPLANE_RESTART_DELAY=0
export PAPERPLANE_FRONTENDS=/x/root/frontend PATH=/x/stubs:$BB
fresh() {
    rm -rf /x/root/run/* ; : >/x/log
}
# wait_for TEXT: until /x/log has TEXT; a 60 s hang guard. Its TIMEOUT sets dead: every later wait then returns at
# once, so a failing scenario ends within one guard.
dead=
wait_for() {
    [ -n "$dead" ] && return 1
    n=0
    while [ $n -lt 600 ]; do
        grep -q "$1" /x/log && return 0
        $BB/sleep 0.1
        n=$((n + 1))
    done
    echo "TIMEOUT $1"
    dead=1
    return 1
}

# 1. A frontend that fails and leaves a child behind: bounded restarts, then the menu.
cat >/x/root/frontend/demo/start.sh <<EOF
#!$BB/sh
echo "frontend ran \$\$" >>/x/log
$BB/sleep 777 &
exit 7
EOF
chmod +x /x/root/frontend/demo/start.sh
echo "root=/dev/mmcblk0p2 frontend=demo" >/x/root/proc/cmdline
fresh
$BB/sh /x/lib/boot.sh >/dev/null 2>&1 </dev/null &
BOOT=$!
wait_for "menu started"
echo "RUNS $(grep -c "frontend ran" /x/log)"
echo "STATUS $(cat /x/root/run/paperplane/frontend_status)"
echo "LEFTOVER $(ps | grep -c "[s]leep 777")"
kill -9 $BOOT 2>/dev/null
for p in $(ps | grep "sleep 60" | grep -v grep | while read -r a b; do echo $a; done); do kill -9 $p; done

# 2. A frontend still running when shutdown.sh is called, as from the kernel at low battery.
cat >/x/root/frontend/demo/start.sh <<EOF
#!$BB/sh
echo "frontend ran \$\$" >>/x/log
$BB/sleep 888 &
$BB/sleep 888
EOF
fresh
$BB/sh /x/lib/boot.sh >/dev/null 2>&1 </dev/null &
BOOT=$!
wait_for "frontend ran"
# Its two sleeps start after that line: until both are there (60 s at most).
n=0; while [ "$(ps | grep -c "[s]leep 888")" -lt 2 ] && [ $n -lt 600 ]; do $BB/sleep 0.1; n=$((n + 1)); done
echo "RUNNING $(ps | grep -c "[s]leep 888")"
PID=$(cat /x/root/run/paperplane/frontend.pid)
echo "SID_MATCHES $(cut -d" " -f6 /proc/$PID/stat) $PID"
echo "/dev/mmcblk0p3 /mnt/games vfat rw 0 0" >>/x/root/proc/mounts
PAPERPLANE_SHUTDOWN_WATCHDOG=30 $BB/sh /x/lib/shutdown.sh poweroff >/dev/null 2>&1 </dev/null
echo "AFTER_SHUTDOWN $(ps | grep -c "[s]leep 888")"
kill -9 $BOOT 2>/dev/null
sed "s/^/LOG /" /x/log
echo "GAMES $(cat /x/root/run/paperplane/games_unmount)"

# 3. The request route: poweroff written by the frontend goes through shutdown.sh.
cat >/x/root/frontend/demo/start.sh <<EOF
#!$BB/sh
printf "poweroff\\n" >"\$PAPERPLANE_REQUEST"
exit 0
EOF
echo "/dev/root / ext4 ro 0 0" >/x/root/proc/mounts
fresh
$BB/sh /x/lib/boot.sh >/dev/null 2>&1 </dev/null &
BOOT=$!
wait_for "busybox poweroff -f"
echo "REQUEST_DONE $(grep -c "busybox poweroff -f" /x/log)"
kill -9 $BOOT 2>/dev/null

# 4. "Back to demo" from the text menu: inputd and every reader it started (subshells with a
# child each, as read_device's dd) end with its session before the frontend starts again.
cat >/x/root/frontend/demo/start.sh <<EOF
#!$BB/sh
if [ -e /x/ran-once ]; then echo "frontend again" >>/x/log; $BB/sleep 60; exit 0; fi
: >/x/ran-once
printf "menu\\n" >"\$PAPERPLANE_REQUEST"
exit 0
EOF
cat >/x/lib/menu.sh <<EOF
#!$BB/sh
if [ -e /x/root/run/paperplane/frontend_back ]; then
    n=0
    while [ \$n -lt 600 ] && [ \$(ps | grep -c "[s]leep 999") -lt 3 ]; do $BB/sleep 0.1; n=\$((n + 1)); done
    echo "READERS_BEFORE \$(ps | grep -c "[s]leep 999")" >>/x/log
    echo "menu back" >>/x/log
    printf "frontend\\n" >/x/root/run/paperplane/menu_request
    exit 0
fi
echo "menu started" >>/x/log
$BB/sleep 60
EOF
cat >/x/lib/inputd.sh <<EOF
#!$BB/sh
echo "inputd \$\$ \$(cut -d" " -f6 /proc/\$\$/stat)" >>/x/log
( $BB/sleep 999 ) &
( while :; do $BB/sleep 999; done ) &
$BB/sleep 999
EOF
chmod +x /x/lib/menu.sh /x/lib/inputd.sh
fresh
rm -f /x/ran-once
$BB/sh /x/lib/boot.sh >/dev/null 2>&1 </dev/null &
BOOT=$!
wait_for "frontend again"
echo "BACK_READERS_LEFT $(ps | grep -c "[s]leep 999")"
echo "BACK_INPUTD $(grep "^inputd" /x/log)"
echo "BACK_MENU $(grep -c "menu back" /x/log)"
grep READERS_BEFORE /x/log
kill -9 $BOOT 2>/dev/null
'''

    CONSOLE_SCENARIO = r'''
BB=/x/bb
mkdir -p $BB /x/root/proc/sys/kernel
cp /in/busybox $BB/busybox
for a in sh cat sed rm; do ln -s busybox $BB/$a; done
export PATH=$BB
# The console step: a plain file stands in for the /proc one.
echo "4 4 1 7" >/x/root/proc/sys/kernel/printk
cat >/x/quiet.sh <<EOF
PROC=/x/root/proc
EOF
sed -n "/^quiet_kernel_console() {/,/^}/p" /in/boot.sh >>/x/quiet.sh
echo quiet_kernel_console >>/x/quiet.sh
$BB/sh /x/quiet.sh
echo "PRINTK $(cat /x/root/proc/sys/kernel/printk)"
rm /x/root/proc/sys/kernel/printk
$BB/sh /x/quiet.sh
echo "NO_PRINTK_RC_ENDS_SCRIPT_OK $?"
'''

    # logger.sh save_sdtune with this BusyBox's od, cp, mv and sync FILE. The sysfs links
    # are made as on the device: block device, card, host class device, platform device.
    SDTUNE_SCENARIO = r'''
BB=/x/bb
mkdir -p $BB
cp /in/busybox $BB/busybox
for a in sh cat cp mkdir mv od rm sync ln printf sed ls; do ln -s busybox $BB/$a; done
export PATH=$BB
R=/x/root
H=$R/sys/devices/platform/ff370000.dwmmc
mkdir -p $H/mmc_host/mmc0/mmc0:0001 $R/sys/block/mmcblk0 $R/run/paperplane $R/run/paperplane-boot
ln -s ../.. $H/mmc_host/mmc0/device
ln -s ../../devices/platform/ff370000.dwmmc/mmc_host/mmc0/mmc0:0001 $R/sys/block/mmcblk0/device
cp /in/record $H/pp_sdtune
{
    echo "SYS=$R/sys RUN_DIR=$R/run/paperplane BOOT_MNT=$R/run/paperplane-boot BOOT_DEV=$R/dev/mmcblk0p1"
    # BOOT as write_record leaves it on a test boot (read-write), so boot_writable mounts nothing here: this
    # BusyBox's own mount applet cannot run in the container.
    echo "BOOT_MODE=rw"
    sed -n "/^SDTUNE_NAME=/,/^SDTUNE_NEW=/p" /in/logger.sh
    sed -n "/^save_sdtune() {/,/^}/p;/^boot_writable() {/,/^}/p" /in/logger.sh
    echo 'save_sdtune; echo "RC $?"'
} >/x/t.sh
sh /x/t.sh
echo "STATUS $(cat $R/run/paperplane/sdtune)"
echo "FILE $(od -An -tx1 -v $R/run/paperplane-boot/sdtune.bin)"
echo "TMP $(ls $R/run/paperplane-boot)"
rm $R/run/paperplane/sdtune.done
sh /x/t.sh
echo "STATUS2 $(cat $R/run/paperplane/sdtune)"
'''

    # The logger's read_uboot_slot (boot-record.sh) with this BusyBox's dd and od, on a sparse disk file.
    UBOOT_SLOT_SCENARIO = r'''
BB=/x/bb
mkdir -p $BB
cp /in/busybox $BB/busybox
for a in sh cat dd od printf sed mkdir; do ln -s busybox $BB/$a; done
export PATH=$BB
R=/x/root
mkdir -p $R/run/paperplane $R/dev
dd if=/in/uboot.img of=$R/dev/mmcblk0 bs=512 seek=16384 count=1 2>/dev/null
{
    echo "RUN_DIR=$R/run/paperplane BOOT_DEV=$R/dev/mmcblk0p1"
    # The V4's facts (devices/a10mini-v4/device.json) and common.sh's is_uint, as device_facts and
    # common.sh give them to the logger.
    echo "PP_LOADER_KIND=rk_slot_crc PP_LOADER_SLOT_SECTOR=16384"
    sed -n "/^is_uint() {/,/^}/p" /in/common.sh
    sed -n "/^UBOOT_SLOT_SECTOR=/,/^UBOOT_SLOT=/p" /in/boot-record.sh
    sed -n "/^read_uboot_slot() {/,/^}/p" /in/boot-record.sh
    echo 'read_uboot_slot; echo "RC $?"'
} >/x/t.sh
sh /x/t.sh
echo "SLOT $(cat $R/run/paperplane/uboot_slot)"
'''

    # The logger's rotation and numbering (boot-record.sh) under this BusyBox's ash, over five boots on a card with
    # 300 records, a damaged counter on some; then the time for 1000 records (host CPU, not the
    # device's).
    ROTATION_SCENARIO = r'''
BB=/x/bb
mkdir -p $BB
cp /in/busybox $BB/busybox
for a in sh cat rm mkdir printf sed ls ln tr grep; do ln -s busybox $BB/$a; done
export PATH=$BB
R=/x/root
mkdir -p $R/run/paperplane $R/run/paperplane-boot/logs $R/proc
L=$R/run/paperplane-boot/logs
{
    echo "PAPERPLANE_ROOT=$R LIB=/in PAPERPLANE_PATH=$BB"
    echo '. /in/common.sh'
    sed -n "/^ROTATE_KEEP=/,/^ROTATE_MAX_BOOTS=/p" /in/boot-record.sh
    echo 'BOOT_NO_FILE=$RUN_DIR/boot_no'
    sed -n "/^allocate_boot_no() {/,/^}/p;/^record_no() {/,/^}/p;/^rotate_logs() {/,/^}/p" /in/boot-record.sh
    # As write_files: BOOT's folder and figures, the number, this boot's record, then the rotation.
    echo 'REC_DIR=$BOOT_MNT/logs REC_PREFIX=boot REC_KEEP=$ROTATE_KEEP ROTATE_NAME=log_rotation'
    echo 'allocate_boot_no; : >"$BOOT_MNT/logs/$BOOT_NAME.txt"; rotate_logs; echo "BOOT $BOOT_NO $(cat $RUN_DIR/log_rotation)"'
} >/x/t.sh
echo "1.00 1.00" >$R/proc/uptime
i=1; while [ $i -le 300 ]; do n=$(printf %05d $i); : >$L/boot-$n.txt; : >$L/boot-$n.csv; i=$((i+1)); done
echo 300 >$L/boot_count.txt
: >$L/boot-00001.tmp; : >$L/notes.txt
for c in garbage "" 7 keep 0; do
    rm -f $R/run/paperplane/boot_no $R/run/paperplane/log_rotation
    : >$R/run/paperplane/t_settled
    [ "$c" = keep ] || printf '%s\n' "$c" >$L/boot_count.txt
    sh /x/t.sh
done
echo "OTHERS $(ls $L | grep -v '^boot-[0-9]*\.txt$' | grep -v '^boot-[0-9]*\.csv$' | tr '\n' ' ')"
echo "COUNT $(ls $L | grep -c '^boot-[0-9]*\.txt$')"
# 1000 records, one rotation of 50 boots, timed with the kernel's clock.
rm -f $L/*
i=1; while [ $i -le 1000 ]; do n=$(printf %05d $i); : >$L/boot-$n.txt; : >$L/boot-$n.csv; i=$((i+1)); done
rm -f $R/run/paperplane/boot_no $R/run/paperplane/log_rotation
ln -sf /proc/uptime $R/proc/uptime
sh /x/t.sh
'''

    # common.sh's record_on, failure_mark and the logger's record_why_line (boot-record.sh) under this BusyBox's ash,
    # with no PATH (no fork) for the line itself.
    RECORD_WHY_SCENARIO = r'''
BB=/x/bb
mkdir -p $BB
cp /in/busybox $BB/busybox
for a in sh mkdir sed; do ln -s busybox $BB/$a; done
export PATH=$BB
R=/x/root
mkdir -p $R/run/paperplane $R/proc
{
    echo "PAPERPLANE_ROOT=$R PAPERPLANE_PATH=$BB"
    echo '. /in/common.sh'
    sed -n "/^record_why_line() {/,/^}/p" /in/boot-record.sh
    echo 'for c in "root=/x" "root=/x pp_testlog=1"; do'
    echo '    echo "$c" >$PROC/cmdline; TESTLOG_STATE='
    echo '    rm -f $FAILURE_FILE; record_on && echo "ON $c" || echo "OFF $c"; (PATH=/none; record_why_line)'
    echo '    failure_mark fatal; failure_mark menu-exit; failure_mark fatal'
    echo '    record_on && echo "ON $c" || echo "OFF $c"; (PATH=/none; record_why_line)'
    echo 'done'
} >/x/t.sh
sh /x/t.sh
'''

    def test_record_why_under_busybox_ash(self):
        result = self.run_in_container(self.RECORD_WHY_SCENARIO, {
            name: os.path.join(SYSTEM, "lib", "paperplane", name) for name in ("common.sh", "boot-record.sh")})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OFF root=/x\nrecord_why=none\nON root=/x\nrecord_why=failure (fatal,menu-exit)\n"
                                        "ON root=/x pp_testlog=1\nrecord_why=testlog\nON root=/x pp_testlog=1\n"
                                        "record_why=testlog, failure (fatal,menu-exit)\n")

    def test_rotation_under_busybox_ash(self):
        result = self.run_in_container(self.ROTATION_SCENARIO, {
            name: os.path.join(SYSTEM, "lib", "paperplane", name) for name in ("common.sh", "boot-record.sh")})
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        boots = re.findall(r"^BOOT (\d+) removed=(\d+) files of (\d+) boots, kept (\d+) boots, keep=100 ms=(\d+)$", out, re.M)
        self.assertEqual([b[0] for b in boots], ["301", "302", "303", "304", "305", "1001"], out)
        self.assertEqual([b[2] for b in boots], ["50", "50", "50", "50", "5", "50"], out)
        self.assertEqual([b[1] for b in boots[:5]], ["100", "100", "100", "100", "10"])
        self.assertIn("OTHERS boot-00001.tmp boot_count.txt notes.txt \n", out, "other files stay")
        self.assertIn("COUNT 100\n", out)
        print(f"\n  [host arm64 ash] rotation of 50 boots among 1000: {boots[-1][4]} ms", file=sys.stderr)

    def test_u_boot_slot_read_under_busybox(self):
        result = self.run_in_container(self.UBOOT_SLOT_SCENARIO, {
            "boot-record.sh": os.path.join(SYSTEM, "lib", "paperplane", "boot-record.sh"),
            "common.sh": os.path.join(SYSTEM, "lib", "paperplane", "common.sh"),
            "uboot.img": uboot_slot()})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RC 0", result.stdout)
        self.assertIn("SLOT u_boot_slot=crc32:1f323b66\n", result.stdout)

    def test_sdtune_save_under_busybox(self):
        # Its own file per run: two runs at once must not remove each other's.
        fd, record = tempfile.mkstemp(prefix="sdtune-record-", suffix=".bin")
        with os.fdopen(fd, "wb") as fh:
            fh.write(Logger.SDTUNE_RECORD)
        self.addCleanup(os.unlink, record)
        result = self.run_in_container(self.SDTUNE_SCENARIO, {
            "logger.sh": os.path.join(SYSTEM, "lib", "paperplane", "logger.sh"), "record": record})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RC 0", result.stdout)
        self.assertIn("STATUS saved", result.stdout)
        self.assertIn("FILE " + " ".join(f"{b:02x}" for b in Logger.SDTUNE_RECORD[:16]), " ".join(result.stdout.split()))
        self.assertIn("TMP sdtune.bin\n", result.stdout)
        self.assertIn("STATUS2 unchanged", result.stdout)

    def run_in_container(self, scenario, copy, docker_args=()):
        if shutil.which("docker") is None:
            self.skipTest("no docker")
        if subprocess.run(["docker", "image", "inspect", "debian:trixie-slim"],
                          capture_output=True).returncode != 0:
            self.skipTest("no local debian:trixie-slim image, and nothing is pulled here")
        spec = importlib.util.spec_from_file_location("bdi", os.path.join(ROOT, "image", "boot", "rockchip.py"))
        builder = importlib.util.module_from_spec(spec)
        sys.modules["bdi"] = builder
        spec.loader.exec_module(builder)
        pin = locks.read(ROOT, "chips/rk3326/chip.json")["busybox"]
        common = sys.modules["image.common"]
        blob = common.extract_deb_member(common.busybox_deb(ROOT, pin), pin["deb_member"])
        scratch = tempfile.mkdtemp(prefix="a10bb-")
        self.addCleanup(shutil.rmtree, scratch, True)
        with open(os.path.join(scratch, "busybox"), "wb") as fh:
            fh.write(blob)
        os.chmod(os.path.join(scratch, "busybox"), 0o755)
        with open(os.path.join(scratch, "scenario.sh"), "w") as fh:
            fh.write(scenario)
        for name, source in copy.items():
            shutil.copyfile(source, os.path.join(scratch, name))
        return self.run_scenario_file(scratch, docker_args)

    def run_scenario_file(self, scratch, docker_args=()):
        """SCRATCH/scenario.sh under /bin/sh, SCRATCH seen as /in. The container ends with this process (lifeline)
        and is stopped once the scenario ends or runs past its 120 s; the scenario runs in it through docker exec.
        A job the scenario leaves running has its own stdio: docker exec waits up to 2 s for the scenario's output
        to close."""
        container = f"a10cfw-bbtest-{os.getpid()}-{self.id().split('.')[-1]}"
        life = lifeline.start(["--init", "--name", container, "--pull=never", "--platform", "linux/arm64",
                               "--tmpfs", "/x:rw,exec,size=64m", "--network", "none", *docker_args,
                               "-v", f"{scratch}:/in:ro", "debian:trixie-slim"], "/bin/sh")
        try:
            return subprocess.run(["docker", "exec", container, "/bin/sh", "/in/scenario.sh"],
                                  capture_output=True, text=True, timeout=120)
        finally:
            lifeline.stop(life, container)

    GAME_SCENARIO = r'''
set -e
BB=/x/busybox
cp /in/busybox $BB
sed -n '/^game_in_group() {/,/^}/p' /in/shutdown.sh >/x/fn.sh
cp /bin/sleep /x/retroarch
cp /bin/sleep /x/pp-menu
setsid /x/retroarch 60 </dev/null >/dev/null 2>&1 &
setsid /x/pp-menu 60 </dev/null >/dev/null 2>&1 &
# Until both run under their own names (setsid has made their sessions by then); a 60 s hang guard.
n=0
while { [ -z "$(pidof retroarch)" ] || [ -z "$(pidof pp-menu)" ]; } && [ $n -lt 1200 ]; do sleep 0.05; n=$((n + 1)); done
RA=$(pidof retroarch)
MENU=$(pidof pp-menu)
cat >/x/t.sh <<EOF
PROC=/proc
GAME_COMMS=retroarch
. /x/fn.sh
if game_in_group "\$1"; then echo yes; else echo no; fi
EOF
echo "RA $($BB sh /x/t.sh $RA)"
echo "MENU $($BB sh /x/t.sh $MENU)"
echo "NONE $($BB sh /x/t.sh 999999)"
'''

    # The SD power cut's shell parts under ash: sdcut.sh on good and bad files, opt_has, and
    # powercut.sh on a fake sysfs with BusyBox's own sleep (reboot is a stand-in: no reboot here).
    POWERCUT_SCENARIO = r'''
set -e
BB=/x/busybox
cp /in/busybox $BB
R=/x/root
mkdir -p $R/etc $R/sys/bus/platform/drivers/dwmmc_rockchip/ff370000.dwmmc $R/sys/class/regulator/regulator.8 $R/run
: >$R/sys/bus/platform/drivers/dwmmc_rockchip/unbind
printf 'vcc_sd\n' >$R/sys/class/regulator/regulator.8/name
printf 'enabled\n' >$R/sys/class/regulator/regulator.8/state
cat >/x/conf.sh <<'EOF'
PAPERPLANE_ROOT=/x/root
. /in/common.sh
. /in/sdcut.sh
if sdcut_conf; then echo "OK $SDCUT_HOST $SDCUT_DRIVER $SDCUT_MS [$SDCUT_REGULATOR]"; else echo "NO [$SDCUT_BAD]"; fi
EOF
printf '# c\nhost=ff370000.dwmmc\ndriver=dwmmc_rockchip\nms=300' >$R/etc/paperplane-sd-powercut
echo "CONF1 $($BB sh /x/conf.sh)"
printf 'host=ff370000.dwmmc\ndriver=dwmmc_rockchip\nms=300\nregulator=vcc_sd\n' >$R/etc/paperplane-sd-powercut
echo "CONF4 $($BB sh /x/conf.sh)"
printf 'host=ff370000.dwmmc\ndriver=dwmmc_rockchip\nms=300\nregulator=../x\n' >$R/etc/paperplane-sd-powercut
echo "CONF5 $($BB sh /x/conf.sh)"
printf 'host=ff370000.dwmmc\ndriver=dwmmc_rockchip\nms=0300\n' >$R/etc/paperplane-sd-powercut
echo "CONF2 $($BB sh /x/conf.sh)"
rm $R/etc/paperplane-sd-powercut
echo "CONF3 $($BB sh /x/conf.sh)"
sed -n '/^opt_has() {/,/^}/p' /in/shutdown.sh >/x/opt.sh
cat >>/x/opt.sh <<'EOF'
for t in "rw,errors=remount-ro ro" "ro,relatime ro" "rw,dirsync sync"; do
    set -- $t; if opt_has "$1" "$2"; then echo "OPT $1 $2 yes"; else echo "OPT $1 $2 no"; fi
done
EOF
$BB sh /x/opt.sh
printf '#!/x/busybox sh\ncase $1 in reboot) echo "REBOOT $*" >>/x/log; exit 0 ;; esac\nexec /x/busybox "$@"\n' >/x/bbwrap
chmod 755 /x/bbwrap
: >$R/kmsg
$BB sh /in/powercut.sh /x/bbwrap 300 $R/sys $R/kmsg $R/run ff370000.dwmmc dwmmc_rockchip vcc_sd
echo "UNBIND $(cat $R/sys/bus/platform/drivers/dwmmc_rockchip/unbind)"
cat $R/kmsg | sed 's/^/KMSG /'
cat /x/log
'''

    def test_power_cut_parts_under_busybox_ash(self):
        result = self.run_in_container(self.POWERCUT_SCENARIO, {
            name: os.path.join(SYSTEM, "lib", "paperplane", name)
            for name in ("common.sh", "sdcut.sh", "shutdown.sh", "powercut.sh")})
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("CONF1 OK ff370000.dwmmc dwmmc_rockchip 300 []\n", out, "a last line without a newline counts")
        self.assertIn("CONF4 OK ff370000.dwmmc dwmmc_rockchip 300 [vcc_sd]\n", out)
        self.assertIn("CONF5 OK ff370000.dwmmc dwmmc_rockchip 300 []\n", out, "a bad name is not used; the cut goes on")
        self.assertIn("CONF2 NO [bad ms '0300']\n", out)
        self.assertIn("CONF3 NO []\n", out)
        self.assertIn("OPT rw,errors=remount-ro ro no\nOPT ro,relatime ro yes\nOPT rw,dirsync sync no\n", out)
        self.assertIn("UNBIND ff370000.dwmmc\n", out)
        self.assertIn("KMSG pp_powercut: before unbind ms=300 vcc_sd state=enabled microvolts=? users=?\n", out)
        self.assertRegex(out, r"KMSG pp_powercut: unbind rc=0 waited_ms=\d+ vcc_sd state=enabled")
        self.assertIn("KMSG pp_powercut: after ms=300 vcc_sd state=enabled microvolts=? users=?; reboot -f now\n", out)
        self.assertTrue(out.endswith("REBOOT reboot -f\n"), out)

    # reboottest's console_to_pstore against real sysctl files. A sysctl file answers only a read at offset 0 (kernel/
    # sysctl.c, do_proc_dointvec: later reads get end of file); ash's read builtin reads one byte at a time
    # (shell_common.c shell_builtin_read). 1: the kernel's own printk file, read only. 2: the function, with
    # PROC/sys/kernel/printk a link to tcp_rmem in this container's own network namespace (a fresh proc mount):
    # three ints, the same handler family (proc_dointvec_minmax), so a write changes nothing outside the container.
    SYSCTL_SCENARIO = r"""
set -u
BB=/x/busybox
cp /in/busybox $BB
R=/x/root
mkdir -p $R/proc/sys/kernel $R/run/paperplane /x/p
echo "5.00 1.00" >$R/proc/uptime
$BB sh -c 'read -r a b rest </proc/sys/kernel/printk; echo "READ rc=$? [$a] [$b]"'
set -- $($BB cat /proc/sys/kernel/printk); echo "CAT $#"
mount -t proc proc /x/p || echo "NO_PROC_MOUNT"
ln -s /x/p/sys/net/ipv4/tcp_rmem $R/proc/sys/kernel/printk
set -- $($BB cat $R/proc/sys/kernel/printk); echo "BEFORE $*"
sed -n '/^rt_log() {/,/^}/p;/^console_to_pstore() {/,/^}/p' /in/reboottest >/x/fn.sh
cat >/x/t.sh <<'EOF'
PAPERPLANE_ROOT=/x/root
. /in/common.sh
. /x/fn.sh
console_to_pstore
EOF
$BB sh /x/t.sh
set -- $($BB cat $R/proc/sys/kernel/printk); echo "AFTER $*"
sed 's/^/LOG /' $R/run/paperplane/reboot_test 2>/dev/null
exit 0
"""

    def test_the_console_level_is_read_whole_from_a_sysctl_file_under_busybox_ash(self):
        """Busybox ash's read builtin gets "1" and end of file from the printk sysctl file, so console_to_pstore reads it
        with cat, writes, reads it back and logs both."""
        result = self.run_in_container(self.SYSCTL_SCENARIO, {
            "common.sh": os.path.join(SYSTEM, "lib", "paperplane", "common.sh"),
            "reboottest": os.path.join(SYSTEM, "lib", "paperplane", "reboottest")},
            docker_args=("--cap-add", "SYS_ADMIN", "--cap-add", "NET_ADMIN",
                         "--security-opt", "apparmor=unconfined"))  # AppArmor's Docker profile refuses mount
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertRegex(out, r"(?m)^READ rc=1 \[\d\] \[\]$", "the read builtin sees one character of a sysctl file")
        self.assertIn("CAT 4\n", out, "cat sees the whole line")
        self.assertNotIn("NO_PROC_MOUNT", out, result.stderr)
        before = re.search(r"(?m)^BEFORE (.*)$", out).group(1).split()
        after = re.search(r"(?m)^AFTER (.*)$", out).group(1).split()
        self.assertEqual(len(before), 3, out)
        self.assertLessEqual(int(before[0]), int(before[1]))
        expect = [str(int(before[1]) + 1)] + before[1:]
        self.assertEqual(after, expect, out)
        self.assertRegex(out, rf"(?m)^LOG 5\.00 console level for pstore: {' '.join(before)} -> {' '.join(expect)}$")

    def test_game_check_under_busybox_ash(self):
        result = self.run_in_container(self.GAME_SCENARIO, {
            "shutdown.sh": os.path.join(SYSTEM, "lib", "paperplane", "shutdown.sh")})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RA yes\n", result.stdout)
        self.assertIn("MENU no\n", result.stdout)
        self.assertIn("NONE no\n", result.stdout)

    def test_mask_net_under_busybox_sed(self):
        """mask_net with the pinned BusyBox's sed (the device's): MASK_CASES as with the host's (Logger)."""
        fn = os.path.join(tempfile.mkdtemp(prefix="a10mask-"), "mask.sh")
        self.addCleanup(shutil.rmtree, os.path.dirname(fn), True)
        with open(fn, "w") as fh:
            fh.write(mask_net_function())
        inp = fn[:-len("mask.sh")] + "in.txt"
        with open(inp, "w") as fh:
            fh.write("".join(i + "\n" for i, _ in MASK_CASES))
        result = self.run_in_container("cp /in/busybox /x/busybox; . /in/mask.sh; BUSYBOX=/x/busybox; mask_net </in/in.txt\n",
                                       {"mask.sh": fn, "in.txt": inp})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [o for _, o in MASK_CASES])

    def test_mask_sync_under_busybox_sed(self):
        """mask_sync with the pinned BusyBox's sed (the device's): SYNC_CASES as with the host's (Logger)."""
        fn = os.path.join(tempfile.mkdtemp(prefix="a10mask-"), "mask.sh")
        self.addCleanup(shutil.rmtree, os.path.dirname(fn), True)
        with open(fn, "w") as fh:
            fh.write(shell_function("mask_sync"))
        inp = fn[:-len("mask.sh")] + "in.txt"
        with open(inp, "w") as fh:
            fh.write("".join(i + "\n" for i, _ in SYNC_CASES))
        result = self.run_in_container(
            "cp /in/busybox /x/busybox; . /in/mask.sh; BUSYBOX=/x/busybox; mask_sync </in/in.txt\n",
            {"mask.sh": fn, "in.txt": inp})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [o for _, o in SYNC_CASES])

    def test_mask_ts_under_busybox_sed(self):
        """With the pinned BusyBox's sed, as on the device."""
        fn = os.path.join(tempfile.mkdtemp(prefix="a10mask-"), "mask.sh")
        self.addCleanup(shutil.rmtree, os.path.dirname(fn), True)
        with open(fn, "w") as fh:
            fh.write(shell_function("mask_ts"))
        inp = fn[:-len("mask.sh")] + "in.txt"
        with open(inp, "w") as fh:
            fh.write("".join(i + "\n" for i, _ in TS_CASES))
        result = self.run_in_container(
            "cp /in/busybox /x/busybox; . /in/mask.sh; BUSYBOX=/x/busybox; mask_ts </in/in.txt\n",
            {"mask.sh": fn, "in.txt": inp})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [o for _, o in TS_CASES])

    def test_console_step_under_busybox_ash(self):
        result = self.run_in_container(self.CONSOLE_SCENARIO, {
            "boot.sh": os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PRINTK 1 4 1 7", result.stdout)

    def test_supervisor_under_busybox_ash(self):
        if shutil.which("docker") is None:
            self.skipTest("no docker")
        if subprocess.run(["docker", "image", "inspect", "debian:trixie-slim"],
                          capture_output=True).returncode != 0:
            self.skipTest("no local debian:trixie-slim image, and nothing is pulled here")
        spec = importlib.util.spec_from_file_location("bdi", os.path.join(ROOT, "image", "boot", "rockchip.py"))
        builder = importlib.util.module_from_spec(spec)
        sys.modules["bdi"] = builder
        spec.loader.exec_module(builder)
        pin = locks.read(ROOT, "chips/rk3326/chip.json")["busybox"]
        common = sys.modules["image.common"]
        blob = common.extract_deb_member(common.busybox_deb(ROOT, pin), pin["deb_member"])
        scratch = tempfile.mkdtemp(prefix="a10bb-")
        self.addCleanup(shutil.rmtree, scratch, True)
        with open(os.path.join(scratch, "busybox"), "wb") as fh:
            fh.write(blob)
        os.chmod(os.path.join(scratch, "busybox"), 0o755)
        with open(os.path.join(scratch, "scenario.sh"), "w") as fh:
            fh.write(self.SCENARIO)
        shutil.copytree(os.path.join(SYSTEM, "lib", "paperplane"), os.path.join(scratch, "lib"),
                        ignore=shutil.ignore_patterns(".DS_Store"))
        result = self.run_scenario_file(scratch)
        out = result.stdout
        if "TIMEOUT" in out or result.returncode:
            self.fail(out + result.stderr)
        self.assertIn("RUNS 3", out)
        self.assertIn("failed 3 times", out)
        self.assertIn("LEFTOVER 0", out, "the process group kill must take the frontend's children")
        self.assertIn("RUNNING 2", out)
        sid, pid = re.search(r"SID_MATCHES (\d+) (\d+)", out).groups()
        self.assertEqual(sid, pid, "setsid must not fork, or the pid file would not name the group")
        self.assertIn("AFTER_SHUTDOWN 0", out)
        lines = re.findall(r"LOG (.*)", out)
        self.assertEqual(sum(l.startswith("frontend ran") for l in lines), 1,
                         "shutdown stopped it, so the supervisor must not start it again")
        self.assertIn("busybox poweroff -f", lines)
        self.assertRegex(out, r"GAMES busy, remount,ro rc=\d+, lazy unmount rc=\d+", "umount has no privilege in the container")
        self.assertIn("REQUEST_DONE 1", out)
        # Back to the frontend: inputd was its own session, and nothing of it is left.
        self.assertIn("BACK_MENU 1", out)
        self.assertIn("READERS_BEFORE 3", out)
        self.assertIn("BACK_READERS_LEFT 0", out)
        ipid, isid = re.search(r"BACK_INPUTD inputd (\d+) (\d+)", out).groups()
        self.assertEqual(ipid, isid, "inputd must lead its own session for the group kill")



def warm(fx, *more):
    """Runs each stand-in in the fixture's stubs (and the paths in more) once, all at once, with nothing to act on, so
    that the timed run never pays macOS's check of a newly written program at its first start (0.1 s to over 1 s
    each, exec_cache.py): a few of those in a row took 1.5 s on a quiet host. Each is ended after 3 s at most (some
    sleep). os.path.join keeps an absolute path in more as it is."""
    env = {"PATH": "/usr/bin:/bin", "PAPERPLANE_TEST_LOG": "/dev/null", "PAPERPLANE_ROOT": os.path.join(fx.dir, "warm")}
    procs = [subprocess.Popen([os.path.join(fx.stubs, n)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, start_new_session=True)
             for n in sorted(os.listdir(fx.stubs)) + list(more)]
    for p in procs:
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()


class ShutdownWorstCase(unittest.TestCase):
    """The power-off's worst case: shutdown.sh with every step before GAMES's unmount at its limit
    (a game that ignores SIGTERM: 5 s and the KILL; the file transfer's 1.25 s and SSH's 1.1 s stops), and the radios'
    stops taking their whole budget and their slack (RADIO_SLACK). GAMES's unmount must start by GAMES_BY_MS, 11 s
    after the watchdog's start, well before the watchdog at 15 s; then the power-off itself. A plain boot (no record:
    no capture before the watchdog starts), so the request's uptime is the watchdog's start. The fixture's uptime runs
    on the host's clock (ServicesTimer.clock); each stand-in logs the uptime it ran at. A timing job (alone, in
    test_diag_shell_timer): the watchdog is the device's limit. ppbt's and ppwifi's own bounds: test_ppbt's and
    test_wifi's worst cases."""

    fixture = Shutdown.fixture
    session = Shutdown.session
    stat = Shutdown.stat
    READY = Shutdown.READY
    LOG = Shutdown.LOG
    STUBBORN = Shutdown.STUBBORN
    LEAD = ServicesTimer.LEAD

    def clock(self, start):
        ServicesTimer.running_clock(self, start)

    def test_games_unmounts_before_the_watchdog_with_every_step_at_its_limit(self):
        fx = self.fx = self.fixture()
        fx.write("proc/cmdline", "root=/dev/mmcblk0p2 rootwait ro init=/init\n")
        fx.write("proc/mounts", "/dev/root / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n")
        for sub in ("etc/ppwifi", "etc/ppbt", "run/ppbt", "run/ppxfer", "run/ppssh", "mnt/games"):
            os.makedirs(os.path.join(fx.root, sub), exist_ok=True)
        fx.write("etc/ppwifi/device.conf", "PPWIFI_IFACE=wlan0\n")
        fx.write("etc/ppbt/device.conf", "PPBT_CHIP=x\n")
        fx.write("run/ppxfer/pid", "1\n")
        fx.write("run/ppssh/pid", "1\n")
        up = 'u=; read -r u _ <"$PAPERPLANE_ROOT/proc/uptime"'
        fx.stub_script("ppxfer", f'{up}; echo "ppxfer $* at=$u" >>"$PAPERPLANE_TEST_LOG"; sleep 1.25')
        fx.stub_script("ppssh", f'{up}; echo "ppssh $* at=$u" >>"$PAPERPLANE_TEST_LOG"; sleep 1.1')
        for name, var in (("ppbt", "PPBT_SHUTDOWN_BUDGET"), ("ppwifi", "PPWIFI_SHUTDOWN_BUDGET")):
            fx.stub_script(name, f'{up}; b=${var}; echo "{name} $* budget=$b at=$u" >>"$PAPERPLANE_TEST_LOG"\n'
                                 'sleep "$(( b / 10 )).$(( b % 10 ))"; sleep 0.5\n'
                                 f'{up}; echo "{name} end at=$u" >>"$PAPERPLANE_TEST_LOG"; exit 1')
        fx.write_exec(os.path.join(fx.stubs, "umount"), f"#!{DASH}\n{up}\n"
                      'echo "umount $* at=$u" >>"$PAPERPLANE_TEST_LOG"\n')
        # Every sleep logged too, so a wait between two steps shows in the commands' order.
        fx.write_exec(os.path.join(fx.stubs, "sleep"), f'#!{DASH}\necho "sleep $*" >>"$PAPERPLANE_TEST_LOG"\nexec /bin/sleep "$@"\n')
        warm(fx, *(os.path.join(fx.lib, n) for n in ("ppxfer", "ppssh", "ppbt", "ppwifi")))
        self.clock(100.0)
        self.session(fx, self.STUBBORN, game="retroarch")
        r = fx.call([os.path.join(fx.lib, "shutdown.sh"), "poweroff"],
                    env=fx.env(PAPERPLANE_SHUTDOWN_WATCHDOG="15"), stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        cmds = fx.commands()
        kmsg = fx.read("dev/kmsg")
        start = float(re.search(r"pp_shutdown: poweroff start uptime=(\S+)", kmsg).group(1))

        def at(prefix):
            line = next(c for c in cmds if c.startswith(prefix))
            return line, float(line.rsplit("at=", 1)[1]) - start
        bt, t_bt = at("ppbt shutdown")
        wifi, t_wifi = at("ppwifi shutdown")
        games, t_games = at(f"umount {fx.root}/mnt/games")
        report = f"{bt} ({t_bt:.2f}), {wifi} ({t_wifi:.2f}), GAMES at {t_games:.2f} s\n" + "\n".join(cmds)
        self.assertEqual(fx.read("run/paperplane/frontend_stop"), "game=1 waited_tries=50 of 50 killed=1\n")
        # The budgets follow shutdown.sh's rule from the time each stop starts (the fixture's clock, one look either
        # way): Bluetooth min(60, left - 5), Wi-Fi min(50, left - 5), each at least 10 tenths, left = the tenths
        # until 11 s after the watchdog's start (the request's uptime here: a plain boot has no capture before it).
        # The two run side by side; GAMES's unmount follows the later one's end at once. The absolute sum (7.45 s before
        # the radios at their limits, GAMES by about 11 s) is the device's arithmetic (shutdown.sh, GAMES_BY_MS): this
        # host's own process starts make every stand-in step longer than its sleep, so the wall times here are not that
        # sum.
        bt_budget = int(re.search(r"budget=(\d+)", bt).group(1))
        wifi_budget = int(re.search(r"budget=(\d+)", wifi).group(1))
        for budget, start, rule in ((bt_budget, t_bt, lambda left: min(60, left - 5)),
                                    (wifi_budget, t_wifi, lambda left: min(50, left - 5))):
            want = {max(10, rule(int((11.0 - start + d) * 10))) for d in (-0.1, 0.0, 0.1)}
            self.assertIn(budget, want, report)
        # Side by side: each starts before the other ends.
        self.assertLess(cmds.index(bt), cmds.index(at("ppwifi end")[0]), report)
        self.assertLess(cmds.index(wifi), cmds.index(at("ppbt end")[0]), report)
        # At once: nothing runs between the later stop's end and GAMES's sync and unmount, no stand-in and no sleep
        # (each logged: the commands' order, not the host's clock, which a busy host stretches).
        i = max(cmds.index(at("ppbt end")[0]), cmds.index(at("ppwifi end")[0]))
        self.assertEqual([cmds[i + 1], cmds[i + 2].rsplit(" at=", 1)[0]], ["sync", f"umount {fx.root}/mnt/games"], report)
        self.assertLess(t_games, 15.0, report)  # timing: the watchdog, the device's limit
        self.assertEqual(fx.read("run/paperplane/bt_stop"), f"rc=1 budget_tenths={bt_budget}\n")
        self.assertIn("pp_shutdown: game partition unmount: clean", kmsg)
        self.assertIn("busybox poweroff -f", cmds, report)
        if os.environ.get("PP_TEST_REPORT"):
            print("\n" + (report if os.environ["PP_TEST_REPORT"] == "all" else report.split("\n")[0]), file=sys.stderr)

if __name__ == "__main__":
    unittest.main(verbosity=1)
