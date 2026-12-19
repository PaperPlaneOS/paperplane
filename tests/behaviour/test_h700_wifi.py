#!/usr/bin/env python3
"""Host tests of the RG SP's Wi-Fi in the shared ppwifi (system/lib/paperplane/ppwifi).

Run with: python3 -I tests/behaviour/test_h700_wifi.py

ppwifi's SDIO host steps act only with device.conf's PPWIFI_SDIO_* keys, the rest only with the device's switches
PP_WIFI_KEEP_LEASE, PP_WIFI_ASK_ADDRESS and PP_WIFI_CHANNEL_FIRST (on for the RG SP). These tests run those functions
against stand-ins under dash and the image's BusyBox; the switches' effect on whole flows is tested in
tests/behaviour/test_wifi.py PpwifiStateMachine.
"""

import atexit
import importlib.util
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
OVERLAY = os.path.join(DEVICE, "overlay")
SYSTEM = os.path.join(ROOT, "system")
PPWIFI = os.path.join(SYSTEM, "lib", "paperplane", "ppwifi")
# The RG SP's /lib/paperplane as its root holds it: system/ with the device's overlay folder over it (it has none),
# staged with the builder's own copy_overlay (stage_run_lib).
STAGED = tempfile.mkdtemp(prefix="pp-rgsp-wifi-staged-")
atexit.register(shutil.rmtree, STAGED, True)
RUN_LIB = os.path.join(STAGED, "lib", "paperplane")
DOCKER_IMAGE = "debian:trixie-slim"


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


h700 = load("image.boot.extlinux", "image/boot/extlinux.py")
common = sys.modules["image.common"]
wireless_lib = sys.modules["image.wireless"]
PINS = h700.load_pins()
# The RG SP's facts as its builder writes them (/etc/paperplane-device): the three Wi-Fi switches are 1.
FACTS = common.load_device_facts(os.path.join(ROOT, PINS["device"]["path"]), PINS)
# The RG SP's device.conf as its builder writes it, for the values the tests below use (no module tree here).
DEVICE_CONF = wireless_lib.device_conf(h700.wireless_record(PINS)["record"], {}, True)


def stage_run_lib() -> None:
    for overlay in (os.path.join(ROOT, PINS["system"]), os.path.join(ROOT, PINS["device"]["path"], PINS["device"]["overlay"])):
        common.copy_overlay(STAGED, overlay)


stage_run_lib()


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def code_lines(text):
    return [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]


def function_body(text, name):
    body = text[text.index(f"\n{name}() {{\n") + 1:]
    return body[:body.index("\n}\n") + 3]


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


# Each switch's functions and the gate every call goes through.
SWITCHED = {"dhcp_keep": "sw_keep_lease", "dhcp_ask_start": "sw_ask_address", "dhcp_ask_note": "sw_ask_address",
            "chan_hint": "sw_channel_first", "chan_after_on": "sw_channel_first", "chan_saved": "sw_channel_first"}
# Functions called only from inside those (or from the SDIO host's own functions).
INNER = {"addr_card_read": ["dhcp_ask_start"], "addr_card_save": ["dhcp_ask_note"], "chan_forget": ["chan_after_on"],
         "ipv4_ok": ["dhcp_ask_start", "dhcp_ask_note", "addr_card_read", "addr_card_save"]}

# The probe retry: in do_on, after the interface wait and before its log line.
RETRY_START = "        # The probe retry (an SDIO chip"
RETRY_END = "        now_ms; iface_ms=$(( NOW_MS - t0 ))\n"


def retry_hunk():
    text = read(PPWIFI)
    start = text.index(RETRY_START)
    end = text.index(RETRY_END)
    return text, start, end


class OneFile(unittest.TestCase):
    def test_every_switch_call_is_gated(self):
        """Each function of a switch is called exactly once, always as 'sw_<switch> && <function>' (so a device whose
        facts say 0, or none, never runs it), and its helpers only from inside the switch's functions."""
        text = read(PPWIFI)
        code = code_lines(text)
        defined = set(re.findall(r"(?m)^([a-z_0-9]+)\(\) \{$", text))
        for name, gate in SWITCHED.items():
            self.assertIn(name, defined)
            # A call: the name as a command (not a definition, not inside a log line's text).
            calls = [l.strip() for l in code if re.search(rf"(^|&& |\|\| |; |then |do ){name}( |;|$)", l.strip())]
            self.assertEqual(len(calls), 1, (name, calls))
            self.assertRegex(calls[0], rf"(^|&& ){gate} && {name}$", name)
        for name, callers in INNER.items():
            found = sorted({fn for fn in defined if fn != name
                            and re.search(rf"\b{name}\b", "\n".join(code_lines(function_body(text, fn))))})
            self.assertEqual(found, sorted(callers), name)
        for gate, var in (("sw_keep_lease", "PP_WIFI_KEEP_LEASE"), ("sw_ask_address", "PP_WIFI_ASK_ADDRESS"),
                          ("sw_channel_first", "PP_WIFI_CHANNEL_FIRST")):
            self.assertIn(f'{gate}() {{ device_facts; [ "${{{var}:-0}}" = 1 ]; }}\n', text)
        # Cleared before anything can read them: nothing from the environment stands in for the facts.
        self.assertLess(text.index("PP_WIFI_KEEP_LEASE= PP_WIFI_ASK_ADDRESS= PP_WIFI_CHANNEL_FIRST=\n"),
                        text.index("\nsw_keep_lease() {"))
        self.assertEqual("\n".join(code).count("device_facts"), 3, "read only by the three switches")

    def test_the_sdio_steps_need_device_conf_s_keys(self):
        """With no PPWIFI_SDIO_HOST (the V4's device.conf has none) each host step
        returns before any command or sysfs path; the probe retry needs PPWIFI_SDIO_MATCH and _DRIVER. load_device
        clears the three keys before it sources device.conf, so the environment cannot set them."""
        text = read(PPWIFI)
        self.assertIn('host_dev() {\n    HOST_DEV=\n    [ -n "${PPWIFI_SDIO_HOST:-}" ] || return 1\n', text)
        for fn, first in (("host_unbind", "    host_dev || return 0\n"), ("host_bind_on", "    host_dev || return 0\n"),
                          ("host_off_wanted", "    host_dev || return 1\n"),
                          ("host_off_after_off", '    [ -n "${PPWIFI_SDIO_HOST:-}" ] || return 0\n')):
            body = function_body(text, fn).split("\n", 1)[1]
            body = "\n".join(l for l in body.splitlines() if not l.lstrip().startswith(("local ", "#"))) + "\n"
            self.assertTrue(body.startswith(first), fn)
        self.assertIn('        if [ "$step" = "no $IFACE" ] && [ -n "${PPWIFI_SDIO_MATCH:-}" ] && [ -n "${PPWIFI_SDIO_DRIVER:-}" ]; then\n',
                      text)
        load = function_body(text, "load_device")
        self.assertLess(load.index("    PPWIFI_SDIO_HOST=\n    PPWIFI_SDIO_MATCH=\n    PPWIFI_SDIO_DRIVER=\n"),
                        load.index('    . "$DEVICE_CONF"\n'))
        # The RG SP's device.conf sets the keys the tests below use; the V4's sets none.
        for line in ("PPWIFI_SDIO_HOST=4021000.mmc", "PPWIFI_SDIO_MATCH=v024CdC821", "PPWIFI_SDIO_DRIVER=rtw88_8821cs"):
            self.assertIn(line + "\n", DEVICE_CONF)

    def test_a_persons_off_keeps_the_lease(self):
        """A person's Wi-Fi off keeps the lease too (dhcp_keep at=off), unless the
        job's own request is 'on' (the restart of a Wi-Fi wanted on whose wpa_supplicant ended, in reconcile: it
        releases as before). A change to another network still stops udhcpc with TERM, so its release reaches the
        network it leaves (connect_network). Forgetting a network stops no udhcpc (job_forget), as before."""
        text = read(PPWIFI)
        body = function_body(text, "dhcp_keep")
        user = body[body.index("        user)\n"):body.index("            at=off\n")]
        self.assertIn("            read_want\n", user)
        self.assertIn('[ "$WANT" = on ] && [ "$WANT_GEN" = "${MY_GEN:-}" ] && return 0', user)
        self.assertIn("        MY_SRC=$WANT_SRC\n", function_body(text, "reconcile"))
        self.assertIn('if [ -s "$R/lease" ] && [ "$cur" != "$hex" ]; then\n        stop_named "$T_STOP_HELPERS" udhcpc\n',
                      function_body(text, "connect_network"))
        forget = function_body(text, "job_forget")
        self.assertNotIn("udhcpc", forget)
        self.assertNotIn("stop_named", forget)

    def test_a_power_off_keeps_the_lease(self):
        """A power-off keeps the lease as a sleep does (no test word: meant to stay), and so does a person's off
        (test_a_persons_off_keeps_the_lease). cmd_shutdown and cmd_suspend are the only places that set MY_SRC
        shutdown and suspend."""
        text = read(PPWIFI)
        self.assertEqual(re.findall(r"^ *[^#\n]*\bMY_SRC=(suspend|shutdown)\b", text, re.M), ["suspend", "shutdown"])
        body = function_body(text, "cmd_shutdown")
        self.assertIn("MY_SRC=shutdown", body)
        self.assertLess(body.index("MY_SRC=shutdown"), body.index("    do_off\n"))
        off = function_body(text, "do_off")
        self.assertLess(off.index("    sw_keep_lease && dhcp_keep\n"), off.index('stop_named "$T_STOP_HELPERS" wpa_cli udhcpc'))

    def test_boot_sh_calls_it_after_the_first_frame_only(self):
        """boot.sh is system/'s on both devices; the call sits behind the device's PP_CAP_WIFI_HOST, read in
        wifi_after_first_frame (the services timer, after the first frame)."""
        self.assertFalse(os.path.exists(os.path.join(OVERLAY, "lib", "paperplane", "boot.sh")))
        text = read(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh"))
        body = function_body(text, "wifi_after_first_frame")
        self.assertIn('        if [ "$LINE" != 1 ]; then\n            device_facts\n'
                      '            [ "${PP_CAP_WIFI_HOST:-0}" = 1 ] && "$LIB/ppwifi" boot host_off\n'
                      '            return 0\n        fi\n', body)
        self.assertEqual(text.count("host_off"), 1)

    def test_scripts_parse(self):
        # ppwifi, sleep-record.sh, common.sh and shutdown.sh are system/'s on both devices.
        for rel in ("lib/paperplane/ppwifi", "lib/paperplane/sleep-record.sh", "lib/paperplane/common.sh",
                    "lib/paperplane/shutdown.sh"):
            r = subprocess.run(["/bin/sh", "-n", os.path.join(SYSTEM, rel)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, rel + r.stderr)


# The hunk run as it is, inside a function, with ppwifi's own helpers (sourced with
# PPWIFI_SOURCE_ONLY=1) and a stand-in sysfs. A background job plays the driver: once the function's
# name is in the bind file, wlan0 appears.
RETRY_SCRIPT = r"""
. "$PAPERPLANE_LIB/ppwifi"
IFACE=wlan0; PPWIFI_SDIO_MATCH=v024CdC821; PPWIFI_SDIO_DRIVER=rtw88_8821cs
superseded() { return 1; }
mkdir -p "$RUN_DIR" "$R"
if [ "$CASE" = binds ]; then
    ( n=0; while [ $n -lt 50 ]; do
        if [ -s "$SYS/bus/sdio/drivers/rtw88_8821cs/bind" ]; then mkdir -p "$SYS/class/net/wlan0"; break; fi
        sleep 0.05; n=$((n + 1)); done ) &
fi
eval "retry() { local t rc n; step=\"no \$IFACE\"; t0=0
$(cat "$HUNK")
}"
retry
echo "step=$step"
cat "$RUN_DIR/wifi.log"
wait
"""


class ProbeRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "root")
        for d in ("run/paperplane", "proc", "sys/bus/sdio/devices", "sys/class/net"):
            os.makedirs(os.path.join(self.root, d))
        with open(os.path.join(self.root, "proc", "uptime"), "w") as fh:
            fh.write("12.34 50.00\n")
        text, start, end = retry_hunk()
        self.hunk = os.path.join(self.tmp.name, "hunk")
        with open(self.hunk, "w") as fh:
            fh.write(text[start:end])

    def function(self, name="mmc2:0001:1", modalias="sdio:c07v024CdC821", bound=False, driver_dir=True):
        d = os.path.join(self.root, "sys", "bus", "sdio", "devices", name)
        os.makedirs(d)
        with open(os.path.join(d, "modalias"), "w") as fh:
            fh.write(modalias + "\n")
        if bound:
            os.makedirs(os.path.join(d, "driver"))
        if driver_dir:
            os.makedirs(os.path.join(self.root, "sys", "bus", "sdio", "drivers", "rtw88_8821cs"), exist_ok=True)

    def run_retry(self, case, shell="/bin/dash"):
        env = {"PAPERPLANE_ROOT": self.root, "PAPERPLANE_LIB": RUN_LIB, "PAPERPLANE_PATH": "/bin:/usr/bin", "PATH": "/bin:/usr/bin",
               "PPWIFI_SOURCE_ONLY": "1", "PPWIFI_T_IFACE": "5", "HUNK": self.hunk, "CASE": case}
        r = subprocess.run([shell, "-c", RETRY_SCRIPT], env=env, capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        return r

    def log_lines(self, out):
        return [line.split(" ", 1)[1] for line in out.splitlines()[1:]]

    def test_no_function(self):
        self.function(name="mmc1:0001:1", modalias="sdio:c07v0271d0418")   # another chip
        r = self.run_retry("none")
        self.assertEqual(r.stdout.splitlines()[0], "step=no wlan0")
        self.assertEqual(self.log_lines(r.stdout), ["probe_retry skipped why=no_function"])

    def test_bound(self):
        self.function(bound=True)
        r = self.run_retry("none")
        self.assertEqual(self.log_lines(r.stdout), ["probe_retry skipped why=bound"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "sys/bus/sdio/drivers/rtw88_8821cs/bind")))

    def test_bind_then_wlan0(self):
        self.function()
        r = self.run_retry("binds")
        self.assertEqual(r.stdout.splitlines()[0], "step=", r.stdout + r.stderr)
        self.assertRegex(self.log_lines(r.stdout)[0],
                         r"^probe_retry dev=mmc2:0001:1 driver=rtw88_8821cs rc=0 ms=\d+ iface=yes$")
        with open(os.path.join(self.root, "sys/bus/sdio/drivers/rtw88_8821cs/bind")) as fh:
            self.assertEqual(fh.read(), "mmc2:0001:1\n", "written once")

    def test_bind_fails(self):
        self.function(driver_dir=False)   # the driver is not loaded: no bind file to write
        r = self.run_retry("none")
        self.assertEqual(r.stdout.splitlines()[0], "step=no wlan0")
        self.assertRegex(self.log_lines(r.stdout)[0],
                         r"^probe_retry dev=mmc2:0001:1 driver=rtw88_8821cs rc=[1-9]\d* ms=\d+ iface=no$")

    def test_under_the_images_busybox(self):
        if not docker_ready():
            raise unittest.SkipTest(f"no docker or {DOCKER_IMAGE}")
        script = r"""
BB=/x/bb; mkdir -p $BB; cp /in/busybox $BB/busybox; ln -s busybox $BB/sh
for c in none bound binds fails; do
    cp -r /in/$c /x/$c
    PAPERPLANE_ROOT=/x/$c PAPERPLANE_LIB=/in/lib PAPERPLANE_PATH=$BB PATH=$BB PPWIFI_SOURCE_ONLY=1 PPWIFI_T_IFACE=5 \
        HUNK=/in/hunk CASE=$c $BB/sh -c "$1"
done
"""
        cases = {}
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            os.makedirs(os.path.join(inp, "lib"))
            pinned_busybox(os.path.join(inp, "busybox"))
            for name in ("common.sh", "ppwifi"):
                shutil.copy(os.path.join(RUN_LIB, name), os.path.join(inp, "lib"))
            shutil.copy(self.hunk, os.path.join(inp, "hunk"))
            for case, kw in (("none", {"modalias": "sdio:c07v0271d0418"}), ("bound", {"bound": True}),
                             ("binds", {}), ("fails", {"driver_dir": False})):
                shutil.rmtree(os.path.join(self.root, "sys", "bus", "sdio"))
                os.makedirs(os.path.join(self.root, "sys", "bus", "sdio", "devices"))
                self.function(**kw)
                shutil.copytree(self.root, os.path.join(inp, case))
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                                "none", "--tmpfs", "/x:exec", "--name", f"pp-h700-s1-retry-{os.getpid()}", "-v",
                                f"{inp}:/in:ro", DOCKER_IMAGE, "/in/busybox", "sh", "-c", script, "t",
                                RETRY_SCRIPT.replace("/bin/dash", "sh")],
                               capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = [l.split(" ", 1)[1] if l[:1].isdigit() else l for l in r.stdout.splitlines()]
        self.assertEqual(lines[:4], ["step=no wlan0", "probe_retry skipped why=no_function",
                                     "step=no wlan0", "probe_retry skipped why=bound"], r.stdout + r.stderr)
        self.assertEqual(lines[4], "step=")
        self.assertRegex(lines[5], r"^probe_retry dev=mmc2:0001:1 driver=rtw88_8821cs rc=0 ms=\d+ iface=yes$")
        self.assertEqual(lines[6], "step=no wlan0")
        self.assertRegex(lines[7], r"^probe_retry dev=mmc2:0001:1 driver=rtw88_8821cs rc=[1-9]\d* ms=\d+ iface=no$")



# The immediate rebind and the chip lock, run as they are (ppwifi sourced with PPWIFI_SOURCE_ONLY=1) against a stand-in
# sysfs. The stand-in for the shell that makes the sysfs writes plays the driver core: a write of the function's name
# to the driver's bind file probes it, and the first FAKE/bind_fails of these probes fail too (no driver link). Each
# case starts as the insmod's failed probe leaves it: the function there without a driver. FAKE/hang: the write never
# returns.
REBIND_KSH = r"""#!/bin/sh
f=$5
case $f in
    */bus/sdio/drivers/*/bind)
        [ -e "$FAKE/hang" ] && exec sleep 600
        n=$(cat "$FAKE/bind_n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" >"$FAKE/bind_n"
        if [ "$n" -le "$(cat "$FAKE/bind_fails" 2>/dev/null || echo 0)" ]; then exit 19; fi
        mkdir -p "$SYSD/bus/sdio/devices/$4/driver"
        ;;
esac
exit 0
"""
REBIND_SCRIPT = r"""
. "$PAPERPLANE_LIB/ppwifi"
IFACE=wlan0; PPWIFI_SDIO_MATCH=v024CdC821; PPWIFI_SDIO_DRIVER=rtw88_8821cs; PPWIFI_SDIO_HOST=4021000.mmc
export SYSD="$SYS"
superseded() { [ -e "$FAKE/superseded" ]; }
HAVE_LOCK=0 HAVE_CHIP=0 DEADLINE=0
mkdir -p "$RUN_DIR" "$R"
case $CASE in
    chip_*)
        case $CASE in
            chip_held|chip_stale) mkdir "$CHIP_LOCK"; echo "$HOLDER" >"$CHIP_LOCK/pid" ;;
            chip_nohost) PPWIFI_SDIO_HOST= ;;
        esac
        chip_take
        echo "have=$HAVE_CHIP holder=$(cat "$CHIP_LOCK/pid" 2>/dev/null || echo none)"
        unlock
        echo "after=$(cat "$CHIP_LOCK/pid" 2>/dev/null || echo none)"
        ;;
    *)
        step=
        probe_rebind
        echo "step=$step"
        echo "binds=$(cat "$FAKE/bind_n" 2>/dev/null || echo 0)"
        ;;
esac
echo "log:"
cat "$RUN_DIR/wifi.log" 2>/dev/null || :
"""
# case: (rebinds that fail, function bound before (None: no function), other files in FAKE)
REBIND_CASES = {"once": (0, False, ()), "twice": (1, False, ()), "always": (9, False, ()), "bound": (0, True, ()),
                "nofn": (0, None, ()), "superseded": (0, False, ("superseded",)), "chip_free": (0, False, ()),
                "chip_held": (0, False, ()), "chip_stale": (0, False, ()), "chip_nohost": (0, False, ()),
                "chip_superseded": (0, False, ("superseded",))}
LIVE, DEAD = "4242", "4243"   # pids the stand-in /proc knows as running, and not at all


class ProbeRebindAndChipLock(unittest.TestCase):
    """probe_rebind: an SDIO function left without a driver by the insmod's probe is bound again at once, at most
    PROBE_TRIES (2) times, and nothing at all happens when the probe worked. chip_take: the lock ppbt holds while it
    drives the chip's Bluetooth enable line; a wait past T_CHIP or a superseded job goes on without it, a dead holder's
    lock is broken, and a device without an SDIO host never touches it. Under dash here, under the image's BusyBox in
    Docker (there also a bind write that never returns: the on fails, bounded)."""

    def make(self, base, case):
        fails, bound, flags = REBIND_CASES.get(case, (0, False, ("hang",)))
        root = os.path.join(base, case)
        fake = os.path.join(root, "fake")
        for d in ("run/paperplane", "proc/" + LIVE, "sys/bus/sdio/devices", "sys/bus/sdio/drivers/rtw88_8821cs",
                  "fake/bin"):
            os.makedirs(os.path.join(root, d))
        with open(os.path.join(root, "proc", "uptime"), "w") as fh:
            fh.write("12.34 50.00\n")
        with open(os.path.join(root, "proc", LIVE, "stat"), "w") as fh:
            fh.write(LIVE + " (ppbt) S 1 1 1\n")
        if bound is not None:
            fn = os.path.join(root, "sys", "bus", "sdio", "devices", "mmc2:0001:1")
            os.makedirs(fn)
            with open(os.path.join(fn, "modalias"), "w") as fh:
                fh.write("sdio:c07v024CdC821\n")
            if bound:
                os.makedirs(os.path.join(fn, "driver"))
        with open(os.path.join(fake, "bind_fails"), "w") as fh:
            fh.write(f"{fails}\n")
        for flag in flags:
            open(os.path.join(fake, flag), "w").close()
        path = os.path.join(fake, "bin", "ksh")
        with open(path, "w") as fh:
            fh.write(REBIND_KSH)
        os.chmod(path, 0o755)
        return root

    def env(self, root, case):
        return {"PAPERPLANE_ROOT": root, "PAPERPLANE_LIB": RUN_LIB, "PPWIFI_SOURCE_ONLY": "1",
                "FAKE": os.path.join(root, "fake"), "PPWIFI_SH": os.path.join(root, "fake", "bin", "ksh"),
                "PPWIFI_T_INSMOD": "5", "PPWIFI_T_CHIP": "3", "PPWIFI_PIDPROC": os.path.join(root, "proc"),
                "HOLDER": DEAD if case == "chip_stale" else LIVE, "CASE": case}

    def check(self, case, out):
        head, log = out.split("log:\n", 1)
        lines = [re.sub(r"\bms=\d+", "ms=N", l.split(" ", 1)[1]) for l in log.splitlines()]
        rebind = "probe_rebind dev=mmc2:0001:1 driver=rtw88_8821cs tries={} rc={} ms=N bound={}"
        if case == "once":
            self.assertEqual(lines, [rebind.format(1, 0, "yes")])
            self.assertEqual(head, "step=\nbinds=1\n")
        elif case == "twice":
            self.assertEqual(lines, [rebind.format(2, 0, "yes")])
            self.assertEqual(head, "step=\nbinds=2\n")
        elif case == "always":
            self.assertRegex(lines[0], r"^probe_rebind dev=mmc2:0001:1 driver=rtw88_8821cs tries=2 rc=[1-9]\d* ms=N bound=no$")
            self.assertEqual(len(lines), 1)
            self.assertEqual(head, "step=\nbinds=2\n", "bounded; the slow retry is do_on's")
        elif case in ("bound", "nofn"):
            self.assertEqual(lines, [], "the probe worked (or no such chip): no write, no line")
            self.assertEqual(head, "step=\nbinds=0\n")
        elif case == "superseded":
            self.assertEqual(lines, [rebind.format(0, "-", "no")])
            self.assertEqual(head, "step=\nbinds=0\n")
        elif case == "hang":
            self.assertRegex(lines[0], r"^probe_rebind dev=mmc2:0001:1 driver=rtw88_8821cs tries=1 rc=12[45] ms=N bound=no$")
            self.assertTrue(head.startswith("step=probe rebind timed out\n"), head)
        elif case == "chip_free":
            self.assertRegex(head, r"^have=1 holder=\d+\nafter=none\n$")
            self.assertEqual(lines, [])
        elif case == "chip_held":
            self.assertEqual(head, f"have=0 holder={LIVE}\nafter={LIVE}\n", "not taken, and not dropped either")
            self.assertEqual(lines, [f"chip_lock skipped ms=N holder={LIVE}"])
        elif case == "chip_stale":
            self.assertRegex(head, r"^have=1 holder=\d+\nafter=none\n$")
            self.assertNotIn(f"holder={DEAD}\n", head)
            self.assertEqual(lines, [f"lock stale holder={DEAD} broken dir=chip"])
        elif case == "chip_nohost":
            self.assertEqual(head, "have=0 holder=none\nafter=none\n")
            self.assertEqual(lines, [])
        elif case == "chip_superseded":
            self.assertEqual(head, "have=1 holder=" + head.split("holder=", 1)[1].split("\n")[0] + "\nafter=none\n",
                             "free: taken at once, superseded or not")

    def test_under_dash(self):
        with tempfile.TemporaryDirectory() as tmp:
            for case in REBIND_CASES:
                root = self.make(tmp, case)
                env = dict(self.env(root, case), PAPERPLANE_PATH="/bin:/usr/bin", PATH="/bin:/usr/bin")
                r = subprocess.run(["/bin/dash", "-c", REBIND_SCRIPT], env=env, capture_output=True, text=True,
                                   timeout=60, stdin=subprocess.DEVNULL)
                self.assertEqual(r.returncode, 0, case + r.stdout + r.stderr)
                with self.subTest(case=case):
                    self.check(case, r.stdout)

    def test_a_held_lock_superseded_stops_the_wait(self):
        """A sleep's request while the on waits for the chip lock: it stops waiting at once (no T_CHIP here would
        end the wait: hang guard 600 s)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make(tmp, "chip_superseded")
            env = dict(self.env(root, "chip_held"), PAPERPLANE_PATH="/bin:/usr/bin", PATH="/bin:/usr/bin",
                       PPWIFI_T_CHIP="6000")
            r = subprocess.run(["/bin/dash", "-c", REBIND_SCRIPT], env=env, capture_output=True, text=True,
                               timeout=60, stdin=subprocess.DEVNULL)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(r.stdout.split("log:\n")[0], f"have=0 holder={LIVE}\nafter={LIVE}\n")

    def test_under_the_images_busybox(self):
        if not docker_ready():
            raise unittest.SkipTest(f"no docker or {DOCKER_IMAGE}")
        script = r"""
BB=/x/bb; mkdir -p $BB; cp /in/busybox $BB/busybox; $BB/busybox --install -s $BB
for c in $CASES; do
    cp -r /in/$c /x/$c
    sed -i "1s|.*|#!$BB/sh|" /x/$c/fake/bin/ksh
    pp=/x/$c/proc; [ "$c" = hang ] && pp=/proc
    echo "== $c"
    PAPERPLANE_ROOT=/x/$c PAPERPLANE_LIB=/in/lib PAPERPLANE_PATH=$BB PATH=$BB PPWIFI_SOURCE_ONLY=1 FAKE=/x/$c/fake \
        PPWIFI_SH=/x/$c/fake/bin/ksh PPWIFI_T_INSMOD=5 PPWIFI_T_CHIP=3 PPWIFI_PIDPROC=$pp HOLDER=$(cat /in/$c.holder) \
        CASE=$c $BB/sh -c "$1"
done
"""
        cases = tuple(REBIND_CASES) + ("hang",)
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            os.makedirs(os.path.join(inp, "lib"))
            pinned_busybox(os.path.join(inp, "busybox"))
            for name in ("common.sh", "ppwifi"):
                shutil.copy(os.path.join(RUN_LIB, name), os.path.join(inp, "lib"))
            for case in cases:
                self.make(inp, case)
                with open(os.path.join(inp, case + ".holder"), "w") as fh:
                    fh.write(self.env("", case)["HOLDER"])
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                                "none", "--tmpfs", "/x:exec", "--name", f"pp-h700-rebind-{os.getpid()}", "-e",
                                "CASES=" + " ".join(cases), "-v", f"{inp}:/in:ro", DOCKER_IMAGE, "/in/busybox", "sh",
                                "-c", script, "t", REBIND_SCRIPT], capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        parts = dict(p.split("\n", 1) for p in r.stdout.split("== ")[1:])
        for case in cases:
            with self.subTest(case=case):
                self.check(case, parts[case])


# The switches' and the SDIO host's functions run as they are (ppwifi sourced with PPWIFI_SOURCE_ONLY=1,
# the RG SP's facts on the root: start_udhcpc asks sw_ask_address) against a
# stand-in root: a stand-in wpa_cli (answers from files), a stand-in udhcpc (records its words, writes
# its discover lines to stderr, which ppwifi sends to ppwifi.err) and a stand-in for the shell that
# makes the sysfs writes, which plays the kernel (unbind drops the driver link; bind makes it and,
# 0.3 s later, the SDIO function). Names and the address are stand-ins (192.0.2.0/24 is for docs).
S2_WPA_CLI = r"""#!/bin/sh
shift 4
echo "$*" >>"$FAKE/calls"
case $1 in
    status)
        n=$(cat "$FAKE/status_n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" >"$FAKE/status_n"
        st=SCANNING
        if [ -s "$FAKE/assoc_at" ] && [ "$n" -ge "$(cat "$FAKE/assoc_at")" ]; then st=COMPLETED; fi
        echo "wpa_state=$st"
        [ "$st" = COMPLETED ] && echo "freq=$(cat "$FAKE/freq")"
        ;;
    scan)
        n=$(cat "$FAKE/scan_n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" >"$FAKE/scan_n"
        r=$(sed -n "${n}p" "$FAKE/scan_replies" 2>/dev/null)
        echo "${r:-OK}"
        ;;
    *) echo OK ;;
esac
"""
S2_UDHCPC = r"""#!/bin/sh
echo "$*" >"$FAKE/udhcpc.args"
n=$(cat "$FAKE/discovers" 2>/dev/null || echo 1)
i=0; while [ "$i" -lt "$n" ]; do echo "udhcpc: broadcasting discover" >&2; i=$((i + 1)); done
"""
S2_KSH = r"""#!/bin/sh
f=$5
case $f in
    */unbind) rm -f "$DEV/driver" ;;
    */bind)
        n=$(cat "$FAKE/bind_n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" >"$FAKE/bind_n"
        if [ "$n" -le "$(cat "$FAKE/bind_fails" 2>/dev/null || echo 0)" ]; then exit 1; fi
        ln -s "$DRV" "$DEV/driver"
        ( sleep 0.3; mkdir -p "$SYSD/bus/sdio/devices/mmc2:0001:1"
          echo sdio:c07v024CdC821 >"$SYSD/bus/sdio/devices/mmc2:0001:1/modalias" ) &
        ;;
esac
exit 0
"""
S2_SCRIPT = r"""
. "$PAPERPLANE_LIB/ppwifi"
IFACE=wlan0; PPWIFI_SDIO_MATCH=v024CdC821; PPWIFI_SDIO_HOST=4021000.mmc
superseded() { return 1; }
dhcp_check() { :; }
games_ready() { [ -d "$GAMES_MNT" ]; }
export DEV="$SYS/bus/platform/devices/4021000.mmc" DRV="$SYS/bus/platform/drivers/sunxi-mmc" SYSD="$SYS"
mkdir -p "$RUN_DIR" "$R" "$GAMES_DIR"
printf 'aaaa\ncccc\n' >"$R/saved"
link() { printf 'wpa_state=COMPLETED\nssid=x\nbssid=x\nssid_hex=%s\n' "$1" >"$R/link"; }
case $CASE in
    hit|miss|busy|late)
        printf 'aaaa 2437\nbbbb 5180\nzz 1\ncccc 5745\n' >"$CHANNELS"
        echo 2437 >"$FAKE/freq"
        case $CASE in
            hit) echo 2 >"$FAKE/assoc_at" ;;
            miss) echo OK >"$FAKE/scan_replies" ;;
            busy) printf 'FAIL-BUSY\nFAIL-BUSY\nOK\n' >"$FAKE/scan_replies" ;;
            late) echo FAIL-BUSY >"$FAKE/scan_replies"; echo 3 >"$FAKE/assoc_at"; echo 5200 >"$FAKE/freq" ;;
        esac
        chan_hint
        echo "hint=$HINT"; echo "hintfile=$(cat "$CHAN_HINT")"
        chan_after_on
        [ "$CASE" = miss ] && { echo 5200 >"$FAKE/freq"; echo 1 >"$FAKE/assoc_at"; }
        link aaaa
        chan_saved
        echo "file:"; cat "$CHANNELS"
        echo "calls:"; grep -v '^status' "$FAKE/calls"
        ;;
    full)
        echo 2412 >"$FAKE/freq"; echo 1 >"$FAKE/assoc_at"
        chan_hint; echo "hint=$HINT"; [ -e "$CHAN_HINT" ] || echo "no hint file"
        chan_after_on
        link aaaa; chan_saved; chan_saved
        echo 2462 >"$FAKE/freq"; chan_saved
        echo "file:"; cat "$CHANNELS"
        ;;
    ask|refused|noask|card|cardstale|cardbad|cardnone|nogames)
        # pp_testlog=1 counts the discovers; the card's file (ADDRS_CARD) is asked with when
        # this boot has no address for the network (tmpfs first).
        case $CASE in ask|refused|card|cardstale) echo "root=/dev/mmcblk0p2 pp_testlog=1" >"$PROC/cmdline" ;; esac
        link aaaa
        case $CASE in ask|refused) echo "aaaa 192.0.2.20" >"$ADDRS" ;; esac
        case $CASE in
            ask) printf 'aaaa 192.0.2.44\n' >"$ADDRS_CARD" ;;
            card) printf 'zzzz 192.0.2.99\naaaa 192.0.2.20\ncccc 192.0.2.6\n' >"$ADDRS_CARD" ;;
            cardstale) printf 'bbbb 192.0.2.5\naaaa 192.0.2.77\ncccc 192.0.2.6\n' >"$ADDRS_CARD" ;;
            cardbad) printf 'aaaa 999.1.1.1\ngarbage\naaaa\n' >"$ADDRS_CARD" ;;
        esac
        printf 'udhcpc: broadcasting discover\nold line\n' >"$ERR"
        case $CASE in refused|cardstale) echo 2 >"$FAKE/discovers" ;; esac
        start_udhcpc
        wait
        echo "args=$(cat "$FAKE/udhcpc.args")"
        ip=192.0.2.20; case $CASE in refused|cardstale) ip=192.0.2.31 ;; esac
        printf 'ip=%s/24\nrouter=192.0.2.1\n' "$ip" >"$R/lease"
        [ "$CASE" = nogames ] && rm -rf "$GAMES_MNT"
        dhcp_ask_note
        dhcp_ask_note
        echo "addrs:"; cat "$ADDRS"
        echo "card:"; cat "$ADDRS_CARD" 2>/dev/null || echo "(none)"
        ;;
    bind|bindretry|bindfails)
        mkdir -p "$DEV" "$DRV"; : >"$DRV/bind"; : >"$DRV/unbind"
        echo "$DRV" >"$R/host_driver"
        [ "$CASE" = bindretry ] && echo 1 >"$FAKE/bind_fails"
        [ "$CASE" = bindfails ] && echo 2 >"$FAKE/bind_fails"
        if host_bind_on; then echo "rc=0"; else echo "rc=1"; fi
        [ -e "$DEV/driver" ] && echo bound
        ;;
    unbind|unbound|nodevice|modules|bluetooth)
        mkdir -p "$DRV"; : >"$DRV/bind"; : >"$DRV/unbind"
        [ "$CASE" = nodevice ] || mkdir -p "$DEV"
        [ "$CASE" = unbind ] || [ "$CASE" = modules ] || [ "$CASE" = bluetooth ] && ln -s "$DRV" "$DEV/driver"
        # Bluetooth on (ppbt's mark) keeps the host bound.
        [ "$CASE" = bluetooth ] && mkdir -p "$PAPERPLANE_ROOT/run/ppbt" && : >"$PAPERPLANE_ROOT/run/ppbt/needs_host"
        [ "$CASE" = modules ] && echo "rtw88_8821cs 1 0 - Live 0x0" >"$PROC/modules"
        PPWIFI_MODULES="cfg80211 rtw88_8821cs"
        OFF_RESULT=off MY_SRC=user
        write_want off user
        host_off_after_off
        [ -e "$DEV/driver" ] || echo unbound
        [ -e "$R/host_driver" ] && echo "driver_file=${DRV##*/}:$(cat "$R/host_driver" | sed 's|.*/||')"
        if host_off_wanted; then echo wanted; else echo not_wanted; fi
        ;;
    keep)
        # The stand-in udhcpc writes "release" on TERM, as udhcpc -R sends its release at exit (dhcpc.c ret0), and
        # marks itself up once its trap is set (up_wait: until then, at most 10 s; a new script's first start on macOS
        # can take over a second, where a fixed 0.2 s let the TERM come before the trap).
        up_wait() { i=0; while [ ! -e "$FAKE/up" ] && [ $i -lt 1000 ]; do sleep 0.01; i=$((i + 1)); done; }
        # A person's off (want off, source user), a power-off (no word) and a suspend:
        # KILL, no release; so too an off whose request a newer 'on' replaced meanwhile. The restart of a Wi-Fi
        # wanted on (user-restart: this job's own request is 'on', as when reconcile finds wpa_supplicant gone):
        # dhcp_keep leaves it, and do_off's usual stop (stop_named, TERM) ends it, so the release is sent. The
        # retired test word pp_wifi_keeplease=1 changes nothing on the command line.
        cp "$FAKE/bin/releaser" "$FAKE/bin/udhcpc"
        echo "ip=192.0.2.20/24" >"$R/lease"
        for src in user user-newer user-restart shutdown shutdown-word; do
            if [ "$src" = shutdown-word ]; then
                echo "root=/dev/mmcblk0p2 pp_wifi_keeplease=1" >"$PROC/cmdline"
            else
                echo "root=/dev/mmcblk0p2" >"$PROC/cmdline"
            fi
            case $src in
                user|user-newer) write_want off user ;;
                user-restart) write_want on user ;;
                *) write_want off "${src%-word}" ;;
            esac
            read_want; MY_GEN=$WANT_GEN
            if [ "$src" = user-newer ]; then sleep 0.1; write_want on user; fi
            rm -f "$FAKE/released" "$FAKE/up"
            "$FAKE/bin/udhcpc" & pid=$!
            up_wait
            s=${src%-word}; s=${s%-newer}; s=${s%-restart}
            MY_SRC=$s dhcp_keep; sleep 0.2; alive "$pid" && echo "$src: running after dhcp_keep"
            MY_SRC=$s stop_named "$T_STOP_HELPERS" udhcpc
            alive "$pid" || echo "$src: stopped seen=$STOP_SEEN killed=${STOP_KILLED:--}"
            echo "$src: $(cat "$FAKE/released" 2>/dev/null || echo 'no release')"
        done
        rm -f "$FAKE/released" "$FAKE/up"
        "$FAKE/bin/udhcpc" & pid=$!
        up_wait
        MY_SRC=suspend dhcp_keep; sleep 0.2; alive "$pid" || echo "suspend: gone"
        echo "suspend: $(cat "$FAKE/released" 2>/dev/null || echo 'no release')"
        ;;
esac
echo "log:"
cat "$RUN_DIR/wifi.log" 2>/dev/null || :
"""
S2_CASES = ("hit", "miss", "busy", "late", "full", "ask", "refused", "noask", "bind", "bindretry", "bindfails",
            "unbind", "unbound", "nodevice", "modules", "bluetooth", "card", "cardstale", "cardbad", "cardnone", "nogames")


class S2Hunks(unittest.TestCase):
    """The functions of the switches and of the SDIO host against stand-ins, with the RG SP's facts: under dash here,
    under the image's BusyBox in Docker."""

    def make(self, base, case):
        root = os.path.join(base, case)
        fake = os.path.join(root, "fake")
        for d in ("run/paperplane", "proc", "sys/bus/sdio/devices", "sys/class/net", "mnt/games", "fake/bin"):
            os.makedirs(os.path.join(root, d))
        with open(os.path.join(root, "proc", "uptime"), "w") as fh:
            fh.write("12.34 50.00\n")
        open(os.path.join(root, "proc", "modules"), "w").close()
        # The RG SP's facts (the three switches on), as its builder writes them.
        common.stage_device_facts(root, FACTS)
        for name, text in (("wpa_cli", S2_WPA_CLI), ("udhcpc-stand-in", S2_UDHCPC), ("ksh", S2_KSH),
                           # One sleep, started before the up mark, waited for (a trapped TERM ends the wait): a sleep
                           # forked every 0.05 s was, for a moment after each fork, a second process named udhcpc,
                           # and stop_named could take it for one (seen=udhcpc,sleep).
                           ("releaser", "#!/bin/sh\ntrap 'echo release >\"$FAKE/released\"; exit 0' TERM\n"
                                        "sleep 1000 & s=$!\ni=0\n"
                                        "while [ -d /proc/$s ] && [ \"$(cat /proc/$s/comm 2>/dev/null)\" != sleep ] && "
                                        "[ $i -lt 1000 ]; do i=$((i + 1)); done\n"
                                        ": >\"$FAKE/up\"\nwait $s\n")):
            path = os.path.join(fake, "bin", name)
            with open(path, "w") as fh:
                fh.write(text)
            os.chmod(path, 0o755)
        return root

    def env(self, root, shell_bin="/bin:/usr/bin"):
        fake = os.path.join(root, "fake")
        return {"PAPERPLANE_ROOT": root, "PAPERPLANE_LIB": RUN_LIB, "PAPERPLANE_PATH": shell_bin, "PATH": shell_bin,
                "PPWIFI_SOURCE_ONLY": "1", "PPWIFI_BIN": os.path.join(fake, "bin"), "FAKE": fake,
                "PPWIFI_SH": os.path.join(fake, "bin", "ksh"),
                "PPWIFI_UDHCPC": os.path.join(fake, "bin", "udhcpc-stand-in"), "PPWIFI_T_HINT": "0"}

    def lines(self, out):
        """The log lines without their uptime, and every ms=/function_ms= value as N."""
        log = out.split("log:\n", 1)[1].splitlines()
        return [re.sub(r"\b(ms|function_ms)=\d+", r"\1=N", l.split(" ", 1)[1]) for l in log]

    def check(self, case, out):
        lines = self.lines(out)
        head = out.split("log:\n", 1)[0]
        if case in ("hit", "miss", "busy", "late"):
            self.assertIn("hint=2437 5745\nhintfile=initial_freq_list=2437 5745\n", head)
            self.assertIn("set initial_freq_list 0\n", head, "cleared in wpa_supplicant every time")
        if case == "hit":
            self.assertEqual(lines, ["channel_first freqs=2437,5745 result=hit ms=N full_scan=- tries=0 forgot=0",
                                     "channel_saved path=hit ms=N freq=2437 saved=same"])
            self.assertIn("file:\naaaa 2437\nbbbb 5180\nzz 1\ncccc 5745\ncalls:", head, "no write when nothing changed")
        elif case == "miss":
            self.assertEqual(lines, ["channel_first freqs=2437,5745 result=miss ms=N full_scan=OK tries=1 forgot=2",
                                     "channel_saved path=miss ms=N freq=5200 saved=new"])
            self.assertIn("file:\naaaa 5200\ncalls:", head, "the stale ones forgotten; bbbb is not saved")
            self.assertIn("calls:\nset initial_freq_list 0\nscan\n", head)
        elif case == "busy":
            self.assertEqual(lines[0], "channel_first freqs=2437,5745 result=miss ms=N full_scan=OK tries=3 forgot=2")
        elif case == "late":
            self.assertEqual(lines, ["channel_first freqs=2437,5745 result=late ms=N full_scan=FAIL-BUSY tries=1 forgot=0",
                                     "channel_saved path=hit ms=N freq=5200 saved=changed"])
        elif case == "full":
            self.assertIn("hint=\nno hint file\n", head)
            self.assertEqual(lines, ["channel_saved path=full ms=N freq=2412 saved=new",
                                     "channel_saved path=- ms=- freq=2412 saved=same",
                                     "channel_saved path=- ms=- freq=2462 saved=changed"])
            self.assertIn("file:\naaaa 2462\n", head)
        elif case in ("ask", "refused", "noask", "card", "cardstale", "cardbad", "cardnone", "nogames"):
            args = head.split("args=", 1)[1].split("\n", 1)[0]
            # (asked address or None, the dhcp_ask line, the card file after the lease or None)
            want = {
                "ask": ("192.0.2.20", "asked=yes got=same discovers=1 ms=N from=tmpfs card=changed", "aaaa 192.0.2.20\n"),
                "refused": ("192.0.2.20", "asked=yes got=other discovers=2 ms=N from=tmpfs card=new", "aaaa 192.0.2.31\n"),
                "noask": (None, "asked=no got=- discovers=- ms=N from=- card=new", "aaaa 192.0.2.20\n"),
                "card": ("192.0.2.20", "asked=yes got=same discovers=1 ms=N from=card card=same",
                         "zzzz 192.0.2.99\naaaa 192.0.2.20\ncccc 192.0.2.6\n"),
                "cardstale": ("192.0.2.77", "asked=yes got=other discovers=2 ms=N from=card card=changed",
                              "aaaa 192.0.2.31\ncccc 192.0.2.6\n"),
                "cardbad": (None, "asked=no got=- discovers=- ms=N from=- card=changed", "aaaa 192.0.2.20\n"),
                "cardnone": (None, "asked=no got=- discovers=- ms=N from=- card=new", "aaaa 192.0.2.20\n"),
                "nogames": (None, "asked=no got=- discovers=- ms=N from=- card=no_games", None)}[case]
            if want[0] is None:
                self.assertNotIn(" -r ", args)
                self.assertTrue(args.endswith("-t 6 -T 1 -A 1"), args)
            else:
                self.assertTrue(args.endswith("-t 6 -T 1 -A 1 -r " + want[0]), args)
            self.assertEqual(lines, ["dhcp_ask " + want[1]])
            self.assertIn("-f -R -i wlan0", args, "a person's off and a power-off still release")
            ip = "192.0.2.31" if case in ("refused", "cardstale") else "192.0.2.20"
            self.assertIn(f"addrs:\naaaa {ip}\ncard:\n", head)
            self.assertTrue(head.endswith("card:\n" + (want[2] or "(none)\n")), head)
        elif case == "bind":
            self.assertEqual(lines, ["host_bind dev=4021000.mmc driver=sunxi-mmc rc=0 ms=N tries=1 bound=yes function=yes function_ms=N"])
            self.assertIn("rc=0\nbound\n", head)
        elif case == "bindretry":
            self.assertEqual(lines, ["host_bind dev=4021000.mmc driver=sunxi-mmc rc=0 ms=N tries=2 bound=yes function=yes function_ms=N"])
        elif case == "bindfails":
            self.assertRegex(lines[0], r"^host_bind dev=4021000.mmc driver=sunxi-mmc rc=[1-9]\d* ms=N tries=2 bound=no "
                                       r"function=no function_ms=-$")
            self.assertIn("rc=1\n", head)
        elif case == "unbind":
            self.assertEqual(lines, ["host_unbind dev=4021000.mmc driver=sunxi-mmc rc=0 ms=N unbound=yes src=user"])
            self.assertIn("unbound\ndriver_file=sunxi-mmc:sunxi-mmc\nnot_wanted\n", head)
        elif case == "unbound":
            self.assertEqual(lines, ["host_unbind skipped why=unbound src=user"])
        elif case == "nodevice":
            self.assertEqual(lines, [], "no Wi-Fi host in this device tree: no line")
            self.assertIn("not_wanted", head)
        elif case == "modules":
            self.assertEqual(lines, ["host_unbind skipped why=modules src=user"])
        elif case == "bluetooth":
            self.assertEqual(lines, ["host_unbind skipped why=bluetooth src=user"])
            self.assertNotIn("unbound\n", head, "the host stays bound while Bluetooth needs it")
            self.assertIn("wanted\n", head.replace("not_wanted", ""))

    def test_under_dash(self):
        with tempfile.TemporaryDirectory() as tmp:
            for case in S2_CASES:
                root = self.make(tmp, case)
                # No setsid on this host (BusyBox has it); the host's /proc is not Linux's.
                setsid = os.path.join(root, "fake", "host", "setsid")
                os.makedirs(os.path.dirname(setsid))
                with open(setsid, "w") as fh:
                    fh.write('#!/bin/sh\nexec "$@"\n')
                os.chmod(setsid, 0o755)
                path = os.path.dirname(setsid) + ":/bin:/usr/bin"
                env = dict(self.env(root, path), CASE=case, PPWIFI_PIDPROC=os.path.join(root, "proc"))
                r = subprocess.run(["/bin/dash", "-c", S2_SCRIPT], env=env, capture_output=True, text=True,
                                   timeout=120, stdin=subprocess.DEVNULL)
                self.assertEqual(r.returncode, 0, case + r.stdout + r.stderr)
                with self.subTest(case=case):
                    self.check(case, r.stdout)

    def test_under_the_images_busybox(self):
        if not docker_ready():
            raise unittest.SkipTest(f"no docker or {DOCKER_IMAGE}")
        script = r"""
BB=/x/bb; mkdir -p $BB; cp /in/busybox $BB/busybox; $BB/busybox --install -s $BB
for c in $CASES; do
    cp -r /in/$c /x/$c
    for f in /x/$c/fake/bin/*; do sed -i "1s|.*|#!$BB/sh|" "$f"; done
    echo "== $c"
    PAPERPLANE_ROOT=/x/$c PAPERPLANE_LIB=/in/lib PAPERPLANE_PATH=$BB PATH=$BB PPWIFI_SOURCE_ONLY=1 PPWIFI_BIN=/x/$c/fake/bin \
        FAKE=/x/$c/fake PPWIFI_SH=/x/$c/fake/bin/ksh PPWIFI_UDHCPC=/x/$c/fake/bin/udhcpc-stand-in PPWIFI_T_HINT=0 \
        CASE=$c $BB/sh -c "$1"
done
"""
        cases = S2_CASES + ("keep",)
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in")
            os.makedirs(os.path.join(inp, "lib"))
            pinned_busybox(os.path.join(inp, "busybox"))
            for name in ("common.sh", "ppwifi"):
                shutil.copy(os.path.join(RUN_LIB, name), os.path.join(inp, "lib"))
            for case in cases:
                self.make(inp, case)
            r = subprocess.run(["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network",
                                "none", "--tmpfs", "/x:exec", "--name", f"pp-h700-s2-hunks-{os.getpid()}", "-e",
                                "CASES=" + " ".join(cases), "-v", f"{inp}:/in:ro", DOCKER_IMAGE, "/in/busybox", "sh",
                                "-c", script, "t", S2_SCRIPT], capture_output=True, text=True, timeout=600)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        parts = dict(p.split("\n", 1) for p in r.stdout.split("== ")[1:])
        for case in S2_CASES:
            with self.subTest(case=case):
                self.check(case, parts[case])
        keep = parts["keep"]
        for line in ("user-restart: running after dhcp_keep", "user-restart: stopped seen=udhcpc killed=-",
                     "user-restart: release"):
            self.assertIn(line + "\n", keep, "the restart of a Wi-Fi wanted on: udhcpc's usual stop (TERM), the release")
        for src in ("user", "user-newer"):
            self.assertNotIn(f"{src}: running after dhcp_keep", keep, "a person's off kills udhcpc")
            self.assertIn(f"{src}: no release\n", keep, "a person's off: no release")
        for src in ("shutdown", "shutdown-word"):
            self.assertNotIn(f"{src}: running after dhcp_keep", keep, "a power-off kills udhcpc")
            self.assertIn(f"{src}: no release\n", keep, "a power-off, with or without pp_wifi_keeplease=1: no release")
        for line in ("suspend: gone", "suspend: no release"):
            self.assertIn(line + "\n", keep, "a suspend kills udhcpc")
        self.assertEqual(self.lines(keep), ["dhcp_keep lease=yes at=off", "dhcp_keep lease=yes at=off",
                                            "dhcp_keep lease=yes at=power_off", "dhcp_keep lease=yes at=power_off",
                                            "dhcp_keep lease=yes at=sleep"])



if __name__ == "__main__":
    unittest.main()
