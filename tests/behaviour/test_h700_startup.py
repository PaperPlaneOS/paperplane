#!/usr/bin/env python3
"""Host tests of the RG SP start-up stamps, the power-state record and the soak test image's entries.

Run with: python3 -I tests/behaviour/test_h700_startup.py

Covers the start-up shell of init and boot.sh ("#!/bin/busybox-boot sh"), the "pp_start:" stamps (written only with
pp_testlog=1), the logger's clock_mark, power_state, LED, backlight and power-supply sections and restart counting,
and the test kits, under dash and, with Docker, the image's own BusyBox. The RG SP's Wi-Fi tests are in
tests/behaviour/test_h700_wifi.py.
"""

import importlib.util
import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
DEVICE = os.path.join(ROOT, "devices", "rg-sp")
# The current test kit the card layouts here start from (each test replaces its entries).
KIT = os.path.join(ROOT, "tests", "kits", "rg-sp-test")
OVERLAY = os.path.join(DEVICE, "overlay")
SYSTEM = os.path.join(ROOT, "system")
# The RG SP's root takes sequence.sh, startup-record.sh and sleep-record.sh from
# system/, the files its overlay replaces from the overlay, and /etc/paperplane-device from the builder. STAGED
# holds that /lib/paperplane (LIB) and the facts file (FACTS), staged with the builder's own functions (stage_lib).
STAGED = tempfile.mkdtemp(prefix="pp-rgsp-staged-")
atexit.register(shutil.rmtree, STAGED, True)
LIB = os.path.join(STAGED, "lib", "paperplane")
FACTS = os.path.join(STAGED, "etc", "paperplane-device")
# A sync that does nothing, first on the scripts' PATH: the host's sync(8) flushes every disk of this computer, which
# under the suites' load took seconds a test. Where the syncs' place matters, a test has its own stand-in.
NOSYNC = os.path.join(STAGED, "nosync")
os.makedirs(NOSYNC)
with open(os.path.join(NOSYNC, "sync"), "w") as fh:
    fh.write("#!/bin/sh\nexit 0\n")
os.chmod(os.path.join(NOSYNC, "sync"), 0o755)
HOST_PATH = NOSYNC + ":/bin:/usr/bin"
DOCKER_IMAGE = "debian:trixie-slim"


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


h700 = load("image.boot.extlinux", "image/boot/extlinux.py")
common = sys.modules["image.common"]
testkit = sys.modules["image.testkit"]  # the test kits, imported by the family module


def stage_lib() -> None:
    pins = h700.load_pins()
    for overlay in (os.path.join(ROOT, pins["system"]), os.path.join(ROOT, pins["device"]["path"], pins["device"]["overlay"])):
        common.copy_overlay(STAGED, overlay)
    common.stage_device_facts(STAGED, common.load_device_facts(os.path.join(ROOT, pins["device"]["path"]), pins))


stage_lib()

# The start-up stamps: init and boot.sh are system/'s, for both
# devices, and write "<6>pp_start: <step>" to the kernel log only on a test boot. Each defines one function, stamp,
# once: printf to the kernel log when the kernel handed it pp_testlog=1 in its environment, else ":"; each stamp is a
# line "stamp <step>". STAMP_DEF is that definition (init names /dev/kmsg itself; boot.sh under PAPERPLANE_ROOT).
STAMP = re.compile(r"^( *)stamp ([a-z0-9_]+)$")
STAMP_DEF = ('if [ "${pp_testlog:-}" = 1 ]; then\n'
             "    stamp() { printf '<6>pp_start: %s\\n' \"$1\" 2>/dev/null >>KMSG; }\n"
             "else\n    stamp() { :; }\nfi\n")
KMSG = {"init": "/dev/kmsg", "lib/paperplane/boot.sh": '"${PAPERPLANE_ROOT:-}/dev/kmsg"'}
INIT_STAMPS = ["init", "init_again", "init_proc"]
BOOT_STAMPS = ["boot", "mount_run", "mount_tmp", "mount_sys", "mount_shm", "frontend_exec", "menu_exec",
               "console", "services", "modules_done"]   # in file order


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# The small start-up shell: the #! line and init's proc mount name /bin/busybox-boot (on the V4 a link to the full
# BusyBox).
SMALL_SHELL = "#!/bin/busybox-boot sh"
PROC_MOUNT = "/bin/busybox-boot mount -t proc proc /proc"


def stamp_names(text):
    return [m.group(2) for m in map(STAMP.match, text.split("\n")) if m]


def docker_ready():
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "image", "inspect", DOCKER_IMAGE], capture_output=True).returncode == 0


def pinned_busybox(dest):
    v4 = sys.modules["image.common"]
    bb = locks.read(ROOT, "chips/h700/chip.json")["busybox"]
    with open(dest, "wb") as fh:
        fh.write(v4.extract_deb_member(v4.busybox_deb(ROOT, bb), bb["deb_member"]))
    os.chmod(dest, 0o755)


class LoggingOnly(unittest.TestCase):
    """The RG SP's init and boot.sh are system/'s (no overlay copy); the stamps are logging only, written on a test
    boot only."""

    def test_one_init_and_one_boot_sh(self):
        for rel in ("init", "lib/paperplane/boot.sh"):
            self.assertFalse(os.path.exists(os.path.join(OVERLAY, rel)), rel)
            self.assertEqual(read(os.path.join(STAGED, rel)), read(os.path.join(SYSTEM, rel)), rel)

    def test_the_small_shell(self):
        for rel in ("init", "lib/paperplane/boot.sh"):
            self.assertEqual(read(os.path.join(SYSTEM, rel)).split("\n", 1)[0], SMALL_SHELL, rel)
        # The proc mount stays an absolute path: before /proc exists a bare applet name would go through
        # /proc/self/exe (WP1 notes, "Trace"). It is init's first command after the stamps and PATH.
        code = [l for l in read(os.path.join(SYSTEM, "init")).split("\n")[1:]
                if l.strip() and not l.lstrip().startswith("#")]
        after = [l for l in code[code.index("fi") + 1:] if not STAMP.match(l) and not l.startswith(("PATH=", "export"))]
        self.assertEqual(after[0], PROC_MOUNT)

    def test_stamps_only_through_the_test_of_the_word(self):
        """One definition per file, exactly STAMP_DEF, before the first stamp; every other line naming pp_start or
        pp_testlog is a comment."""
        for rel in ("init", "lib/paperplane/boot.sh"):
            text = read(os.path.join(SYSTEM, rel))
            definition = STAMP_DEF.replace("KMSG", KMSG[rel])
            self.assertEqual(text.count(definition), 1, rel)
            self.assertLess(text.index(definition), text.index("\nstamp "), rel)
            for line in text.replace(definition, "").split("\n"):
                if "pp_start" in line or "pp_testlog" in line:
                    self.assertTrue(line.lstrip().startswith("#"), (rel, line))
            self.assertEqual(text.count("stamp()"), 2, rel)

    def test_stamp_names(self):
        self.assertEqual(stamp_names(read(os.path.join(SYSTEM, "init"))), INIT_STAMPS)
        self.assertEqual(stamp_names(read(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh"))), BOOT_STAMPS)

    def test_init_rules_still_hold(self):
        """system/init's own rules: no exec, no '.', no arithmetic, no redirection on ':'."""
        for line in STAMP_DEF.replace("KMSG", KMSG["init"]).split("\n"):
            self.assertNotIn("$((", line)
            self.assertFalse(line.lstrip().startswith(("exec", ". ", ": ")))
            self.assertNotRegex(line, r":\s*[<>]")

    def test_stamps_sit_where_the_split_says(self):
        """The order in which they run on a frontend boot: init's, then boot.sh's main path."""
        lines = read(os.path.join(LIB, "boot.sh")).splitlines()
        at = {STAMP.match(l).group(2): i for i, l in enumerate(lines) if STAMP.match(l)}
        self.assertEqual(lines[at["boot"] + 1], "LIB=${PAPERPLANE_LIB:-/lib/paperplane}")
        self.assertEqual(lines[at["mount_run"] - 1].strip(), 'mkdir -p "$RUN_DIR" "$PAPERPLANE_ROOT/run/user/0" 2>/dev/null')
        self.assertEqual(lines[at["modules_done"] - 1].strip(), "load_modules")
        self.assertEqual(lines[at["frontend_exec"] + 1].strip(),
                         'setsid "$FRONTEND_DIR/start.sh" </dev/null >>"$FRONTEND_LOG" 2>&1 &')
        self.assertEqual(lines[at["menu_exec"] + 1].strip(), '"$MENU"')
        self.assertEqual(lines[at["services"] - 1], "start_services")
        self.assertEqual(lines[at["console"] - 1], "open_console")
        init = read(os.path.join(SYSTEM, "init")).splitlines()
        self.assertEqual(init[init.index("stamp init_proc") - 1], PROC_MOUNT)

    def test_scripts_parse(self):
        for rel in ("init", "lib/paperplane/boot.sh", "lib/paperplane/logger.sh", "lib/paperplane/startup-record.sh"):
            r = subprocess.run(["/bin/sh", "-n", os.path.join(STAGED, rel)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, rel + r.stderr)


# Each file's stamp definition (the if ... fi block) and then its stamp lines, in file order, run alone.
STAMP_SCRIPT = r"""
for f in "$@"; do
    sed -n '/^if \[ "\${pp_testlog:-}" = 1 \]; then$/,/^fi$/p' "$f" >"$T/def"
    grep -E '^ *stamp [a-z0-9_]+$' "$f" | sed 's/^ *//' >"$T/lines"
    . "$T/def"
    while IFS= read -r line; do
        eval "$line"
        echo "rc=$?"
    done <"$T/lines"
done
"""

STAMP_DOCKER = r"""
BB=/x/bb; mkdir -p $BB; cp /in/busybox $BB/busybox
for a in sh grep sed cat; do ln -s busybox $BB/$a; done; export PATH=$BB
for w in 1 none; do
    mkdir -p /x/$w/dev /x/$w/t
    if [ $w = 1 ]; then export pp_testlog=1; else unset pp_testlog; fi
    T=/x/$w/t PAPERPLANE_ROOT=/x/$w $BB/sh -c "$1" stamps /in/init /in/boot.sh
    echo "== $w"; cat /x/$w/dev/kmsg 2>/dev/null || echo "no kmsg"
done
"""


class StampLines(unittest.TestCase):
    """Every stamp run alone: with pp_testlog=1 in the environment one line each to dev/kmsg, rc 0, nothing on
    stderr; without it (or with any other value) nothing opened or written, rc 0; with no /dev a failed
    redirection that the script goes past."""

    def sources(self, root):
        """init and boot.sh, init's /dev/kmsg pointed at the fake root (the line otherwise as it is)."""
        src = os.path.join(root, "src")
        os.makedirs(src)
        with open(os.path.join(src, "init"), "w") as fh:
            fh.write(read(os.path.join(SYSTEM, "init")).replace(">>/dev/kmsg", '>>"$PAPERPLANE_ROOT/dev/kmsg"'))
        shutil.copy(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh"), os.path.join(src, "boot.sh"))
        return [os.path.join(src, "init"), os.path.join(src, "boot.sh")]

    def expected(self):
        return "".join(f"<6>pp_start: {n}\n" for n in INIT_STAMPS + BOOT_STAMPS)

    def run_dash(self, root, word, files, scratch=None):
        env = {"PATH": HOST_PATH, "PAPERPLANE_ROOT": root, "T": scratch or root}
        if word is not None:
            env["pp_testlog"] = word
        return subprocess.run(["/bin/dash", "-c", STAMP_SCRIPT, "stamps"] + files, env=env, capture_output=True,
                              text=True, timeout=30)

    def test_under_dash_into_a_fake_kmsg(self):
        for word, written in (("1", True), (None, False), ("0", False), ("", False), ("11", False)):
            with tempfile.TemporaryDirectory() as root, self.subTest(word=word):
                os.makedirs(os.path.join(root, "dev"))
                r = self.run_dash(root, word, self.sources(root))
                self.assertEqual(r.stderr, "")
                self.assertEqual(r.stdout, "rc=0\n" * 13)
                kmsg = os.path.join(root, "dev", "kmsg")
                if written:
                    self.assertEqual(read(kmsg), self.expected())
                else:
                    self.assertFalse(os.path.exists(kmsg), "nothing opened without the word")

    def test_no_dev_folder_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = self.run_dash(os.path.join(tmp, "none"), "1", [os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")], tmp)
            self.assertEqual(r.stderr, "")
            rcs = r.stdout.splitlines()
            self.assertEqual(len(rcs), len(BOOT_STAMPS))
            self.assertNotIn("rc=0", rcs, "a failed redirection: non-zero, and the script goes on")

    def test_under_the_images_busybox(self):
        if not docker_ready():
            raise unittest.SkipTest(f"no docker or {DOCKER_IMAGE}")
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            os.makedirs(inp)
            pinned_busybox(os.path.join(inp, "busybox"))
            for path in self.sources(tmp):
                shutil.copy(path, inp)
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                                "none", "--tmpfs", "/x:exec", "--name",
                                f"pp-h700-startup-stamps-{os.getpid()}", "-v", f"{inp}:/in:ro", DOCKER_IMAGE,
                                "/in/busybox", "sh", "-c", STAMP_DOCKER, "t", STAMP_SCRIPT],
                               capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stderr, "")
        on, off = r.stdout.split("== 1\n")
        self.assertEqual(on, "rc=0\n" * 13)
        self.assertEqual(off, self.expected() + "rc=0\n" * 13 + "== none\nno kmsg\n")


# The logger's start-up sections (lib/paperplane/startup-record.sh, system/'s; sourced by logger.sh), against a
# fake root.
LOGGER_PART = ('. "$PAPERPLANE_LIB/common.sh"; . "$PAPERPLANE_LIB/startup-record.sh"; '
               'RECORD_WHY=$1; shift; "$@"')


class LoggerParts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.run_dir = os.path.join(self.root, "run", "paperplane")
        for d in (self.run_dir, os.path.join(self.root, "proc"), os.path.join(self.root, "dev")):
            os.makedirs(d)
        self.write("proc/uptime", "8.80 20.00\n")
        self.write("proc/timer_list", "Timer List Version: v0.11\nHRTIMER_MAX_CLOCK_BASES: 8\n"
                                      "now at 8801234567 nsecs\n\ncpu: 0\n")
        ps = os.path.join(self.root, "sys", "class", "power_supply")
        self.supply("axp20x-usb", online="0", present="0", voltage_now="4000", type="USB")
        self.supply("battery", status="Discharging", online="1", present="1", voltage_now="3931000",
                    current_now="373000", capacity="78", type="Battery")
        self.ps = ps
        # LEDs and the backlight (made-up names: the record names none yet).
        for name, values in (("green:power", {"brightness": "1", "max_brightness": "1",
                                               "trigger": "[none] default-on timer"}),
                             ("green:status", {"brightness": "0", "max_brightness": "1"})):
            for key, value in values.items():
                self.write(f"sys/class/leds/{name}/{key}", value + "\n")
        self.write("sys/class/backlight/backlight/scale", "non-linear\n")
        self.write("sys/class/backlight/backlight/actual_brightness", "1250\n")
        self.write("sys/class/backlight/backlight/brightness", "1250\n")
        self.write("run/paperplane/backlight", "path=/sys/class/backlight/backlight found: brightness=1250 max=2499 "
                                            "bl_power=0\n")

    def write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def supply(self, name, **values):
        for key, value in values.items():
            self.write(f"sys/class/power_supply/{name}/{key}", value + "\n")

    def run_part(self, why, *cmd, shell="/bin/dash"):
        env = {"PAPERPLANE_ROOT": self.root, "PAPERPLANE_LIB": LIB, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_PATH": HOST_PATH,
               "PATH": HOST_PATH}
        r = subprocess.run([shell, "-c", LOGGER_PART, "part", why] + list(cmd), env=env, capture_output=True,
                           text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual(r.stderr, "")
        return r

    def drawn(self):
        self.write("run/paperplane/menu_first_draw", "0.66\n")

    def kmsg(self):
        path = os.path.join(self.root, "dev", "kmsg")
        return read(path) if os.path.exists(path) else ""

    def test_nothing_before_the_first_frame(self):
        r = self.run_part("initial", "power_state")
        self.assertEqual(r.stdout, "not read yet (read after the first frame)\n")
        self.run_part("initial", "clock_mark")
        self.assertEqual(self.kmsg(), "")
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "power_state.first")))
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "clock_mark")))

    def test_power_state_first_and_at_each_record(self):
        self.drawn()
        first = self.run_part("initial", "power_state").stdout
        self.assertEqual(first, "read=8.80 record=initial\n"
                                "axp20x-usb online=0 present=0 voltage_now=4000\n"
                                "battery status=Discharging online=1 present=1 voltage_now=3931000 "
                                "current_now=373000 capacity=78\n")
        self.write("proc/uptime", "9.13 20.00\n")
        self.supply("axp20x-usb", online="1")
        later = self.run_part("shutdown-poweroff", "power_state").stdout
        self.assertEqual(later, first + "read=9.13 record=shutdown-poweroff\n"
                                        "axp20x-usb online=1 present=0 voltage_now=4000\n"
                                        "battery status=Discharging online=1 present=1 voltage_now=3931000 "
                                        "current_now=373000 capacity=78\n")

    def test_power_state_at_a_power_off_without_a_frame(self):
        r = self.run_part("shutdown-poweroff", "power_state")
        self.assertTrue(r.stdout.startswith("read=8.80 record=shutdown-poweroff\n"))

    def test_any_names_and_no_entries(self):
        self.drawn()
        shutil.rmtree(self.ps)
        self.supply("some-charger", online="1")
        os.makedirs(os.path.join(self.ps, "empty-one"))
        self.assertEqual(self.run_part("settled", "power_lines").stdout, "empty-one\nsome-charger online=1\n")
        shutil.rmtree(self.ps)
        self.assertEqual(self.run_part("settled", "power_lines").stdout,
                         "no entries in /sys/class/power_supply\n")

    def sys_snapshot(self):
        found = {}
        for base, _dirs, names in os.walk(os.path.join(self.root, "sys")):
            for name in names:
                path = os.path.join(base, name)
                found[path] = (read(path), os.stat(path).st_mtime_ns)
        return found

    def test_new_sections_wait_for_the_first_frame(self):
        for fn in ("led_lines", "power_supply_lines"):
            self.assertEqual(self.run_part("initial", fn).stdout, "not read yet (read after the first frame)\n", fn)
        self.assertEqual(self.run_part("initial", "backlight_lines").stdout,
                         "path=/sys/class/backlight/backlight found: brightness=1250 max=2499 bl_power=0\n"
                         "now: not read yet (read after the first frame)\n")

    def test_new_sections_after_the_first_frame(self):
        self.drawn()
        before = self.sys_snapshot()
        self.assertEqual(self.run_part("settled", "led_lines").stdout,
                         "green:power brightness=1 max_brightness=1 trigger=[none] default-on timer\n"
                         "green:status brightness=0 max_brightness=1\n")
        self.assertEqual(self.run_part("settled", "backlight_lines").stdout,
                         "path=/sys/class/backlight/backlight found: brightness=1250 max=2499 bl_power=0\n"
                         "now: /sys/class/backlight/backlight scale=non-linear actual_brightness=1250\n")
        self.assertEqual(self.run_part("settled", "power_supply_lines").stdout,
                         "axp20x-usb/type=USB\naxp20x-usb/online=0\n"
                         "battery/type=Battery\nbattery/capacity=78\nbattery/status=Discharging\n"
                         "battery/voltage_now=3931000\n")
        self.assertEqual(self.sys_snapshot(), before, "nothing in sysfs written or touched")

    def test_new_sections_with_nothing_there(self):
        self.drawn()
        for d in ("leds", "backlight", "power_supply"):
            shutil.rmtree(os.path.join(self.root, "sys", "class", d))
        os.unlink(os.path.join(self.root, "run", "paperplane", "backlight"))
        self.assertEqual(self.run_part("settled", "led_lines").stdout, "no entries in /sys/class/leds\n")
        self.assertEqual(self.run_part("settled", "power_supply_lines").stdout,
                         "no entries in /sys/class/power_supply\n")
        env = {"PAPERPLANE_ROOT": self.root, "PAPERPLANE_LIB": LIB, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_PATH": HOST_PATH, "PATH": HOST_PATH}
        r = subprocess.run(["/bin/dash", "-c", LOGGER_PART, "part", "settled", "backlight_lines"], env=env,
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual((r.returncode, r.stdout), (1, "now: no entries in /sys/class/backlight\n"),
                         "the run file's absence still shows as a failed section")
        self.assertIn("backlight", r.stderr)

    def test_a_supply_without_a_type(self):
        self.drawn()
        os.unlink(os.path.join(self.ps, "axp20x-usb", "type"))
        self.assertEqual(self.run_part("settled", "power_supply_lines").stdout.splitlines()[:2],
                         ["axp20x-usb/type=", "axp20x-usb/online=0"])

    def test_nothing_written_to_sysfs_by_the_new_code(self):
        text = read(os.path.join(LIB, "startup-record.sh"))
        code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotRegex(code, r'>\s*"?\$(SYS|LED_DIR|BACKLIGHT_DIR|POWER_DIR|d)\b')
        self.assertNotRegex(code, r'\b(echo|printf)\b[^\n]*>\s*"?\$\{?(d|LED_DIR|BACKLIGHT_DIR|POWER_DIR)')

    def test_clock_mark_once(self):
        self.drawn()
        self.run_part("initial", "clock_mark")
        self.write("proc/timer_list", "x\ny\nnow at 9 nsecs\n")
        self.run_part("settled", "clock_mark")
        self.assertEqual(self.kmsg(), "<6>pp_start: clock monotonic_ns=8801234567\n")

    def test_clock_mark_unreadable(self):
        self.drawn()
        os.unlink(os.path.join(self.root, "proc", "timer_list"))
        self.run_part("initial", "clock_mark")
        self.assertEqual(self.kmsg(), "<6>pp_start: clock monotonic_ns=unreadable\n")

    def test_the_record_calls_them(self):
        # One logger.sh for both devices; the record's own code is boot-record.sh, which logger.sh sources only for a
        # record or a sequence step (record_parts), and which sources these two files.
        logger = read(os.path.join(LIB, "logger.sh"))
        text = read(os.path.join(LIB, "boot-record.sh"))
        self.assertEqual(logger, read(os.path.join(SYSTEM, "lib", "paperplane", "logger.sh")), "system/'s, no copy")
        self.assertIn('    . "$LIB/boot-record.sh"\n', logger)
        self.assertIn('\n. "$LIB/startup-record.sh"; . "$LIB/sleep-record.sh"\n', text)
        # The clock line, the loader's hash and its boot stages in a full record (pp_testlog=1, or Diagnostic logs on:
        # full_record), before compose_txt, so the clock line is in this record's dmesg; otherwise only in a failure's
        # record, the loader's hash and stages at a power-off or restart (the RG SP's rule, PP_LOADER_READ
        # test_first_record_or_failure_poweroff).
        self.assertIn('    if [ "$RECORD_NOW" = 1 ]; then\n        record_parts\n        record_reads\n', logger)
        self.assertIn("full_record() {\n    testlog_on || [ -e \"$DIAG_FILE\" ]\n}\n", text)
        self.assertIn("record_reads() {\n    full_record && clock_mark\n", text)
        self.assertIn("        test_first_record_or_failure_poweroff)\n            if full_record; then\n"
                      "                read_loader_kind\n            else\n"
                      "                case $RECORD_WHY in shutdown-*) read_loader_kind; read_bootstage ;; esac\n"
                      "            fi ;;\n    esac\n    full_record && read_bootstage\n", text)
        body = text[text.index("compose_txt() {"):]
        body = body[:body.index("\n}\n")]
        self.assertTrue(body.rstrip().endswith("    full_record && section 'power state (/sys/class/power_supply, read only)' "
                                               "power_state\n    return 0"), "the last section of the record")
        self.assertIn("    if record_has backlight; then\n        section 'backlight' backlight_lines\n"
                      "    else\n        section 'backlight' cat \"$RUN_DIR/backlight\"\n    fi\n"
                      "    full_record && section 'leds (/sys/class/leds, read only)' led_lines\n"
                      "    section 'sd tuning cache' cat \"$SDTUNE_STATUS\"\n"
                      "    if [ -n \"${PP_RECORD_SUPPLIES:-}\" ]; then\n        section 'power supply' power_supply_values\n"
                      "    else\n        section 'power supply' power_supply_lines\n    fi\n", body)
        # The RG SP's facts: its record has the backlight's now: lines in every record, and the supplies by type.
        facts = read(FACTS)
        self.assertIn("\nPP_RECORD_ALWAYS='stages entry backlight'\n", facts)
        self.assertIn("\nPP_RECORD_SUPPLIES=''\n", facts)

    def test_under_the_images_busybox(self):
        if not docker_ready():
            raise unittest.SkipTest(f"no docker or {DOCKER_IMAGE}")
        script = r'''
BB=/x/bb; mkdir -p $BB; cp /in/busybox $BB/busybox
for a in sh cat; do ln -s busybox $BB/$a; done
cp -r /in/root /x/root
echo 0.66 >/x/root/run/paperplane/menu_first_draw
export PAPERPLANE_ROOT=/x/root PAPERPLANE_LIB=/in/lib PAPERPLANE_DEVICE_FACTS=/in/paperplane-device PAPERPLANE_PATH=$BB PATH=$BB
$BB/sh -c "$1" part initial clock_mark
$BB/sh -c "$1" part initial power_state
$BB/sh -c "$1" part shutdown-poweroff power_state
$BB/sh -c "$1" part settled led_lines
$BB/sh -c "$1" part settled backlight_lines
$BB/sh -c "$1" part settled power_supply_lines
echo "== kmsg"; cat /x/root/dev/kmsg
'''
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            os.makedirs(os.path.join(inp, "lib"))
            pinned_busybox(os.path.join(inp, "busybox"))
            shutil.copy(FACTS, os.path.join(inp, "paperplane-device"))
            for name in ("common.sh", "startup-record.sh"):
                shutil.copy(os.path.join(LIB, name), os.path.join(inp, "lib"))
            shutil.copytree(self.root, os.path.join(inp, "root"))
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                                "none", "--tmpfs", "/x:exec", "--name", f"pp-h700-startup-logger-{os.getpid()}", "-v",
                                f"{inp}:/in:ro", DOCKER_IMAGE, "/in/busybox", "sh", "-c", script, "t", LOGGER_PART],
                               capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stderr, "")
        block = ("axp20x-usb online=0 present=0 voltage_now=4000\nbattery status=Discharging online=1 present=1 "
                 "voltage_now=3931000 current_now=373000 capacity=78\n")
        self.assertEqual(r.stdout, "read=8.80 record=initial\n" + block + "read=8.80 record=initial\n" + block
                         + "read=8.80 record=shutdown-poweroff\n" + block
                         + "green:power brightness=1 max_brightness=1 trigger=[none] default-on timer\n"
                         + "green:status brightness=0 max_brightness=1\n"
                         + "path=/sys/class/backlight/backlight found: brightness=1250 max=2499 bl_power=0\n"
                         + "now: /sys/class/backlight/backlight scale=non-linear actual_brightness=1250\n"
                         + "axp20x-usb/type=USB\naxp20x-usb/online=0\nbattery/type=Battery\nbattery/capacity=78\n"
                         + "battery/status=Discharging\nbattery/voltage_now=3931000\n"
                         + "== kmsg\n<6>pp_start: clock monotonic_ns=8801234567\n")


# The games boots' two logger sections (startup-record.sh games_sections, gpu_lines, dapm_lines) on a
# fake root. Driver, clock and widget names below are made up for the test, in the shapes the kernel
# writes (Linux 7.2: drm uevent DRIVER=, clk_summary columns, soc-dapm.c widget lines); none is
# assumed by the code, which lists the folders.
GAMES_MOUNTS = "debugfs /sys/kernel/debug debugfs rw,relatime 0 0\n"


class GamesLoggerParts(unittest.TestCase):
    write, supply, run_part, drawn, sys_snapshot = (LoggerParts.write, LoggerParts.supply, LoggerParts.run_part,
                                                    LoggerParts.drawn, LoggerParts.sys_snapshot)

    def setUp(self):
        LoggerParts.setUp(self)
        for name in ("card0", "card1", "renderD128"):
            self.write(f"dev/dri/{name}", "")
        self.write("sys/class/drm/card0/device/uevent", "DRIVER=sun4i-drm\nOF_NAME=display-engine\nMODALIAS=x\n")
        for name in ("card1", "renderD128"):
            self.write(f"sys/class/drm/{name}/device/uevent", "DRIVER=panfrost\nOF_NAME=gpu\n")
        self.write("sys/class/drm/version", "drm 1.1.0\n")
        self.write("sys/kernel/debug/clk/clk_summary",
                   "                                 enable  prepare  protect\n"
                   "   clock                          count    count    count        rate\n"
                   "-----------------------------------------------------------------\n"
                   "    pll-gpu                          1       1        0        432000000\n"
                   "       gpu0                          1       1        0        432000000\n"
                   "    mmc0                             0       0        0        50000000\n")
        self.write("proc/meminfo", "MemTotal:        1000000 kB\nCmaTotal:          32768 kB\nCmaFree:           30000 kB\n")
        self.write("sys/class/thermal/thermal_zone0/type", "cpu-thermal\n")
        self.write("sys/class/thermal/thermal_zone0/temp", "45000\n")
        self.write("sys/class/thermal/thermal_zone1/type", "gpu-thermal\n")
        self.write("proc/modules", "panfrost 90112 0 - Live 0x0000000000000000\n"
                                   "gpu_sched 49152 1 panfrost, Live 0x0000000000000000\n"
                                   "other 4096 0 - Live 0x0000000000000000\n")
        self.write("sys/kernel/debug/asoc/card-x/dapm/bias_level", "Off\n")
        self.write("sys/kernel/debug/asoc/card-x/dapm/Speaker", "Speaker: Off  in 0 out 0\n widget-type spk\n")
        self.write("sys/kernel/debug/asoc/card-x/codec-y/dapm/bias_level", "Standby\n")
        self.write("sys/kernel/debug/asoc/card-x/codec-y/dapm/Left DAC",
                   "Left DAC: On  in 1 out 1 - R1(0x1) mask 0x8000\n stream Playback active\n")

    def mounted(self):
        self.write("proc/mounts", GAMES_MOUNTS)

    GPU = ("-- /sys/class/drm\ncard0 DRIVER=sun4i-drm OF_NAME=display-engine\ncard1 DRIVER=panfrost OF_NAME=gpu\n"
           "renderD128 DRIVER=panfrost OF_NAME=gpu\n-- /sys/class/devfreq\nno entries\n"
           "-- clk_summary, gpu lines\n"
           "                                 enable  prepare  protect\n"
           "-----------------------------------------------------------------\n"
           "    pll-gpu                          1       1        0        432000000\n"
           "       gpu0                          1       1        0        432000000\n"
           "-- /proc/meminfo, CMA\nCmaTotal:          32768 kB\nCmaFree:           30000 kB\n"
           "-- thermal zones (temp in millidegrees C)\nthermal_zone0 type=cpu-thermal temp=45000\n"
           "thermal_zone1 type=gpu-thermal temp=?\n"
           "-- GPU modules (/proc/modules)\npanfrost 90112 0 - Live 0x0000000000000000\n"
           "gpu_sched 49152 1 panfrost, Live 0x0000000000000000\n")
    DAPM = ("-- card-x/dapm\nSpeaker: Off  in 0 out 0\nbias_level: Off\n"
            "-- card-x/codec-y/dapm\nLeft DAC: On  in 1 out 1 - R1(0x1) mask 0x8000\nbias_level: Standby\n")

    def test_games_sections_wait_for_the_first_frame(self):
        self.mounted()
        for fn in ("gpu_lines", "dapm_lines"):
            self.assertEqual(self.run_part("initial", fn).stdout, "not read yet (read after the first frame)\n", fn)

    def test_gpu_and_dapm_after_the_first_frame(self):
        self.drawn()
        self.mounted()
        before = self.sys_snapshot()
        out = self.run_part("settled", "gpu_lines").stdout
        head, rest = out.split("-- /sys/class/drm\n", 1)
        self.assertTrue(head.startswith("-- /dev/dri\n"))
        for name in ("card0", "card1", "renderD128"):
            self.assertIn(name, head)
        self.assertEqual("-- /sys/class/drm\n" + rest, self.GPU)
        dapm = self.run_part("settled", "dapm_lines").stdout
        # The card's own folder first, then its components' (two globs, each sorted by the shell).
        self.assertEqual(dapm, self.DAPM)
        self.assertEqual(self.sys_snapshot(), before, "nothing in sysfs or debugfs written or touched")

    def test_debugfs_not_mounted(self):
        self.drawn()
        self.assertEqual(self.run_part("settled", "dapm_lines").stdout,
                         "debugfs not mounted: nothing read (mounting it is not done here)\n")
        self.assertIn("-- clk_summary, gpu lines\ndebugfs not mounted\n", self.run_part("settled", "gpu_lines").stdout)
        code = [l for l in read(os.path.join(LIB, "startup-record.sh")).splitlines() if not l.lstrip().startswith("#")]
        self.assertFalse([l for l in code if re.search(r"(^|[;&|]\s*)mount\b|debugfs_dir", l.strip())],
                         "the new code never mounts debugfs")

    def test_nothing_there(self):
        self.drawn()
        self.mounted()
        for rel in ("sys/class/drm", "sys/class/thermal", "sys/kernel/debug/asoc", "dev/dri"):
            shutil.rmtree(os.path.join(self.root, rel))
        os.unlink(os.path.join(self.root, "proc", "modules"))
        out = self.run_part("settled", "gpu_lines").stdout
        for want in ("no card or render node\n", "no thermal zones\n", "-- GPU modules (/proc/modules)\nnone loaded\n"):
            self.assertIn(want, out)
        self.assertEqual(self.run_part("settled", "dapm_lines").stdout, "no asoc folder in debugfs\n")

    def test_the_record_calls_games_sections_once(self):
        text = read(os.path.join(LIB, "boot-record.sh"))
        body = text[text.index("compose_txt() {"):]
        body = body[:body.index("\n}\n")]
        self.assertEqual(body.count("games_sections"), 1)
        self.assertIn("        section 'clocks: display, video PLL, SD' clock_lines\n", body)
        self.assertLess(body.index("clock_lines"), body.index("games_sections"), "after debugfs_dir has run")
        self.assertIn("        section 'sound card 0' sound_card; games_sections; sleep_sections\n    fi\n", body)

    def test_games_sections_under_the_images_busybox(self):
        if not docker_ready():
            raise unittest.SkipTest(f"no docker or {DOCKER_IMAGE}")
        self.drawn()
        self.mounted()
        script = r'''
BB=/x/bb; mkdir -p $BB; cp /in/busybox $BB/busybox
for a in sh cat grep ls; do ln -s busybox $BB/$a; done
cp -r /in/root /x/root
export PAPERPLANE_ROOT=/x/root PAPERPLANE_LIB=/in/lib PAPERPLANE_DEVICE_FACTS=/in/paperplane-device PAPERPLANE_PATH=$BB PATH=$BB
$BB/sh -c "$1" part settled gpu_lines | $BB/grep -v '^[-c]r'
$BB/sh -c "$1" part settled dapm_lines
'''
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            os.makedirs(os.path.join(inp, "lib"))
            pinned_busybox(os.path.join(inp, "busybox"))
            shutil.copy(FACTS, os.path.join(inp, "paperplane-device"))
            for name in ("common.sh", "startup-record.sh"):
                shutil.copy(os.path.join(LIB, name), os.path.join(inp, "lib"))
            shutil.copytree(self.root, os.path.join(inp, "root"))
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                                "none", "--tmpfs", "/x:exec", "--name", f"pp-h700-gf-logger-{os.getpid()}", "-v",
                                f"{inp}:/in:ro", DOCKER_IMAGE, "/in/busybox", "sh", "-c", script, "t", LOGGER_PART],
                               capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stderr, "")
        lines = r.stdout.split("-- /sys/class/drm\n", 1)
        self.assertTrue(lines[0].startswith("-- /dev/dri\n"), r.stdout)
        self.assertEqual("-- /sys/class/drm\n" + lines[1], self.GPU + self.DAPM)


def kit_entries(spec: dict) -> dict:
    """A kit's spec (KIT changed) as the builder reads it: testkit.kit_entries on the device's default slot."""
    device = h700.load_device_record(h700.load_pins())
    slot = h700.load_default(os.path.join(DEVICE, "default.json"), device)["default"]
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, testkit.KIT_FILE), "w") as fh:
            json.dump(spec, fh)
        return testkit.kit_entries(testkit.load_kit(tmp, os.path.basename(DEVICE)), device, h700, slot)


def kit_with(entries: list) -> dict:
    """KIT with these entries (its README kept)."""
    with open(os.path.join(KIT, testkit.KIT_FILE)) as fh:
        spec = json.load(fh)
    spec["entries"] = entries
    return spec


class SoakEntries(unittest.TestCase):
    """One entry, 31 boots: what a soak kit needs from the builder and sequence.sh."""

    def spec(self, readme=None):
        """KIT with one entry, soak, 31 boots on the default pair."""
        with open(os.path.join(KIT, testkit.KIT_FILE)) as fh:
            spec = json.load(fh)
        spec["name"] = "soak"
        spec["entries"] = [{"name": "soak", "args": [], "boots": 31}]
        spec["readme"] = readme or ["PaperPlane soak test for the RG SP", "", "@BOOTS@ boots in all.",
                                    "", "Boot logs are in the logs folder."]
        return spec

    def load_spec(self, spec):
        return kit_entries(spec)

    def test_accepted_with_its_counts(self):
        entries = self.load_spec(self.spec())
        self.assertEqual([(e["name"], e["boots"]) for e in entries["entries"]], [("soak", 31)])
        self.assertEqual(testkit.readme_text(entries), "PaperPlane soak test for the RG SP\n\n32 boots in all.\n\n"
                                                    "Boot logs are in the logs folder.\n")
        files = testkit.sequence_files(entries)
        self.assertEqual(files["extlinux/sequence.txt"], b"soak 31\n")
        self.assertEqual(files["extlinux/sequence.state"], b"soak 0 0 pending\n")

    def test_limits(self):
        for boots in (0, 100):
            spec = self.spec()
            spec["entries"][0]["boots"] = boots
            with self.assertRaisesRegex(common.BuildError, r"boots must be 1-99"):
                self.load_spec(spec)
        with self.assertRaisesRegex(common.BuildError, r"placeholder left"):
            testkit.readme_text(self.load_spec(self.spec(["@SOMETHING@"])))

    def test_sequence_sh_counts_31_boots_then_stays(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "extlinux")
            os.makedirs(d)
            entry = "LABEL small2-lz4\n  LINUX /Image-small2.lz4\n  FDT /rg-sp-hdmi.dtb\n  APPEND x\n"
            for name, text in (("extlinux.conf", entry), ("extlinux.conf.small2-lz4", entry),
                               ("sequence.txt", "small2-lz4 31\n"), ("sequence.state", "small2-lz4 0 0 pending\n")):
                with open(os.path.join(d, name), "w") as fh:
                    fh.write(text)
            outs = []
            for i, (drawn, setup) in enumerate([(1, 1)] + [(1, 0)] * 32 + [(0, 0)]):
                r = subprocess.run(["/bin/dash", os.path.join(LIB, "sequence.sh"), "step", d, "small2-lz4",
                                    str(drawn), str(setup)], capture_output=True, text=True, timeout=30,
                                   env={"PATH": HOST_PATH, "PAPERPLANE_PATH": HOST_PATH, "PAPERPLANE_LIB": LIB,
                                        "PAPERPLANE_DEVICE_FACTS": FACTS})
                self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
                outs.append(r.stdout.strip())
            self.assertEqual(outs[0], "position=1/1 entry=small2-lz4 boots=0/31 counted=no (card setup boot) "
                                      "next=small2-lz4")
            self.assertEqual(outs[1], "position=1/1 entry=small2-lz4 boots=1/31 counted=yes next=small2-lz4")
            self.assertEqual(outs[31], "position=1/1 entry=small2-lz4 boots=31/31 counted=yes next=small2-lz4 "
                                       "sequence finished")
            self.assertEqual(outs[32], "position=1/1 entry=small2-lz4 boots=31/31 counted=no (entry done) "
                                       "next=small2-lz4 sequence finished")
            self.assertTrue(outs[33].endswith("sequence finished"))
            self.assertEqual(read(os.path.join(d, "sequence.state")), "small2-lz4 31 0 done\n")
            self.assertEqual(read(os.path.join(d, "extlinux.conf")), entry)
            self.assertEqual(sorted(os.listdir(d)), ["extlinux.conf", "extlinux.conf.small2-lz4", "sequence.state",
                                                     "sequence.txt"])


# The logger's sequence_record (boot-record.sh, system/'s; with the device's facts: PP_CAP_SEQUENCE, PP_SEQ_DIR),
# run alone against a fake root and BOOT: what the logger does at each record with BOOT mounted.
SEQUENCE_RECORD = ('. "$PAPERPLANE_LIB/common.sh"; device_facts; SEQUENCE_STATUS=$RUN_DIR/sequence; '
                   'SEQUENCE_DONE=$RUN_DIR/sequence.done; LIB=$PAPERPLANE_LIB; BOOT_MNT=$BOOT_MNT_TEST; '
                   'eval "$(sed -n \'/^entry_record() {/,/^}/p;/^sequence_record() {/,/^}/p\' '
                   '"$PAPERPLANE_LIB/boot-record.sh")"; '
                   'RECORD_WHY=$1; sequence_record; cat "$SEQUENCE_STATUS"')


class RestartsCount(unittest.TestCase):
    """A kit's 15 boots through the logger's sequence_record and sequence.sh: the set-up boot and plain 2-6 power off, hwtest 7-9 power off, restart
    10-14 end in a restart from the menu (record shutdown-reboot, shutdown.sh reboot) and 15 powers
    off. A restart counts as a boot: sequence_record steps at any shutdown-* record."""

    def test_plain_hwtest_and_restart_entries(self):
        entries = kit_entries(kit_with([{"name": "plain", "args": [], "boots": 5},
                                        {"name": "hwtest", "args": ["pp_hwtest=1"], "boots": 3},
                                        {"name": "restart", "args": [], "boots": 6}]))
        with tempfile.TemporaryDirectory() as root:
            boot = os.path.join(root, "boot")
            ext = os.path.join(boot, "extlinux")
            os.makedirs(ext)
            files = {f"extlinux.conf.{e['name']}": f"LABEL {e['name']}\n  LINUX /{e['kernel']}\n  FDT /{e['dtb']}\n"
                     f"  APPEND x{' ' + ' '.join(e['args']) if e['args'] else ''} pp_entry={e['name']}\n"
                     for e in entries["entries"]}
            files["extlinux.conf"] = files["extlinux.conf.plain"]
            for name, data in testkit.sequence_files(entries).items():
                files[os.path.basename(name)] = data.decode()
            for name, text in files.items():
                with open(os.path.join(ext, name), "w") as fh:
                    fh.write(text)
            run = os.path.join(root, "run", "paperplane")
            os.makedirs(os.path.join(root, "proc"))
            env = {"PAPERPLANE_ROOT": root, "PAPERPLANE_LIB": LIB, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_PATH": HOST_PATH, "PATH": HOST_PATH,
                   "BOOT_MNT_TEST": boot}
            ran, lines = [], []
            for n in range(1, 18):
                why = "shutdown-reboot" if 10 <= n <= 14 else "shutdown-poweroff"
                conf = read(os.path.join(ext, "extlinux.conf"))
                append = conf.splitlines()[3].split()[1:]
                entry = conf.splitlines()[0].split()[1]
                ran.append((n, entry, "pp_hwtest=1" in append))
                with open(os.path.join(root, "proc", "cmdline"), "w") as fh:
                    fh.write("root=/dev/mmcblk0p2 " + " ".join(append) + "\n")
                shutil.rmtree(run, ignore_errors=True)
                os.makedirs(run)
                with open(os.path.join(run, "menu_first_draw"), "w") as fh:
                    fh.write("0.66\n")
                if n == 1:
                    with open(os.path.join(run, "games_setup"), "w") as fh:
                        fh.write("made\n")
                # A record before the power-off or restart only reads where the card is.
                r = subprocess.run(["/bin/dash", "-c", SEQUENCE_RECORD, "rec", "settled"], env=env, capture_output=True,
                                   text=True, timeout=30, stdin=subprocess.DEVNULL)
                self.assertTrue(r.stdout.endswith("(counted at power-off)\n"), r.stdout + r.stderr)
                r = subprocess.run(["/bin/dash", "-c", SEQUENCE_RECORD, "rec", why], env=env, capture_output=True,
                                   text=True, timeout=30, stdin=subprocess.DEVNULL)
                self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
                lines.append(r.stdout.strip())
            entry_of = {n: e for n, e, _h in ran}
            self.assertEqual([n for n, e, _h in ran if e == "plain"], [1, 2, 3, 4, 5, 6])
            self.assertEqual([n for n, e, _h in ran if e == "hwtest"], [7, 8, 9])
            self.assertEqual([n for n, e, _h in ran if e == "restart"], list(range(10, 18)))
            self.assertEqual([n for n, _e, h in ran if h], [7, 8, 9], "pp_hwtest=1 on the hwtest boots only")
            self.assertEqual(lines[0], "position=1/3 entry=plain boots=0/5 counted=no (card setup boot) next=plain")
            self.assertEqual(lines[5], "position=1/3 entry=plain boots=5/5 counted=yes next=hwtest switched=yes")
            self.assertEqual(lines[8], "position=2/3 entry=hwtest boots=3/3 counted=yes next=restart switched=yes")
            for n in range(10, 15):
                self.assertEqual(lines[n - 1], f"position=3/3 entry=restart boots={n - 9}/6 counted=yes next=restart",
                                 f"boot {n} ends in a restart and counts")
            self.assertEqual(lines[14], "position=3/3 entry=restart boots=6/6 counted=yes next=restart "
                                        "sequence finished")
            self.assertEqual(lines[15], "position=3/3 entry=restart boots=6/6 counted=no (entry done) next=restart "
                                        "sequence finished")
            self.assertEqual(read(os.path.join(ext, "sequence.state")),
                             "plain 5 0 done\nhwtest 3 0 done\nrestart 6 0 done\n")
            self.assertEqual(entry_of[15], "restart")
            self.assertEqual(testkit.readme_text(entries).count("@"), 0)
            self.assertIn("15 boots.", testkit.readme_text(entries))

    def test_hwtest_then_games_with_a_restart(self):
        """A kit's 8 boots: the set-up boot 1 and hwtest 2-3 (pp_hwtest=1), games 4-8;
        boot 7 ends in a restart, boot 8 follows it and powers off."""
        entries = kit_entries(kit_with([{"name": "hwtest", "args": ["pp_hwtest=1"], "boots": 2},
                                        {"name": "games", "args": [], "boots": 5}]))
        with tempfile.TemporaryDirectory() as root:
            boot = os.path.join(root, "boot")
            ext = os.path.join(boot, "extlinux")
            os.makedirs(ext)
            files = {f"extlinux.conf.{e['name']}": f"LABEL {e['name']}\n  LINUX /{e['kernel']}\n  FDT /{e['dtb']}\n"
                     f"  APPEND x{' ' + ' '.join(e['args']) if e['args'] else ''} pp_entry={e['name']}\n"
                     for e in entries["entries"]}
            files["extlinux.conf"] = files["extlinux.conf.hwtest"]
            for name, data in testkit.sequence_files(entries).items():
                files[os.path.basename(name)] = data.decode()
            for name, text in files.items():
                with open(os.path.join(ext, name), "w") as fh:
                    fh.write(text)
            run = os.path.join(root, "run", "paperplane")
            os.makedirs(os.path.join(root, "proc"))
            env = {"PAPERPLANE_ROOT": root, "PAPERPLANE_LIB": LIB, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_PATH": HOST_PATH, "PATH": HOST_PATH,
                   "BOOT_MNT_TEST": boot}
            ran, lines = [], []
            for n in range(1, 10):
                why = "shutdown-reboot" if n == 7 else "shutdown-poweroff"
                conf = read(os.path.join(ext, "extlinux.conf"))
                append = conf.splitlines()[3].split()[1:]
                ran.append((n, conf.splitlines()[0].split()[1], "pp_hwtest=1" in append))
                with open(os.path.join(root, "proc", "cmdline"), "w") as fh:
                    fh.write("root=/dev/mmcblk0p2 " + " ".join(append) + "\n")
                shutil.rmtree(run, ignore_errors=True)
                os.makedirs(run)
                with open(os.path.join(run, "menu_first_draw"), "w") as fh:
                    fh.write("0.66\n")
                if n == 1:
                    with open(os.path.join(run, "games_setup"), "w") as fh:
                        fh.write("made\n")
                r = subprocess.run(["/bin/dash", "-c", SEQUENCE_RECORD, "rec", why], env=env, capture_output=True,
                                   text=True, timeout=30, stdin=subprocess.DEVNULL)
                self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
                lines.append(r.stdout.strip())
            self.assertEqual([n for n, e, _h in ran if e == "hwtest"], [1, 2, 3])
            self.assertEqual([n for n, e, _h in ran if e == "games"], [4, 5, 6, 7, 8, 9])
            self.assertEqual([n for n, _e, h in ran if h], [1, 2, 3], "pp_hwtest=1 on the hwtest boots only")
            self.assertEqual(lines[0], "position=1/2 entry=hwtest boots=0/2 counted=no (card setup boot) next=hwtest")
            self.assertEqual(lines[2], "position=1/2 entry=hwtest boots=2/2 counted=yes next=games switched=yes")
            self.assertEqual(lines[6], "position=2/2 entry=games boots=4/5 counted=yes next=games",
                             "boot 7 ends in a restart and counts")
            self.assertEqual(lines[7], "position=2/2 entry=games boots=5/5 counted=yes next=games sequence finished")
            self.assertIn("8 boots.", testkit.readme_text(entries))

    def test_the_restart_word_on_screen_only(self):
        """shutdown.sh: "Restarting" on the console at a restart (the RG SP's fact); the record name stays
        shutdown-reboot and the request word stays reboot. The word is a device fact, the RG SP runs system/'s
        shutdown.sh (no overlay copy), and shutdown.sh prints the word it is given."""
        text = read(os.path.join(LIB, "shutdown.sh"))
        self.assertEqual(text, read(os.path.join(SYSTEM, "lib", "paperplane", "shutdown.sh")))
        self.assertFalse(os.path.exists(os.path.join(OVERLAY, "lib", "paperplane", "shutdown.sh")))
        self.assertIn("    reboot) action=reboot; word=${PP_RESTART_WORD:-} ;;\n", text)
        self.assertNotIn("Rebooting", text)
        self.assertNotIn("Restarting", text)
        self.assertIn('"$LIB/logger.sh" once "shutdown-$action"', text)
        self.assertIn('"$BUSYBOX" "$action" -f', text)
        self.assertIn("            poweroff|reboot)\n", read(os.path.join(LIB, "boot.sh")))
        self.assertIn("PP_RESTART_WORD='Restarting'\n", read(FACTS))
        # The chips' words (chips/<chip>/chip.json device_defaults, restart_word).
        self.assertEqual(h700.common.device_data(ROOT, "a10mini-v4")["facts"]["PP_RESTART_WORD"], "Rebooting",
                         "the V4's stays")
        self.assertEqual(h700.common.device_data(ROOT, os.path.basename(DEVICE))["facts"]["PP_RESTART_WORD"],
                         "Restarting")


class SoakImage(unittest.TestCase):
    """A stand-in image (tests/integration/test_h700_image.py's stand-ins) from a one-entry, 31-boot test kit:
    the sequence files, the README, and the stamped init and boot.sh on its root."""

    @classmethod
    def setUpClass(cls):
        cls.img = load("test_h700_image", "tests/integration/test_h700_image.py")
        cls.img.need_tools()
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.inputs = cls.img.Inputs(cls.tmpdir.name)

        def change(spec):
            spec["name"] = "soak"
            spec["entries"] = [dict(spec["entries"][0], boots=31)]
            spec["readme"] = ["Soak test", "@BOOTS@ boots in all."]
        kit = cls.inputs.kit(change)
        out = os.path.join(cls.tmpdir.name, "out")
        cls.manifest = cls.img.quiet_build(cls.inputs, out, os.path.join(cls.tmpdir.name, "work"), kit)
        for key, value in cls.img.read_image(os.path.join(out, cls.manifest["image"])).items():
            setattr(cls, key, value)
        with open(os.path.join(kit, testkit.KIT_FILE)) as fh:
            cls.first = json.load(fh)["entries"][0]["name"]

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def root_file(self, path):
        self.assertIn(path, self.tree)
        return self.fs.read(self.tree[path])

    def test_boot_files(self):
        self.assertEqual(self.fat["README.txt"].decode(), "Soak test\n32 boots in all.\n")
        self.assertEqual(self.fat["extlinux/sequence.txt"].decode(), f"{self.first} 31\n")
        self.assertEqual(self.fat["extlinux/extlinux.conf"], self.fat[f"extlinux/extlinux.conf.{self.first}"])

    def test_stamped_files_on_the_root(self):
        # The start-up and record scripts are system/'s (ppwifi below).
        for rel, mode in (("init", 0o755), ("lib/paperplane/boot.sh", 0o755), ("lib/paperplane/logger.sh", 0o755),
                          ("lib/paperplane/boot-record.sh", 0o755), ("lib/paperplane/startup-record.sh", 0o755),
                          ("lib/paperplane/common.sh", 0o644), ("lib/paperplane/shutdown.sh", 0o755)):
            self.assertEqual(self.root_file("/" + rel), read(os.path.join(SYSTEM, rel)).encode(), rel)
            self.assertEqual(self.fs.inode(self.tree["/" + rel])["mode"] & 0o777, mode, rel)
        # reboottest is a test kit's only, never on this image's root.
        self.assertNotIn("/lib/paperplane/reboottest", self.tree)
        # No copy of a system/ file left; ppwifi is system/'s, 0755.
        self.assertEqual(self.manifest["root"]["device_overlay_replaces"], [])
        self.assertEqual(self.root_file("/lib/paperplane/ppwifi"), read(os.path.join(SYSTEM, "lib/paperplane/ppwifi")).encode())
        self.assertEqual(self.fs.inode(self.tree["/lib/paperplane/ppwifi"])["mode"] & 0o777, 0o755)

# ----------------------------------------------------------------------- sleep record ---
# The logger's sleep sections (lib/paperplane/sleep-record.sh, system/'s; ppwifi's probe retry is in
# tests/behaviour/test_h700_wifi.py), against fake roots, in the record's own spelling.
# Every name below (wakeup sources, interrupts, register values) is made up in the shapes Linux 7.2 writes; the
# code assumes none of them.
SLEEP_PART = ('. "$PAPERPLANE_LIB/common.sh"; . "$PAPERPLANE_LIB/startup-record.sh"; . "$PAPERPLANE_LIB/sleep-record.sh"; '
              'RECORD_WHY=$1; shift; "$@"')
STUB_WORDS = ["0x0700010c", "0x07000110", "0x07000114", "0x07000118", "0x0700011c", "0x07000120", "0x07000124",
              "0x07000128", "0x0700012c", "0x07000130", "0x07000134", "0x07000138", "0x0700013c"]
# The stand-in BusyBox: devmem prints as BusyBox 1.37's devmem.c does ("0x%0*llX", upper case), and
# counts its calls; anything else exits 9.
FAKE_DEVMEM = r"""#!/bin/sh
[ "$1" = devmem ] || exit 9
echo "$2" >>"$FAKE_DEVMEM_LOG"
case $2 in
    0x0700010c|0x0700013c) echo 0x00000070 ;;
    0x07000110) echo 0x0000009C ;;
    0x07000114) echo 0x0A1B2C3D ;;
    0x07000118) exit 1 ;;
    *) echo 0x00000000 ;;
esac
"""
FAKE_DMESG = """#!/bin/sh
echo '[    5.000000] something else'
echo '[    6.447049] PM: suspend entry (deep)'
echo '[    6.600000] pp_boot: resume cntfrq=24000000 cnt_suspend=1 cnt_resume=2 asleep_ms=0 error=0'
echo '[    6.951900] PM: suspend exit'
"""
INTERRUPTS = ("           CPU0       CPU1       CPU2       CPU3       \n"
              " 11:      12345       2345       1111        999     GICv2  30 Level     arch_timer\n"
              " 52:          3          0          0          0  sunxi_pio_edge   7 Edge      gpio-keys-lid\n"
              "IPI0:       100        101        102        103       Rescheduling interrupts\n")


class SleepRecord(unittest.TestCase):
    write, drawn, sys_snapshot = LoggerParts.write, LoggerParts.drawn, LoggerParts.sys_snapshot

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        for d in ("run/paperplane", "proc", "dev", "stubs"):
            os.makedirs(os.path.join(self.root, d))
        self.write("proc/uptime", "17.63 40.00\n")
        self.write("proc/interrupts", INTERRUPTS)
        self.write("sys/power/mem_sleep", "s2idle [deep]\n")
        self.write("sys/power/state", "freeze mem\n")
        self.write("sys/power/pm_async", "1\n")
        for name, value in (("success", "1"), ("fail", "0"), ("failed_freeze", "0"), ("last_failed_dev", ""),
                            ("last_failed_errno", "0"), ("last_failed_step", "")):
            self.write(f"sys/power/suspend_stats/{name}", value + "\n")
        for n, (name, ev, wk, ac) in enumerate((("axp20x-pek", 4, 1, 4), ("gpio-keys-lid", 0, 0, 0),
                                                 ("some source, with spaces", 2, 0, 2))):
            for key, value in (("event_count", ev), ("wakeup_count", wk), ("active_count", ac), ("name", name)):
                self.write(f"sys/class/wakeup/wakeup{n}/{key}", f"{value}\n")
        self.write("stubs/busybox", FAKE_DEVMEM)
        self.write("stubs/dmesg", FAKE_DMESG)
        for name in ("busybox", "dmesg"):
            os.chmod(os.path.join(self.root, "stubs", name), 0o755)
        self.devmem_log = os.path.join(self.root, "devmem.log")

    def run_part(self, why, *cmd, shell="/bin/dash"):
        env = {"PAPERPLANE_ROOT": self.root, "PAPERPLANE_LIB": LIB, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_BUSYBOX": os.path.join(self.root, "stubs", "busybox"),
               "PAPERPLANE_PATH": os.path.join(self.root, "stubs") + ":" + HOST_PATH, "PATH": HOST_PATH,
               "FAKE_DEVMEM_LOG": self.devmem_log}
        r = subprocess.run([shell, "-c", SLEEP_PART, "part", why] + list(cmd), env=env, capture_output=True,
                           text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual(r.stderr, "")
        return r

    READ = ("mem_sleep=s2idle [deep]\nstate=freeze mem\npm_async=1\npm_wakeup_irq=absent\n"
            "suspend_stats/fail=0\nsuspend_stats/failed_freeze=0\nsuspend_stats/last_failed_dev=-\n"
            "suspend_stats/last_failed_errno=0\nsuspend_stats/last_failed_step=-\nsuspend_stats/success=1\n"
            "wakeup wakeup0 event_count=4 wakeup_count=1 active_count=4 name=axp20x-pek\n"
            "wakeup wakeup1 event_count=0 wakeup_count=0 active_count=0 name=gpio-keys-lid\n"
            "wakeup wakeup2 event_count=2 wakeup_count=0 active_count=2 name=some source, with spaces\n"
            + "".join("irq " + line + "\n" for line in INTERRUPTS.splitlines()))
    PM = ("[    6.447049] PM: suspend entry (deep)\n"
          "[    6.600000] pp_boot: resume cntfrq=24000000 cnt_suspend=1 cnt_resume=2 asleep_ms=0 error=0\n"
          "[    6.951900] PM: suspend exit\n")
    STUB = ("read=17.63 record=initial\nsuspends_before_read=1\n0x0700010c=0x00000070\n0x07000110=0x0000009c\n"
            "0x07000114=0x0a1b2c3d\n0x07000118=unreadable\n"
            + "".join(f"{a}=0x00000000\n" for a in STUB_WORDS[4:12]) + "0x0700013c=0x00000070\n")

    def test_nothing_before_the_first_frame(self):
        for fn in ("sleep_state", "stub_registers"):
            self.assertEqual(self.run_part("initial", fn).stdout, "not read yet (read after the first frame)\n", fn)
        self.assertFalse(os.path.exists(self.devmem_log), "devmem never runs before the first frame")
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "run", "paperplane"))), [])

    def test_sleep_state_first_and_current_read(self):
        self.drawn()
        before = self.sys_snapshot()
        first = self.run_part("initial", "sleep_state").stdout
        self.assertEqual(first, "read=17.63 record=initial\n" + self.READ + self.PM)
        self.write("proc/uptime", "30.01 60.00\n")
        self.write("sys/power/suspend_stats/success", "2\n")
        self.write("sys/power/pm_wakeup_irq", "")   # CONFIG_PM_SLEEP_DEBUG: the file is there, nothing recorded
        later = self.run_part("shutdown-poweroff", "sleep_state").stdout
        self.assertEqual(later, "read=17.63 record=initial\n" + self.READ + "read=30.01 record=shutdown-poweroff\n"
                         + self.READ.replace("pm_wakeup_irq=absent", "pm_wakeup_irq=none")
                         .replace("success=1", "success=2") + self.PM)
        self.write("sys/power/pm_wakeup_irq", "52\n")
        self.assertIn("\npm_wakeup_irq=52\n", self.run_part("settled", "sleep_state").stdout)
        self.assertEqual({k: v for k, v in self.sys_snapshot().items() if "pm_wakeup_irq" not in k and
                          "suspend_stats/success" not in k},
                         {k: v for k, v in before.items() if "suspend_stats/success" not in k},
                         "nothing in sysfs written or touched by the logger")

    def test_unreadable_and_missing(self):
        self.drawn()
        os.unlink(os.path.join(self.root, "proc", "interrupts"))
        os.unlink(os.path.join(self.root, "sys", "power", "pm_async"))
        out = self.run_part("initial", "sleep_state").stdout
        self.assertIn("\npm_async=?\n", out)
        self.assertIn("\ninterrupts=unreadable\n", out)
        self.assertNotIn("\nirq ", out)

    def test_stub_registers_once_per_boot(self):
        self.drawn()
        out = self.run_part("initial", "stub_registers").stdout
        self.assertEqual(out, self.STUB)
        with open(self.devmem_log) as fh:
            self.assertEqual(fh.read().split(), STUB_WORDS, "13 words, 0x0700010c to 0x0700013c, step 4, with devmem")
        self.write("proc/uptime", "40.00 80.00\n")
        self.assertEqual(self.run_part("shutdown-poweroff", "stub_registers").stdout, self.STUB, "kept for the boot")
        with open(self.devmem_log) as fh:
            self.assertEqual(len(fh.read().split()), 13, "read once per boot")

    def test_wifi_host_node(self):
        node = os.path.join(self.root, "proc", "device-tree", "soc", "mmc@4021000")
        self.assertEqual(self.run_part("settled", "wifi_host").stdout, "node=missing\n")
        os.makedirs(node)
        self.assertEqual(self.run_part("settled", "wifi_host").stdout, "node=present\nstatus=none\n")
        with open(os.path.join(node, "status"), "wb") as fh:
            fh.write(b"okay\0")
        self.assertEqual(self.run_part("settled", "wifi_host").stdout, "node=present\nstatus=okay\n")

    def test_the_contract_headings(self):
        """The two headings verbatim."""
        text = read(os.path.join(LIB, "sleep-record.sh"))
        for heading in ("sleep state (/sys/power, wakeup sources, interrupts; read only)",
                        "wifi host (device tree, read only)", "wifi summary"):
            self.assertIn(f"section '{heading}'", text)
        # The stub's heading names the first and last of the device's addresses (PP_SLEEP_STUB_REGS): here the RG
        # SP's.
        code = ('. "$PAPERPLANE_LIB/common.sh"; . "$PAPERPLANE_LIB/startup-record.sh"; . "$PAPERPLANE_LIB/sleep-record.sh"; '
                'section() { printf "%s\\n" "$1"; }; sleep_sections')
        for shell in ("/bin/dash", "/bin/bash"):
            r = subprocess.run([shell, "-c", code], capture_output=True, text=True, timeout=30,
                               env={"PAPERPLANE_LIB": LIB, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_PATH": HOST_PATH,
                                    "PATH": HOST_PATH, "PPWIFI_DEVICE_CONF": FACTS})
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            self.assertEqual(r.stdout.splitlines(), [
                "sleep state (/sys/power, wakeup sources, interrupts; read only)",
                "suspend stub registers (RTC 0x0700010c-0x0700013c, read once per boot)",
                "wifi host (device tree, read only)", "wifi summary"], shell)

    def test_the_record_calls_them_once(self):
        text = read(os.path.join(LIB, "boot-record.sh"))
        self.assertIn('. "$LIB/startup-record.sh"; . "$LIB/sleep-record.sh"\n', text)
        body = text[text.index("compose_txt() {"):]
        body = body[:body.index("\n}\n")]
        self.assertEqual(body.count("sleep_sections"), 1)
        self.assertLess(body.index("sleep_sections"), body.index("section 'dmesg' dmesg"))

    def test_nothing_written_to_sysfs_or_mem(self):
        code = "\n".join(l for l in read(os.path.join(LIB, "sleep-record.sh")).splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertNotRegex(code, r'>\s*"?\$\{?(SYS|POWER_SYS|WAKEUP_DIR|WIFI_HOST_NODE|PROC|DEV|d|f)\b')
        self.assertEqual(re.findall(r'"\$BUSYBOX" (\S+) (\S+) (\S+)', code), [("devmem", '"$a"', "32")],
                         "devmem only reads (address and width, no value)")

    def test_under_the_images_busybox(self):
        if not docker_ready():
            raise unittest.SkipTest(f"no docker or {DOCKER_IMAGE}")
        self.drawn()
        os.makedirs(os.path.join(self.root, "proc", "device-tree", "soc", "mmc@4021000"))
        self.write("proc/device-tree/soc/mmc@4021000/status", "okay")
        script = r"""
BB=/x/bb; mkdir -p $BB; cp /in/busybox $BB/busybox
for a in sh cat grep; do ln -s busybox $BB/$a; done
cp -r /in/root /x/root
sed -i "1s|.*|#!$BB/sh|" /x/root/stubs/busybox /x/root/stubs/dmesg
export PAPERPLANE_ROOT=/x/root PAPERPLANE_LIB=/in/lib PAPERPLANE_DEVICE_FACTS=/in/paperplane-device PAPERPLANE_PATH=/x/root/stubs:$BB PATH=$BB
export PAPERPLANE_BUSYBOX=/x/root/stubs/busybox FAKE_DEVMEM_LOG=/x/devmem.log
$BB/sh -c "$1" part initial sleep_state
echo "== stub"; $BB/sh -c "$1" part initial stub_registers
echo "== host"; $BB/sh -c "$1" part initial wifi_host
"""
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            os.makedirs(os.path.join(inp, "lib"))
            pinned_busybox(os.path.join(inp, "busybox"))
            shutil.copy(FACTS, os.path.join(inp, "paperplane-device"))
            for name in ("common.sh", "startup-record.sh", "sleep-record.sh"):
                shutil.copy(os.path.join(LIB, name), os.path.join(inp, "lib"))
            shutil.copytree(self.root, os.path.join(inp, "root"))
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                                "none", "--tmpfs", "/x:exec", "--name", f"pp-h700-s1-sleep-{os.getpid()}", "-v",
                                f"{inp}:/in:ro", DOCKER_IMAGE, "/in/busybox", "sh", "-c", script, "t", SLEEP_PART],
                               capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stderr, "")
        # BusyBox's ash runs its own dmesg applet before anything on PATH, so the stand-in dmesg is not
        # reached here; the container's kernel log is not readable (the error goes to /dev/null), so the
        # PM lines are absent. They are checked under dash above.
        self.assertEqual(r.stdout, "read=17.63 record=initial\n" + self.READ + "== stub\n" + self.STUB
                         + "== host\nnode=present\nstatus=okay\n")


# One test word, pp_testlog=1, for every test-only part of the record. The logger's own definitions (logger.sh up
# to its main part) run against a fake root; the record with the word, without it, and with a later pp_testlog=0,
# under dash here and under the image's BusyBox in Docker. The record's regulators are chip-wide, the RG34XX's
# three (chips/h700/chip.json record.regulators).
TESTLOG_SECTIONS = ("leds (/sys/class/leds, read only)", "vdd-dram vdd-gpu-sys vdd-cpu and pp_boot", "clocks: display, video PLL, SD",
                    "SD hosts (debugfs ios)", "power supplies (uevent)", "sound card 0",
                    "gpu (read only, after the first frame)",
                    "sound: DAPM widgets (debugfs asoc, read only, after the first frame)",
                    "sleep state (/sys/power, wakeup sources, interrupts; read only)",
                    "suspend stub registers (RTC 0x0700010c-0x0700013c, read once per boot)",
                    "wifi host (device tree, read only)", "power state (/sys/class/power_supply, read only)")
PLAIN_SECTIONS = ("backlight", "power supply", "sd tuning cache", "wifi status", "/proc/cmdline",
                  "pstore from the previous boot", "dmesg")
TESTLOG_SCRIPT = r"""
. "$PAPERPLANE_LIB/logger-defs.sh"
BOOT_NO=7; BUILD_ID=pp-00000000
compose_txt "$1" 2>&1
echo "== reads"
clock_mark() { echo clock_mark; }; read_loader() { echo read_loader; }; read_bootstage() { echo read_bootstage; }
RECORD_NOW=0; record_on && RECORD_NOW=1
for RECORD_WHY in initial shutdown-poweroff; do
    echo "-- $RECORD_WHY"
    . "$PAPERPLANE_LIB/gate.sh"
done
:
"""


class TestLogSwitch(unittest.TestCase):
    """pp_testlog=1: the record's test-only sections and reads only with the word; the testlog= line always. The
    logger writes a record on a test boot only (TestBootOnly), and also after a failure: compose_txt's off case is
    that record, with the loader's hash and boot stages at a power-off or restart only. The record_why= line
    always."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lib = os.path.join(self.tmp.name, "lib")
        os.makedirs(self.lib)
        for name in ("common.sh", "startup-record.sh", "sleep-record.sh", "boot-record.sh"):
            shutil.copy(os.path.join(LIB, name), self.lib)
        text = read(os.path.join(LIB, "logger.sh"))
        cut = text.index('read_first_line "$BUILD_ID_FILE"\nBUILD_ID=')
        with open(os.path.join(self.lib, "logger-defs.sh"), "w") as fh:
            fh.write(text[:cut] + "record_parts\n")
        # The reads are boot-record.sh's record_reads, which write_record calls for a record only (RECORD_NOW 1),
        # before BOOT is mounted.
        self.assertIn('    if [ "$RECORD_NOW" = 1 ]; then\n        record_parts\n        record_reads\n', text)
        with open(os.path.join(self.lib, "gate.sh"), "w") as fh:
            fh.write('[ "$RECORD_NOW" = 1 ] && record_reads\n')

    def root(self, name, cmdline):
        root = os.path.join(self.tmp.name, name)
        for d in ("run/paperplane", "proc", "dev", "stubs"):
            os.makedirs(os.path.join(root, d))
        files = {"proc/cmdline": cmdline + "\n", "proc/uptime": "17.63 40.00\n", "proc/interrupts": INTERRUPTS,
                 "proc/timer_list": "Timer List\nX\nnow at 17630000000 nsecs\n",
                 "run/paperplane/menu_first_draw": "0.60\n", "run/paperplane/backlight": "path=x found\n",
                 "sys/power/mem_sleep": "s2idle [deep]\n", "sys/power/suspend_stats/success": "0\n",
                 "sys/class/power_supply/battery/type": "Battery\n",
                 "sys/class/power_supply/battery/capacity": "70\n",
                 "sys/class/leds/led-a/brightness": "0\n",
                 "stubs/busybox": "#!/bin/sh\n[ \"$1\" = devmem ] && echo 0x00000000\n",
                 "stubs/dmesg": "#!/bin/sh\necho '[    0.000000] pp_boot: cntfrq=24000000'\n"}
        if name in self.FAILURES:
            files["run/paperplane/failure"] = self.FAILURES[name]
        for rel, text in files.items():
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)
        for name in ("busybox", "dmesg"):
            os.chmod(os.path.join(root, "stubs", name), 0o755)
        return root

    CASES = (("on", "root=/dev/mmcblk0p2 pp_testlog=1 pp_entry=test-a"), ("off", "root=/dev/mmcblk0p2 pp_entry=plain"),
             ("last", "root=/dev/mmcblk0p2 pp_testlog=1 pp_testlog=0"), ("failure", "root=/dev/mmcblk0p2"),
             ("onfailure", "root=/dev/mmcblk0p2 pp_testlog=1"))
    # What failed this boot (common.sh FAILURE_FILE), one word a line, a repeat included.
    FAILURES = {"failure": "frontend-exit\nfrontend-exit\nfrontend-failed\n", "onfailure": "fatal\n"}
    WHY = {"on": "testlog", "off": "none", "last": "none", "failure": "failure (frontend-exit,frontend-failed)",
           "onfailure": "testlog, failure (fatal)"}

    def check(self, case, out):
        record, reads = out.split("== reads\n", 1)
        on = case in ("on", "onfailure")
        self.assertIn(f"\ntestlog={'on' if on else 'off'}\nrecord_why={self.WHY[case]}\n", record)
        for heading in TESTLOG_SECTIONS:
            self.assertEqual(f"\n== {heading} ==\n" in record, on, heading)
        for heading in PLAIN_SECTIONS:
            self.assertIn(f"\n== {heading} ==\n", record)
        if on:
            self.assertEqual(reads, "-- initial\nclock_mark\nread_loader\nread_bootstage\n"
                                    "-- shutdown-poweroff\nclock_mark\nread_loader\nread_bootstage\n")
        elif case == "failure":
            self.assertEqual(reads, "-- initial\n-- shutdown-poweroff\nread_loader\nread_bootstage\n",
                             "a failure's record without the word: as before step 1, at a power-off only")
        else:
            self.assertEqual(reads, "-- initial\n-- shutdown-poweroff\n",
                             "without the word: never the loader's hash or stages")

    def test_under_dash(self):
        for case, cmdline in self.CASES:
            root = self.root(case, cmdline)
            env = {"PAPERPLANE_ROOT": root, "PAPERPLANE_LIB": self.lib, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_BUSYBOX": os.path.join(root, "stubs", "busybox"),
                   "PAPERPLANE_PATH": os.path.join(root, "stubs") + ":" + HOST_PATH, "PATH": HOST_PATH}
            r = subprocess.run(["/bin/dash", "-c", TESTLOG_SCRIPT, "t", "settled"], env=env, capture_output=True,
                               text=True, timeout=60, stdin=subprocess.DEVNULL)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            with self.subTest(case=case):
                self.check(case, r.stdout)

    def test_under_the_images_busybox(self):
        if not docker_ready():
            raise unittest.SkipTest(f"no docker or {DOCKER_IMAGE}")
        script = r"""
BB=/x/bb; mkdir -p $BB; cp /in/busybox $BB/busybox; $BB/busybox --install -s $BB
for c in on off last failure onfailure; do
    cp -r /in/$c /x/$c
    for f in /x/$c/stubs/*; do sed -i "1s|.*|#!$BB/sh|" "$f"; done
    echo "=== $c"
    PAPERPLANE_ROOT=/x/$c PAPERPLANE_LIB=/in/lib PAPERPLANE_DEVICE_FACTS=/in/paperplane-device PAPERPLANE_BUSYBOX=/x/$c/stubs/busybox PAPERPLANE_PATH=/x/$c/stubs:$BB PATH=$BB \
        $BB/sh -c "$1" t settled
done
"""
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            shutil.copytree(self.lib, os.path.join(inp, "lib"))
            pinned_busybox(os.path.join(inp, "busybox"))
            shutil.copy(FACTS, os.path.join(inp, "paperplane-device"))
            for case, cmdline in self.CASES:
                shutil.copytree(self.root(case, cmdline), os.path.join(inp, case))
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                                "none", "--tmpfs", "/x:exec", "--name", f"pp-h700-testlog-{os.getpid()}", "-v",
                                f"{inp}:/in:ro", DOCKER_IMAGE, "/in/busybox", "sh", "-c", script, "t", TESTLOG_SCRIPT],
                               capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        parts = dict(p.split("\n", 1) for p in r.stdout.split("=== ")[1:])
        for case, _c in self.CASES:
            with self.subTest(case=case):
                self.check(case, parts[case])


# The boot record only on a test boot. The whole logger.sh and shutdown.sh run against a stand-in root whose
# run/paperplane-boot folder plays BOOT, with stand-ins for mount, umount, sync, dmesg, sleep (the watchdog's long
# sleep returns at once) and BusyBox (sha256sum, poweroff -f), each logging its words. Three boots: the plain image
# (no pp_entry=, no pp_testlog=1), a test image's entry without the word, and a test boot; under dash and bash
# here, and under the image's BusyBox in Docker.
BOOTONLY_STUBS = {
    "mount": '#!/bin/sh\necho "mount $*" >>"$FAKE/calls"\nexit 0\n',
    "umount": '#!/bin/sh\necho "umount $*" >>"$FAKE/calls"\nexit 0\n',
    "sync": '#!/bin/sh\nexit 0\n',
    "dmesg": "#!/bin/sh\necho '[    0.000000] pp_boot: cntfrq=24000000'\n",
    "sleep": '#!/bin/sh\ncase $1 in [1-9][0-9]) exit 0 ;; esac\nexec "$REAL_SLEEP" "$@"\n',
    "busybox": ('#!/bin/sh\ncase $1 in\n    sha256sum) echo "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  -" ;;\n'
                '    sed) shift; exec sed "$@" ;;\n'
                '    poweroff|reboot) echo "$*" >>"$FAKE/power"; exit "${FAKE_POWER_RC:-0}" ;;\n    *) : ;;\nesac\nexit 0\n'),
}
BOOTONLY_CASES = {
    "plain": "root=/dev/mmcblk0p2 rootwait ro init=/init quiet frontend=paperplane",
    "cardplain": "root=/dev/mmcblk0p2 rootwait ro init=/init quiet frontend=paperplane pp_entry=plain",
    "testboot": "root=/dev/mmcblk0p2 rootwait ro init=/init quiet frontend=paperplane pp_testlog=1 pp_entry=test",
}
BOOTONLY_SCRIPT = r"""
mkdir -p "$FAKE"
"$SH" "$PAPERPLANE_LIB/logger.sh" once settled; echo "settled rc=$?"
"$SH" "$PAPERPLANE_LIB/logger.sh"; echo "loop rc=$?"
[ -e "$PAPERPLANE_ROOT/run/paperplane/log.fifo" ] && echo "loop opened the fifo"
"$SH" "$PAPERPLANE_LIB/shutdown.sh" poweroff; echo "shutdown rc=$?"
"""


class TestBootOnly(unittest.TestCase):
    """The plain image's boot reads nothing for a record and writes nothing on BOOT; a test image's entry without
    the word still counts its boot for the sequence (BOOT mounted for that alone); a test boot writes the record."""

    def make(self, base, case):
        root = os.path.join(base, case)
        boot = os.path.join(root, "run", "paperplane-boot")
        for d in ("proc", "dev", "run/paperplane", "stubs", "fake", "etc", "run/paperplane-boot/extlinux"):
            os.makedirs(os.path.join(root, d))
        files = {"proc/cmdline": BOOTONLY_CASES[case] + "\n", "proc/uptime": "31.50 60.00\n", "proc/mounts": "",
                 "proc/modules": "", "run/paperplane/menu_first_draw": "0.66\n", "run/paperplane/t3": "0.62\n",
                 "run/paperplane/backlight": "path=x found\n",
                 "etc/paperplane-loader": "LOADER_FIRST_SECTOR=16\nLOADER_SECTORS=1\nLOADER_SHA256=" + "0" * 64 + "\n",
                 "run/paperplane-boot/Image-k.lz4": "kernel\n", "run/paperplane-boot/README.txt": "readme\n"}
        if case == "plain":
            files["run/paperplane-boot/extlinux/extlinux.conf"] = "LABEL k-lz4\n  APPEND " + BOOTONLY_CASES[case] + "\n"
        else:
            for name in ("plain", "test"):
                cmdline = BOOTONLY_CASES["cardplain" if name == "plain" else "testboot"]
                files[f"run/paperplane-boot/extlinux/extlinux.conf.{name}"] = f"LABEL {name}\n  APPEND {cmdline}\n"
            first = "plain" if case == "cardplain" else "test"
            files["run/paperplane-boot/extlinux/extlinux.conf"] = files[f"run/paperplane-boot/extlinux/extlinux.conf.{first}"]
            files["run/paperplane-boot/extlinux/sequence.txt"] = f"{first} 2\n{'test' if first == 'plain' else 'plain'} 1\n"
            files["run/paperplane-boot/extlinux/sequence.state"] = (f"{first} 1 0 pending\n"
                                                                 f"{'test' if first == 'plain' else 'plain'} 0 0 pending\n")
        if case == "testboot":
            # GAMES mounted by the menu: the records go there.
            os.makedirs(os.path.join(root, "mnt", "games"))
            files["proc/mounts"] = "/dev/mmcblk0p3 /mnt/games vfat rw 0 0\n"
        for rel, text in files.items():
            with open(os.path.join(root, rel), "w") as fh:
                fh.write(text)
        for name, text in BOOTONLY_STUBS.items():
            path = os.path.join(root, "stubs", name)
            with open(path, "w") as fh:
                fh.write(text)
            os.chmod(path, 0o755)
        return root, boot

    @staticmethod
    def snapshot(boot):
        out = {}
        for base, _dirs, names in os.walk(boot):
            for name in names:
                path = os.path.join(base, name)
                out[os.path.relpath(path, boot)] = read(path)
        return out

    def env(self, root, lib, shell, stubs_first):
        stubs = os.path.join(root, "stubs")
        return {"PAPERPLANE_ROOT": root, "PAPERPLANE_LIB": lib, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_BUSYBOX": os.path.join(stubs, "busybox"),
                "PAPERPLANE_PATH": stubs_first, "PATH": stubs_first, "FAKE": os.path.join(root, "fake"), "SH": shell,
                "REAL_SLEEP": "/bin/sleep", "PAPERPLANE_CAPTURE_TRIES": "40"}

    def check(self, case, root, before, out, calls_known=True):
        boot = os.path.join(root, "run", "paperplane-boot")
        run = os.path.join(root, "run", "paperplane")
        after = self.snapshot(boot)
        calls = read(os.path.join(root, "fake", "calls")) if os.path.exists(os.path.join(root, "fake", "calls")) else ""
        kmsg = read(os.path.join(root, "dev", "kmsg"))
        self.assertIn("settled rc=0\nloop rc=0\n", out)
        # The logger's own loop: on a test boot it runs (here it opens a plain file for the FIFO, writes the initial
        # record and ends at its end); on any other boot it ends before it opens anything.
        self.assertEqual("loop opened the fifo" in out, case == "testboot")
        self.assertIn("poweroff -f", read(os.path.join(root, "fake", "power")))
        self.assertIn("pp_shutdown: poweroff start", kmsg)
        boot_dev = os.path.join(root, "dev", "mmcblk0p1")
        vfat = [l for l in calls.splitlines() if l.startswith("mount -t vfat")]
        if case == "plain":
            self.assertEqual(after, before, "nothing written on BOOT")
            if calls_known:
                self.assertEqual(calls, "", "nothing mounted, BOOT or any other")
            for name in ("loader", "bootstage", "bootstage.txt", "clock_mark", "prereboot", "prereboot.start",
                         "boot_no", "log_status", "sequence", "logger.started", "pp_entry"):
                self.assertFalse(os.path.exists(os.path.join(run, name)), name)
            self.assertIn("pp_shutdown: boot partition unmount: not mounted (logger)", kmsg)
            self.assertRegex(kmsg, r"pp_shutdown: poweroff -f now .* record=none")
            return
        if case == "cardplain":
            self.assertEqual(vfat, [f"mount -t vfat -o rw,noatime {boot_dev} {boot}"], "BOOT once, at the power-off")
            changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
            self.assertEqual(changed, ["extlinux/extlinux.conf", "extlinux/sequence.state"], "the sequence's files only")
            self.assertEqual(after["extlinux/sequence.state"], "plain 2 0 done\ntest 0 0 pending\n")
            self.assertEqual(after["extlinux/extlinux.conf"], before["extlinux/extlinux.conf.test"], "the next entry")
            self.assertEqual(read(os.path.join(run, "log_status")),
                             "sequence step only (shutdown-poweroff, no pp_testlog=1)\n")
            self.assertIn("position=1/2 entry=plain boots=2/2 counted=yes next=test switched=yes",
                          read(os.path.join(run, "sequence")))
            for name in ("loader", "bootstage", "clock_mark", "prereboot", "prereboot.start", "boot_no"):
                self.assertFalse(os.path.exists(os.path.join(run, name)), name)
            self.assertNotIn("logs", {k.split("/")[0] for k in after})
            return
        # BOOT read-only once for where the card's sequence is (the records' sequence line), read-write at the
        # power-off for its step; the records (settled, the loop's initial one, the power-off's) on GAMES.
        self.assertEqual(vfat, [f"mount -t vfat -o ro,noatime {boot_dev} {boot}",
                                f"mount -t vfat -o rw,noatime {boot_dev} {boot}"])
        self.assertNotIn("logs", {k.split("/")[0] for k in after})
        games = self.snapshot(os.path.join(root, "mnt", "games", "PaperPlane", "logs"))
        self.assertEqual(games["boot_count.txt"], "1\n")
        record = games["system-00001.txt"]
        self.assertIn("system-00001.csv", games)
        for line in ("record=shutdown-poweroff\n", "testlog=on\n", "pp_entry=test\n",
                     "sequence=position=1/2 entry=test boots=2/2 counted=yes next=plain switched=yes\n",
                     "\n== state before the power-off or reboot ==\n", "\n== leds (/sys/class/leds, read only) ==\n"):
            self.assertIn(line, record)
        self.assertRegex(record, r"\nloader=sha256:e3b0c442\w+ sectors=16\+1 match=no expected=0{64}\n")
        self.assertNotIn("bootstage=not read", record)
        self.assertEqual(after["extlinux/sequence.state"], "test 2 0 done\nplain 0 0 pending\n")
        self.assertTrue(os.path.exists(os.path.join(run, "prereboot.start")))
        self.assertRegex(kmsg, r"pp_shutdown: poweroff -f now .* record=system-00001")

    def test_under_dash_and_bash(self):
        for shell in ("/bin/dash", "/bin/bash"):
            with tempfile.TemporaryDirectory() as tmp:
                for case in BOOTONLY_CASES:
                    root, boot = self.make(tmp, case)
                    before = self.snapshot(boot)
                    env = self.env(root, LIB, shell, os.path.join(root, "stubs") + ":/bin:/usr/bin:/usr/sbin:/sbin")
                    r = subprocess.run([shell, "-c", BOOTONLY_SCRIPT], env=env, capture_output=True, text=True,
                                       timeout=120, stdin=subprocess.DEVNULL)
                    with self.subTest(shell=shell, case=case):
                        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                        self.check(case, root, before, r.stdout)

    def test_a_failure_writes_the_plain_record_on_the_plain_image(self):
        """On the plain image (no word, no pp_entry=), a failure noted before the logger runs (as
        boot.sh's record_failure leaves it) makes the logger write the record without its test-only parts, and the
        power-off's record with the captures and the loader's hash; a failed power-off writes one after its text."""
        for shell in ("/bin/dash", "/bin/bash"):
            with tempfile.TemporaryDirectory() as tmp:
                root, boot = self.make(os.path.join(tmp, "fatal"), "plain")
                with open(os.path.join(root, "run", "paperplane", "failure"), "w") as fh:
                    fh.write("fatal\n")
                env = self.env(root, LIB, shell, os.path.join(root, "stubs") + ":/bin:/usr/bin:/usr/sbin:/sbin")
                r = subprocess.run([shell, "-c", BOOTONLY_SCRIPT], env=env, capture_output=True, text=True,
                                   timeout=120, stdin=subprocess.DEVNULL)
                with self.subTest(shell=shell, case="fatal"):
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertIn("settled rc=0\nloop rc=0\nloop opened the fifo\nshutdown rc=0\n", r.stdout)
                    after = self.snapshot(boot)
                    record = after["logs/boot-00001.txt"]
                    for line in ("record=shutdown-poweroff\n", "testlog=off\nrecord_why=failure (fatal)\n",
                                 "\n== state before the power-off or reboot ==\n"):
                        self.assertIn(line, record)
                    self.assertNotIn("\n== leds (/sys/class/leds, read only) ==\n", record, "no test-only section")
                    self.assertRegex(record, r"\nloader=sha256:e3b0c442\w+ sectors=16\+1 match=no expected=0{64}\n")
                    calls = read(os.path.join(root, "fake", "calls"))
                    vfat = [l for l in calls.splitlines() if l.startswith("mount -t vfat")]
                    self.assertEqual(len(vfat), 3, calls)
                    self.assertFalse(os.path.exists(os.path.join(root, "run", "paperplane", "clock_mark")))
                    self.assertRegex(read(os.path.join(root, "dev", "kmsg")), r"poweroff -f now .* record=boot-00001")
                root, boot = self.make(os.path.join(tmp, "powerfail"), "plain")
                before = self.snapshot(boot)
                env = self.env(root, LIB, shell, os.path.join(root, "stubs") + ":/bin:/usr/bin:/usr/sbin:/sbin")
                env["FAKE_POWER_RC"] = "1"
                r = subprocess.run([shell, "-c", '"$SH" "$PAPERPLANE_LIB/shutdown.sh" poweroff; echo "shutdown rc=$?"'],
                                   env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
                with self.subTest(shell=shell, case="powerfail"):
                    self.assertIn("shutdown rc=1\n", r.stdout, r.stderr)
                    self.assertIn("\n Powering off failed, rc=1. It is safe to remove power.\n",
                                  read(os.path.join(root, "dev", "tty1")))
                    after = self.snapshot(boot)
                    self.assertEqual(sorted(set(after) - set(before)),
                                     ["logs/boot-00001.csv", "logs/boot-00001.txt", "logs/boot_count.txt"])
                    record = after["logs/boot-00001.txt"]
                    self.assertIn("\nrecord=poweroff-failed\n", record)
                    self.assertIn("\ntestlog=off\nrecord_why=failure (poweroff-failed)\n", record)
                    self.assertIn("\nloader=not read\n", record, "not a power-off record: as before step 1")
                    calls = read(os.path.join(root, "fake", "calls"))
                    self.assertEqual(len([l for l in calls.splitlines() if l.startswith("mount -t vfat")]), 1, calls)

    def test_start_logger_once_after_a_failure(self):
        """On any boot a failure starts the logger (common.sh record_failure)."""
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            os.makedirs(lib)
            shutil.copy(os.path.join(LIB, "common.sh"), lib)
            with open(os.path.join(lib, "logger.sh"), "w") as fh:
                fh.write('#!/bin/sh\n: >"$PAPERPLANE_ROOT/ran"\n')
            os.chmod(os.path.join(lib, "logger.sh"), 0o755)
            root = os.path.join(tmp, "plain")
            os.makedirs(os.path.join(root, "run", "paperplane"))
            os.makedirs(os.path.join(root, "proc"))
            with open(os.path.join(root, "proc", "cmdline"), "w") as fh:
                fh.write(BOOTONLY_CASES["plain"] + "\n")
            env = {"PAPERPLANE_ROOT": root, "PAPERPLANE_LIB": lib, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_PATH": HOST_PATH, "PATH": HOST_PATH}
            r = subprocess.run(["/bin/dash", "-c", '. "$PAPERPLANE_LIB/common.sh"; start_logger_once; wait; '
                                'record_on && echo on || echo off; record_failure frontend-failed; wait; '
                                'record_on && echo on || echo off; testlog_on && echo word || echo no-word'],
                               env=env, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            self.assertEqual(r.stdout, "off\non\nno-word\n", r.stderr)
            self.assertTrue(os.path.exists(os.path.join(root, "ran")))
            self.assertEqual(read(os.path.join(root, "run", "paperplane", "failure")), "frontend-failed\n")

    def test_start_logger_once(self):
        """common.sh's start_logger_once starts the logger on a test boot only (boot.sh calls it after the first frame:
        the settled timer, a menu or frontend exit, the way back, a fatal stop)."""
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            os.makedirs(lib)
            shutil.copy(os.path.join(LIB, "common.sh"), lib)
            with open(os.path.join(lib, "logger.sh"), "w") as fh:
                fh.write('#!/bin/sh\n: >"$PAPERPLANE_ROOT/ran"\n')
            os.chmod(os.path.join(lib, "logger.sh"), 0o755)
            for case in BOOTONLY_CASES:
                root = os.path.join(tmp, case)
                os.makedirs(os.path.join(root, "run", "paperplane"))
                os.makedirs(os.path.join(root, "proc"))
                with open(os.path.join(root, "proc", "cmdline"), "w") as fh:
                    fh.write(BOOTONLY_CASES[case] + "\n")
                env = {"PAPERPLANE_ROOT": root, "PAPERPLANE_LIB": lib, "PAPERPLANE_DEVICE_FACTS": FACTS, "PAPERPLANE_PATH": HOST_PATH, "PATH": HOST_PATH}
                r = subprocess.run(["/bin/dash", "-c", '. "$PAPERPLANE_LIB/common.sh"; start_logger_once; start_logger_once; '
                                    'wait; if testlog_on; then echo on; else echo off; fi; '
                                    'if sequence_card; then echo card; else echo plain; fi'],
                                   env=env, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
                test = case == "testboot"
                with self.subTest(case=case):
                    self.assertEqual(r.stdout, ("on\n" if test else "off\n") + ("plain\n" if case == "plain" else "card\n"))
                    self.assertEqual(os.path.isdir(os.path.join(root, "run", "paperplane", "logger.started")), test)
                    self.assertEqual(os.path.exists(os.path.join(root, "ran")), test)

    def test_under_the_images_busybox(self):
        if not docker_ready():
            raise unittest.SkipTest(f"no docker or {DOCKER_IMAGE}")
        script = r"""
BB=/x/bb; mkdir -p $BB; cp /in/busybox $BB/busybox; $BB/busybox --install -s $BB
cp -r /in/lib /x/lib
for f in /x/lib/*; do sed -i "1s|^#!/bin/sh.*|#!$BB/sh|" "$f"; done
for c in $CASES; do
    cp -r /in/$c /x/$c
    for f in /x/$c/stubs/*; do sed -i "1s|.*|#!$BB/sh|" "$f"; done
    echo "=== $c"
    PAPERPLANE_ROOT=/x/$c PAPERPLANE_LIB=/x/lib PAPERPLANE_DEVICE_FACTS=/in/paperplane-device PAPERPLANE_BUSYBOX=/x/$c/stubs/busybox PAPERPLANE_PATH=/x/$c/stubs:$BB \
        PATH=/x/$c/stubs:$BB FAKE=/x/$c/fake SH=$BB/sh REAL_SLEEP=$BB/sleep $BB/sh -c "$1"
    echo "rc=$?"
    tar -C /x -cf /out/$c.tar $c
done
"""
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            outdir = os.path.join(tmp, "out")
            os.makedirs(outdir)
            shutil.copytree(LIB, os.path.join(inp, "lib"))
            pinned_busybox(os.path.join(inp, "busybox"))
            shutil.copy(FACTS, os.path.join(inp, "paperplane-device"))
            # The plain image's boot only: this BusyBox runs its own mount applet before any stand-in on PATH, so a
            # boot that mounts BOOT cannot be played here (dash and bash above play those). The plain boot mounts nothing.
            cases = ("plain",)
            befores = {}
            for case in cases:
                root, boot = self.make(inp, case)
                befores[case] = self.snapshot(boot)
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                                "none", "--tmpfs", "/x:exec", "--name", f"pp-h700-bootonly-{os.getpid()}", "-e",
                                "CASES=" + " ".join(cases), "-v", f"{inp}:/in:ro", "-v", f"{outdir}:/out",
                                DOCKER_IMAGE, "/in/busybox", "sh", "-c", script, "t", BOOTONLY_SCRIPT],
                               capture_output=True, text=True, timeout=600)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            parts = dict(p.split("\n", 1) for p in r.stdout.split("=== ")[1:])
            import tarfile
            for case in cases:
                with tarfile.open(os.path.join(outdir, f"{case}.tar")) as tar:
                    tar.extractall(os.path.join(tmp, "got"), filter="data")
                root = os.path.join(tmp, "got", case)
                # The stand-in root's paths inside the container: /x/<case>.
                with self.subTest(case=case):
                    self.assertIn("shutdown rc=0\nrc=0\n", parts[case])
                    self.check(case, root, befores[case], parts[case], calls_known=False)


if __name__ == "__main__":
    unittest.main()
