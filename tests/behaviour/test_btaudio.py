#!/usr/bin/env python3
"""Host tests for the Bluetooth audio test (system/lib/paperplane/btaudiotest) and what the image builder adds for it on
its kit's image only (image/btaudio.py: the hooks in ppbt, the system bus's policy and boot-record.sh; the kit key),
under dash against test_diag_shell's fixture tree.

Run with: python3 -I tests/behaviour/test_btaudio.py

Stand-ins play Bluetooth: ppbt (scan, pair, connect: the devices and op_status files the agent writes), ppbt-audio
(find: the audio devices BlueZ knows; relay: a process that waits), bluealsactl (list-pcms: the stream while the
"world" has one; info), bluealsad and insmod. What this can't show: BlueZ, BlueALSA, the radio, the loopback card or
any sound.

Host only; writes only its fixture folders (removed afterwards); no bytecode.
"""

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
NAME_HEX = "4865616470686f6e6573"  # "Headphones"
PAD_HEX = "50726f20436f6e74726f6c6c6572"
ADDRESS_PATH = "/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dpsrc/sink"

# The world the stand-ins share (FAKE_WORLD): audio (ppbt-audio find's lines), pcm (a stream is there), connects
# (a connect brings the stream back when this file exists).
PPBT = r'''
echo "ppbt $*" >>"$PAPERPLANE_TEST_LOG"
W=$FAKE_WORLD
B=$PAPERPLANE_ROOT/run/ppbt
case $1 in
    pair)
        sed -i.bak "s/^id=$2 kind=other paired=0/id=$2 kind=other paired=1/" "$B/devices"
        sed -i.bak "s/^paired=0 connected=0 name_hex=/paired=1 connected=1 name_hex=/" "$W/audio"
        printf 'op=pair id=%s state=failed reason=no_input\n' "$2" >"$B/op_status"
        : >"$W/pcm" ;;
    connect)
        printf 'op=connect id=%s state=failed reason=no_input\n' "$2" >"$B/op_status"
        [ -e "$W/connects" ] && { sed -i.bak "s/^paired=1 connected=0 /paired=1 connected=1 /" "$W/audio"; : >"$W/pcm"; } ;;
esac
exit 0
'''
RELAY = r'''
case $1 in
    find) cat "$FAKE_WORLD/audio" 2>/dev/null ;;
    relay) echo "0 relay start capture=fake buffer_ms=100"; exec sleep 1000 ;;
esac
'''
BLUEALSACTL = r'''
case $1 in
    list-pcms) [ -e "$FAKE_WORLD/pcm" ] && echo "%s" ;;
    info) printf 'Device: /org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF\nRunning: true\nRate: 44100 Hz\nSelected codec: SBC:ffff0235\nDelay: 150.0 ms\nVolume: 63 63\n' ;;
esac
''' % ADDRESS_PATH
BLUEALSAD = 'echo "bluealsad $*" >>"$PAPERPLANE_TEST_LOG"; exec sleep 1000\n'
INSMOD = 'echo "insmod $*" >>"$PAPERPLANE_TEST_LOG"\n'
# The applets btaudiotest asks BusyBox for, from the host.
BUSYBOX = r'''
a=$1; shift
case $a in sed|tr|wc) exec "$a" "$@" ;; esac
exit 1
'''


class Fixture:
    def __init__(self, test, testlog=True):
        fx = ds.Fixture(ds.DASH)
        test.addCleanup(fx.cleanup)
        self.fx = fx
        with open(os.path.join(SYSTEM, "lib", "paperplane", "btaudiotest")) as fh:
            fx.install_script("btaudiotest", fh.read())
        fx.prepare_run_dir()
        self.world = os.path.join(fx.dir, "world")
        os.makedirs(self.world)
        for sub in ("run/ppbt", "run/user/0", "proc/sys/kernel", "proc/net"):
            os.makedirs(os.path.join(fx.root, sub), exist_ok=True)
        if not testlog:
            fx.write("proc/cmdline", "root=/dev/mmcblk0p2 rootwait ro init=/init\n")
        fx.write("proc/sys/kernel/osrelease", "7.2.0-pp1-h1\n")
        fx.write("proc/modules", "")
        fx.write("proc/stat", "cpu  100 0 50 800 10 0 0 0 0 0\n")
        fx.write("proc/meminfo", "MemTotal: 1000000 kB\nMemAvailable: 600000 kB\n")
        fx.write("proc/net/dev", "Inter-|\n face |\n  wlan0: 1000 10 0 0 0 0 0 0 2000 20 0 0 0 0 0 0\n")
        fx.write("run/ppbt/state", "on\n")
        fx.write("run/ppbt/op_status", "op=none id= state=idle reason=\n")
        fx.write("run/ppbt/devices",
                 f"id=d1 kind=pad paired=1 connected=1 input=1 bearer=classic rssi= name_hex={PAD_HEX}\n"
                 f"id=d2 kind=other paired=0 connected=0 input=0 bearer=classic rssi=-50 name_hex={NAME_HEX}\n")
        bins = os.path.join(fx.dir, "bins")
        os.makedirs(bins)
        self.bins = bins
        for name, body in (("ppbt", PPBT), ("ppbt-audio", RELAY), ("bluealsactl", BLUEALSACTL),
                           ("bluealsad", BLUEALSAD), ("busybox", BUSYBOX)):
            fx.write_exec(os.path.join(bins, name), f"#!{ds.DASH}\n{body}")
        for name, body in (("insmod", INSMOD), ("renice", "exit 0\n")):
            fx.write_exec(os.path.join(fx.stubs, name), f"#!{ds.DASH}\n{body}")

    def env(self):
        b = self.bins
        return self.fx.env(FAKE_WORLD=self.world, BTAUDIO_PPBT=f"{b}/ppbt", BTAUDIO_RELAY=f"{b}/ppbt-audio",
                           BTAUDIO_BLUEALSACTL=f"{b}/bluealsactl", BTAUDIO_BLUEALSAD=f"{b}/bluealsad",
                           PAPERPLANE_BUSYBOX=f"{b}/busybox")

    def world_write(self, name, text):
        with open(os.path.join(self.world, name), "w") as fh:
            fh.write(text)

    def world_remove(self, name):
        os.unlink(os.path.join(self.world, name))

    def call(self, *args):
        return self.fx.call([os.path.join(self.fx.lib, "btaudiotest"), *args], env=self.env(),
                            stdin=subprocess.DEVNULL)

    def spawn_run(self, src="user"):
        proc = subprocess.Popen([os.path.join(self.fx.lib, "btaudiotest"), "run", f"src={src}"], env=self.env(),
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

    def asoundrc(self):
        return os.path.join(self.fx.root, "run", "user", "0", ".asoundrc")

    def pid(self, name):
        with open(os.path.join(self.fx.root, "run", "ppbt-audio", f"{name}.pid")) as fh:
            return int(fh.read())


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie of the fixture's own children counts as gone.
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(r.stdout.strip()) and not r.stdout.strip().startswith("Z")


class Script(unittest.TestCase):
    def test_a_plain_boot_does_nothing(self):
        t = Fixture(self, testlog=False)
        for args in (("service",), ("run", "src=user"), ("stop", "src=user")):
            self.assertEqual(t.call(*args).returncode, 0, args)
        self.assertEqual(t.log(), "")
        self.assertFalse(any(c.startswith(("ppbt ", "bluealsad", "insmod")) for c in t.fx.commands()))

    def test_pairs_the_first_audio_device_and_routes_the_games_to_it(self):
        t = Fixture(self)
        t.world_write("audio", f"paired=0 connected=0 name_hex={NAME_HEX}\n")
        self.assertEqual(t.call("service").returncode, 0)
        self.assertIn("bluealsad -p a2dp-source -c sbc --a2dp-force-audio-cd --initial-volume=50", t.fx.commands())
        t.spawn_run()
        t.wait_log("route to=bluetooth")
        cmds = t.fx.commands()
        self.assertIn("ppbt scan 120", cmds)
        self.assertIn("ppbt pair d2", cmds)
        self.assertNotIn("ppbt pair d1", cmds)
        self.assertIn(f"insmod {t.fx.root}/lib/modules/7.2.0-pp1-h1/kernel/sound/drivers/snd-aloop.ko pcm_substreams=1",
                      cmds)
        log = t.log()
        for text in ("run start src=user", f"pair start id=d2 name_hex={NAME_HEX}", "pair done id=d2",
                     "aloop load rc=0", "relay start capture=fake", "stream there"):
            self.assertIn(text, log)
        with open(t.asoundrc()) as fh:
            rc = fh.read()
        self.assertIn("pcm.!pp_mix {", rc)
        self.assertIn('pcm "hw:CARD=Loopback,DEV=0"', rc)
        self.assertIn("ipc_key 7291", rc)
        # The first measurement: the stream's state without the address.
        t.wait_log("tick ")
        tick = [l for l in t.log().splitlines() if " tick " in l][0]
        self.assertIn("Running=true", tick)
        self.assertIn("Selected_codec=SBC:ffff0235", tick)
        self.assertIn("wlan_rx=1000 wlan_tx=2000", tick)
        self.assertNotIn("AA_BB", t.log())

    def test_a_stream_that_goes_routes_the_next_game_to_the_device_and_asks_to_connect(self):
        t = Fixture(self)
        t.world_write("audio", f"paired=1 connected=1 name_hex={NAME_HEX}\n")
        t.fx.write("run/ppbt/devices",
                   f"id=d2 kind=other paired=1 connected=1 input=0 bearer=classic rssi= name_hex={NAME_HEX}\n")
        t.world_write("pcm", "")
        t.spawn_run(src="resume")
        t.wait_log("route to=bluetooth")
        self.assertNotIn("pair look", t.log())
        # The headphones go: the route goes (the running game keeps its open mixer), a connect is asked for.
        t.world_write("audio", f"paired=1 connected=0 name_hex={NAME_HEX}\n")
        t.world_remove("pcm")
        t.wait_log("route to=device why=stream_gone")
        self.assertFalse(os.path.exists(t.asoundrc()))
        t.wait_log("connect end id=d2")
        self.assertIn("ppbt connect d2", t.fx.commands())
        # The next try comes CONNECT_EVERY_S later on the device's clock; this time they answer and the route comes back.
        t.world_write("connects", "")
        t.fx.write("proc/uptime", "40.00 30.00\n")
        t.wait_log("connect end id=d2", 2)
        t.wait_log("route to=bluetooth", 2)
        self.assertTrue(os.path.exists(t.asoundrc()))

    def test_a_sleep_keeps_the_route_and_a_persons_off_ends_it(self):
        t = Fixture(self)
        t.world_write("audio", f"paired=1 connected=1 name_hex={NAME_HEX}\n")
        t.world_write("pcm", "")
        self.assertEqual(t.call("service").returncode, 0)
        t.spawn_run()
        t.wait_log("route to=bluetooth")
        pids = {n: t.pid(n) for n in ("run", "relay", "bluealsad")}
        self.assertEqual(t.call("stop", "src=suspend").returncode, 0)
        self.assertIn("stop src=suspend", t.log())
        for name, pid in pids.items():
            ds.wait_until(lambda: not alive(pid), f"{name} gone")
        self.assertTrue(os.path.exists(t.asoundrc()))
        self.assertEqual(t.call("stop", "src=user").returncode, 0)
        self.assertIn("route to=device why=bt_off", t.log())
        self.assertFalse(os.path.exists(t.asoundrc()))

    def test_the_services_lines_reach_the_log_without_addresses(self):
        t = Fixture(self)
        t.world_write("audio", f"paired=1 connected=0 name_hex={NAME_HEX}\n")
        os.makedirs(os.path.join(t.fx.root, "run", "ppbt-audio"), exist_ok=True)
        t.fx.write("run/ppbt-audio/bluealsad.log", "bluealsad: W: Device AA:BB:CC:DD:EE:FF connected\n")
        t.spawn_run()
        t.wait_log("bluealsad: bluealsad: W: Device xx:xx:xx:xx:xx:xx connected")
        self.assertNotIn("AA:BB", t.log())


class Image(unittest.TestCase):
    def test_a_plain_image_carries_none_of_it(self):
        for rel in ("lib/paperplane/ppbt", "lib/paperplane/boot-record.sh", "etc/ppbt/dbus.conf"):
            with open(os.path.join(SYSTEM, *rel.split("/"))) as fh:
                text = fh.read()
            self.assertNotIn("btaudio", text, rel)
            self.assertNotIn("bluealsa", text, rel)

    def hooked(self):
        stage = self.enterContext(tempfile.TemporaryDirectory())
        for rel in ("lib/paperplane/ppbt", "lib/paperplane/boot-record.sh", "etc/ppbt/dbus.conf"):
            os.makedirs(os.path.join(stage, os.path.dirname(rel)), exist_ok=True)
            shutil.copy(os.path.join(SYSTEM, *rel.split("/")), os.path.join(stage, *rel.split("/")))
        with self.assertRaisesRegex(common.BuildError, "needs /lib/paperplane/btaudiotest"):
            btaudio.add_hooks(stage)
        shutil.copy(os.path.join(SYSTEM, "lib", "paperplane", "btaudiotest"), os.path.join(stage, "lib", "paperplane"))
        self.assertEqual(btaudio.add_hooks(stage), ["/lib/paperplane/ppbt"] * 4 + ["/etc/ppbt/dbus.conf",
                                                                                   "/lib/paperplane/boot-record.sh"])
        out = {}
        for rel in ("lib/paperplane/ppbt", "lib/paperplane/boot-record.sh", "etc/ppbt/dbus.conf"):
            with open(os.path.join(stage, *rel.split("/"))) as fh:
                out[rel] = fh.read()
        return out

    def test_the_hooks_go_where_ppbt_needs_them(self):
        files = self.hooked()
        ppbt = files["lib/paperplane/ppbt"]
        for rel in ("lib/paperplane/ppbt", "lib/paperplane/boot-record.sh"):
            self.assertEqual(subprocess.run([ds.DASH, "-n"], input=files[rel], text=True).returncode, 0, rel)
        # A2DP and AVRCP on a test boot only, after the plain list.
        plain = ppbt.index("NOPLUGIN=a2dp,avrcp,")
        test = ppbt.index("testlog_on && NOPLUGIN=bap,")
        self.assertLess(plain, test)
        # The service after bluetoothd and before the agent; the run after "on done"; the stop first in an off.
        service = ppbt.index('"$LIB/btaudiotest" service')
        self.assertLess(ppbt.index('"$BLUETOOTHD" -n'), service)
        self.assertLess(service, ppbt.index('"$AGENT" "$R" "$LOG"'))
        self.assertLess(ppbt.index('blog "on done'), ppbt.index('"$LIB/btaudiotest" run src=$MY_SRC'))
        do_off = ppbt.index("do_off() {")
        stop = ppbt.index('"$LIB/btaudiotest" stop src=')
        self.assertLess(do_off, stop)
        self.assertLess(stop, ppbt.index('printf "quit\\n"', do_off))
        self.assertIn('<allow own="org.bluealsa"/>', files["etc/ppbt/dbus.conf"])
        self.assertIn("section 'bluetooth audio test, last 256 KiB'", files["lib/paperplane/boot-record.sh"])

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
        self.assertIsNone(btaudio.load(None, good, "chip.json", ds.ROOT, None, None, None))

    def test_staging_writes_the_programs_and_leaves_the_ports_libraries_to_the_ports_stage(self):
        stage = self.enterContext(tempfile.TemporaryDirectory())
        bins = {n: {"data": n.encode(), "sha256": "x", "bytes": len(n), "path": p, "from": "test"}
                for n, p in btaudio.BINARIES.items()}
        lib = "usr/lib/aarch64-linux-gnu/"
        bta = {"binaries": bins, "ports_shared": {lib + "libffi.so.8.1.4"},
               "libs": {"manifest": "m.json", "files": {lib + "libsbc.so.1.3.1": {"data": b"sbc", "mode": 0o644},
                                                        lib + "libsbc.so.1": {"link": "libsbc.so.1.3.1"},
                                                        lib + "libffi.so.8.1.4": {"data": b"ffi", "mode": 0o644}}}}
        report = btaudio.stage(stage, bta, {})
        mode = lambda rel: os.stat(os.path.join(stage, rel)).st_mode & 0o777
        self.assertEqual(mode("usr/bin/bluealsad"), 0o755)
        self.assertEqual(mode("usr/sbin/ppbt-audio"), 0o755)
        self.assertEqual(mode(lib + "alsa-lib/libasound_module_pcm_bluealsa.so"), 0o644)
        self.assertEqual(mode("usr/share/doc/bluez-alsa/LICENSE"), 0o644)
        self.assertEqual(os.readlink(os.path.join(stage, lib + "libsbc.so.1")), "libsbc.so.1.3.1")
        self.assertFalse(os.path.exists(os.path.join(stage, lib + "libffi.so.8.1.4")))
        self.assertEqual(report["shared_with_ports"], ["/" + lib + "libffi.so.8.1.4"])
        with self.assertRaisesRegex(common.BuildError, "is on the root before"):
            btaudio.stage(stage, bta, {})

    def test_the_kit_key_needs_a_frontend_and_test_boots(self):
        kit_dir = self.enterContext(tempfile.TemporaryDirectory())
        spec = {"format": 1, "name": "x", "devices": ["rg-sp"], "bt_audio_test": True,
                "entries": [{"name": "test", "args": ["pp_testlog=1"]}, {"name": "plain", "args": []}]}

        def kit():
            with open(os.path.join(kit_dir, "kit.json"), "w") as fh:
                __import__("json").dump(spec, fh)
            return testkit.load_kit(kit_dir, "rg-sp")

        with self.assertRaisesRegex(common.BuildError, "bt_audio_test needs a frontend and pp_testlog=1"):
            common.root_extras({"name": "menu"}, kit(), {}, "rg-sp")
        spec["entries"] = spec["entries"][:1]
        with self.assertRaisesRegex(common.BuildError, "bt_audio_test needs a frontend"):
            common.root_extras(None, kit(), {}, "rg-sp")
        extras = common.root_extras({"name": "menu"}, kit(), {}, "rg-sp")
        self.assertTrue(extras["bt_audio_test"])
        self.assertNotIn("lib/paperplane/btaudiotest", common.root_skip(extras))
        self.assertIn("lib/paperplane/btaudiotest", common.root_skip(dict(extras, bt_audio_test=False)))
        spec["bt_audio_test"] = "yes"
        with self.assertRaisesRegex(common.BuildError, "bt_audio_test must be true or false"):
            kit()


if __name__ == "__main__":
    unittest.main()
