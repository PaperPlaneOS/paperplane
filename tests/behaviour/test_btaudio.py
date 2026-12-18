#!/usr/bin/env python3
"""Host tests for Bluetooth audio's image staging (image/btaudio.py: the programs, libraries and pins every image with
Bluetooth takes) and for the test kit's measurement (system/lib/paperplane/btaudiolog, with the hooks the builder adds
to its kit's image only), under dash against test_diag_shell's fixture tree.

Run with: python3 -I tests/behaviour/test_btaudio.py

Stand-ins: bluealsactl (list-pcms, info) and BusyBox's sed, tr, wc and grep from the host. What this can't show:
BlueZ, BlueALSA, the radio, the loopback card or any sound (test_ppbt.py and test_ppbt_audio.py show ppbt's and the
relay's part).

Host only; writes only its fixture folders (removed afterwards); no bytecode.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_diag_shell as ds  # noqa: E402  (its Fixture, stand-ins and helpers)
sys.path.insert(0, ds.ROOT)
from image import btaudio, common, testkit  # noqa: E402

SYSTEM = ds.SYSTEM
PCM_PATH = "/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dpsrc/sink"
BLUEALSACTL = r'''
case $1 in
    list-pcms) echo "%s" ;;
    info) printf 'Device: /org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF\nRunning: true\nRate: 44100 Hz\nSelected codec: SBC:ffff0235\nDelay: 150.0 ms\nSoftVolume: false\nVolume: 63 63\n' ;;
esac
''' % PCM_PATH
# The applets btaudiolog asks BusyBox for, from the host.
BUSYBOX = r'''
a=$1; shift
case $a in sed|tr|wc|grep) exec "$a" "$@" ;; esac
exit 1
'''
# bluetoothd's lines: one of each kind the copy keeps or leaves out (a name, a signal strength, an adapter debug line
# that is not a disconnection).
BLUEZ_LOG = ("bluetoothd[9]: Device dev_AA_BB_CC_DD_EE_FF connected\n"
             "bluetoothd[9]: src/adapter.c:dev_disconnected() Device AA:BB:CC:DD:EE:FF disconnected, reason 3\n"
             "bluetoothd[9]: src/adapter.c:device_found_callback() hci0 addr 11:22:33:44:55:66, rssi -60 flags 0x0000\n"
             "bluetoothd[9]: src/adapter.c:start_discovery() sender :1.4\n"
             "bluetoothd[9]: src/device.c:device_set_name() Name: Neighbour Phone\n"
             "bluetoothd[9]: profiles/audio/avdtp.c:avdtp_ref() 0x1234: ref=2\n")


class Fixture:
    def __init__(self, test, testlog=True):
        fx = ds.Fixture(ds.DASH)
        test.addCleanup(fx.cleanup)
        self.fx = fx
        with open(os.path.join(SYSTEM, "lib", "paperplane", "btaudiolog")) as fh:
            fx.install_script("btaudiolog", fh.read())
        fx.prepare_run_dir()
        for sub in ("run/ppbt", "run/ppbt-audio", "proc/net"):
            os.makedirs(os.path.join(fx.root, sub), exist_ok=True)
        if not testlog:
            fx.write("proc/cmdline", "root=/dev/mmcblk0p2 rootwait ro init=/init\n")
        fx.write("proc/stat", "cpu  100 0 50 800 10 0 0 0 0 0\n")
        fx.write("proc/meminfo", "MemTotal: 1000000 kB\nMemAvailable: 600000 kB\n")
        fx.write("proc/net/dev", "Inter-|\n face |\n  wlan0: 1000 10 0 0 0 0 0 0 2000 20 0 0 0 0 0 0\n")
        fx.write("run/ppbt/state", "on\n")
        fx.write("run/ppbt/summary", "bt=on\naudio=1\naudio_card=2\n")
        fx.write("run/ppbt-audio/volume", "10\n")
        fx.write("run/paperplane/bt.log", "100 on done ms=3000 src=user\n"
                 "200 agent audio there id=d5 ms=900\n200 agent scan start s=30\n")
        fx.write("run/ppbt/bluetoothd.log", BLUEZ_LOG)
        bins = os.path.join(fx.dir, "bins")
        os.makedirs(bins)
        self.bins = bins
        for name, body in (("bluealsactl", BLUEALSACTL), ("busybox", BUSYBOX)):
            fx.write_exec(os.path.join(bins, name), f"#!{ds.DASH}\n{body}")

    def env(self):
        b = self.bins
        return self.fx.env(BTAUDIO_BLUEALSACTL=f"{b}/bluealsactl", PAPERPLANE_BUSYBOX=f"{b}/busybox")

    def call(self, *args):
        return self.fx.call([os.path.join(self.fx.lib, "btaudiolog"), *args], env=self.env(), stdin=subprocess.DEVNULL)

    def spawn_run(self, src="user"):
        proc = subprocess.Popen([os.path.join(self.fx.lib, "btaudiolog"), "run", f"src={src}"], env=self.env(),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self.fx.procs.append(proc)
        return proc

    def log(self):
        path = os.path.join(self.fx.run, "btaudio.log")
        if not os.path.exists(path):
            return ""
        with open(path, errors="replace") as fh:
            return fh.read()

    def wait_log(self, text, count=1):
        return ds.wait_until(lambda: self.log().count(text) >= count, f"{text!r} in btaudio.log")


class Script(unittest.TestCase):
    def test_a_plain_boot_does_nothing(self):
        t = Fixture(self, testlog=False)
        for args in (("run", "src=user"), ("stop", "src=user")):
            self.assertEqual(t.call(*args).returncode, 0, args)
        self.assertEqual(t.log(), "")

    def test_a_run_measures_and_copies_the_lines_masked(self):
        t = Fixture(self)
        proc = t.spawn_run()
        t.wait_log("tick ")
        tick = [l for l in t.log().splitlines() if " tick " in l][0]
        for text in ("Running=true", "Selected_codec=SBC:ffff0235", "SoftVolume=false", "Volume=63_63",
                     "wlan_rx=1000 wlan_tx=2000", "audio=1 audio_card=2 level=10", "mem_avail_kb=600000"):
            self.assertIn(text, tick)
        t.wait_log("bluetoothd: ")
        log = t.log()
        self.assertIn("agent audio there id=d5", log)
        self.assertNotIn("scan start", log)  # only the audio-related agent lines
        self.assertIn("Device dev_xx:xx:xx:xx:xx:xx connected", log)
        self.assertIn("dev_disconnected() Device xx:xx:xx:xx:xx:xx disconnected, reason 3", log)
        self.assertIn("avdtp_ref()", log)
        for left_out in ("rssi", "Neighbour Phone", "start_discovery"):
            self.assertNotIn(left_out, log)
        self.assertNotIn("AA_BB", log)
        self.assertNotIn("AA:BB", log)
        # The stop ends the run at once (KILL); lines that came after its last copy are copied by the off's flush.
        with open(os.path.join(t.fx.run, "bt.log"), "a") as fh:
            fh.write("300 agent disconnected id=d5 kind=audio bearer=classic\n300 agent stop\n")
        self.assertEqual(t.call("stop", "src=suspend").returncode, 0)
        proc.wait(timeout=10)  # hang guard: a KILL ends it at once
        self.assertIn("stop src=suspend", t.log())
        self.assertNotIn("agent disconnected", t.log())
        self.assertEqual(t.call("flush").returncode, 0)
        log = t.log()
        self.assertIn("300 agent disconnected id=d5", log)
        self.assertEqual(log.count("agent audio there id=d5"), 1)  # read once, from where the run had read
        self.assertIn("run end", log)
        self.assertEqual(t.call("flush").returncode, 0)  # once a stop
        self.assertEqual(t.log().count("run end"), 1)

    def test_the_services_memory_and_mappings(self):
        t = Fixture(self)
        sleeper = subprocess.Popen(["sleep", "60"])  # a live pid for the script's kill -0
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        pid = str(sleeper.pid)
        t.fx.write("run/ppbt-audio/bluealsad.pid", pid + "\n")
        os.makedirs(os.path.join(t.fx.root, "proc", pid))
        t.fx.write(f"proc/{pid}/stat", f"{pid} (bluealsad) S 1 1 1 0 -1 0 0 0 0 0 30 20 0 0 20 0 1 0 100\n")
        t.fx.write(f"proc/{pid}/status", "Name:\tbluealsad\nVmRSS:\t    2468 kB\n")
        t.fx.write(f"proc/{pid}/comm", "bluealsad\n")
        t.fx.write(f"proc/{pid}/maps",
                   "aaaab000-aaaac000 r-xp 00000000 b3:02 12 /usr/bin/bluealsad\n"
                   "aaaad000-aaaae000 rw-p 00001000 b3:02 12 /usr/bin/bluealsad\n"
                   "ffff9000-ffffa000 r-xp 00002000 b3:02 40 /usr/lib/aarch64-linux-gnu/libglib-2.0.so.0.8400.4\n"
                   "ffffb000-ffffc000 rw-p 00000000 00:00 0 \n")
        proc = t.spawn_run()
        t.wait_log("tick ")
        tick = [l for l in t.log().splitlines() if " tick " in l][0]
        self.assertIn("bluealsad_cpu_ms=500 bluealsad_rss_kb=2468 ", tick)  # the status file's tab after the key
        t.call("stop", "src=user")
        proc.wait(timeout=10)  # hang guard
        self.assertEqual(t.call("maps").returncode, 0)
        maps = [l.split(" ", 1)[1] for l in t.log().splitlines() if " maps " in l or " bluealsad maps " in l]
        self.assertEqual(maps, [f"bluealsad maps pid={pid} comm=bluealsad",
                                "maps aaaab000-aaaac000 00000000 /usr/bin/bluealsad",
                                "maps ffff9000-ffffa000 00002000 /usr/lib/aarch64-linux-gnu/libglib-2.0.so.0.8400.4"])

    def test_bluetoothds_lines_carry_the_time_they_were_written_at(self):
        """In place of bluetoothd (ppbt's hook): bluetoothd with its arguments and the debug files, each of its lines,
        stdout and stderr, the last one without its newline too, with the uptime in ms first."""
        t = Fixture(self)
        t.fx.write("proc/uptime", "12.34 1.00\n")
        fake = os.path.join(t.bins, "bluetoothd")
        t.fx.write_exec(fake, f"#!{ds.DASH}\n"
                              'echo "bluetoothd[9]: Bluetooth daemon 5.82 args=$*"\n'
                              'echo "bluetoothd[9]: src/adapter.c:adapter_start() adapter /org/bluez/hci0" >&2\n'
                              'printf "bluetoothd[9]: last"\n')
        r = t.fx.call([os.path.join(t.fx.lib, "btaudiolog"), "-n", "-f", "main.conf"],
                      env=dict(t.env(), BTAUDIO_BLUETOOTHD=fake), stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "12340 bluetoothd[9]: Bluetooth daemon 5.82 args=--debug=*src/adapter.c:*src/device.c:*profiles/audio/* "
            "-n -f main.conf",
            "12340 bluetoothd[9]: src/adapter.c:adapter_start() adapter /org/bluez/hci0",
            "12340 bluetoothd[9]: last"])

    def test_a_later_run_replaces_the_one_before(self):
        t = Fixture(self)
        first = t.spawn_run(src="user")
        t.wait_log("run start src=user")
        t.spawn_run(src="resume")
        t.wait_log("run start src=resume")
        first.wait(timeout=10)  # hang guard
        t.wait_log("run end")


class Image(unittest.TestCase):
    def test_the_plain_scripts_have_no_measurement(self):
        for rel in ("lib/paperplane/ppbt", "lib/paperplane/boot-record.sh"):
            with open(os.path.join(SYSTEM, *rel.split("/"))) as fh:
                self.assertNotIn("btaudiolog", fh.read(), rel)

    SCRIPTS = ("lib/paperplane/ppbt", "lib/paperplane/ppwifi", "lib/paperplane/boot-record.sh")

    def hooked(self):
        stage = self.enterContext(tempfile.TemporaryDirectory())
        for rel in self.SCRIPTS:
            os.makedirs(os.path.join(stage, os.path.dirname(rel)), exist_ok=True)
            shutil.copy(os.path.join(SYSTEM, *rel.split("/")), os.path.join(stage, *rel.split("/")))
        with self.assertRaisesRegex(common.BuildError, "needs /lib/paperplane/btaudiolog"):
            btaudio.add_hooks(stage)
        shutil.copy(os.path.join(SYSTEM, "lib", "paperplane", "btaudiolog"), os.path.join(stage, "lib", "paperplane"))
        self.assertEqual(set(btaudio.add_hooks(stage)), {"/" + rel for rel in self.SCRIPTS})
        out = {}
        for rel in self.SCRIPTS:
            with open(os.path.join(stage, *rel.split("/"))) as fh:
                out[rel] = fh.read()
        return out

    def test_the_hooks_go_where_ppbt_needs_them(self):
        files = self.hooked()
        ppbt = files["lib/paperplane/ppbt"]
        for rel in self.SCRIPTS:
            self.assertEqual(subprocess.run([ds.DASH, "-n"], input=files[rel], text=True).returncode, 0, rel)
        # The run after "on done"; its stop first in an off, before the relay's; the relay's counters on test boots.
        self.assertLess(ppbt.index('blog "on done'), ppbt.index('"$LIB/btaudiolog" run src=$MY_SRC'))
        do_off = ppbt.index("do_off() {")
        stop = ppbt.index('"$LIB/btaudiolog" stop src=')
        self.assertLess(do_off, stop)
        self.assertLess(stop, ppbt.index("    audio_stop\n", do_off))
        stats = ppbt.index("testlog_on && export PPBT_AUDIO_STATS_MS=10000")
        self.assertLess(ppbt.index("relay_start() {"), stats)
        self.assertLess(stats, ppbt.index('"$RELAY" relay "$PLUGIN"'))
        # The flush once the off has stopped the processes; the mappings at each start of the service; bluetoothd
        # through btaudiolog (its debug lines).
        flush = ppbt.index('"$LIB/btaudiolog" flush')
        self.assertLess(ppbt.index('stop_named 5 dbus-daemon', do_off), flush)
        self.assertLess(flush, ppbt.index("    wait_save\n", do_off))
        maps = ppbt.index('"$LIB/btaudiolog" maps')
        self.assertLess(ppbt.index("service_start() {"), maps)
        self.assertLess(ppbt.index('>"$AR/bluealsad.pid"'), maps)
        wrap = ppbt.index("BLUETOOTHD=$LIB/btaudiolog;")
        self.assertLess(wrap, ppbt.index('"$BLUETOOTHD" -n -f'))
        self.assertLess(ppbt.index("do_on() {"), wrap)
        # The measurement's own log; Bluetooth's errors and its 200 lines are in every full record (boot-record.sh).
        record = files["lib/paperplane/boot-record.sh"]
        for title in ("bluetooth audio measurement, last 256 KiB", "bluetooth audio measurement errors, last 8 KiB",
                      "bluetooth errors (ppbt.err), last 8 KiB",
                      "bluetooth log (on, off, sleep, wake, power-off, audio), last 200 lines"):
            self.assertIn(f"section '{title}'", record)

    def marks(self, text, start, end):
        """The step names marked between START and END, in their order."""
        body = text[text.index(start):]
        body = body[:body.index(end)]
        return [line.split("kit_step ", 1)[1] for line in body.splitlines() if "testlog_on && kit_step " in line]

    def test_the_step_times_of_bluetooths_on_and_off_and_wifis_off(self):
        """Each step of ppbt's on and off and ppwifi's off is marked where it ends, in order, and the times follow the
        on's or off's own line on a test boot."""
        files = self.hooked()
        ppbt, ppwifi = files["lib/paperplane/ppbt"], files["lib/paperplane/ppwifi"]
        self.assertEqual(self.marks(ppbt, "do_off() {", "\n}\n"),
                         ["measure", "audio", "agent", "bluetoothd", "dbus", "flush", "save", "modules", "host"])
        self.assertEqual(self.marks(ppbt, "do_on() {", "\n}\n"),
                         ["host", "modules", "dbus", "restore", "powered", "service"])
        self.assertEqual(self.marks(ppwifi, "\ndo_off() {", "\n}\n"),
                         ["services", "wait", "helpers", "disc", "wpa", "files", "ip", "modules", "last"])
        for text, start, done, line in ((ppbt, "do_off() {", 'blog "off done ms=', 'blog "off steps$KIT_STEPS"'),
                                        (ppbt, "do_off() {", 'blog "off STUCK ms=', 'blog "off steps$KIT_STEPS"'),
                                        (ppbt, "do_on() {", 'blog "on done ms=', 'blog "on steps$KIT_STEPS"'),
                                        (ppwifi, "\ndo_off() {", 'wlog "off done ms=', 'wlog "off steps$KIT_STEPS"'),
                                        (ppwifi, "\ndo_off() {", 'wlog "off STUCK ms=', 'wlog "off steps$KIT_STEPS"')):
            at = text.index(done, text.index(start))
            self.assertEqual(text[at:].split("\n", 2)[1].strip(), "testlog_on && " + line, done)
        # The marks' own time: each the ms since the one before, from the step's start.
        fn = [l for l in ppbt.splitlines() if l.startswith("kit_step() {")]
        self.assertEqual(len(fn), 1)
        r = subprocess.run([ds.DASH, "-c", 'n=0; now_ms() { n=$((n + 1)); NOW_MS=$((1000 + n * n * 10)); }\n' + fn[0] +
                            '\nnow_ms; KIT_T=$NOW_MS; KIT_STEPS=; kit_step audio; kit_step agent; echo "steps$KIT_STEPS"'],
                           capture_output=True, text=True)
        self.assertEqual(r.stdout, "steps audio:30 agent:50\n", r.stderr)

    def test_the_pins_name_every_program(self):
        pin = {"package": "bluez-alsa", "output": "x", "sha256": "0" * 64, "bytes": 1}
        good = {"bt_audio": {"libs": {"manifest": "m.json", "default_dir": "work/x"},
                             "binaries": {n: dict(pin) for n in btaudio.BINARIES},
                             "modules": {"h1": {"kernel/sound/drivers/snd-aloop.ko": "1" * 64}}}}
        self.assertEqual(sorted(btaudio.load_pins(good, "chip.json")["binaries"]), sorted(btaudio.BINARIES))
        bad = __import__("copy").deepcopy(good)
        del bad["bt_audio"]["binaries"]["ppbt-audio"]
        with self.assertRaisesRegex(common.BuildError, "bt_audio.binaries must name"):
            btaudio.load_pins(bad, "chip.json")
        with self.assertRaisesRegex(common.BuildError, "no bt_audio section"):
            btaudio.load_pins({}, "chip.json")
        # No Bluetooth or no games set: no Bluetooth audio, and a kit that asks for the measurement is refused.
        self.assertIsNone(btaudio.load(None, good, "chip.json", ds.ROOT, None, None, None))
        kit = {"where": "kit.json", "spec": {"bt_audio_test": True}}
        with self.assertRaisesRegex(common.BuildError, "needs \"bluetooth\": true and the games set"):
            btaudio.load(kit, good, "chip.json", ds.ROOT, None, {"libs": {"files": {}}}, None)

    def bta(self, kit_test):
        bins = {n: {"data": n.encode(), "sha256": "x", "bytes": len(n), "path": p, "from": "test"}
                for n, p in btaudio.BINARIES.items() if kit_test or n not in btaudio.KIT_BINARIES}
        lib = "usr/lib/aarch64-linux-gnu/"
        return {"binaries": bins, "ports_shared": {lib + "libffi.so.8.1.4"}, "kit_test": kit_test,
                "libs": {"manifest": "m.json", "files": {lib + "libsbc.so.1.3.1": {"data": b"sbc", "mode": 0o644},
                                                         lib + "libsbc.so.1": {"link": "libsbc.so.1.3.1"},
                                                         lib + "libffi.so.8.1.4": {"data": b"ffi", "mode": 0o644}}}}

    def test_every_image_with_bluetooth_stages_the_programs_and_the_kit_adds_bluealsactl(self):
        lib = "usr/lib/aarch64-linux-gnu/"
        stage = self.enterContext(tempfile.TemporaryDirectory())
        report = btaudio.stage(stage, self.bta(False), {})
        mode = lambda rel: os.stat(os.path.join(stage, rel)).st_mode & 0o777
        self.assertEqual(mode("usr/bin/bluealsad"), 0o755)
        self.assertEqual(mode("usr/sbin/ppbt-audio"), 0o755)
        self.assertEqual(mode(lib + "alsa-lib/libasound_module_pcm_bluealsa.so"), 0o644)
        self.assertEqual(mode("usr/share/doc/bluez-alsa/LICENSE"), 0o644)
        self.assertFalse(os.path.exists(os.path.join(stage, "usr/bin/bluealsactl")))
        self.assertEqual(os.readlink(os.path.join(stage, lib + "libsbc.so.1")), "libsbc.so.1.3.1")
        self.assertFalse(os.path.exists(os.path.join(stage, lib + "libffi.so.8.1.4")))
        self.assertEqual(report["shared_with_ports"], ["/" + lib + "libffi.so.8.1.4"])
        self.assertFalse(report["measurement"])
        self.assertEqual(btaudio.programs(self.bta(False)), ("usr/bin/bluealsad", "usr/sbin/ppbt-audio"))
        with self.assertRaisesRegex(common.BuildError, "is on the root before"):
            btaudio.stage(stage, self.bta(False), {})
        kit_stage = self.enterContext(tempfile.TemporaryDirectory())
        btaudio.stage(kit_stage, self.bta(True), {})
        self.assertTrue(os.path.exists(os.path.join(kit_stage, "usr/bin/bluealsactl")))
        self.assertIn("usr/bin/bluealsactl", btaudio.programs(self.bta(True)))

    def test_the_kit_key_needs_a_frontend_and_test_boots(self):
        kit_dir = self.enterContext(tempfile.TemporaryDirectory())
        spec = {"format": 1, "name": "x", "devices": ["rg-sp"], "bt_audio_test": True,
                "entries": [{"name": "test", "args": ["pp_testlog=1"]}, {"name": "plain", "args": []}]}

        def kit():
            with open(os.path.join(kit_dir, "kit.json"), "w") as fh:
                json.dump(spec, fh)
            return testkit.load_kit(kit_dir, "rg-sp")

        with self.assertRaisesRegex(common.BuildError, "bt_audio_test needs a frontend and pp_testlog=1"):
            common.root_extras({"name": "menu"}, kit(), {}, "rg-sp")
        spec["entries"] = spec["entries"][:1]
        with self.assertRaisesRegex(common.BuildError, "bt_audio_test needs a frontend"):
            common.root_extras(None, kit(), {}, "rg-sp")
        extras = common.root_extras({"name": "menu"}, kit(), {}, "rg-sp")
        self.assertTrue(extras["bt_audio_test"])
        self.assertNotIn("lib/paperplane/btaudiolog", common.root_skip(extras))
        self.assertIn("lib/paperplane/btaudiolog", common.root_skip(dict(extras, bt_audio_test=False)))
        spec["bt_audio_test"] = "yes"
        with self.assertRaisesRegex(common.BuildError, "bt_audio_test must be true or false"):
            kit()

    def test_the_test_image_kit(self):
        kit = testkit.load_kit(os.path.join(ds.ROOT, "tests", "kits", "btaudio4-rg-sp"), "rg-sp")
        self.assertTrue(kit["spec"]["bt_audio_test"])
        self.assertTrue(common.root_extras({"name": "menu"}, kit, {}, "rg-sp")["bt_audio_test"])


if __name__ == "__main__":
    unittest.main()
