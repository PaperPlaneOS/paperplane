#!/usr/bin/env python3
"""Host tests of the Bluetooth audio relay (packages/ppbt-audio/ppbt-audio.c), built from source in the glibc SDK's
set btaudio and run there on a private system bus (Debian's dbus-daemon with system/etc/ppbt/dbus.conf) against a
stand-in BlueALSA (tests/behaviour/bt/fake_bluealsa.c, which also stands in for BlueZ's A2DP transport).

Run with: python3 -I tests/behaviour/test_ppbt_audio.py

ALSA's null PCM stands in for the capture (PPBT_AUDIO_CAPTURE=null) and, in most scenarios, for the Bluetooth side
(PPBT_AUDIO_PCM=null); PPBT_AUDIO_CTL is empty (something always plays) or "-" (nothing plays): the container has no
sound card, so the loopback card's controls, the real streams and BlueALSA's plugin are not shown here. One scenario
plays to a stand-in for BlueALSA's plugin (tests/behaviour/bt/fake_bluealsa_pcm.c), whose IO thread blocks every
signal and waits in sigwait() as the plugin's does. What is shown: the relay opens the Bluetooth side when BlueALSA's
PCM comes and closes it when it goes, waits without waking while it is gone, sets the volume from the frontend's file
in software or native mode (the first level waiting for the transport's Volume while nothing plays), sends nothing to
a PCM whose transport has gone, writes the device's own change back but not a late confirmation of its own value,
writes silence ahead of a stream's start, and ends on TERM while the plugin's IO thread runs. One container per
scenario (--rm, --network none).
"""

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
import lifeline  # noqa: E402  (a container that ends with this process)
import container_exec  # noqa: E402  (files and scripts into a container, no stdin)

BT_LIBS = os.path.join(ROOT, "work", "h700-bt-libs", "root")
TMP = tempfile.mkdtemp(prefix="pp-relay-test-")
atexit.register(shutil.rmtree, TMP, True)


def sdk_image():
    # The glibc SDK with the set btaudio (sdk/glibc): alsa-lib's and libdbus's headers, as the relay's package builds.
    return subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "sdk.py"), "tag", "glibc", "btaudio"],
                          capture_output=True, text=True, check=True).stdout.strip()


def docker_ready():
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "image", "inspect", sdk_image()], capture_output=True).returncode == 0


HARNESS = r'''
set -u
T=/t; OUT=/out; AR=$T/ar
mkdir -p $T/run/dbus $AR
cp /btlibs/usr/bin/dbus-daemon /usr/local/bin/
cp -a /btlibs/usr/lib/aarch64-linux-gnu/. /usr/lib/aarch64-linux-gnu/ 2>/dev/null
cd $T
gcc -std=gnu11 -O2 -Wall -Wextra -Werror $(pkg-config --cflags alsa dbus-1) -o relay /repo/packages/ppbt-audio/ppbt-audio.c \
  $(pkg-config --libs alsa dbus-1) || { echo "relay: no build" >$OUT/fatal; exit 1; }
gcc -std=gnu11 -O1 -Wall -Werror $(pkg-config --cflags dbus-1) -o fake /repo/tests/behaviour/bt/fake_bluealsa.c \
  $(pkg-config --libs dbus-1) || { echo "fake: no build" >$OUT/fatal; exit 1; }
gcc -std=gnu11 -O1 -Wall -Werror -shared -fPIC -DPIC $(pkg-config --cflags alsa) -o fakepcm.so \
  /repo/tests/behaviour/bt/fake_bluealsa_pcm.c $(pkg-config --libs alsa) -lpthread || { echo "fakepcm: no build" >$OUT/fatal; exit 1; }
sed 's|unix:path=/run/dbus/system_bus_socket|unix:path=/t/run/dbus/system_bus_socket|' /repo/system/etc/ppbt/dbus.conf >$T/dbus.conf
dbus-daemon --config-file=$T/dbus.conf --nofork --nopidfile </dev/null >$OUT/dbus.log 2>&1 &
n=0; while [ ! -S $T/run/dbus/system_bus_socket ] && [ $n -lt 300 ]; do sleep 0.05; n=$((n + 1)); done
export DBUS_SYSTEM_BUS_ADDRESS=unix:path=$T/run/dbus/system_bus_socket
dead=
# The waits end at their event; each one's 60 s limit only guards against a hang (TIMEOUT in the steps file).
wait_in() { [ -n "$dead" ] && return 1; local n=0 c; while [ $n -lt 600 ]; do c=$(grep -c -- "$2" "$1" 2>/dev/null); [ "${c:-0}" -ge "${3:-1}" ] && return 0; sleep 0.1; n=$((n + 1)); done; echo "TIMEOUT waiting for $2 x${3:-1} in $1" >>$OUT/steps; dead=1; return 1; }
wait_relay() { wait_in $OUT/relay.log "$@"; }
wait_fake() { wait_in $OUT/fake.log "$@"; }
level() { printf '%s\n' "$1" >$AR/volume.tmp && mv -f $AR/volume.tmp $AR/volume; }
start_fake() { ./fake </dev/null >/dev/null 2>>$OUT/fake.log & FAKE=$!; wait_fake "fake-bluealsa: up"; }
# A late confirmation is told from a change of the device's own by ECHO_MS: the scenarios' long one only guards
# against a slow host (the device's is 1 s).
start_relay() { PPBT_AUDIO_RUN=$AR PPBT_AUDIO_CTL=${CTL-} PPBT_AUDIO_PCM=null PPBT_AUDIO_CAPTURE=null PPBT_AUDIO_ECHO_MS=60000 \
  ./relay relay /none </dev/null >>$OUT/relay.log 2>>$OUT/relay.err & RELAY=$!; wait_relay " relay start "; }
switches() { grep voluntary_ctxt_switches /proc/$RELAY/status | grep -v nonvoluntary | tr -dc 0-9; }
finish() { kill $RELAY 2>/dev/null; wait $RELAY 2>/dev/null; kill $FAKE 2>/dev/null; echo done >$OUT/finished; }
step() { echo "== $1" >>$OUT/steps; }
'''

# No AVRCP volume: software volume. The PCM comes, goes and comes again; nothing wakes the relay while it is gone.
SOFT = r'''
export FAKE_BLUEALSA_BLUEZ=1
level 10
start_fake; start_relay
step "pcm"; kill -USR1 $FAKE; wait_relay "bt_open "; wait_relay "volume_set level=10 byte=64 mode=software"
wait_fake "set Volume=64,64 n=2"; wait_relay "stream start"
step "level 7"; level 7; wait_relay "volume_set level=7 byte=44 mode=software"; wait_fake "set Volume=44,44"
step "gone"; kill -USR2 $FAKE; wait_relay "transport gone"; wait_relay "bt_close why=pcm_gone"; wait_relay "stream stop why=pcm_gone"
a=$(switches)
# window: nothing may wake the relay while the headphones are gone (no timer, no retry, no capture).
sleep 1
b=$(switches); echo "$a $b" >$OUT/switches
step "back"; kill -USR1 $FAKE; wait_relay "bt_open " 2; wait_relay "stream start" 2
step "level 0"; level 0; wait_relay "volume_set level=0 byte=0 mode=software"; wait_fake "set Volume=128,128"
step "stop"; kill $RELAY; wait_relay "stop why=signal"; wait $RELAY; echo "rc=$?" >$OUT/relay.rc
finish
'''

# AVRCP absolute volume: native volume; the headphones' own change is written back as a level.
NATIVE = r'''
export FAKE_BLUEALSA_BLUEZ=1 FAKE_AVRCP_VOLUME=1 FAKE_BLUEALSA_PCM=1
level 10
start_fake; start_relay
step "native"; wait_relay "pcm there pcms=1 native=1"; wait_relay "volume_set level=10 byte=64 mode=native"
wait_fake "set Volume=64,64"
step "a late confirmation"; level 12; wait_fake "set Volume=76,76"; level 13; wait_fake "set Volume=83,83"
kill -URG $FAKE; wait_fake "device confirms 76"; wait_relay "volume_reported byte=76" 2; cat $AR/volume >$OUT/late
step "the device's own"; kill -HUP $FAKE; wait_relay "volume_from_device level=16"; cat $AR/volume >$OUT/level
step "level 12"; level 12; wait_relay "volume_set level=12 byte=76 mode=native" 2
step "gone"; kill -USR2 $FAKE; wait_relay "transport gone"; wait_relay "pcm gone pcms=0"; wait_fake "pcm down"
finish
'''

# AVRCP comes up after the stream (the transport's Volume a little after the PCM) while nothing plays: the first level
# waits for it and goes native, with no software volume before.
LATE = r'''
export FAKE_BLUEALSA_BLUEZ=1 CTL=-
level 10
start_fake; start_relay
step "pcm"; kill -USR1 $FAKE; wait_relay "pcm there pcms=1 native=0"
step "avrcp"; kill -WINCH $FAKE; wait_fake "transport volume"; wait_relay "transport volume=1"
wait_relay "volume_set level=10 byte=64 mode=native"; wait_fake "set Volume=64,64"
finish
'''

# BlueALSA's plugin (its stand-in): a stream's start writes silence ahead; TERM ends the relay while the plugin's IO
# thread, which blocks every signal and waits in sigwait(), runs.
PLUGIN = r'''
export FAKE_BLUEALSA_BLUEZ=1 FAKE_PCM_LOG=$OUT/pcm.log
level 10
start_fake
PPBT_AUDIO_RUN=$AR PPBT_AUDIO_CTL= PPBT_AUDIO_CAPTURE=null PPBT_AUDIO_STATS_MS=1000 ./relay relay $T/fakepcm.so \
  </dev/null >>$OUT/relay.log 2>>$OUT/relay.err & RELAY=$!; wait_relay " relay start "
step "pcm"; kill -USR1 $FAKE; wait_relay "bt_open "; wait_relay "stream start"; wait_in $OUT/pcm.log "start queued="
step "term"; kill -TERM $RELAY; wait_relay "stop why=signal"; wait $RELAY; echo "rc=$?" >$OUT/relay.rc
wait_in $OUT/pcm.log "close"
finish
'''


@unittest.skipUnless(docker_ready(), "needs Docker and the glibc SDK's set btaudio")
@needs.skip_unless(os.path.exists(os.path.join(BT_LIBS, "usr", "bin", "dbus-daemon")),
                   "the Bluetooth inputs (work/h700-bt-libs)")
class Relay(unittest.TestCase):
    runs = {}

    @classmethod
    def run_scenario(cls, name, body):
        if name in cls.runs:
            return cls.runs[name]
        out = os.path.join(TMP, name)
        os.makedirs(out)
        container = f"a10cfw-relay-{os.getpid()}-{name}"
        life = lifeline.start(["--init", "--name", container, "--pull=never", "--network", "none",
                               "-v", f"{ROOT}:/repo:ro", "-v", f"{BT_LIBS}:/btlibs:ro", "-v", f"{out}:/out",
                               sdk_image()], "bash")
        try:
            proc = container_exec.run_script(container, "bash", HARNESS + body, timeout=300)
        finally:
            lifeline.stop(life, container)
        cls.runs[name] = out
        if not os.path.exists(os.path.join(out, "finished")):
            raise AssertionError(f"{name}: rc={proc.returncode}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
        return out

    def read(self, out, rel):
        path = os.path.join(out, rel)
        if not os.path.exists(path):
            return ""
        with open(path, errors="replace") as fh:
            return fh.read()

    def check_steps(self, out):
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "relay.log") + self.read(out, "relay.err")
                         + self.read(out, "fake.log"))

    def test_software_volume_and_a_pcm_that_comes_and_goes(self):
        out = self.run_scenario("soft", SOFT)
        self.check_steps(out)
        log = self.read(out, "relay.log")
        fake = self.read(out, "fake.log")
        # Without AVRCP absolute volume: BlueALSA's software volume first, then the level on both channels.
        self.assertLess(fake.index("set SoftVolume=1"), fake.index("set Volume=64,64 n=2"))
        self.assertIn("set Volume=44,44 n=2", fake)
        self.assertIn("set Volume=128,128 n=2", fake)  # level 0: volume 0, muted
        # Gone: closed, nothing streams, and nothing woke the relay in the window.
        a, b = self.read(out, "switches").split()
        self.assertEqual(a, b)
        # The sound started before any volume was known: software, set once the Bluetooth PCM was open.
        self.assertLess(log.index("bt_open "), log.index("volume_set "))
        # Its transport gone first: nothing more sent to the PCM on its way out.
        gone = log[log.index("transport gone"):log.index("pcm gone")]
        self.assertNotIn("volume_set", gone)
        self.assertNotIn("set_gone", fake)
        self.assertEqual(log.count("bt_open "), 2)
        self.assertIn("pcm gone pcms=0", log)
        self.assertNotIn("volume_from_device", log)
        self.assertEqual(self.read(out, "relay.rc").strip(), "rc=0")
        for line in log.splitlines():
            self.assertRegex(line, r"^\d+ relay ")
        self.assertNotIn("0A_1B", log)
        self.assertNotIn("0A:1B", log)

    def test_native_volume_and_the_devices_own_change(self):
        out = self.run_scenario("native", NATIVE)
        self.check_steps(out)
        fake = self.read(out, "fake.log")
        self.assertNotIn("SoftVolume", fake)
        self.assertEqual(self.read(out, "level").strip(), "16")  # 100 of 127, as a level of 20
        log = self.read(out, "relay.log")
        self.assertIn("volume_reported byte=100 level=16 mode=native", log)
        self.assertIn("set Volume=76,76", fake)
        # The headphones' late confirmation of 12 after 13 was sent: not a change of their own.
        self.assertEqual(self.read(out, "late").strip(), "13")
        self.assertEqual(log.count("volume_from_device"), 1, log)
        # The transport gone, the PCM not yet: nothing sent (a native-to-software switch before).
        self.assertNotIn("set_gone", fake)
        self.assertNotIn("volume_set", log[log.index("transport gone"):])

    def test_the_first_level_waits_for_the_transports_volume(self):
        out = self.run_scenario("late", LATE)
        self.check_steps(out)
        fake = self.read(out, "fake.log")
        self.assertNotIn("SoftVolume", fake)
        self.assertEqual(fake.count("set Volume="), 1, fake)
        self.assertNotIn("mode=software", self.read(out, "relay.log"))

    def test_silence_ahead_of_the_stream_and_term_while_the_plugin_runs(self):
        out = self.run_scenario("plugin", PLUGIN)
        self.check_steps(out)
        log = self.read(out, "relay.log")
        self.assertEqual(self.read(out, "relay.rc").strip(), "rc=0")
        # Two periods of silence written ahead of the one start (the plugin's stand-in never runs dry).
        stop = [line for line in log.splitlines() if " relay stats " in line and line.endswith("why=stop")]
        self.assertEqual(len(stop), 1, log)
        self.assertIn(" prefilled=1024 ", stop[0])
        pcm = self.read(out, "pcm.log")
        self.assertEqual(pcm.count("start queued="), 1, pcm)


if __name__ == "__main__":
    unittest.main()
