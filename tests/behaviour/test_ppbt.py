#!/usr/bin/env python3
"""Host tests of PaperPlane's Bluetooth: ppbt (system/lib/paperplane/ppbt) under the image's own BusyBox, with the
real ppbt-agent, Debian's dbus-daemon and system/etc/ppbt/dbus.conf, against a stand-in bluetoothd
(tests/behaviour/bt/fake_bluez.c) and stand-ins for the kernel.

Run with: python3 -I tests/behaviour/test_ppbt.py

One container per scenario (the glibc SDK's set games; --rm, --network none). Skipped without the Bluetooth inputs and
ppbt-agent's build (tools/fetch_debian_set.sh, tools/build_ppbt_agent.sh).
"""

import atexit
import hashlib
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
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import needs  # noqa: E402  (a missing build output: a skip, or a failure in CI)
import lifeline  # noqa: E402  (a container that ends with this process)
import container_exec  # noqa: E402  (files and scripts into a container, no stdin)
BT_LIBS = os.path.join(ROOT, "work", "h700-bt-libs", "root")
SYSROOT = os.path.join(ROOT, "work", "ppbt-agent", "sysroot", "root")
AGENT = os.path.join(ROOT, "work", "ppbt-agent", "out", "ppbt-agent")
PPBT = os.path.join(ROOT, "system", "lib", "paperplane", "ppbt")
# PPBT_TEST_KEEP=DIR keeps every scenario's files there (a new, empty folder) for reading after a failure.
TMP = os.environ.get("PPBT_TEST_KEEP") or tempfile.mkdtemp(prefix="pp-ppbt-test-")
if not os.environ.get("PPBT_TEST_KEEP"):
    atexit.register(shutil.rmtree, TMP, True)
os.makedirs(TMP, exist_ok=True)
# The stand-in's addresses (tests/behaviour/bt/fake_bluez.c): none may reach a log or a frontend's file, in any spelling.
ADDRESSES = ["0A:1B:2C:3D:4E:%02X" % i for i in range(1, 15)] + ["0A:00:00:00:00:01"]
NEIGHBOUR = "Neighbour Phone"


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


h700 = load("image.boot.extlinux", "image/boot/extlinux.py")
bt_lib = sys.modules["image.bluetooth"]
common = sys.modules["image.common"]
PINS = h700.load_pins()


def games_image():
    # The glibc SDK with the games set (sdk/glibc), tools/sdk.py names it from its files.
    return subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "sdk.py"), "tag", "glibc", "games"],
                          capture_output=True, text=True, check=True).stdout.strip()


def docker_ready():
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "image", "inspect", games_image()], capture_output=True).returncode == 0


def inputs_ready():
    return all(os.path.exists(p) for p in (os.path.join(BT_LIBS, "usr", "bin", "dbus-daemon"),
                                          os.path.join(SYSROOT, "usr", "include", "dbus-1.0", "dbus", "dbus.h"), AGENT))


BUSYBOX = os.path.join(TMP, "busybox")


def pinned_busybox():
    if os.path.exists(BUSYBOX):
        return
    v4 = sys.modules["image.common"]
    bb = locks.read(ROOT, "chips/h700/chip.json")["busybox"]
    with open(BUSYBOX, "wb") as fh:
        fh.write(v4.extract_deb_member(v4.busybox_deb(ROOT, bb), bb["deb_member"]))
    os.chmod(BUSYBOX, 0o755)


def device_conf(enable_ms=200):
    """The RG SP's device.conf as the builder writes it (h700_bt_device_conf), for a stand-in module tree."""
    wireless = h700.wireless_record(PINS)
    record = wireless["record"]
    bt = bt_lib.load_record(wireless, "manifest/h700-firmware.json")
    order = [m["path"] for m in bt["modules"]]
    trees = {"7.2.0-pp1-test": {"sets": {"bt": {"order": order}}}}
    text = bt_lib.device_conf(record, bt, trees)
    return text.replace("PPBT_ENABLE_LOW_MS=1000", f"PPBT_ENABLE_LOW_MS={enable_ms}"), bt


# The scenario's shell library, run in the container under bash (the stand-in kernel) with ppbt under BusyBox.
HARNESS = r'''
set -u
T=/t; R=$T/root; OUT=/out
mkdir -p $T/bin $T/bbbin $T/lib/paperplane $R/proc $R/sys $R/run/paperplane $R/run/ppwifi $R/mnt/games $R/etc/ppbt \
  $R/etc/bluetooth $R/usr/sbin $R/usr/libexec/bluetooth $R/usr/bin $R/dev
cp /bb $T/busybox; $T/busybox --install -s $T/bbbin
cp -a /btlibs/usr/. /usr/
gcc -std=gnu11 -O1 -Wall -Werror -I/devroot/usr/include/dbus-1.0 -I/devroot/usr/lib/aarch64-linux-gnu/dbus-1.0/include \
  -o $T/bin/bluetoothd /repo/tests/behaviour/bt/fake_bluez.c -l:libdbus-1.so.3 || { echo "fake_bluez: no build" >$OUT/fatal; exit 1; }
gcc -std=gnu11 -O1 -Wall -Werror -I/devroot/usr/include/dbus-1.0 -I/devroot/usr/lib/aarch64-linux-gnu/dbus-1.0/include \
  -o $R/usr/bin/bluealsad /repo/tests/behaviour/bt/fake_bluealsa.c -l:libdbus-1.so.3 || { echo "fake_bluealsa: no build" >$OUT/fatal; exit 1; }
# The relay's stand-in (its name is the relay's, as ppbt finds it by): its start, its folder and its stop, logged.
mkdir -p $R/usr/sbin
cat >$R/usr/sbin/ppbt-audio <<'EOF'
#!/bin/bash
echo "relay $1 run=$PPBT_AUDIO_RUN bus=${DBUS_SYSTEM_BUS_ADDRESS:+set}" >>/out/relay.log
trap 'echo "relay stop" >>/out/relay.log; exit 0' TERM
while :; do sleep 0.1; done
EOF
chmod +x $R/usr/sbin/ppbt-audio
cp /repo/system/lib/paperplane/common.sh /repo/system/lib/paperplane/ppbt $T/lib/paperplane/
cp /agent $R/usr/sbin/ppbt-agent
cp $T/bin/bluetoothd $R/usr/libexec/bluetooth/bluetoothd
ln -s /usr/bin/dbus-daemon $R/usr/bin/dbus-daemon
sed 's|unix:path=/run/dbus/system_bus_socket|unix:path=/t/root/run/dbus/system_bus_socket|' \
  /repo/system/etc/ppbt/dbus.conf >$R/etc/ppbt/dbus.conf
cp /repo/system/etc/bluetooth/*.conf $R/etc/bluetooth/
cp /conf/device.conf $R/etc/ppbt/device.conf
# The stand-in kernel: /proc/modules, hci0, the GPIO, the Wi-Fi host.
: >$R/proc/modules
echo "/dev/mmcblk0p3 /mnt/games vfat rw 0 0" >$R/proc/mounts
mkdir -p $R/proc/sys/kernel; echo 7.2.0-pp1-test >$R/proc/sys/kernel/osrelease
# BT_EN (211) and device-wake (209): their direction files stand for the pins' state, kept across unexport.
mkdir -p $R/sys/class/bluetooth $R/sys/class/gpio/gpiochip0 $R/sys/class/gpio/gpio211 $R/sys/class/gpio/gpio209
echo 300b000.pinctrl >$R/sys/class/gpio/gpiochip0/label; echo 0 >$R/sys/class/gpio/gpiochip0/base
: >$R/sys/class/gpio/export; : >$R/sys/class/gpio/unexport; : >$R/sys/class/gpio/gpio211/direction
: >$R/sys/class/gpio/gpio209/direction
DRV=$R/sys/bus/platform/drivers/sunxi-mmc; HOSTDEV=$R/sys/bus/platform/devices/4021000.mmc
mkdir -p $DRV $HOSTDEV $R/sys/bus/sdio/devices/mmc2:0001:1
echo "sdio:c07v024CdC821" >$R/sys/bus/sdio/devices/mmc2:0001:1/modalias
: >$DRV/bind; : >$DRV/unbind; ln -s $DRV $HOSTDEV/driver
echo $DRV >$R/run/ppwifi/host_driver; echo off >$R/run/ppwifi/state
( while :; do
    if [ -s $DRV/bind ]; then ln -sfn $DRV $HOSTDEV/driver; : >$DRV/bind; echo "bind" >>$OUT/kernel.log; fi
    if [ -s $DRV/unbind ]; then rm -f $HOSTDEV/driver; : >$DRV/unbind; echo "unbind" >>$OUT/kernel.log; fi
    sleep 0.05
  done ) </dev/null >/dev/null 2>&1 &
cat >$T/fake-insmod <<'EOF'
#!/bin/bash
n=$(basename "$1" .ko | tr - _)
echo "insmod $n enable=$(cat /t/root/sys/class/gpio/gpio211/direction)" >>/out/kernel.log
# Who held ppwifi's chip lock as the radio module loaded.
[ "$n" = hci_uart ] && echo "radio chip_lock=$(cat /t/root/run/ppwifi/chip/pid 2>/dev/null || echo none)" >>/out/kernel.log
# The loopback card: card 2, id Loopback (after the codec and the TV's card).
[ "$n" = snd_aloop ] && { echo "insmod snd_aloop $2" >>/out/kernel.log; mkdir -p /t/root/proc/asound/card2; echo Loopback >/t/root/proc/asound/card2/id; }
echo "$n 16384 0 - Live 0x0" >>/t/root/proc/modules
if [ "$n" = hci_uart ]; then
  c=$(cat /t/hci_loads 2>/dev/null || echo 0); c=$((c + 1)); echo $c >/t/hci_loads
  if [ "${FAKE_SILENT:-0}" = all ] || { [ "${FAKE_SILENT:-0}" = first ] && [ $c = 1 ]; }; then exit 0; fi
  mkdir -p /t/root/sys/class/bluetooth/hci0
fi
EOF
cat >$T/fake-rmmod <<'EOF'
#!/bin/bash
echo "rmmod $1" >>/out/kernel.log
# FAKE_RMMOD_HANG=<module>: that rmmod never returns (a driver's remove that hangs).
[ "${FAKE_RMMOD_HANG:-}" = "$1" ] && exec sleep 600
# FAKE_RMMOD_DELAY=<seconds>: each rmmod takes that long before it unloads (a driver's remove that is slow).
[ -n "${FAKE_RMMOD_DELAY:-}" ] && sleep "$FAKE_RMMOD_DELAY"
grep -v "^$1 " /t/root/proc/modules >/t/m.tmp; cat /t/m.tmp >/t/root/proc/modules
# hci_h5's close drives BT_EN and device-wake low, and the driver lets them go as they are.
if [ "$1" = hci_uart ]; then
  rm -rf /t/root/sys/class/bluetooth/hci0
  echo low >/t/root/sys/class/gpio/gpio211/direction; echo low >/t/root/sys/class/gpio/gpio209/direction
  echo "radio_off chip_lock=$(cat /t/root/run/ppwifi/chip/pid 2>/dev/null || echo none)" >>/out/kernel.log
fi
# FAKE_RMMOD_RELOAD="<module> <other>": this rmmod of <module> loads <other> again, once (someone else's modprobe during
# an off, such as module loading bringing bluetooth back during a sleep's off).
if [ -n "${FAKE_RMMOD_RELOAD:-}" ] && [ "$1" = "${FAKE_RMMOD_RELOAD%% *}" ] && [ ! -e /t/reloaded ]; then
  : >/t/reloaded; echo "${FAKE_RMMOD_RELOAD#* } 16384 0 - Live 0x0" >>/t/root/proc/modules
  echo "reload ${FAKE_RMMOD_RELOAD#* }" >>/out/kernel.log
fi
exit 0
EOF
chmod +x $T/fake-insmod $T/fake-rmmod
cat >$T/ppbt <<'EOF'
#!/t/busybox sh
# The SAVE scenarios' gate: an agent's __save waits while /t/save_gate exists (a save that starts late, under load).
if [ "$1" = __save ]; then while [ -e /t/save_gate ]; do /t/busybox sleep 0.05; done; fi
exec /t/busybox sh /t/lib/paperplane/ppbt "$@"
EOF
chmod +x $T/ppbt
# log_refusals DIR: from here on, each try of ppbt's for the lock DIR that finds it held is a line in kernel.log.
log_refusals() { cat >$T/ppbt <<EOF
#!/t/busybox sh
mkdir() {
  command mkdir "\$@" && return 0
  [ "\$1" != $1 ] || echo "refused $1 holder=\$(cat $1/pid)" >>/out/kernel.log
  return 1
}
. /t/lib/paperplane/ppbt
EOF
}
export PAPERPLANE_ROOT=$R PAPERPLANE_LIB=$T/lib/paperplane PAPERPLANE_BUSYBOX=$T/busybox PAPERPLANE_PATH=$T/bbbin
export PPBT_SELF=$T/ppbt PPBT_SH=$T/bbbin/sh PPBT_INSMOD=$T/fake-insmod PPBT_RMMOD=$T/fake-rmmod
export PPBT_BLUETOOTHD=$R/usr/libexec/bluetooth/bluetoothd PPBT_DBUS_DAEMON=$R/usr/bin/dbus-daemon
export PPBT_AGENT=$R/usr/sbin/ppbt-agent PPBT_DBUS_CONF=$R/etc/ppbt/dbus.conf PPBT_MAIN_CONF=$R/etc/bluetooth/main.conf
export PPBT_T_HCI=15 FAKE_BLUEZ_STORE=$R/run/ppbt/lib FAKE_BLUEZ_SYSFS=$R/sys
# The stand-in insmod and rmmod (bash scripts) on the host's clock: no scenario tests their limits, and beside an image
# build one took past T_INSMOD's 8 s (on FAILED step="insmod hid_microsoft rc=125"). Hang guards.
export PPBT_T_INSMOD=600 PPBT_T_RMMOD=600
dead=
P() { $T/ppbt "$@"; }
S() { cat $R/run/ppbt/summary 2>/dev/null; }
# The waits end at their event. Each one's 60 s limit only guards against a hang: under load a step can take several
# times its usual length. A wait that reaches its limit writes TIMEOUT to the steps file, which the tests check, and
# sets dead: every later wait then returns at once, so a failing scenario ends within one limit.
# wait_for KEY=VALUE: until the summary holds that line.
wait_for() { [ -n "$dead" ] && return 1; local n=0; while [ $n -lt 600 ]; do S | grep -qx "$1" && return 0; sleep 0.1; n=$((n + 1)); done; echo "TIMEOUT waiting for $1" >>$OUT/steps; dead=1; return 1; }
# wait_on: until Bluetooth is on and the on's job has ended (its lock gone): a suspend or a shutdown that comes before
# leaves the off to that job.
wait_on() { wait_for bt=on || return 1; local n=0; while [ $n -lt 600 ]; do [ -e $R/run/ppbt/lock ] || return 0; sleep 0.1; n=$((n + 1)); done; echo "TIMEOUT waiting for the on's job" >>$OUT/steps; dead=1; return 1; }
# wait_log TEXT [COUNT]: until bt.log has COUNT (default 1) lines holding TEXT.
wait_log() { [ -n "$dead" ] && return 1; local n=0 c; while [ $n -lt 600 ]; do c=$(grep -c "$1" $R/run/paperplane/bt.log 2>/dev/null); [ "${c:-0}" -ge "${2:-1}" ] && return 0; sleep 0.1; n=$((n + 1)); done; echo "TIMEOUT waiting for $1 x${2:-1}" >>$OUT/steps; dead=1; return 1; }
# wait_choice 1|0: until the person's choice on GAMES says that.
wait_choice() { [ -n "$dead" ] && return 1; local n=0; while [ $n -lt 600 ]; do [ "$(cat $R/mnt/games/PaperPlane/bluetooth/enabled 2>/dev/null)" = "$1" ] && return 0; sleep 0.1; n=$((n + 1)); done; echo "TIMEOUT waiting for the choice $1" >>$OUT/steps; dead=1; return 1; }
# wait_there PATH: until PATH is there and not empty.
wait_there() { [ -n "$dead" ] && return 1; local n=0; while [ $n -lt 1200 ]; do [ -s "$1" ] && return 0; sleep 0.05; n=$((n + 1)); done; echo "TIMEOUT waiting for $1" >>$OUT/steps; dead=1; return 1; }
# wait_kernel TEXT COUNT: until kernel.log has COUNT lines starting with TEXT.
wait_kernel() { [ -n "$dead" ] && return 1; local n=0 c; while [ $n -lt 600 ]; do c=$(grep -c "^$1" $OUT/kernel.log 2>/dev/null)
  [ "${c:-0}" -ge "$2" ] && return 0; sleep 0.1; n=$((n + 1)); done; echo "TIMEOUT waiting for $1 x$2" >>$OUT/steps; dead=1; return 1; }
step() { echo "== $1" >>$OUT/steps; }
# restart: the stand-in's restart after a power-off: run/ppbt's markers go (tmpfs), and the kernel starts without the
# modules a power-off leaves loaded, hci0 with them, and with the enable pin not set.
restart() { rm -f $R/run/ppbt/shutdown $R/run/ppbt/want; : >$R/proc/modules; rm -rf $R/sys/class/bluetooth/hci0
  : >$R/sys/class/gpio/gpio211/direction; }
snap() { mkdir -p $OUT/$1; S >$OUT/$1/summary; cp $R/run/ppbt/devices $OUT/$1/devices 2>/dev/null; P status >$OUT/$1/status; P list >$OUT/$1/list; }
dev_id() { grep "name_hex=$(printf %s "$1" | od -An -tx1 -v | tr -d ' \n')\$" $R/run/ppbt/devices | head -1 | sed 's/^id=\([^ ]*\).*/\1/'; }
finish() { cp $R/run/paperplane/bt.log $OUT/bt.log 2>/dev/null; cp $R/run/ppbt/bluetoothd.log $OUT/bluetoothd.log 2>/dev/null
  cp $R/run/paperplane/ppbt.err $OUT/ppbt.err 2>/dev/null; ls -la $R/mnt/games/PaperPlane/bluetooth >$OUT/games.ls 2>&1
  [ -s $R/mnt/games/PaperPlane/bluetooth/pairings.tar ] && $T/busybox tar -tf $R/mnt/games/PaperPlane/bluetooth/pairings.tar >$OUT/tar.list
  $T/busybox ps -o comm >$OUT/ps.txt; cp $R/proc/modules $OUT/modules.txt; echo done >$OUT/finished; }
'''

FULL = r'''
step "status off"; snap s0
step on; P on; wait_for bt=on; snap s1
step scan; P scan 2; wait_for scan=running; snap s2a; wait_for scan=done; snap s2
PRO=$(dev_id "Pro Controller"); BUSY=$(dev_id "Busy Pad"); echo "$PRO $BUSY" >$OUT/ids
step pair; P pair $PRO; wait_for op_state=ok; snap s3
step "pair fails"; P pair $BUSY; wait_for op_state=failed; snap s4
step "busy refused"; P pair $BUSY; P pair $PRO; wait_log "pair refused"; S >$OUT/busy.summary
wait_for op_state=failed; wait_log "pair failed" 2
step off; P off; wait_for bt=off; snap s5; $T/busybox ps -o comm >$OUT/s5/ps.txt; cp $R/proc/modules $OUT/s5/modules
step "on again"; P on; wait_for bt=on; snap s6
step home; $T/busybox killall -USR2 bluetoothd; wait_for connected=1; snap s7a; wait_for input=1; snap s7
step sleep; P suspend; echo rc=$? >$OUT/suspend.rc; snap s8a; $T/busybox ps -o comm >$OUT/s8a/ps.txt; cp $R/proc/modules $OUT/s8a/modules
cp $R/mnt/games/PaperPlane/bluetooth/enabled $OUT/s8a/enabled 2>/dev/null
P resume; wait_for bt=on; snap s8; cp $R/mnt/games/PaperPlane/bluetooth/enabled $OUT/s8/enabled 2>/dev/null
cp $R/mnt/games/PaperPlane/bluetooth/pairings.tar $OUT/kept.tar
step forget; P forget $(dev_id "Pro Controller"); wait_for op_state=ok; wait_log "save paired=0"; snap s10
step "off unbinds"; P off; wait_for bt=off; wait_log "off done" 3; snap s11
[ -e $R/sys/bus/platform/devices/4021000.mmc/driver ] && echo bound >$OUT/s11/host || echo unbound >$OUT/s11/host
finish
'''

RELOAD = r'''
export FAKE_SILENT=first
step on; P on; wait_for bt=on; snap s1
# Off: the summary says off before the host's release and the log's "off done": wait for that line.
P off; wait_for bt=off; wait_log "off done"
finish
'''

# The bus daemon's listen() comes this long after its socket file is there, as under load.
LATE_BUS = r'''
cat >$T/late.c <<'EOF'
#define _GNU_SOURCE
#include <dlfcn.h>
#include <sys/socket.h>
#include <unistd.h>
int listen(int fd, int n) { usleep(700000); return ((int (*)(int, int))dlsym(RTLD_NEXT, "listen"))(fd, n); }
EOF
gcc -O1 -shared -fPIC -o $T/late.so $T/late.c || echo "TIMEOUT no late.so" >>$OUT/steps
printf '#!/bin/sh\nLD_PRELOAD=%s exec %s "$@"\n' $T/late.so $PPBT_DBUS_DAEMON >$T/late-bus; chmod +x $T/late-bus
export PPBT_DBUS_DAEMON=$T/late-bus
step on; P on; wait_on
P off; wait_for bt=off; wait_log "off done"
step again; P on; wait_on; finish
'''

SILENT = r'''
export FAKE_SILENT=all
step on; P on; wait_log "on FAILED"; wait_log "off done"; snap s1; finish
'''

# A chip whose firmware a program loads (device.conf's PPBT_ATTACH, the A133P's XR829): no enable or wake pin, hci0 comes
# from the program and goes with it. FAKE_ATTACH_FAILS=N: its first N starts end without one.
ATTACH = r'''
sed -i -e '/^PPBT_ENABLE_/d' -e '/^PPBT_WAKE_/d' $R/etc/ppbt/device.conf; echo PPBT_ATTACH=ppattach >>$R/etc/ppbt/device.conf
cat >$R/usr/sbin/ppattach <<'EOF'
#!/bin/bash
c=$(cat /t/attach_starts 2>/dev/null || echo 0); c=$((c + 1)); echo $c >/t/attach_starts
echo "attach start chip_lock=$(cat /t/root/run/ppwifi/chip/pid 2>/dev/null || echo none)" >>/out/kernel.log
[ $c -le "${FAKE_ATTACH_FAILS:-0}" ] && { echo "no answer from the chip"; exit 1; }
trap 'rm -rf /t/root/sys/class/bluetooth/hci0; echo "attach stop" >>/out/kernel.log; exit 0' TERM
sleep 0.3; mkdir -p /t/root/sys/class/bluetooth/hci0
while :; do sleep 0.05; done
EOF
chmod +x $R/usr/sbin/ppattach
export FAKE_SILENT=all
'''

ATTACH_WORKS = ATTACH + r'''
step on; P on; wait_for bt=on; snap s1; ls $R/run/ppwifi/chip >$OUT/chip.on 2>&1
step off; P off; wait_for bt=off; wait_log "off done"; finish
'''

ATTACH_NO_WIFI = ATTACH + r'''
rm -rf $R/run/ppwifi
step on; P on; wait_for bt=on; ls $R/run/ppwifi/chip >$OUT/chip.on 2>&1
step off; P off; wait_for bt=off; wait_log "off done"; finish
'''

ATTACH_AGAIN = ATTACH + r'''
export FAKE_ATTACH_FAILS=1
step on; P on; wait_for bt=on; P off; wait_for bt=off; wait_log "off done"; finish
'''

ATTACH_SILENT = ATTACH + r'''
export FAKE_ATTACH_FAILS=9
step on; P on; wait_log "on FAILED"; wait_log "off done"; snap s1; finish
'''

# A pairing's save that starts late (under load it can run after the off and the next on, read that run's empty store
# and remove pairings.tar). The gate holds the agent's __save; the off must wait for it, and the next on's store must
# not be what it saves. SAVE_LATE: the gate opens once the off waits; SAVE_STUCK: never (T_SAVE 1 s), the old tar stays.
SAVE_WAIT = r'''
G=$R/mnt/games/PaperPlane/bluetooth
step on; P on; wait_for bt=on
step scan; P scan 2; wait_for scan=done
PRO=$(dev_id "Pro Controller")
'''

SAVE_LATE = SAVE_WAIT + r'''
: >/t/save_gate
step pair; P pair $PRO; wait_for op_state=ok
# The gate opens once the off's save wait has found the held save (its "off save_wait" line).
step off; P off; wait_log "off save_wait saves=1"; S >$OUT/during.summary; rm -f /t/save_gate
wait_for bt=off; wait_log "off done"
step "on again"; P on; wait_for bt=on; wait_log "on done" 2
cp $G/pairings.tar $OUT/kept.tar 2>/dev/null
step stale; P __save; P off; wait_for bt=off
finish
'''

SAVE_STUCK = SAVE_WAIT + r'''
step pair; P pair $PRO; wait_for op_state=ok; wait_log "save paired=1"; cp $G/pairings.tar $OUT/first.tar
step forget; : >/t/save_gate; P forget $PRO; wait_for op_state=ok
step off; export PPBT_T_SAVE=10; P off; wait_for bt=off; wait_log "off done"; rm -f /t/save_gate; sleep 0.5
cp $G/pairings.tar $OUT/kept.tar 2>/dev/null
finish
'''

# A reused pid: the log names a save whose pid now belongs to another process. The off neither
# waits for it nor KILLs it.
REUSED = r"""
step on; P on; wait_for bt=on
sleep 30 </dev/null >/dev/null 2>&1 & OTHER=$!; echo $OTHER >$OUT/other.pid
echo "$(cut -d' ' -f1 /proc/uptime | tr -d .)0 agent run __save pid=$OTHER" >>$R/run/paperplane/bt.log
step off; a=$(cut -d' ' -f1 /proc/uptime); P off; wait_for bt=off; b=$(cut -d' ' -f1 /proc/uptime)
wait_log "off done"
kill -0 $OTHER 2>/dev/null && echo alive >$OUT/other.state || echo gone >$OUT/other.state
kill $OTHER 2>/dev/null
finish
"""

# A save the agent never logged (the agent killed between its fork and its log line), holding save.lock while its
# tar is held (a gate): the off waits for it, and it still saves the run's pairing.
UNLOGGED = SAVE_WAIT + r"""
G=$R/mnt/games/PaperPlane/bluetooth
step pair; P pair $PRO; wait_for op_state=ok; wait_log "save paired=1"
cat >/t/slowtar <<'EOF'
#!/bin/bash
echo started >/t/tar_started
while [ -e /t/tar_gate ]; do sleep 0.05; done
exec /t/busybox tar "$@"
EOF
chmod +x /t/slowtar; : >/t/tar_gate
ID=$(cut -d' ' -f1 $R/run/ppbt/run)
step "unlogged save"; PPBT_RUN_ID=$ID PPBT_TAR=/t/slowtar $T/ppbt __save </dev/null >/dev/null 2>&1 &
wait_there /t/tar_started
step off; P off; wait_log "off save_wait saves=1"; rm -f /t/tar_gate
wait_for bt=off; wait_log "off done"
finish
"""

# The power-off's worst case: every step that can hang hangs, and the stop ends within its
# budget and shutdown.sh's RADIO_SLACK (0.5 s). The device's own limits (no PPBT_T_RMMOD hang guard): a bluetoothd that
# ignores TERM, a save that never ends; an rmmod that would hang and ppwifi's lock held are never waited for (a
# power-off's off neither unloads nor releases the host).
WORST_PRE = r"""
T_BUDGET=${T_BUDGET:-20}
twin() { mkdir -p /t/hang; printf '#!/bin/bash\ntrap "" TERM; echo set >/t/hang/trap\nwhile :; do sleep 0.05; done\n' >/t/hang/bluetoothd
  chmod +x /t/hang/bluetoothd; /t/hang/bluetoothd </dev/null >/dev/null 2>&1 & echo $! >$OUT/twin.pid; wait_there /t/hang/trap; }
hold_wifi() { mkdir $R/run/ppwifi/lock; sleep 600 </dev/null >/dev/null 2>&1 & echo $! >$R/run/ppwifi/lock/pid; }
timed_shutdown() { a=$(cut -d' ' -f1 /proc/uptime); PPBT_SHUTDOWN_BUDGET=$T_BUDGET PPBT_T_RMMOD= PPBT_T_INSMOD= P shutdown
  echo "rc=$?" >$OUT/sd.rc; b=$(cut -d' ' -f1 /proc/uptime); echo "$a $b" >$OUT/sd.times; }
"""

WORST_RMMOD = WORST_PRE + r"""
step on; P on; wait_on
step "shutdown, rmmod would hang"; export FAKE_RMMOD_HANG=hci_uart; timed_shutdown; snap d1; cp $R/proc/modules $OUT/d1/modules
$T/busybox ps -o comm >$OUT/d1/ps.txt
[ -e $R/sys/bus/platform/devices/4021000.mmc/driver ] && echo bound >$OUT/d1/host || echo unbound >$OUT/d1/host
finish
"""

WORST_HOST = WORST_PRE + r"""
step on; P on; wait_on
step "shutdown, Wi-Fi's lock held"; hold_wifi; timed_shutdown
kill $(cat $R/run/ppwifi/lock/pid) 2>/dev/null; rm -rf $R/run/ppwifi/lock
finish
"""

WORST_ALL = SAVE_WAIT + WORST_PRE + r"""
step pair; P pair $PRO; wait_for op_state=ok; wait_log "save paired=1"
step forget; : >/t/save_gate; P forget $PRO; wait_for op_state=ok
twin; hold_wifi; export FAKE_RMMOD_HANG=hci_uart
step "shutdown, everything hangs"; timed_shutdown
rm -f /t/save_gate; kill $(cat $OUT/twin.pid) $(cat $R/run/ppwifi/lock/pid) 2>/dev/null; rm -rf $R/run/ppwifi/lock
finish
"""


# Bluetooth left on: a person's on and off are kept on GAMES; "boot" (the frontend's, after its start)
# turns it on again only when the last choice was on, and never writes the choice itself; shutdown leaves it.
CHOICE = r'''
G=$R/mnt/games/PaperPlane/bluetooth/enabled
step "boot, no choice yet"; P boot; echo rc=$? >$OUT/c0.rc; sleep 0.5; snap c0
step on; P on; wait_for bt=on; wait_choice 1; cp $G $OUT/c1.enabled
step "shutdown, as a power-off"; P shutdown; snap c2; cp $G $OUT/c2.enabled; cp $R/proc/modules $OUT/c2/modules
$T/busybox ps -o comm >$OUT/c2/ps.txt
# The restart: run/ (tmpfs) starts empty again; GAMES keeps the choice.
restart
step "boot"; P boot; wait_for bt=on; snap c3; cp $G $OUT/c3.enabled
step "boot while on"; P boot; sleep 0.3; snap c4
step off; P off; wait_for bt=off; wait_choice 0; cp $G $OUT/c5.enabled
step "boot after off"; P boot; sleep 1; snap c6
finish
'''

# Sleep: nothing while off; a sleep while Bluetooth starts ends off and the wake turns it on again; a
# person's off between the sleep and the wake is kept.
SLEEP = r'''
G=$R/mnt/games/PaperPlane/bluetooth/enabled
step "suspend while off"; P suspend; echo rc=$? >$OUT/z0.rc; P resume; sleep 0.3; snap z0
step "a sleep while it starts"; P on; wait_log "on start src=user"; wait_there $R/proc/modules; P suspend; echo rc=$? >$OUT/z1.rc; snap z1; cp $R/proc/modules $OUT/z1/modules
step "the wake"; P resume; wait_for bt=on; snap z2; sleep 0.5; cp $G $OUT/z2.enabled
step "a person's off while asleep"; P suspend; P off; wait_choice 0; P resume; sleep 1; snap z3; cp $G $OUT/z3.enabled
finish
'''

# A controller whose HID never comes: the pairing's link is up, Connect works, but no input appears: the pair fails
# with no_input after the agent's limit (1.5 s here), and so does a connect.
NOHID = r'''
export FAKE_NO_HID=1 PPBT_INPUT_WAIT_MS=1500
step on; P on; wait_for bt=on
step scan; P scan 2; wait_for scan=done
PRO=$(dev_id "Pro Controller")
step pair; P pair $PRO; wait_for op_state=failed; snap n1
step connect; P connect $PRO; wait_for op=connect; wait_for op_state=failed; snap n2
finish
'''

# The kinds: hidden by a frontend only what clearly is something else.
KINDS = r'''
export FAKE_MORE=1
step on; P on; wait_for bt=on
step scan; P scan 2; wait_for scan=done; snap k1
finish
'''

# Headphones (FAKE_AUDIO): their pairing starts BlueALSA's service first and waits for its endpoint; their stream is
# "connected", brings the loopback card and the relay, and keeps their name on GAMES; put away and back by themselves;
# a sleep stops the service and the relay, and the wake asks them back (they do not come by themselves here) once the
# endpoint is there; forgetting them stops the service.
AUDIO = r'''
export FAKE_AUDIO=1
step on; P on; wait_for bt=on
step scan; P scan 2; wait_for scan=done; snap a1
JAB=$(dev_id "Jabra Elite"); echo $JAB >$OUT/jab
: >$R/run/paperplane/diag
step pair; P pair $JAB; wait_for op_state=ok; wait_for audio=1; wait_for audio_card=2; wait_log "audio last_saved"; snap a2
$T/busybox ps -o comm >$OUT/a2/ps.txt; cp $R/proc/modules $OUT/a2/modules
cp $R/run/ppbt-audio/bluealsad.maps $OUT/a2/maps 2>/dev/null; cat $R/run/ppbt-audio/bluealsad.pid >$OUT/a2/service.pid
cp $R/mnt/games/PaperPlane/bluetooth/last_audio $OUT/a2/last_audio
step "put away"; $T/busybox killall -HUP bluetoothd; wait_for audio=0; snap a3
step "back by themselves"; $T/busybox killall -USR2 bluetoothd; wait_for audio=1; snap a4
step sleep; P suspend; echo rc=$? >$OUT/a5.rc; snap a5; $T/busybox ps -o comm >$OUT/a5/ps.txt
cp $R/run/ppbt/reconnect $OUT/a5/reconnect 2>/dev/null
step wake; P resume; wait_for bt=on; wait_log "agent reconnect start src=resume"; wait_for audio=1; wait_for audio_card=2
snap a6
$T/busybox ps -o comm >$OUT/a6/ps.txt
step forget; P forget $(dev_id "Jabra Elite"); wait_for op_state=ok; wait_log "audio stop"; wait_for audio_card=; snap a7
$T/busybox ps -o comm >$OUT/a7/ps.txt
step off; P off; wait_for bt=off; wait_log "off done" 2
finish
'''

# After a sleep, headphones whose link is up before BlueALSA's endpoint is there (they came by themselves; the gate
# holds the service back) are not asked to connect.
AUDIO_SELF = r'''
export FAKE_AUDIO=1 FAKE_BLUEALSA_GATE=/t/gate
step on; P on; wait_for bt=on
step scan; P scan 2; wait_for scan=done
step pair; P pair $(dev_id "Jabra Elite"); wait_for op_state=ok; wait_for audio=1
step sleep; P suspend
: >/t/gate
step wake; P resume; wait_for bt=on; n=$(grep -c "agent connected id=" $R/run/paperplane/bt.log)
$T/busybox killall -USR2 bluetoothd; wait_log "agent connected id=" $((n + 1))
rm -f /t/gate; wait_log "agent reconnect skipped src=resume"; snap b1
finish
'''

# A boot with Bluetooth left on: the headphones kept on GAMES are asked to connect once, when BlueALSA's endpoint is
# there; at the next boot they are in their case (no answer to the page): one Connect, no second try. Then out of their
# case, a person's off and on (Settings): asked to connect once, as at a boot.
AUDIO_BOOT = r'''
export FAKE_AUDIO=1 FAKE_AUDIO_AWAY=/t/away
step on; P on; wait_for bt=on
step scan; P scan 2; wait_for scan=done
step pair; P pair $(dev_id "Jabra Elite"); wait_for op_state=ok; wait_for audio=1; wait_log "audio last_saved"
step "power-off"; P shutdown; restart
step boot; P boot; wait_for bt=on; wait_log "agent reconnect start src=boot"; wait_for audio=1; snap d1
step "power-off again"; P shutdown; restart; : >/t/away
step "boot, in their case"; P boot; wait_for bt=on; wait_log "agent connect failed"; snap d2
step off; P off; wait_for bt=off
step "on in Settings, out of their case"; rm -f /t/away; P on; wait_for bt=on; wait_log "agent reconnect start src=boot" 3
wait_for audio=1; snap d3
step off; P off; wait_for bt=off
finish
'''

# BlueALSA's service ends by itself while headphones are paired: started again, once (PPBT_SERVICE_RESTARTS=1); the
# second end is not followed by a start.
AUDIO_CRASH = r'''
export FAKE_AUDIO=1 PPBT_SERVICE_MIN_UP_MS=0 PPBT_SERVICE_RESTARTS=1
step on; P on; wait_for bt=on
step scan; P scan 2; wait_for scan=done
step pair; P pair $(dev_id "Jabra Elite"); wait_for op_state=ok; wait_for audio=1
step crash; $T/busybox killall bluealsad; wait_log "agent service restart n=1"; wait_log "audio service start" 2
wait_log "agent service up" 2
step "crash again"; $T/busybox killall bluealsad; wait_log "agent service restart skipped why=limit"
step off; P off; wait_for bt=off; wait_log "off done"
finish
'''

UNBOUND = r'''
# The Wi-Fi host unbound (ppwifi's state with Wi-Fi off): on binds it, off unbinds it; with Wi-Fi on, off leaves it.
rm -f $R/sys/bus/platform/devices/4021000.mmc/driver
step on; P on; wait_for bt=on; snap s1
[ -e $R/sys/bus/platform/devices/4021000.mmc/driver ] && echo bound >$OUT/s1/host || echo unbound >$OUT/s1/host
step "off"; P off; wait_for bt=off; wait_log "off done"
[ -e $R/sys/bus/platform/devices/4021000.mmc/driver ] && echo bound >$OUT/off.host || echo unbound >$OUT/off.host
step "on, wifi on, off"; P on; wait_for bt=on; echo on >$R/run/ppwifi/state; P off; wait_for bt=off; wait_log "off done" 2
[ -e $R/sys/bus/platform/devices/4021000.mmc/driver ] && echo bound >$OUT/wifi.host || echo unbound >$OUT/wifi.host
finish
'''


# A sleep's off whose budget a slow step spent: a bluetoothd that
# ignores TERM (KILLed after T_STOP) with a 0.1 s budget, so every step after it runs past the budget. Each still gets
# its try (T_TRY; 2 s here for the stand-ins' bash start-up on a busy host), so the off ends off, not stuck, and the
# unloads all ran. Each rmmod takes 0.3 s: more than run_bounded's first looks (0.1 s), so a step left no time once
# the budget is spent (no try) would be KILLed and end stuck.
SLEEP_SPENT = WORST_PRE + r"""
step on; P on; wait_on
twin
step "sleep, the budget spent"; FAKE_RMMOD_DELAY=0.3 PPBT_SUSPEND_BUDGET=1 PPBT_T_TRY=20 P suspend; echo "rc=$?" >$OUT/suspend.rc
snap z1; cp $R/proc/modules $OUT/z1/modules
kill $(cat $OUT/twin.pid) 2>/dev/null
finish
"""

# A module loaded again by someone else after its unload in a sleep's off (bluetooth can load again just after ppbt
# removes it): one more pass, and the off ends off.
# Deterministic: the rmmod after bluetooth's (crc_ccitt's) loads bluetooth again.
SLEEP_RELOAD = r"""
step on; P on; wait_on
step "sleep, bluetooth loaded again"; FAKE_RMMOD_RELOAD="crc_ccitt bluetooth" P suspend; echo "rc=$?" >$OUT/suspend.rc
snap z1; cp $R/proc/modules $OUT/z1/modules
finish
"""

# A reproduction: a stand-in of the record's module timing reads the first ten modules while ppbt is part way
# through its unloads (hci_uart gone, bluetooth still there), then loads bluetooth again 0.05 s after ppbt removed it.
# Whenever it lands, the sleep's off ends off.
SLEEP_REPRO = r"""
step on; P on; wait_on
( while grep -q "^hci_uart " $R/proc/modules; do sleep 0.01; done
  names=$(head -n 10 $R/proc/modules | cut -d' ' -f1 | tr '\n' ' '); echo "names=$names" >$OUT/names
  while grep -q "^bluetooth " $R/proc/modules; do sleep 0.01; done; sleep 0.05
  echo "bluetooth 16384 0 - Live 0x0" >>$R/proc/modules; echo "modprobe bluetooth (reloaded)" >>$OUT/kernel.log ) &
REL=$!
step sleep; P suspend; echo "rc=$?" >$OUT/suspend.rc
wait $REL; snap z1
finish
"""

# A sleep whose rmmod hangs: stuck within the budget and the tries. A timing job (WorstCase).
WORST_SLEEP = WORST_PRE + r"""
step on; P on; wait_on
step "sleep, rmmod hangs"; export FAKE_RMMOD_HANG=hci_uart
a=$(cut -d' ' -f1 /proc/uptime); PPBT_SUSPEND_BUDGET=$T_BUDGET PPBT_T_RMMOD= PPBT_T_INSMOD= P suspend
echo "rc=$?" >$OUT/sd.rc; b=$(cut -d' ' -f1 /proc/uptime); echo "$a $b" >$OUT/sd.times
finish
"""


# A power-off while a Wi-Fi job holds ppwifi's lock (a connect waits up to a minute): shutdown.sh runs "ppbt shutdown"
# beside ppwifi's, and ppbt's off at a power-off never takes that lock (it releases no host).
BUSY = r"""
step on; P on; wait_on
mkdir $R/run/ppwifi/lock; sleep 90 </dev/null >/dev/null 2>&1 & HOLD=$!; echo $HOLD >$R/run/ppwifi/lock/pid
step "shutdown, Wi-Fi busy"
a=$(cut -d' ' -f1 /proc/uptime); P shutdown; echo "rc=$?" >$OUT/sd.rc; b=$(cut -d' ' -f1 /proc/uptime)
echo "$a $b" >$OUT/sd.times; snap d1
kill $HOLD 2>/dev/null; rm -rf $R/run/ppwifi/lock
finish
"""


# The chip lock and the pins. hold: the lock held by a live process, as ppwifi's on holds it while it powers the chip
# up and probes it, until ppbt waits for it (wait_waiting); let_go marks the moment in kernel.log. Bluetooth's on and
# its wake's on load the radio module (and so drive the enable line) only once the lock is theirs; every off lets BT_EN
# and device-wake go, as inputs.
CHIP = r"""
EN=$R/sys/class/gpio/gpio211/direction; WK=$R/sys/class/gpio/gpio209/direction
log_refusals $R/run/ppwifi/chip
hold() { sleep 600 </dev/null >/dev/null 2>&1 & H=$!; mkdir $R/run/ppwifi/chip; echo $H >$R/run/ppwifi/chip/pid
  echo $H >>$OUT/holders; }
let_go() { echo "chip let go" >>$OUT/kernel.log; rm -rf $R/run/ppwifi/chip; kill $H; }
# The second refusal comes after ppbt's first wait; at the first it may not have begun one.
wait_waiting() { wait_kernel "refused $R/run/ppwifi/chip holder=$H\$" 2; }
step "off lets the pins go"; P on; wait_for bt=on; P off; wait_for bt=off; wait_log "off done"; cat $EN $WK >$OUT/pins.off
step "on waits for the chip lock"; hold; P on; wait_waiting; let_go; wait_on
step "the wake waits too"; P suspend; cat $EN $WK >$OUT/pins.sleep; hold; P resume; wait_waiting; let_go
wait_for bt=on; wait_log "on done" 3
finish
"""

# The host unbound and ppwifi's lock held by a Wi-Fi on (as at a wake after a sleep that released the host): once that
# on has bound the host, Bluetooth's on goes ahead without waiting for the rest of it (ppwifi's lock still held).
WIFI_BINDS = r"""
HOSTDEV=$R/sys/bus/platform/devices/4021000.mmc; DRV=$R/sys/bus/platform/drivers/sunxi-mmc
rm -f $HOSTDEV/driver
log_refusals $R/run/ppwifi/lock
mkdir $R/run/ppwifi/lock; sleep 600 </dev/null >/dev/null 2>&1 & HOLD=$!; echo $HOLD >$R/run/ppwifi/lock/pid
step "on while a Wi-Fi on holds its lock"; P on
wait_kernel "refused $R/run/ppwifi/lock" 1
ln -s $DRV $HOSTDEV/driver
wait_for bt=on; wait_log "on done"
[ -d $R/run/ppwifi/lock ] && echo held >$OUT/wifi.lock
kill $HOLD; rm -rf $R/run/ppwifi/lock
finish
"""

# A sleep's off beside ppwifi's suspend (PPBT_WIFI_PID): Wi-Fi reads on until that ends, and the host is released only
# after it. The stand-in never takes ppwifi's lock, as in the moment before ppwifi's suspend takes it.
WIFI_PID = r"""
ST=$R/run/ppwifi/state
step on; P on; wait_on
step "sleep beside ppwifi's suspend"
( echo on >$ST; while [ ! -e /t/wifi_go ]; do sleep 0.05; done; echo off >$ST ) </dev/null >/dev/null 2>&1 & W=$!
PPBT_WIFI_PID=$W P suspend & S=$!
n=0; while [ $n -lt 600 ] && ! grep -qx "rmmod serial_base" $OUT/kernel.log 2>/dev/null; do sleep 0.1; n=$((n + 1)); done
echo "wifi suspend ends" >>$OUT/kernel.log; : >/t/wifi_go
wait $S; echo "rc=$?" >$OUT/suspend.rc
[ -e $R/sys/bus/platform/devices/4021000.mmc/driver ] && echo bound >$OUT/host || echo unbound >$OUT/host
finish
"""


@unittest.skipUnless(docker_ready(), "needs Docker and the games container")
@needs.skip_unless(inputs_ready(), "the Bluetooth inputs (work/h700-bt-libs, work/ppbt-agent)")
class Scenario(unittest.TestCase):
    runs = {}

    @classmethod
    def run_scenario(cls, name, body):
        if name in cls.runs:
            return cls.runs[name]
        pinned_busybox()
        out = os.path.join(TMP, name)
        conf_dir = os.path.join(TMP, name + "-conf")
        os.makedirs(out)
        os.makedirs(conf_dir)
        text, _bt = device_conf()
        with open(os.path.join(conf_dir, "device.conf"), "w") as fh:
            fh.write(text)
        script = HARNESS + body
        # The container ends with this process (lifeline) and is stopped once the scenario ends or runs past its
        # limit; the scenario runs in it through docker exec. A job the scenario leaves running has its own stdio:
        # docker exec waits up to 2 s for the scenario's output to close.
        container = f"a10cfw-ppbt-{os.getpid()}-{name}"
        life = lifeline.start(
            ["--init", "--name", container, "--pull=never", "--network", "none",
             "-v", f"{ROOT}:/repo:ro", "-v", f"{BT_LIBS}:/btlibs:ro", "-v", f"{SYSROOT}:/devroot:ro",
             "-v", f"{AGENT}:/agent:ro", "-v", f"{BUSYBOX}:/bb:ro", "-v", f"{conf_dir}:/conf:ro", "-v", f"{out}:/out",
             games_image()], "bash")
        try:
            proc = container_exec.run_script(container, "bash", script, timeout=300)
        finally:
            lifeline.stop(life, container)
        cls.runs[name] = out
        if proc.returncode != 0 and not os.path.exists(os.path.join(out, "finished")):
            raise AssertionError(f"{name}: container rc={proc.returncode}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
        return out

    def read(self, out, rel):
        path = os.path.join(out, rel)
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()

    def kv(self, text):
        return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)

    def devices(self, text):
        rows = []
        for line in text.splitlines():
            rows.append(dict(w.split("=", 1) for w in line.split()))
        return rows

    def name_hex(self, name):
        return name.encode().hex()

    def test_full_flow(self):
        """The whole flow, then two checks of the same run (one run of FULL, not one per check: with the class's tests
        split between shards each would run it again)."""
        out = self.run_scenario("full", FULL)
        with self.subTest("the flow"):
            self.full_flow(out)
        with self.subTest("the tar holds only the pairing"):
            self.tar_holds_only_the_pairing(out)
        with self.subTest("no address anywhere"):
            self.no_address_anywhere_and_no_other_names_in_the_log(out)

    def full_flow(self, out):
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        self.assertEqual(self.read(out, "finished").strip(), "done")
        # Off before anything: status says so, the list is empty.
        s0 = self.kv(self.read(out, "s0/status"))
        self.assertEqual((s0["available"], s0["state"]), ("1", "off"))
        self.assertEqual(self.read(out, "s0/list"), "")
        # On: every module in order, the radio module last and with BT_EN held low; the summary says on.
        log = self.read(out, "bt.log")
        self.assertRegex(log, r"on done ms=\d+ src=user host=bound radio=first enable=low_200ms hci0_ms=\d+ restored=0")
        kernel = self.read(out, "kernel.log").splitlines()
        loads = [l.split()[1] for l in kernel if l.startswith("insmod")]
        _text, bt = device_conf()
        self.assertEqual(loads[:len(bt["modules"])], [m["name"] for m in bt["modules"]])
        self.assertIn("insmod hci_uart enable=low", kernel)
        self.assertEqual(self.kv(self.read(out, "s1/summary"))["bt"], "on")
        # The scan: the whole window; named devices only; kinds by class and icon, never by name.
        s2a = self.kv(self.read(out, "s2a/summary"))
        self.assertEqual(s2a["scan"], "running")
        rows = self.devices(self.read(out, "s2/devices"))
        by_name = {bytes.fromhex(r["name_hex"]).decode(): r for r in rows}
        self.assertEqual(sorted(by_name), ["Busy Pad", "IINE GAMEPAD", NEIGHBOUR, "Pro Controller"])
        self.assertEqual(by_name["Pro Controller"]["kind"], "pad")
        self.assertEqual(by_name["Pro Controller"]["bearer"], "classic")
        self.assertEqual(by_name["IINE GAMEPAD"]["kind"], "unknown")
        self.assertEqual(by_name["IINE GAMEPAD"]["bearer"], "le")
        self.assertEqual(by_name[NEIGHBOUR]["kind"], "other")
        self.assertEqual(list(rows[0]), ["id", "kind", "paired", "connected", "input", "audio", "bearer", "rssi",
                                         "name_hex"])
        s2 = self.kv(self.read(out, "s2/summary"))
        self.assertEqual((s2["scan"], s2["found"]), ("done", "4"))
        # Pair: trusted, paired, connected; the pairings tar holds that device and nothing of the others. A pairing
        # can leave the link Connected with no HID; the agent still calls Connect (3 calls: trust, Pair, Connect) and
        # says ok only once the controller's input is in sysfs.
        s3 = self.kv(self.read(out, "s3/summary"))
        self.assertEqual((s3["op"], s3["op_state"], s3["paired"], s3["connected"], s3["input"]), ("pair", "ok", "1", "1", "1"))
        self.assertEqual(s3["connected_name_hex"], self.name_hex("Pro Controller"))
        pro = [r for r in self.devices(self.read(out, "s3/devices")) if r["name_hex"] == self.name_hex("Pro Controller")]
        self.assertEqual((pro[0]["paired"], pro[0]["connected"], pro[0]["input"]), ("1", "1", "1"))
        self.assertRegex(log, r"pair ok id=d\d+ calls=3 ")
        self.assertRegex(log, r"input there id=d\d+ ms=\d+")
        self.assertLess(log.index("input there"), log.index("pair ok"))
        self.assertIn('name="Pro Controller"', log)
        self.assertIn("agent RequestAuthorization accepted", log)
        # A pairing that never gets an answer: tried twice, failed, nothing kept.
        s4 = self.kv(self.read(out, "s4/summary"))
        self.assertEqual((s4["op_state"], s4["op_reason"], s4["paired"]), ("failed", "no_answer", "1"))
        self.assertRegex(log, r"pair failed id=d\d+ calls=3 reason=no_answer")
        self.assertIn("pair refused id=", log)
        # The refused pair leaves the running one's status: the summary still names the first pair's device.
        busy = self.kv(self.read(out, "busy.summary"))
        self.assertEqual((busy["op"], busy["op_id"]), ("pair", self.read(out, "ids").split()[1]))
        # Off: no process, no module.
        s5 = self.kv(self.read(out, "s5/summary"))
        self.assertEqual(s5["bt"], "off")
        ps = self.read(out, "s5/ps.txt").split()
        for name in ("ppbt-agent", "bluetoothd", "dbus-daemon"):
            self.assertNotIn(name, ps)
        self.assertEqual(self.read(out, "s5/modules"), "")
        # No audio device paired: BlueALSA's service never ran, nor the relay; no audio steps, no loopback card.
        self.assertNotIn("bluealsad", self.read(out, "ps.txt") + self.read(out, "s8a/ps.txt"))
        self.assertNotIn(" audio ", log)
        self.assertEqual(self.read(out, "relay.log"), "")
        self.assertEqual((s3["audio"], s3["audio_card"]), ("0", ""))
        unloads = [l.split()[1] for l in kernel if l.startswith("rmmod")]
        self.assertEqual(unloads[:len(bt["modules"])], [m["name"] for m in reversed(bt["modules"])])
        # On again: the pairing comes back from the card; the controller connects from its Home button.
        self.assertRegex(log, r"on done .* restored=1 ")
        rows6 = self.devices(self.read(out, "s6/devices"))
        self.assertEqual([(bytes.fromhex(r["name_hex"]).decode(), r["paired"], r["connected"], r["input"]) for r in rows6],
                         [("Pro Controller", "1", "0", "0")])
        self.assertEqual(self.read(out, "s6/list").strip(), f"id={rows6[0]['id']} name_hex={self.name_hex('Pro Controller')}")
        # Home: the link first, the name only with the input (0.3 s later in the stand-in).
        s7a, s7 = self.kv(self.read(out, "s7a/summary")), self.kv(self.read(out, "s7/summary"))
        self.assertEqual((s7["connected"], s7["input"], s7["connected_name_hex"]), ("1", "1", self.name_hex("Pro Controller")))
        if s7a["input"] == "0":
            self.assertEqual((s7a["connected"], s7a["connected_name_hex"]), ("1", ""))
        # A sleep: Bluetooth fully off before the write of mem, the command returning once it is
        # (no process, no module); on again after the wake as the resume's, not a person's: the choice stays 1.
        self.assertEqual(self.read(out, "suspend.rc").strip(), "rc=0")
        self.assertRegex(log, r"suspend off ms=\d+ connected=1 was_on=1 result=off")
        self.assertEqual(self.kv(self.read(out, "s8a/summary"))["bt"], "off")
        self.assertEqual(self.read(out, "s8a/modules"), "")
        for name in ("ppbt-agent", "bluetoothd", "dbus-daemon"):
            self.assertNotIn(name, self.read(out, "s8a/ps.txt").split())
        self.assertIn("resume on", log)
        self.assertRegex(log, r"on done .* src=resume .*restored=1 ")
        self.assertEqual(self.kv(self.read(out, "s8/summary"))["bt"], "on")
        rows8 = self.devices(self.read(out, "s8/devices"))
        self.assertEqual([(bytes.fromhex(r["name_hex"]).decode(), r["paired"]) for r in rows8], [("Pro Controller", "1")])
        self.assertEqual((self.read(out, "s8a/enabled"), self.read(out, "s8/enabled")), ("1\n", "1\n"))
        between = log[log.find("suspend off"):log.find("save paired=0 ")]
        self.assertNotIn("choice saved", between)
        # No watch of the Wi-Fi host (ppwifi leaves it bound while Bluetooth needs it): nothing restarts the radio.
        self.assertNotIn("host_lost", log)
        self.assertNotIn("radio_restart", log)
        # Forget: the tar goes; the list is empty.
        s10 = self.kv(self.read(out, "s10/summary"))
        self.assertEqual((s10["op"], s10["op_state"], s10["paired"]), ("forget", "ok", "0"))
        self.assertNotIn("pairings.tar", self.read(out, "games.ls"))
        self.assertRegex(log, r"save paired=0 ")
        # Off after ppbt bound the host itself, with Wi-Fi off: unbound again.
        self.assertEqual(self.read(out, "s11/host").strip(), "unbound")
        self.assertIn("host_unbind rc=0 unbound=yes", log)

    def tar_holds_only_the_pairing(self, out):
        """The pairings tar as it was before the forget (kept.tar): that device's files only."""
        names = subprocess.run(["tar", "-tf", os.path.join(out, "kept.tar")], capture_output=True, text=True).stdout.split()
        self.assertEqual(sorted(n.rstrip("/") for n in names),
                         sorted(["0A:00:00:00:00:01/settings", "0A:00:00:00:00:01/0A:1B:2C:3D:4E:01",
                                 "0A:00:00:00:00:01/0A:1B:2C:3D:4E:01/info", "0A:00:00:00:00:01/cache/0A:1B:2C:3D:4E:01"]))

    def test_the_off_waits_for_a_late_save(self):
        out = self.run_scenario("savelate", SAVE_LATE)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"))
        self.assertEqual(self.kv(self.read(out, "during.summary"))["bt"], "stopping")
        names = subprocess.run(["tar", "-tf", os.path.join(out, "kept.tar")], capture_output=True, text=True).stdout
        self.assertIn("0A:00:00:00:00:01/0A:1B:2C:3D:4E:01/info", names)
        at = 0
        for word in ("agent stop", "off save_wait saves=1", "save paired=1", "off waited_save", "off done",
                     "on start src=user", "on done"):
            at = log.find(word, at)
            self.assertGreaterEqual(at, 0, f"{word} not in order:\n{log}")
        self.assertRegex(log[at:], r"^on done .* restored=1 ")
        # A save not from the running agent (the scenario's own __save) reads nothing.
        self.assertIn("save skipped why=stale", log)
        self.assertEqual(log.count("save paired="), 1, log)

    def test_a_save_that_never_ends_is_stopped_and_the_old_tar_stays(self):
        out = self.run_scenario("savestuck", SAVE_STUCK)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"))
        self.assertIn("off save_stopped why=time", log)
        self.assertRegex(log, r"off done .* src=user")
        with open(os.path.join(out, "first.tar"), "rb") as a, open(os.path.join(out, "kept.tar"), "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertEqual(log.count("save paired="), 1, log)

    def test_a_reused_pid_is_never_waited_for_or_killed(self):
        out = self.run_scenario("reused", REUSED)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"))
        self.assertEqual(self.read(out, "other.state").strip(), "alive", log)
        self.assertNotIn("off waited_save", log)
        self.assertNotIn("off save_stopped", log)
        self.assertRegex(log, r"off done .* src=user")

    def test_the_off_waits_for_a_save_the_agent_never_logged(self):
        out = self.run_scenario("unlogged", UNLOGGED)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"))
        at = log.find("save paired=1") + 1
        for word in ("agent stop", "off save_wait saves=1", "save paired=1", "off waited_save", "off done"):
            at = log.find(word, at)
            self.assertGreaterEqual(at, 0, f"{word} not in order:\n{log}")
        self.assertEqual(log.count("save paired=1"), 2, log)

    def no_address_anywhere_and_no_other_names_in_the_log(self, out):
        texts = []
        for base, _dirs, names in os.walk(out):
            for name in names:
                if name in ("bluetoothd.log", "tar.list", "kept.tar"):
                    continue    # bluetoothd's own output stays on tmpfs; the tar is on GAMES by design
                texts.append((os.path.relpath(os.path.join(base, name), out), self.read(base, name)))
        for rel, text in texts:
            for addr in ADDRESSES:
                for form in (addr, addr.replace(":", "_"), addr.replace(":", "-"), addr.replace(":", "").lower()):
                    self.assertNotIn(form, text, rel)
        log = self.read(out, "bt.log")
        for name in (NEIGHBOUR, "IINE GAMEPAD", "Busy Pad"):
            self.assertNotIn(name, log)

    def test_first_load_silent_reloads(self):
        out = self.run_scenario("reload", RELOAD)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        self.assertIn("radio no_hci0 try=1", log)
        self.assertRegex(log, r"on done .* radio=reload ")
        self.assertIn("off done", log)

    def test_a_bus_that_listens_late(self):
        out = self.run_scenario("late-bus", LATE_BUS)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        self.assertNotIn("FAILED", log)
        self.assertEqual(log.count("on done"), 2, log)

    def test_a_silent_chip_ends_fully_off(self):
        out = self.run_scenario("silent", SILENT)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        self.assertIn('on FAILED step="radio failed"', log)
        self.assertIn("off done", log)
        self.assertEqual(self.kv(self.read(out, "s1/summary"))["bt"], "off")
        self.assertEqual(self.read(out, "modules.txt"), "")
        self.assertIn("error=on: radio failed", self.read(out, "s1/status"))

    def test_a_program_that_attaches_the_chip(self):
        out = self.run_scenario("attach", ATTACH_WORKS)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        self.assertRegex(log, r"on done .* radio=attached ")
        self.assertIn("off done", log)
        kernel = self.read(out, "kernel.log").splitlines()
        # After the radio module and with the chip lock held (a Wi-Fi start would spoil the upload), free once on.
        start = next(i for i, line in enumerate(kernel) if line.startswith("attach start"))
        self.assertGreater(start, next(i for i, line in enumerate(kernel) if line.startswith("insmod hci_uart")))
        self.assertNotIn("chip_lock=none", kernel[start])
        self.assertIn("No such file", self.read(out, "chip.on"))
        # Ended before its module goes; nothing of it left.
        self.assertLess(kernel.index("attach stop"), kernel.index("rmmod hci_uart"))
        self.assertNotIn("ppattach", self.read(out, "ps.txt"))
        self.assertEqual(self.read(out, "modules.txt"), "")

    def test_the_first_radio_of_a_boot_without_wifi(self):
        """Wi-Fi not used since the start: its folder, where the chip lock is, is made, not waited for without an end."""
        out = self.run_scenario("attach-no-wifi", ATTACH_NO_WIFI)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        self.assertRegex(log, r"on done .* radio=attached ")
        self.assertNotIn("chip_lock", log)
        self.assertNotIn("chip_lock=none", self.read(out, "kernel.log"))
        self.assertIn("No such file", self.read(out, "chip.on"))

    def test_a_program_that_attaches_at_the_second_start(self):
        out = self.run_scenario("attach-again", ATTACH_AGAIN)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        self.assertIn("attach failed last='no answer from the chip'", log)
        self.assertRegex(log, r"on done .* radio=attached_again ")

    def test_a_program_that_never_attaches_ends_fully_off(self):
        out = self.run_scenario("attach-silent", ATTACH_SILENT)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        self.assertEqual(log.count("attach failed"), 2, log)
        self.assertIn('on FAILED step="radio failed"', log)
        self.assertEqual(self.kv(self.read(out, "s1/summary"))["bt"], "off")
        self.assertEqual(self.read(out, "modules.txt"), "")

    def test_bluetooth_left_on(self):
        out = self.run_scenario("choice", CHOICE)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        self.assertEqual(self.read(out, "c0.rc").strip(), "rc=0")
        self.assertEqual(self.kv(self.read(out, "c0/status"))["state"], "off")  # no choice on the card: nothing
        self.assertEqual(self.read(out, "c1.enabled"), "1\n")
        self.assertEqual(self.read(out, "c2.enabled"), "1\n")  # a shutdown keeps the person's choice
        # A power-off stops the processes and keeps the modules (no rmmod, no unbind); after the restart the boot's on
        # loads them again with BT_EN held low first, as after a power-up.
        self.assertRegex(log, r"off done ms=\d+ src=shutdown killed=\S+ modules=kept\n")
        self.assertIn("hci_uart", self.read(out, "c2/modules"))
        for name in ("ppbt-agent", "bluetoothd", "dbus-daemon"):
            self.assertNotIn(name, self.read(out, "c2/ps.txt").split())
        kernel = self.read(out, "kernel.log").splitlines()
        _text, bt = device_conf()
        self.assertEqual(kernel.count("insmod hci_uart enable=low"), 2, kernel)
        self.assertEqual([l for l in kernel if l.startswith("rmmod")],
                         ["rmmod " + m["name"] for m in reversed(bt["modules"])], kernel)  # the person's off only
        self.assertNotIn("unbind", kernel[:kernel.index("rmmod " + bt["modules"][-1]["name"])])  # the person's off's
        self.assertEqual(self.kv(self.read(out, "c3/summary"))["bt"], "on")
        self.assertRegex(log, r"on start src=boot")
        self.assertEqual(self.read(out, "c3.enabled"), "1\n")
        self.assertEqual(log.count("on start src=boot"), 1)  # "boot" while on does nothing
        self.assertEqual(self.read(out, "c5.enabled"), "0\n")
        self.assertEqual(self.kv(self.read(out, "c6/status"))["state"], "off")
        self.assertEqual(log.count("choice saved=1"), 1)  # written once: the boot's on does not write it again
        self.assertEqual(log.count("choice saved=0"), 1)

    def test_sleep(self):
        out = self.run_scenario("sleep", SLEEP)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        self.assertEqual(self.read(out, "z0.rc").strip(), "rc=0")
        self.assertEqual(self.kv(self.read(out, "z0/status"))["state"], "off")
        self.assertEqual(self.read(out, "z1.rc").strip(), "rc=0")
        self.assertEqual(self.kv(self.read(out, "z1/summary"))["bt"], "off")
        self.assertEqual(self.read(out, "z1/modules"), "")
        self.assertRegex(log, r"suspend off ms=\d+ connected=0 was_on=1 result=off")
        self.assertEqual(log.count("resume on"), 1)
        self.assertEqual(self.kv(self.read(out, "z2/summary"))["bt"], "on")
        self.assertRegex(log, r"on start src=resume")
        self.assertEqual(self.read(out, "z2.enabled"), "1\n")  # the person's on, not undone by the sleep
        self.assertEqual(log.count("resume skipped why=changed"), 1)
        self.assertEqual(self.kv(self.read(out, "z3/summary"))["bt"], "off")
        self.assertEqual(self.read(out, "z3.enabled"), "0\n")
        self.assertEqual(log.count("suspend off"), 2)  # nothing logged for the sleep while off

    def test_the_enable_line_waits_for_wi_fi_s_chip_lock_and_every_off_lets_the_pins_go(self):
        """Wi-Fi's power-up and probe hold the chip lock: Bluetooth's on, and its on at a wake, load the radio module
        (BT_EN driven) only once the lock is theirs. Every off unloads the radio module under the lock, then leaves
        BT_EN and device-wake as inputs (a cold boot's state), not driven low."""
        out = self.run_scenario("chip", CHIP)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        kernel = self.read(out, "kernel.log").splitlines()
        holders = self.read(out, "holders").split()
        self.assertEqual(len(holders), 2)
        self.assertEqual(self.read(out, "pins.off"), "in\nin\n")
        self.assertEqual(self.read(out, "pins.sleep"), "in\nin\n")
        self.assertRegex(log, r"off done ms=\d+ src=user killed=\S+ pins=in\n")
        self.assertRegex(log, r"off done ms=\d+ src=suspend killed=\S+ pins=in\n")
        radio = [l.split("=", 1)[1] for l in kernel if l.startswith("radio chip_lock=")]
        offs = [l.split("=", 1)[1] for l in kernel if l.startswith("radio_off chip_lock=")]
        self.assertEqual(len(radio), 3, kernel)
        self.assertEqual(len(offs), 2, kernel)
        for pid in radio + offs:
            self.assertTrue(pid.isdigit() and pid not in holders, (pid, holders, kernel))  # ppbt's own hold
        lets = [i for i, l in enumerate(kernel) if l == "chip let go"]
        loads = [i for i, l in enumerate(kernel) if l.startswith("radio chip_lock=")]
        self.assertEqual(len(lets), 2)
        self.assertLess(lets[0], loads[1])
        self.assertLess(lets[1], loads[2])
        self.assertEqual(log.count("chip_lock waited ms="), 2, log)
        self.assertRegex(log, r"on done ms=\d+ src=resume ")

    def test_bluetooth_s_on_goes_ahead_once_wi_fi_has_bound_the_host(self):
        out = self.run_scenario("wifi-binds", WIFI_BINDS)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        self.assertRegex(log, r"on done ms=\d+ src=user host=bound_by_wifi ")
        self.assertNotIn("bind", self.read(out, "kernel.log").split(), "Bluetooth bound nothing itself")
        self.assertEqual(self.read(out, "wifi.lock"), "held\n")

    def test_a_sleep_s_host_release_comes_after_ppwifi_s_suspend(self):
        out = self.run_scenario("wifi-pid", WIFI_PID)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        self.assertEqual(self.read(out, "suspend.rc").strip(), "rc=0", log)
        self.assertEqual(self.read(out, "host").strip(), "unbound", log)
        self.assertIn("host_unbind rc=0 unbound=yes", log)
        kernel = self.read(out, "kernel.log").splitlines()
        self.assertLess(kernel.index("wifi suspend ends"), kernel.index("unbind"), kernel)

    def test_a_sleep_whose_budget_a_slow_step_spent_still_ends_off(self):
        out = self.run_scenario("sleep-spent", SLEEP_SPENT)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        self.assertEqual(self.read(out, "suspend.rc").strip(), "rc=0", log)
        self.assertRegex(log, r"off done ms=\d+ src=suspend killed=\S*bluetoothd")
        self.assertRegex(log, r"suspend off ms=\d+ connected=0 was_on=1 result=off")
        self.assertNotIn("no time left", log)
        self.assertEqual(self.read(out, "z1/modules"), "")
        self.assertEqual(self.kv(self.read(out, "z1/summary"))["bt"], "off")

    def test_a_module_loaded_again_during_a_sleep_s_off_gets_one_more_pass(self):
        out = self.run_scenario("sleep-reload", SLEEP_RELOAD)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        self.assertIn("reload bluetooth", self.read(out, "kernel.log"))
        self.assertEqual(self.read(out, "suspend.rc").strip(), "rc=0", log)
        self.assertRegex(log, r"off done ms=\d+ src=suspend killed=\S+ reloaded=bluetooth pins=in\n")
        self.assertEqual(self.read(out, "z1/modules"), "")
        kernel = self.read(out, "kernel.log").splitlines()
        self.assertEqual(kernel[kernel.index("reload bluetooth") + 1:].count("rmmod bluetooth"), 1, kernel)

    def test_the_review_s_reload_during_a_sleep_ends_off(self):
        out = self.run_scenario("sleep-repro", SLEEP_REPRO)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        self.assertIn("modprobe bluetooth (reloaded)", self.read(out, "kernel.log"))
        self.assertEqual(self.read(out, "suspend.rc").strip(), "rc=0", log)
        self.assertRegex(log, r"suspend off ms=\d+ connected=0 was_on=1 result=off")
        self.assertNotIn("off STUCK", log)

    def test_no_input_no_ok(self):
        out = self.run_scenario("nohid", NOHID)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        n1 = self.kv(self.read(out, "n1/summary"))
        self.assertEqual((n1["op"], n1["op_state"], n1["op_reason"], n1["paired"], n1["connected"], n1["input"],
                          n1["connected_name_hex"]), ("pair", "failed", "no_input", "1", "1", "0", ""))
        self.assertRegex(log, r"pair failed id=d\d+ calls=3 reason=no_input")
        n2 = self.kv(self.read(out, "n2/summary"))
        self.assertEqual((n2["op"], n2["op_state"], n2["op_reason"], n2["input"]), ("connect", "failed", "no_input", "0"))
        self.assertRegex(log, r"connect failed id=d\d+ calls=1 reason=no_input")
        self.assertNotIn("input there", log)

    def test_kinds_by_what_a_device_says(self):
        out = self.run_scenario("kinds", KINDS)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        kinds = {bytes.fromhex(r["name_hex"]).decode(): r["kind"] for r in self.devices(self.read(out, "k1/devices"))}
        self.assertEqual(kinds, {
            "Pro Controller": "pad", "Busy Pad": "pad", "LE Gamepad": "pad",                   # class, icon, appearance
            "Neighbour Phone": "other", "Neighbour Speaker": "audio", "Neighbour Keyboard": "other",
            "Neighbour Laptop": "other", "LE Mouse": "other", "LE Earbuds": "other",           # not controllers
            "IINE GAMEPAD": "unknown", "LE Watch": "unknown", "Toy Robot": "unknown", "Remote": "unknown"})

    def test_headphones(self):
        out = self.run_scenario("audio", AUDIO)
        steps = self.read(out, "steps")
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", steps, steps + log + self.read(out, "bluetoothd.log"))
        jab = self.read(out, "jab").strip()
        rows = {r["id"]: r for r in self.devices(self.read(out, "a1/devices"))}
        self.assertEqual((rows[jab]["kind"], rows[jab]["audio"]), ("audio", "0"))
        # The pairing: BlueALSA's service before Pair, Pair and Connect once its endpoint is there, ok once the stream
        # is there (no HID).
        self.assertLess(log.index("agent run __audio pair"), log.index("audio service start"))
        self.assertLess(log.index("audio service start"), log.index("agent endpoint ready"))
        self.assertRegex(log, r"agent pair ok id=" + jab)
        fake = self.read(out, "bluetoothd.log")
        jab_calls = [line for line in fake.splitlines() if re.match(r"fake: (pair|connect) 14 ", line)]
        self.assertTrue(jab_calls, fake)
        self.assertTrue(all(line.endswith(" endpoint=1") for line in jab_calls), jab_calls)
        # A record is due here (Diagnostic logs' run file), so the maps are kept.
        maps = self.read(out, "a2/maps").splitlines()
        self.assertEqual(maps[0], "pid=" + self.read(out, "a2/service.pid").strip())
        self.assertTrue(maps[1:] and all(" r-xp " in m for m in maps[1:]), maps)
        self.assertTrue(any(m.endswith("/usr/bin/bluealsad") for m in maps[1:]), maps)
        # The device whose stream came last, by name on GAMES for the next boot; never in the log.
        self.assertEqual(self.read(out, "a2/last_audio"), self.name_hex("Jabra Elite") + "\n")
        self.assertNotIn(self.name_hex("Jabra Elite"), log)
        a2 = self.kv(self.read(out, "a2/summary"))
        self.assertEqual((a2["audio"], a2["audio_card"], a2["input"], a2["connected_name_hex"]),
                         ("1", "2", "0", self.name_hex("Jabra Elite")))
        self.assertIn("insmod snd_aloop pcm_substreams=1", self.read(out, "kernel.log"))
        self.assertIn("snd_aloop", self.read(out, "a2/modules"))
        ps = self.read(out, "a2/ps.txt").split()
        self.assertIn("bluealsad", ps)
        self.assertIn("ppbt-audio", ps)
        relay = self.read(out, "relay.log")
        self.assertTrue(relay.startswith("relay relay run=/t/root/run/ppbt-audio bus=set\n"), relay)
        # Put away: not connected any more, the relay stays; back by themselves: connected, no second relay.
        self.assertEqual(self.kv(self.read(out, "a3/summary"))["audio"], "0")
        self.assertEqual(self.kv(self.read(out, "a4/summary"))["audio"], "1")
        # The sleep: the relay and the service stopped first; the device kept for the wake (its name only).
        self.assertNotIn("bluealsad", self.read(out, "a5/ps.txt").split())
        self.assertNotIn("ppbt-audio", self.read(out, "a5/ps.txt").split())
        self.assertEqual(self.read(out, "a5/reconnect").strip(), self.name_hex("Jabra Elite"))
        self.assertLess(log.index("audio stop"), log.index("suspend off"))
        # The wake: the service once the adapter is powered (an audio device is paired), the reconnect once its
        # endpoint is there, the relay again. No restart of the service at the sleep's off or the forget.
        after = log[log.index("on start src=resume"):]
        self.assertLess(after.index("agent adapter powered=1"), after.index("audio service start"))
        self.assertLess(after.index("agent endpoint ready"), after.index("agent reconnect start src=resume"))
        self.assertNotIn("service restart", log)
        self.assertEqual(relay.count("relay relay "), 2)
        self.assertEqual(self.kv(self.read(out, "a6/summary"))["audio"], "1")
        # Forgotten: no audio device paired, so the service and the relay stop.
        self.assertNotIn("bluealsad", self.read(out, "a7/ps.txt").split())
        a7 = self.kv(self.read(out, "a7/summary"))
        self.assertEqual((a7["audio"], a7["audio_card"]), ("0", ""))
        for a in ADDRESSES:
            self.assertNotIn(a, log + relay)
            self.assertNotIn(a.replace(":", "_"), log + relay)

    def test_headphones_that_come_back_by_themselves_after_a_sleep(self):
        out = self.run_scenario("audio-self", AUDIO_SELF)
        steps = self.read(out, "steps")
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", steps, steps + log)
        after = log[log.index("on start src=resume"):]
        self.assertRegex(after, r"agent reconnect skipped src=resume why=(link|back) ")
        self.assertNotIn("agent reconnect start", after)
        # Their own reconnection only: no Connect from this side after the wake.
        fake = self.read(out, "bluetoothd.log")
        self.assertEqual(fake.count("fake: connect "), 1, fake)  # the pairing's

    def test_headphones_at_a_boot_with_bluetooth_left_on(self):
        out = self.run_scenario("audio-boot", AUDIO_BOOT)
        steps = self.read(out, "steps")
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", steps, steps + log)
        boots = log.split("on start src=boot")
        self.assertEqual(len(boots), 3, log)
        # The first boot: once the endpoint is there, one Connect, and the stream.
        first = boots[1]
        self.assertLess(first.index("agent endpoint ready"), first.index("agent reconnect start src=boot"))
        self.assertRegex(first, r"agent connect ok id=d\d+ calls=1 ")
        self.assertEqual(self.kv(self.read(out, "d1/summary"))["audio"], "1")
        # In their case: one page that fails, no second try, no stream.
        second = boots[2][:boots[2].index("on start src=user")]
        self.assertIn("agent reconnect start src=boot", second)
        self.assertRegex(second, r"agent connect failed id=d\d+ calls=1 reason=failed")
        self.assertEqual(self.kv(self.read(out, "d2/summary"))["audio"], "0")
        # A person's on (Settings): the boot's one Connect once the endpoint is there, and the stream.
        user = boots[2][boots[2].index("on start src=user"):]
        self.assertLess(user.index("agent endpoint ready"), user.index("agent reconnect start src=boot"))
        self.assertRegex(user, r"agent connect ok id=d\d+ calls=1 ")
        self.assertEqual(self.kv(self.read(out, "d3/summary"))["audio"], "1")
        fake = self.read(out, "bluetoothd.log").split("fake: up")
        self.assertEqual(len(fake), 5, fake)  # the on, two boots, the person's on
        for part in fake[2:]:
            self.assertEqual(part.count("fake: connect 14 endpoint=1"), 1, part)
        self.assertNotIn("fake: connect 14 endpoint=0", "".join(fake))
        self.assertNotIn(self.name_hex("Jabra Elite"), log)

    def test_a_service_that_ends_by_itself_is_started_again_once(self):
        out = self.run_scenario("audio-crash", AUDIO_CRASH)
        steps = self.read(out, "steps")
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", steps, steps + log)
        self.assertEqual(log.count("agent service restart n="), 1, log)
        self.assertEqual(log.count("audio service start"), 2, log)
        self.assertIn("agent service restart skipped why=limit", log)
        self.assertLess(log.index("agent service restart skipped why=limit"), log.index("off done"))

    def test_the_shared_wifi_host(self):
        out = self.run_scenario("unbound", UNBOUND)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        self.assertEqual(self.read(out, "s1/host").strip(), "bound")
        self.assertRegex(log, r"host_bind ms=\d+ function=yes")
        self.assertRegex(log, r"on done .* host=bound_now ")
        self.assertEqual(self.read(out, "off.host").strip(), "unbound")
        self.assertEqual(self.read(out, "wifi.host").strip(), "bound")
        self.assertIn("host_unbind skipped why=wifi_on", log)

    def test_shutdown_is_bounded_while_wifi_holds_its_lock(self):
        out = self.run_scenario("busy", BUSY)
        steps = self.read(out, "steps")
        self.assertNotIn("TIMEOUT", steps, steps + self.read(out, "bt.log"))
        log = self.read(out, "bt.log")
        self.assertEqual(self.read(out, "sd.rc").strip(), "rc=0")
        a, b = (float(x) for x in self.read(out, "sd.times").split())
        # Not ppwifi's job: its lock holder runs 90 s; the stop's own lock wait is counted by ppbt (why=wifi_busy below).
        self.assertLess(b - a, 90, log)
        self.assertNotIn("host_unbind", log)
        self.assertRegex(log, r"off done ms=\d+ src=shutdown .* modules=kept")
        self.assertEqual(self.kv(self.read(out, "d1/status"))["state"], "off")


@unittest.skipUnless(docker_ready(), "needs Docker and the games container")
@needs.skip_unless(inputs_ready(), "the Bluetooth inputs (work/h700-bt-libs, work/ppbt-agent)")
class WorstCase(unittest.TestCase):
    """ppbt shutdown with its steps hung ends within its budget and shutdown.sh's RADIO_SLACK: the
    power-off's worst case (test_diag_shell ShutdownWorstCase adds the steps up). The container's clock: a timing job
    (test_ppbt_timing, alone). Scenario's helpers, not its tests."""

    SLACK = 0.5
    run_scenario = Scenario.run_scenario
    read = Scenario.read
    kv = Scenario.kv

    def took(self, out):
        a, b = (float(x) for x in self.read(out, "sd.times").split())
        return b - a

    def check(self, name, body, budget, *words):
        out = self.run_scenario(name, f"T_BUDGET={budget}\n" + body)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        took = self.took(out)
        self.assertLess(took, budget / 10 + self.SLACK, log)
        for w in words:
            self.assertIn(w, log)
        return out, log, took

    def test_a_power_off_runs_no_rmmod(self):
        """A power-off's off stops the processes and leaves the modules and the host as they are: an rmmod that would
        hang never runs."""
        out, log, _ = self.check("worst-rmmod", WORST_RMMOD, 20)
        self.assertEqual(self.read(out, "sd.rc").strip(), "rc=0", log)
        self.assertRegex(log, r"off done ms=\d+ src=shutdown killed=\S+ modules=kept\n")
        kernel = self.read(out, "kernel.log").splitlines()
        self.assertFalse([l for l in kernel if l.startswith("rmmod") or l == "unbind"], kernel)
        self.assertIn("hci_uart", self.read(out, "d1/modules"))
        self.assertEqual(self.read(out, "d1/host").strip(), "bound")
        for name in ("ppbt-agent", "bluetoothd", "dbus-daemon", "bluealsad", "ppbt-audio"):
            self.assertNotIn(name, self.read(out, "d1/ps.txt").split())
        self.assertEqual(self.kv(self.read(out, "d1/status"))["state"], "off")

    def test_the_host_is_not_released_at_a_power_off(self):
        out, log, _ = self.check("worst-host", WORST_HOST, 20)
        self.assertNotIn("host_unbind", log)
        self.assertRegex(log, r"off done ms=\d+ src=shutdown .* modules=kept")

    def test_everything_hung_ends_with_the_budget(self):
        """A bluetoothd that ignores TERM (KILLed) and a save that never ends (stopped at the budget's end): off within
        the budget and the slack, the old pairings kept."""
        out, log, _ = self.check("worst-all", WORST_ALL, 30, "off save_stopped why=time")
        self.assertEqual(self.read(out, "sd.rc").strip(), "rc=0", log)
        self.assertRegex(log, r"off done ms=\d+ src=shutdown killed=\S*bluetoothd\S* modules=kept")

    def test_a_sleep_whose_rmmod_hangs_ends_stuck_within_the_budget_and_its_try(self):
        """At a sleep the hung rmmod is KILLed at the budget's end, and its KILL wait is its try
        (T_TRY, 0.5 s): stuck within the budget, the try and the slack."""
        budget = 20
        out = self.run_scenario("worst-sleep", f"T_BUDGET={budget}\n" + WORST_SLEEP)
        log = self.read(out, "bt.log")
        self.assertNotIn("TIMEOUT", self.read(out, "steps"), log)
        self.assertEqual(self.read(out, "sd.rc").strip(), "rc=1", log)
        self.assertRegex(log, r"off STUCK .* src=suspend why=rmmod hci_uart timed_out=1 rc=12[45]")
        self.assertRegex(log, r"suspend off ms=\d+ connected=0 was_on=1 result=stuck")
        self.assertLess(self.took(out), budget / 10 + 0.5 + self.SLACK, log)


class Script(unittest.TestCase):
    def text(self):
        with open(PPBT, encoding="utf-8") as fh:
            return fh.read()

    def test_busybox_syntax(self):
        pinned_busybox()
        if not docker_ready():
            self.skipTest("needs Docker")
        proc = subprocess.run(["docker", "run", "--rm", "--pull=never", "--network", "none", "-v", f"{BUSYBOX}:/busybox:ro",
                               "-v", f"{PPBT}:/ppbt:ro", games_image(), "/busybox", "sh", "-n", "/ppbt"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_base_calls_and_nothing_before_the_first_frame(self):
        """ppbt is system/'s, on every root. PaperPlane calls it at two points only: boot.sh's services
        timer runs "ppbt boot" at the Wi-Fi step (after the first frame), when the image has Bluetooth and the
        person's last choice on GAMES was on; shutdown.sh runs "ppbt shutdown" beside Wi-Fi's stop, when the image has
        Bluetooth and ppbt ran this boot. Everything else in system/ knows Bluetooth only through ppwifi's skip while
        run/ppbt/needs_host exists."""
        text = self.text()
        boot = text[text.index("\n    boot)\n"):]
        boot = boot[:boot.index(";;")]
        self.assertIn('[ "$STATE" = off ] || exit 0', boot)
        self.assertIn('[ "$LINE" = 1 ] || exit 0', boot)
        self.assertIn("spawn __job boot", boot)
        own = {"lib/paperplane/ppbt", "etc/ppbt/dbus.conf"}
        calls = {}
        for base, _dirs, names in os.walk(os.path.join(ROOT, "system")):
            for name in names:
                rel = os.path.relpath(os.path.join(base, name), os.path.join(ROOT, "system"))
                if rel in own or name == ".DS_Store":
                    continue
                with open(os.path.join(base, name), "rb") as fh:
                    calls[rel] = [l.strip() for l in fh.read().splitlines() if b"ppbt" in l and not l.strip().startswith(b"#")]
        # The Bluetooth audio measurement (btaudiolog: ppbt's files only) is only on its kit's image (test_btaudio.py).
        self.assertEqual({k: v for k, v in calls.items() if v and k not in
                          ("lib/paperplane/ppwifi", "lib/paperplane/boot.sh", "lib/paperplane/shutdown.sh",
                           "lib/paperplane/boot-record.sh", "lib/paperplane/btaudiolog")}, {})
        # The record only reads ppbt's files; it runs nothing of ppbt.
        self.assertEqual(calls["lib/paperplane/boot-record.sh"],
                         [b"BT_RUN=${PPBT_RUN:-$PAPERPLANE_ROOT/run/ppbt}",
                          b"BT_AUDIO_RUN=${PPBT_AUDIO_RUN:-$PAPERPLANE_ROOT/run/ppbt-audio}",
                          b'bt_errors() { tail -c 8192 "$RUN_DIR/ppbt.err" | bt_names; }',
                          b"""if [ -r "$PAPERPLANE_ROOT/etc/ppbt/device.conf" ]; then""",
                          b"""[ -s "$RUN_DIR/ppbt.err" ] && section 'bluetooth errors (ppbt.err), last 8 KiB' bt_errors"""])
        self.assertEqual(calls["lib/paperplane/ppwifi"][-1], b'if [ -e "$PAPERPLANE_ROOT/run/ppbt/needs_host" ]; then')
        self.assertEqual(calls["lib/paperplane/boot.sh"], [b'[ -r "$PAPERPLANE_ROOT/etc/ppbt/device.conf" ] || return 0',
                                                         b'"$LIB/ppbt" boot </dev/null >/dev/null 2>>"$RUN_DIR/ppbt.err"'])
        self.assertIn(b'PPBT_SHUTDOWN_BUDGET=$b "$LIB/ppbt" shutdown </dev/null >/dev/null 2>>"$RUN_DIR/ppbt.err"',
                      calls["lib/paperplane/shutdown.sh"])
        with open(os.path.join(ROOT, "system", "lib", "paperplane", "boot.sh")) as fh:
            boot_sh = fh.read()
        timer = boot_sh[boot_sh.index("wifi_timer() {"):]
        timer = timer[:timer.index("\n}\n")]
        self.assertLess(timer.index("bt_after_first_frame"), timer.index("wifi_after_first_frame"))
        self.assertLess(timer.index("shutting_down"), timer.index("bt_after_first_frame"))

    def test_busybox_applets_are_linked_or_called_by_path(self):
        """Every command ppbt runs by name is a linked applet of the image's root (common.REQUIRED_APPLETS), a shell
        builtin, or called through $BUSYBOX (tar)."""
        text = self.text()
        linked = set(common.REQUIRED_APPLETS)
        for word in ("od", "tr", "setsid", "renice", "sync", "mkfifo", "rm", "mv", "mkdir", "chmod", "sleep", "kill"):
            self.assertIn(word, linked)
        self.assertIn("TAR=${PPBT_TAR:-$BUSYBOX tar}", text)


if __name__ == "__main__":
    unittest.main()
