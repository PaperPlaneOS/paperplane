#!/usr/bin/env python3
"""Tests of PaperPlane's network services: Tailscale (ppts), Syncthing (ppsync), what they share (netapps.sh, ppnet) and
their image files (image/netapps.py).

    python3 -I tests/behaviour/test_netapps.py

Pins and Staging: the chips' netapps pins (both chips the same programs), each program's bytes from its release tarball
in the download cache, the builder's checks and staging. Services: the scripts under the pinned BusyBox (its sh, wget
and the rest) in a privileged arm64 container, GAMES a FAT32 image mounted as the device mounts it, with the real
upstream programs and no network: switches, the conditions of a start (Wi-Fi, lease, the clock's attempt), a game's
hold, the first start's Syncthing configuration and web page login, its database on FAT32, a rescan and the wait for
unsent changes with a second Syncthing as the computer, the stops (frozen, stubborn), the hooks in pptime and ppwifi,
and Tailscale's start, preferences, files and stop. Skipped without Docker or the download cache's tarballs.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import locks  # noqa: E402  (tools/locks.py: a pins file with its lock)
sys.path.insert(0, ROOT)  # image/
from image import common  # noqa: E402
from image import netapps as netapps_lib  # noqa: E402

SYSTEM = os.path.join(ROOT, "system")
PINS = {chip: locks.read(ROOT, f"chips/{chip}/chip.json") for chip in ("h700", "rk3326")}
IMAGE_TAG = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "sdk.py"), "tag", "musl"],
                           capture_output=True, text=True, check=True).stdout.strip()


def have_docker():
    return shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


def tarball(pin):
    """The release tarball of a program's pin from the download cache, or None when the cache lacks it."""
    try:
        return common.pinned_file(ROOT, {"package": pin["package"], "file": pin["file"]})
    except common.BuildError:
        return None


def have_tarballs():
    return all(tarball(p) for p in PINS["h700"]["netapps"]["binaries"].values())


class Pins(unittest.TestCase):
    def test_both_chips_take_the_same_programs(self):
        self.assertEqual(PINS["h700"]["netapps"]["binaries"], PINS["rk3326"]["netapps"]["binaries"])

    def test_each_chip_has_tun_for_its_default_kernel_build(self):
        for chip, build in (("h700", "h1"), ("rk3326", "g7")):
            pins = netapps_lib.load_pins(PINS[chip], chip)
            self.assertEqual(list(pins["modules"][build]), ["kernel/drivers/net/tun.ko"], chip)
            self.assertIn(build, PINS[chip]["games"]["modules"], chip)

    def test_packages_pin_the_tarballs_the_chips_name(self):
        for name, pin in PINS["h700"]["netapps"]["binaries"].items():
            with open(os.path.join(ROOT, "packages", pin["package"], "package.json")) as fh:
                files = {f["path"]: f for f in json.load(fh)["files"]}
            self.assertIn(pin["file"], files, name)
            self.assertRegex(files[pin["file"]]["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(files[pin["file"]]["url"].startswith("https://"), name)

    def test_licences_are_recorded(self):
        with open(os.path.join(ROOT, "THIRD_PARTY.md")) as fh:
            text = fh.read()
        for word in ("Tailscale", "BSD-3-Clause", "Syncthing", "MPL-2.0", "syncthing-source-v2.1.7"):
            self.assertIn(word, text)

    def test_load_pins_refuses_what_it_should(self):
        good = PINS["h700"]
        bad = json.loads(json.dumps(good))
        del bad["netapps"]["binaries"]["syncthing"]
        with self.assertRaises(common.BuildError):
            netapps_lib.load_pins(bad, "t")
        bad = json.loads(json.dumps(good))
        bad["netapps"]["binaries"]["tailscale"]["installed_as"] = "/usr/bin/tailscale"
        with self.assertRaises(common.BuildError):
            netapps_lib.load_pins(bad, "t")
        bad = json.loads(json.dumps(good))
        bad["netapps"]["modules"]["h1"]["kernel/net/other.ko"] = "0" * 64
        with self.assertRaises(common.BuildError):
            netapps_lib.load_pins(bad, "t")


@unittest.skipUnless(have_tarballs(), "needs the download cache's Tailscale and Syncthing tarballs")
class Staging(unittest.TestCase):
    KERNELS = {"h1": {"page_size": 4096, "report": {"banner": "Linux version 7.2.0-pp1-h1 (b@h) #1 SMP"}}}

    def test_programs_are_the_pinned_static_members(self):
        pins = netapps_lib.load_pins(PINS["h700"], "h700")
        got = netapps_lib.read_binaries(pins, self.KERNELS, ROOT)
        self.assertEqual(sorted(got), ["syncthing", "tailscale", "tailscaled"])
        for name, item in got.items():
            self.assertEqual(hashlib.sha256(item["data"]).hexdigest(), pins["binaries"][name]["sha256"])
            self.assertTrue(item["report"]["static"], name)

    def test_a_changed_pin_is_refused(self):
        pins = netapps_lib.load_pins(PINS["h700"], "h700")
        pins["binaries"]["syncthing"] = dict(pins["binaries"]["syncthing"], sha256="0" * 64)
        with self.assertRaises(common.BuildError):
            netapps_lib.read_binaries(pins, self.KERNELS, ROOT)

    def test_stage_writes_the_programs_and_refuses_a_path_already_there(self):
        pins = netapps_lib.load_pins(PINS["h700"], "h700")
        got = netapps_lib.read_binaries(pins, self.KERNELS, ROOT)
        with tempfile.TemporaryDirectory() as stage:
            report = netapps_lib.stage_netapps(stage, got, {"7.2.0-pp1-h1": {"sets": {"netapps": {"load": ["tun"]}}}})
            for path in ("usr/sbin/tailscaled", "usr/sbin/tailscale", "usr/sbin/syncthing"):
                st = os.stat(os.path.join(stage, path))
                self.assertEqual(st.st_mode & 0o777, 0o755, path)
            self.assertEqual(report["modules"], {"7.2.0-pp1-h1": {"load": ["tun"]}})
            with self.assertRaises(common.BuildError):
                netapps_lib.stage_netapps(stage, got, {})

    def test_the_sourced_library_is_not_executable_on_the_root(self):
        self.assertEqual(common.overlay_mode("lib/paperplane/netapps.sh"), 0o644)
        self.assertEqual(common.overlay_mode("lib/paperplane/ppnet"), 0o755)
        self.assertEqual(common.overlay_mode("etc/ppsync/config.xml"), 0o644)


SH = "#!/t/bb/sh\n"

# One run of the services, one "@@ key ..." line per result. GAMES is a FAT32 image at /r/mnt/games (the root of the
# scripts is /r); Wi-Fi's files are stand-ins; the programs are the real ones, with no network.
SETUP = r"""
set -u
B=/t/bb; L=/t/lib
export PAPERPLANE_ROOT=/r PAPERPLANE_LIB=$L PAPERPLANE_PATH=$B PPNET_PIDPROC=/proc PPTS_TUN=/dev/net/tun \
    PPTS_DAEMON=/p/tailscaled PPTS_CLI=/p/tailscale PPTS_MODPROBE=$B/true PPTS_T_KEY=3 PPTS_T_LOGIN=20 \
    PPSYNC_BIN=/p/syncthing PPSYNC_ETC=/t/etc/ppsync PAPERPLANE_BUSYBOX=$B/busybox PAPERPLANE_DEVICE_FACTS=/t/facts \
    PPNET_SYS=/sys
G=/r/mnt/games
mkdir -p /r/proc /r/run/paperplane /r/run/ppwifi $G /r/dev
truncate -s 384M /tmp/fat.img && mkfs.vfat -F 32 -n GAMES /tmp/fat.img >/dev/null &&
    mount -o loop,rw,noatime,utf8,iocharset=ascii /tmp/fat.img $G || { echo "@@ fatal mount"; exit 1; }
echo "/dev/mmcblk0p3 /mnt/games vfat rw,noatime 0 0" >/r/proc/mounts
echo "console=ttyS0" >/r/proc/cmdline
say() { echo "@@ $*"; }
st() { "$L/$1" status | $B/tr '\n' ' '; }
ms() { local s; read -r s _ </proc/uptime; echo $(( ${s%.*} * 1000 + 10#${s#*.} * 10 )); }
# Processes named $1, the computer's Syncthing (PC) left out. Zombies do not count: a killed Syncthing is an orphan
# that the container's PID 1 reaps only at its next wait, and ppsync rightly treats state Z as gone.
PC=
procs() { local n=0 p c; for p in /proc/[0-9]*; do [ "${p#/proc/}" = "$PC" ] && continue; read -r c <"$p/comm" 2>/dev/null; [ "$c" = "$1" ] || continue; [ "$(pstate "${p#/proc/}" 2>/dev/null)" = Z ] || n=$((n+1)); done; echo $n; }
pstate() { local l; read -r l <"/proc/$1/stat"; set -- ${l##*) }; echo "$1"; }
net_on() { echo on >/r/run/ppwifi/state; echo "ip=192.0.2.20/24" >/r/run/ppwifi/lease; }
# The loopback interface's state.
lo() { local f; read -r f </sys/class/net/lo/flags; [ $(( f & 1 )) = 1 ] && echo up || echo down; }
# Open files on GAMES, in every process.
openg() { local n=0 f; for f in /proc/[0-9]*/fd/*; do case $(readlink "$f" 2>/dev/null) in $G/*) n=$((n+1)) ;; esac; done; echo $n; }
# The device's network: the loopback interface never brought up (nothing on the boot path does) and Wi-Fi's default
# route, here through a dummy interface: a connection to 127.0.0.1 then leaves by that route and is never answered.
ip addr flush dev lo; ip link set lo down
{ ip link add wl0 type dummy && ip addr add 198.51.100.20/24 dev wl0 && ip link set wl0 up &&
    ip route add default via 198.51.100.1; } || { echo "@@ fatal network"; exit 1; }
"""

SWITCHES = r"""
# ---- switches and the conditions of a start
say "default ts=[$(st ppts)] sync=[$(st ppsync)] net=[$("$L/ppnet" status | $B/tr '\n' ' ')]"
say "loopback-before $(lo)"
"$L/ppsync" on
say "on-no-wifi [$(st ppsync)] saved=$(cat $G/PaperPlane/sync/enabled) procs=$(procs syncthing)"
net_on
"$L/ppsync" follow
say "no-clock [$(st ppsync)] procs=$(procs syncthing)"
# ---- a game holds the start; its end releases it
sleep 600 & HP=$!
mkdir -p /r/run/ppnet; echo $HP >/r/run/ppnet/held
"$L/ppnet" follow clock
say "held [$(st ppsync)] net=[$("$L/ppnet" status | $B/tr '\n' ' ')] procs=$(procs syncthing) clock=$([ -e /r/run/ppnet/clock ] && echo 1 || echo 0)"
kill $HP; wait $HP 2>/dev/null; rm -f /r/run/ppnet/held
"$L/ppnet" release
say "released [$(st ppsync)] procs=$(procs syncthing) net=[$("$L/ppnet" status | $B/tr '\n' ' ')]"
say "first-start loopback=$(lo) $(grep ' start pid=' /r/run/paperplane/sync.log | head -n 1 | cut -d' ' -f3-)"
# ---- a dead frontend's hold holds nothing
"$L/ppsync" stop test
sleep 0.1 & DP=$!; wait $DP; echo $DP >/r/run/ppnet/held
"$L/ppsync" follow
say "dead-hold [$(st ppsync)]"
rm -f /r/run/ppnet/held
# ---- the first start's configuration, the web page, the database on FAT32
C=$G/PaperPlane/sync/config.xml
say "config name=$(grep -c 'name="paperplane-rg-sp"' $C) tls=$(grep -c '<gui enabled="true" tls="true"' $C) addr=$(grep -c '<address>0.0.0.0:8384</address>' $C) user=$(grep -c '<user>paperplane</user>' $C) hashed=$(grep -c '<password>\$2' $C) plain=$(grep -c '<password>paperplane' $C) left=$(grep -c '@[A-Z]*@' $C) keep=$(grep -c '<param key="keep" val="5">' $C) path=$(grep -c 'path="/mnt/games"' $C) global=$(grep -c '<globalAnnounceEnabled>false' $C) relays=$(grep -c '<relaysEnabled>false' $C) ur=$(grep -c '<urAccepted>-1' $C)"
say "ignore-lines [$(sed -n 's|^            <line>\(.*\)</line>$|\1|p' $C | grep -v '^//' | $B/tr '\n' '|')]"
say "keys cert=$([ -s $G/PaperPlane/sync/cert.pem ] && echo 1) key=$([ -s $G/PaperPlane/sync/key.pem ] && echo 1) default_hash=$(grep -cF "<password>$(cat $G/PaperPlane/sync/default-gui-hash)</password>" $C)"
say "ping $("$L/ppsync" rest /rest/system/ping | $B/tr -d ' \n')"
W="$B/wget -q -T 10 -O /dev/null --no-check-certificate --header Content-Type:application/json"
good=no; $W --post-data '{"username":"paperplane","password":"paperplane"}' https://127.0.0.1:8384/rest/noauth/auth/password && good=yes
bad=no; $W --post-data '{"username":"paperplane","password":"wrong"}' https://127.0.0.1:8384/rest/noauth/auth/password && bad=yes
plain=no; $B/wget -q -T 5 -O /dev/null http://127.0.0.1:8384/rest/system/ping 2>/dev/null && plain=yes
say "web good=$good bad=$bad noauth_rest=$($B/wget -q -T 5 -O /dev/null --no-check-certificate https://127.0.0.1:8384/rest/system/status 2>/dev/null && echo yes || echo no)"
ID=$("$L/ppsync" rest /rest/system/status | sed -n 's/.*"myID": "\([A-Z0-9-]*\)".*/\1/p')
say "dbfiles $(ls $G/PaperPlane/sync/db/index-v2 2>/dev/null | grep -c '\.db$')"
"""

COMPUTER = r"""
# ---- a computer: a second Syncthing on tmpfs, paired over loopback, sharing Saves. It dials every second, not every
# 60 s, so a forgotten or restarted device is asked again within seconds (the device's own settings are as shipped).
mkdir -p /tmp/pc/c /tmp/pc/d /tmp/pc/Saves $G/Saves
HOME=/tmp /p/syncthing generate --config=/tmp/pc/c --data=/tmp/pc/d --no-port-probing >/dev/null 2>&1
sed -i -e 's|<address>127.0.0.1:8384</address>|<address>127.0.0.1:8385</address>|' -e 's|<listenAddress>default</listenAddress>|<listenAddress>tcp://127.0.0.1:22001</listenAddress>|' \
    -e 's|<globalAnnounceEnabled>true|<globalAnnounceEnabled>false|' -e 's|<relaysEnabled>true|<relaysEnabled>false|' \
    -e 's|<reconnectionIntervalS>[0-9]*<|<reconnectionIntervalS>1<|' \
    -e 's|\(<device id="[A-Z0-9-][A-Z0-9-]*"\) name="[^"]*"|\1 name="MacBook"|' /tmp/pc/c/config.xml
STMONITORED=1 STGUIAPIKEY=pc HOME=/tmp /p/syncthing serve --config=/tmp/pc/c --data=/tmp/pc/d --no-browser --no-restart --no-upgrade >/tmp/pc.log 2>&1 &
PC=$!
PW="$B/wget -q -T 10 -O - --header X-API-Key:pc"
# The two linked: each side has started its connection to the other. Syncthing lists a connection as connected from
# the first messages, before it starts it, so a connection the other side refused (a device it did not know yet, or one
# it already had a connection to) is listed for a while, unstarted, before it closes.
started() { grep '"startedAt"' | grep -qv '"0001-'; }
linked() { "$L/ppsync" rest /rest/system/connections | started && $PW http://127.0.0.1:8385/rest/system/connections | started; }
i=0; while ! $PW http://127.0.0.1:8385/rest/system/ping >/dev/null 2>&1 && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
PCID=$($PW http://127.0.0.1:8385/rest/system/status | sed -n 's/.*"myID": "\([A-Z0-9-]*\)".*/\1/p')
"""

SERVICES = r"""
"$L/ppsync" rest /rest/config/devices "{\"deviceID\":\"$PCID\",\"name\":\"pc\",\"addresses\":[\"tcp://127.0.0.1:22001\"]}" >/dev/null
# No watcher, no timed rescan: what reaches the computer was sent by ppsync's own scans.
"$L/ppsync" rest /rest/config/folders "{\"id\":\"saves\",\"label\":\"Saves\",\"path\":\"/r/mnt/games/Saves\",\"fsWatcherEnabled\":false,\"rescanIntervalS\":3600,\"devices\":[{\"deviceID\":\"$PCID\"}]}" >/dev/null
$PW --header Content-Type:application/json --post-data "{\"deviceID\":\"$ID\",\"name\":\"sp\",\"addresses\":[\"tcp://127.0.0.1:22000\"]}" http://127.0.0.1:8385/rest/config/devices >/dev/null
$PW --header Content-Type:application/json --post-data "{\"id\":\"saves\",\"label\":\"Saves\",\"path\":\"/tmp/pc/Saves\",\"devices\":[{\"deviceID\":\"$ID\"}]}" http://127.0.0.1:8385/rest/config/folders >/dev/null
i=0; while ! linked && [ $i -lt 150 ]; do sleep 0.2; i=$((i+1)); done
say "paired $("$L/ppsync" rest /rest/system/connections | grep -c '"connected": true')"
idle() { "$L/ppsync" rest '/rest/db/status?folder=saves' | grep -q '"state": "idle"' &&
         $PW 'http://127.0.0.1:8385/rest/db/status?folder=saves' | grep -q '"state": "idle"'; }
i=0; while ! idle && [ $i -lt 300 ]; do sleep 0.2; i=$((i+1)); done
head -c 3000000 /dev/urandom >$G/Saves/game.srm
"$L/ppsync" drain 300  # its limit a hang guard: the drain ends once nothing is left to send
say "drain-sent pc_has=$(cmp -s $G/Saves/game.srm /tmp/pc/Saves/game.srm && echo yes || echo no) $(grep ' drain ' /r/run/paperplane/sync.log | tail -n 1 | cut -d' ' -f2-)"
"$L/ppsync" drain 100
say "drain-idle $(grep ' drain ' /r/run/paperplane/sync.log | tail -n 1 | cut -d' ' -f2-)"
echo 1 >$G/Saves/small.srm
"$L/ppsync" scan game_exit
i=0; while [ ! -e /tmp/pc/Saves/small.srm ] && [ $i -lt 600 ]; do sleep 0.1; i=$((i+1)); done
say "scan pc_has=$([ -e /tmp/pc/Saves/small.srm ] && echo yes || echo no)"
# ---- frozen: no drain wait, and a stop still ends it at once
SP=$(cat /r/run/ppsync/pid)
echo $$ >/r/run/ppnet/held; kill -STOP -$SP
head -c 1000000 /dev/urandom >$G/Saves/frozen.srm
t0=$(ms); "$L/ppnet" stop suspend; t1=$(ms)
say "frozen-stop ms=$((t1 - t0)) procs=$(procs syncthing) [$(st ppsync)] clock=$([ -e /r/run/ppnet/clock ] && echo 1 || echo 0) $(grep ' stop ' /r/run/paperplane/sync.log | tail -n 1 | cut -d' ' -f2-)"
rm -f /r/run/ppnet/held
# ---- a restart keeps the identity and the configuration
"$L/ppnet" follow clock
ID2=$("$L/ppsync" rest /rest/system/status | sed -n 's/.*"myID": "\([A-Z0-9-]*\)".*/\1/p')
say "restart same_id=$([ -n "$ID" ] && [ "$ID" = "$ID2" ] && echo yes || echo no) configs_made=$(grep -c 'config made' /r/run/paperplane/sync.log)"
# ---- the hooks: a sleep (ppwifi suspend) waits for unsent changes, then stops it; no start while asleep. The wait is
# for connected devices only, so the computer, which reconnects in its own time after the restart, is connected first;
# the wait's limit is a hang guard here, not the device's 5 s, so a slow host cannot cut the sending short.
i=0; while ! linked && [ $i -lt 150 ]; do sleep 0.2; i=$((i+1)); done
echo 2 >$G/Saves/sleep.srm
PPNET_DRAIN_TENTHS=300 PPWIFI_DEVICE_CONF=/t/wifi.conf PPWIFI_BIN=/t/wbin "$L/ppwifi" suspend
"$L/ppnet" follow clock
say "suspend procs=$(procs syncthing) pc_has=$([ -e /tmp/pc/Saves/sleep.srm ] && echo yes || echo no) $(grep ' stop ' /r/run/paperplane/sync.log | tail -n 1 | cut -d' ' -f2-)"
PPWIFI_DEVICE_CONF=/t/wifi.conf PPWIFI_BIN=/t/wbin "$L/ppwifi" resume
"$L/ppnet" follow clock
# ---- ppwifi's off stops it and drops the clock; pptime's attempt starts it again
( PPWIFI_SOURCE_ONLY=1; . "$L/ppwifi"; stop_netapps wifi_off )
say "wifi-off procs=$(procs syncthing) clock=$([ -e /r/run/ppnet/clock ] && echo 1 || echo 0) $(grep ' stop ' /r/run/paperplane/sync.log | tail -n 1 | cut -d' ' -f2-)"
PPTIME_SNTP=/t/no-sntp PPTIME_RETRY_S=0 "$L/pptime" __job lease
say "pptime procs=$(procs syncthing) clock=$([ -e /r/run/ppnet/clock ] && echo 1 || echo 0)"
# ---- the screens' file and changes: offers from the computer, one accepted (a label FAT32 refuses in part), one with a
# space in its ID declined; a usual folder made, paused and run again; the computer forgotten, then paired again when it
# asks
i=0; while ! linked && [ $i -lt 150 ]; do sleep 0.2; i=$((i+1)); done
PP() { $PW --header Content-Type:application/json --post-data "$2" http://127.0.0.1:8385$1 >/dev/null; }
scr() { "$L/ppsync" screen; $B/tr '\t' '|' </r/run/ppsync/screen; }
mkdir -p /tmp/pc/Roms /tmp/pc/Other; echo rom >/tmp/pc/Roms/game.gba
PP /rest/config/folders "{\"id\":\"pc-roms\",\"label\":\"Roms \\\"GBA\\\" <x>/y\",\"path\":\"/tmp/pc/Roms\",\"devices\":[{\"deviceID\":\"$ID\"}]}"
PP /rest/config/folders "{\"id\":\"pc other\",\"label\":\"Other\",\"path\":\"/tmp/pc/Other\",\"devices\":[{\"deviceID\":\"$ID\"}]}"
i=0; while [ "$("$L/ppsync" rest /rest/cluster/pending/folders | grep -c '"offeredBy"')" -lt 2 ] && [ $i -lt 100 ]; do sleep 0.2; i=$((i+1)); done
S=$(scr)
say "screen me=$(echo "$S" | grep -c "^me=$ID\$") name=$(echo "$S" | sed -n 's/^name=//p') user=$(echo "$S" | sed -n 's/^user=//p') default_password=$(echo "$S" | sed -n 's/^default_password=//p') status=$(echo "$S" | sed -n 's/^status=//p') device=[$(echo "$S" | grep "^device|$PCID|" | cut -d'|' -f3-)] folder=[$(echo "$S" | grep '^folder|saves|' | cut -d'|' -f3-)] offers=$(echo "$S" | grep -c "^offer|.*|$PCID|") roms=[$(echo "$S" | grep '^offer|pc-roms|' | cut -d'|' -f4-)] pid=$(echo "$S" | grep -c "^pid=$(cat /r/run/ppsync/pid)\$")"
"$L/ppsync" act accept pc-roms "$PCID"; ra=$?
"$L/ppsync" act decline "pc other" "$PCID"; rd=$?
F=$("$L/ppsync" rest /rest/config/folders/pc-roms)
i=0; while [ ! -e "$G/Roms _GBA_ _x__y/game.gba" ] && [ $i -lt 100 ]; do sleep 0.2; i=$((i+1)); done
say "accept rc=$ra path=[$(echo "$F" | sed -n 's|^  "path": "\(.*\)",|\1|p')] keep=$(echo "$F" | grep -c '"keep": "5"') shared=$(echo "$F" | grep -c "\"deviceID\": \"$PCID\"") ignores=$("$L/ppsync" rest '/rest/db/ignores?folder=pc-roms' | grep -c '^    "PSP/SYSTEM"') got=$([ -e "$G/Roms _GBA_ _x__y/game.gba" ] && echo yes || echo no)"
# a copy in progress (fileops' temporary names, a file and a folder) stays on the device; the finished file is sent
A="$G/Roms _GBA_ _x__y"
mkdir -p "$A/.pp-tmp-0000abcd"; echo part >"$A/.pp-tmp-0000abcd/part.gba"; echo part >"$A/.pp-tmp-1111abcd"; echo done >"$A/done.gba"
"$L/ppsync" scan
IX=$("$L/ppsync" rest '/rest/db/browse?folder=pc-roms')
i=0; while [ ! -e /tmp/pc/Roms/done.gba ] && [ $i -lt 100 ]; do sleep 0.2; i=$((i+1)); done
say "copying indexed=$(echo "$IX" | grep -c 'done\.gba') indexed_tmp=$(echo "$IX" | grep -c '\.pp-tmp-') done=$([ -e /tmp/pc/Roms/done.gba ] && echo yes || echo no) tmp_file=$([ -e /tmp/pc/Roms/.pp-tmp-1111abcd ] && echo yes || echo no) tmp_dir=$([ -e /tmp/pc/Roms/.pp-tmp-0000abcd ] && echo yes || echo no)"
rm -rf "$A/.pp-tmp-0000abcd" "$A/.pp-tmp-1111abcd"
S=$(scr)
say "decline rc=$rd offers=$(echo "$S" | grep -c '^offer|') roms=[$(echo "$S" | grep '^folder|pc-roms|' | cut -d'|' -f3-)]"
"$L/ppsync" act usual States; ru=$?
"$L/ppsync" act usual Nope; rn=$?
i=0; while ! $PW http://127.0.0.1:8385/rest/cluster/pending/folders | grep -q paperplane-states && [ $i -lt 100 ]; do sleep 0.2; i=$((i+1)); done
say "usual rc=$ru other_rc=$rn folder=[$(scr | grep '^folder|paperplane-states|' | cut -d'|' -f3-)] pc_offered=$($PW http://127.0.0.1:8385/rest/cluster/pending/folders | grep -c '"paperplane-states"')"
"$L/ppsync" act folder-off paperplane-states; r1=$?
p1=$("$L/ppsync" rest /rest/config/folders/paperplane-states | sed -n 's/^  "paused": \(.*\),/\1/p')
"$L/ppsync" act folder-on paperplane-states; r2=$?
p2=$("$L/ppsync" rest /rest/config/folders/paperplane-states | sed -n 's/^  "paused": \(.*\),/\1/p')
say "pause off_rc=$r1 paused=$p1 on_rc=$r2 paused=$p2"
"$L/ppsync" act forget "$PCID"; rf=$?
i=0; while ! "$L/ppsync" rest /rest/cluster/pending/devices | grep -q "$PCID" && [ $i -lt 150 ]; do sleep 0.2; i=$((i+1)); done
S=$(scr)
say "forget rc=$rf status=$(echo "$S" | sed -n 's/^status=//p') devices=$(echo "$S" | grep -c '^device|') asking=[$(echo "$S" | grep "^asking|$PCID|" | cut -d'|' -f3-)]"
"$L/ppsync" act pair "$PCID"; rp=$?
i=0; while ! linked && [ $i -lt 150 ]; do sleep 0.2; i=$((i+1)); done
S=$(scr)
say "pair rc=$rp device=[$(echo "$S" | grep "^device|$PCID|" | cut -d'|' -f3-)] asking=$(echo "$S" | grep -c '^asking|') saves_shared=$("$L/ppsync" rest /rest/config/folders/saves | grep -c "\"deviceID\": \"$PCID\"") log=$(grep -c ' change ' /r/run/paperplane/sync.log)"
# ---- the web page's password changed (another hash in the configuration, as the web page writes it): the screens'
# file no longer says it is the default
"$L/ppsync" stop test
HOME=/tmp /p/syncthing generate --config=/tmp/pw --data=/tmp/pw --gui-password=other --no-port-probing >/dev/null 2>&1
NEWPW=$(sed -n 's|^        <password>\(.*\)</password>$|\1|p' /tmp/pw/config.xml)
sed -i "s|^        <password>.*</password>$|        <password>$NEWPW</password>|" $C
"$L/ppsync" follow
i=0; while ! linked && [ $i -lt 150 ]; do sleep 0.2; i=$((i+1)); done
S=$(scr)
say "password-changed hashed=$(grep -c '^        <password>\$2' $C) user=$(echo "$S" | sed -n 's/^user=//p') default_lines=$(echo "$S" | grep -c '^default_password=')"
# ---- a power-off with a device connected and nothing to send: no wait, and quick
"$L/ppsync" drain 100
t0=$(ms); PPNET_DRAIN_TENTHS=50 "$L/ppnet" stop shutdown; t1=$(ms)
say "poweroff-connected total=$((t1 - t0)) procs=$(procs syncthing) $(grep ' drain ' /r/run/paperplane/sync.log | tail -n 1 | cut -d' ' -f2-)"
: >/r/run/ppnet/clock
"$L/ppsync" off
say "off procs=$(procs syncthing) saved=$(cat $G/PaperPlane/sync/enabled) [$(st ppsync)]"
kill $PC 2>/dev/null
# ---- a start overtaken while it waits for the REST API (a stop, then a newer start) leaves the newer one alone; a
# service that lost its pid file is still stopped with Wi-Fi. The stand-in takes connections and never answers.
mkdir -p /t3; printf '#!/t/bb/sh\nsleep 600 | /t/bb/nc -l -p 8384 >/dev/null\n' >/t3/syncthing; chmod 755 /t3/syncthing
PPSYNC_BIN=/t3/syncthing PPSYNC_T_START=60 "$L/ppsync" on & A=$!
i=0; while [ ! -s /r/run/ppsync/pid ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
X=$(cat /r/run/ppsync/pid)
sleep 0.5
setsid /t3/syncthing </dev/null >/dev/null 2>&1 & Y=$!
echo $Y >/r/run/ppsync/pid
kill -KILL -$X
wait $A
say "overtaken rc=$? newer=$([ "$(cat /r/run/ppsync/pid 2>/dev/null)" = $Y ] && [ -e /proc/$Y ] && echo kept || echo lost) failed=$(grep -c 'start failed' /r/run/paperplane/sync.log) [$(st ppsync)]"
rm -f /r/run/ppsync/pid
( PPWIFI_SOURCE_ONLY=1; . "$L/ppwifi"; stop_netapps wifi_off )
say "lost-pid-file procs=$(procs syncthing) $(grep ' swept=' /r/run/paperplane/netapps.log | tail -n 1 | cut -d' ' -f2-)"
"$L/ppsync" off
: >/r/run/ppnet/clock
# ---- a service that ignores TERM is killed after its limit
mkdir -p /t2; printf '#!/t/bb/sh\ntrap "" TERM\n: >/t2/up\nwhile :; do sleep 1; done\n' >/t2/syncthing; chmod 755 /t2/syncthing
PPSYNC_BIN=/t2/syncthing PPSYNC_T_START=3 "$L/ppsync" on
i=0; while [ ! -e /t2/up ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done
t0=$(ms); "$L/ppsync" stop test; t1=$(ms)
say "stubborn ms=$((t1 - t0)) procs=$(procs syncthing) $(grep ' stop ' /r/run/paperplane/sync.log | tail -n 1 | cut -d' ' -f2-)"
"$L/ppsync" off
# ---- Tailscale: start after the clock, preferences, files, a held game, the auth key, stop
"$L/ppts" on
i=0; while [ ! -S /r/run/ppts/tailscaled.sock ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
i=0; while ! grep -q 'backend=NeedsLogin' /r/run/ppts/summary 2>/dev/null && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done
T="/p/tailscale --socket=/r/run/ppts/tailscaled.sock"
say "ts-on [$(st ppts)] procs=$(procs tailscaled)"
say "ts-prefs $($T get 2>/dev/null | grep -E '^(hostname|accept-dns|accept-routes|ssh|auto-update|webclient) ' | tr -s ' ' | tr '\n' ',')"
say "ts-files state=$([ -e $G/PaperPlane/tailscale/tailscaled.state ] && echo 1) var=$([ -d /r/run/ppts/var ] && echo 1) logs=$(ls /r/run/ppts/logs 2>/dev/null | wc -l) tun=$(ip link show tailscale0 >/dev/null 2>&1 && echo 1 || echo 0)"
TP=$(cat /r/run/ppts/pid)
echo $$ >/r/run/ppnet/held; kill -STOP -$TP
# A running process stops when it next handles the signal, not at once.
i=0; while [ "$(pstate $TP)" != T ] && [ $i -lt 50 ]; do sleep 0.02; i=$((i+1)); done
say "ts-frozen state=$(pstate $TP)"
rm -f /r/run/ppnet/held; kill -CONT -$TP
say "ts-continued state=$(pstate $TP)"
t0=$(ms); "$L/ppts" stop test; t1=$(ms)
say "ts-stop ms=$((t1 - t0)) procs=$(procs tailscaled) tun=$(ip link show tailscale0 >/dev/null 2>&1 && echo 1 || echo 0) [$(st ppts)]"
echo tskey-auth-test >$G/PaperPlane/tailscale/authkey
"$L/ppts" follow
i=0; while ! grep -q ' authkey ' /r/run/paperplane/tailscale.log && [ $i -lt 150 ]; do sleep 0.1; i=$((i+1)); done
say "ts-authkey kept=$([ -s $G/PaperPlane/tailscale/authkey ] && echo 1 || echo 0) $(grep ' authkey ' /r/run/paperplane/tailscale.log | tail -n 1 | cut -d' ' -f2-)"
"$L/ppnet" stop shutdown
say "ts-shutdown procs=$(procs tailscaled)"
# ---- a power-off with both services on and no device connected: quick, and GAMES unmounts with nothing open on it
: >/r/run/ppnet/clock
"$L/ppsync" on; "$L/ppts" on
i=0; while [ ! -S /r/run/ppts/tailscaled.sock ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
running="$(procs syncthing)+$(procs tailscaled)"
t0=$(ms); PPNET_DRAIN_TENTHS=50 "$L/ppnet" stop shutdown; t1=$(ms)
say "poweroff total=$((t1 - t0)) running=$running sync=$(procs syncthing) ts=$(procs tailscaled) open=$(openg) umount=$(umount $G 2>/dev/null && echo ok || echo busy) $(grep ' drain ' /r/run/paperplane/sync.log | tail -n 1 | cut -d' ' -f2-)"
say "logs"
cat /r/run/paperplane/sync.log /r/run/paperplane/tailscale.log /r/run/paperplane/netapps.log 2>/dev/null
say "errs"
cat /r/run/paperplane/ppsync.err /r/run/paperplane/ppts.err /r/run/paperplane/ppnet.err 2>/dev/null | tail -n 20
"""


# Syncthing and a games card. A card is a folder bound over Saves, as the menu binds a games card's, with the card's key
# in run/paperplane; each is a copy of the synced Saves, marker included, with a file missing.
CARD_CHANGES = r"""
net_on; mkdir -p /r/run/ppnet; : >/r/run/ppnet/clock
C=$G/PaperPlane/sync/config.xml
card() {  # card KEY: that card's folder over Saves; card none: the system card's
    "$L/ppsync" stop card
    umount $G/Saves 2>/dev/null
    rm -f /r/run/paperplane/games_card_key
    echo "/dev/mmcblk0p3 /mnt/games vfat rw,noatime 0 0" >/r/proc/mounts
    [ "$1" = none ] && return
    mount -o bind /cards/$1 $G/Saves
    echo "/dev/mmcblk1p1 /run/paperplane-gamescard exfat rw 0 0" >>/r/proc/mounts
    echo "/dev/mmcblk1p1 /mnt/games/Saves exfat rw 0 0" >>/r/proc/mounts
    echo "$1" >/r/run/paperplane/games_card_key
}
folder() { "$L/ppsync" rest "/rest/config/folders/$1" | sed -n 's/^  "paused": \(.*\),/paused=\1/p; s/^  "markerName": "\(.*\)",/marker=\1/p' | $B/tr '\n' ' '; }
pc() { ls /tmp/pc/Saves | $B/tr '\n' ' '; }
until_pc() { i=0; while [ ! -e "/tmp/pc/Saves/$1" ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done; }
# This device's index of Saves holds every file the computer has.
until_synced() { i=0; while ! "$L/ppsync" rest '/rest/db/status?folder=saves' | $B/tr -d ' \n' | grep -q '"localFiles":[3-9].*"needTotalItems":0,.*"state":"idle"' && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done; }
until_linked() { i=0; while ! linked && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done; }
share() { "$L/ppsync" rest /rest/config/folders "{\"id\":\"$1\",\"label\":\"$1\",\"path\":\"$2\",\"fsWatcherEnabled\":false,\"rescanIntervalS\":3600,\"devices\":[{\"deviceID\":\"$PCID\"}]}" >/dev/null; }
"$L/ppsync" on
ID=$("$L/ppsync" rest /rest/system/status | sed -n 's/.*"myID": "\([A-Z0-9-]*\)".*/\1/p')
"""

CARD_CASES = r"""
"$L/ppsync" rest /rest/config/devices "{\"deviceID\":\"$PCID\",\"name\":\"pc\",\"addresses\":[\"tcp://127.0.0.1:22001\"]}" >/dev/null
$PW --header Content-Type:application/json --post-data "{\"deviceID\":\"$ID\",\"name\":\"sp\",\"addresses\":[\"tcp://127.0.0.1:22000\"]}" http://127.0.0.1:8385/rest/config/devices >/dev/null
echo a >$G/Saves/a.srm; echo b >$G/Saves/b.srm; mkdir -p $G/Music; echo m >$G/Music/m.txt
share saves $G/Saves
share music $G/Music
$PW --header Content-Type:application/json --post-data "{\"id\":\"saves\",\"label\":\"Saves\",\"path\":\"/tmp/pc/Saves\",\"devices\":[{\"deviceID\":\"$ID\"}]}" http://127.0.0.1:8385/rest/config/folders >/dev/null
until_linked; "$L/ppsync" scan; until_pc a.srm; until_pc b.srm
say "synced pc=[$(pc)]"
"$L/ppsync" stop test
mkdir -p /cards/1234ABCD /cards/00000001
cp -r $G/Saves/. /cards/1234ABCD/; cp -r $G/Saves/. /cards/00000001/
rm /cards/1234ABCD/b.srm /cards/00000001/*.srm
# ---- the games card, its copy of the marker there and a file missing
card 1234ABCD
"$L/ppsync" follow
until_linked; "$L/ppsync" scan
say "other-card marker_copied=$([ -d $G/Saves/.stfolder ] && echo 1) saves=[$(folder saves)] music=[$(folder music)] pc=[$(pc)] log=[$(grep -c 'folders held=1 ' /r/run/paperplane/sync.log)]"
"$L/ppsync" act folder-on saves; say "switched-on rc=$? saves=[$(folder saves)]"
# the web page's own switch: unpaused, it still does not run
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; rest_send PATCH /rest/config/folders/saves '{"paused":false}' )
"$L/ppsync" scan
say "web-page saves=[$(folder saves)] pc=[$(pc)] error=[$("$L/ppsync" rest '/rest/db/status?folder=saves' | sed -n 's/^  "error": "\(.*\)",/\1/p')]"
# a folder made on this card
mkdir -p $G/Saves/New; echo n >$G/Saves/New/n.srm; share new $G/Saves/New
"$L/ppsync" scan
# ---- the system card again
card none
"$L/ppsync" follow
echo c >$G/Saves/c.srm; until_linked; "$L/ppsync" scan; until_pc c.srm
say "back saves=[$(folder saves)] new=[$(folder new)] pc=[$(pc)]"
# ---- a third card
card 00000001
"$L/ppsync" follow; until_linked; "$L/ppsync" scan
say "third saves=[$(folder saves)] new=[$(folder new)] pc=[$(pc)]"
# ---- a held folder removed and made again there: this card's from now on
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; rest_send DELETE /rest/config/folders/saves )
share saves $G/Saves; until_synced
card 00000001; "$L/ppsync" follow
say "made-again saves=[$(folder saves)] pc=[$(pc)]"
card none; "$L/ppsync" follow
say "made-again-system saves=[$(folder saves)] pc=[$(pc)]"
# ---- a card in place whose key is not known
card 1234ABCD; rm /r/run/paperplane/games_card_key
"$L/ppsync" follow
say "unknown saves=[$(folder saves)] new=[$(folder new)] music=[$(folder music)]"
# ---- what the guard is for: the same start without it
card 1234ABCD
sed -i -e 's|<paused>true</paused>|<paused>false</paused>|' -e 's|<markerName>.*</markerName>|<markerName>.stfolder</markerName>|' $C
printf 'last\t1234ABCD\nfolder\t1234ABCD\tsaves\nfolder\t1234ABCD\tnew\n' >$G/PaperPlane/sync/cards
"$L/ppsync" follow; until_linked; "$L/ppsync" scan
i=0; while [ -e /tmp/pc/Saves/c.srm ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
say "without-the-guard pc=[$(pc)]"
"$L/ppsync" stop test; kill $PC
# ---- which paths change with the card
{ echo '<configuration version="52">'; n=0
  while IFS= read -r p; do n=$((n+1)); printf '    <folder id="f%s" label="x" path="%s" type="sendreceive">\n        <paused>false</paused>\n        <markerName>.stfolder</markerName>\n    </folder>\n' "$n" "$p"; done <<'P'
/r/mnt/games/Saves
/r/mnt/games/Saves/
/r/mnt/games//saves/GBA
/r/mnt/games/./Roms/ports
/r/mnt/games
/r/mnt/games/
/r/mnt
/
/r/run/paperplane-gamescard/States
/r/mnt/games/PaperPlane/../Bios
Saves
/r/mnt/games/Music
/r/mnt/games/Savestates
/r/mnt/games/Update/Saves
/r/mnt/other
P
  printf '    <defaults>\n        <folder id="" label="" path="/r/mnt/games">\n            <paused>false</paused>\n            <markerName>.stfolder</markerName>\n        </folder>\n    </defaults>\n</configuration>\n'
} >$C
rm -f $G/PaperPlane/sync/cards
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; guard_folders; echo "@@ paths rc=$? held=$HELD_FOLDERS ids=[$(sed -n 's/^held.*\t//p' $CARDS | $B/tr '\n' ' ')] left=$(grep -c '<paused>false' $C)" )
cp $C /tmp/once
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; guard_folders )
say "twice $(cmp -s $C /tmp/once && echo same || echo changed)"
# ---- the ports' folder was PORTS: its patterns from then, in the configuration and in a folder
printf 'PORTS/.config\nPORTS/.cache\nPORTS/kept\n' >$G/Saves/.stignore
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; printf '                <line>PORTS/.config</line>\n' >>$C; ports_ignores; ports_ignores )
say "ports-ignores [$($B/tr '\n' '|' <$G/Saves/.stignore)] conf=[$(tail -n 1 $C)]"
rm -f $G/Saves/.stignore; cp /tmp/once $C
# ---- the Amiga's Kickstart copies: a card whose folders were shared before their pattern
printf 'PSP/SYSTEM\nmine' >$G/Saves/.stignore
{ printf '    <folder id="a" label="a" path="%s" type="sendreceive">\n' "$G/Saves" "$G/Roms"
  printf '    <defaults>\n        <ignores>\n            <line>PSP/SYSTEM</line>\n        </ignores>\n    </defaults>\n'; } >$C
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; kickstart_ignores; kickstart_ignores )
say "kickstarts [$($B/tr '\n' '|' <$G/Saves/.stignore)] roms=$([ -e $G/Roms/.stignore ] && echo yes || echo no) conf=[$(sed -n 's|^ *<line>\(.*\)</line>|\1|p' $C | $B/tr '\n' ' ')]"
rm -f $G/Saves/.stignore; cp /tmp/once $C
# ---- shared folders that are one system's: their paths follow the menu's rename, and back with a card that has the old name
{ for p in Saves/PS States/PS/ Saves/GBA Roms/MD/Hacks Roms/WS Saves/PS2 Saves; do printf '    <folder id="PS" label="PS" path="%s" type="sendreceive">\n' "$G/$p"; done; printf '        <folder id="" path="%s">\n' "$G/Saves/PS"; } >$C
paths() { sed -n 's|.* path="'"$G"'/\([^"]*\)".*|\1|p' $C | $B/tr '\n' ' '; }
mkdir -p $G/Saves/PS $G/Roms/WS $G/Roms/wonderswan
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; moved_paths ); say "names-before $(paths)"
mkdir -p $G/Saves/psx $G/States/psx $G/Roms/megadrive; rmdir $G/Saves/PS
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; moved_paths ); say "names-after $(paths)"
mkdir -p $G/Saves/PS; rmdir $G/Saves/psx
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; moved_paths ); say "names-back $(paths)"
rm -rf $G/Saves/PS $G/States/psx $G/Roms/megadrive $G/Roms/WS $G/Roms/wonderswan; cp /tmp/once $C
card none
( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; guard_folders; echo "@@ paths-back held=$HELD_FOLDERS paused=$(grep -c '<paused>true' $C) hold=$(grep -c "$HOLD_MARKER" $C)" )
# ---- Bios is the card's only while its files are in use: a folder in it, and one with all of them
{ echo '<configuration version="52">'
  for n in saves:/Saves bios:/Bios all:; do printf '    <folder id="%s" label="x" path="%s" type="sendreceive">\n        <paused>false</paused>\n        <markerName>.stfolder</markerName>\n    </folder>\n' "${n%%:*}" "/r/mnt/games${n#*:}"; done
  echo '</configuration>'; } >$C
held() { ( PPSYNC_SOURCE_ONLY=1; . "$L/ppsync"; guard_folders; echo "$1=[$(sed -n 's/^held.*\t//p' $CARDS | $B/tr '\n' ' ')]" ) | $B/tr '\n' ' '; }
own_bios() { echo "/dev/mmcblk1p1 /mnt/games/Bios exfat rw 0 0" >>/r/proc/mounts; }
rm -f $G/PaperPlane/sync/cards
say "bios-system $(held none; card 1234ABCD; held card; own_bios; held own; card none; held back)"
card 1234ABCD
printf 'last\t1234ABCD\tsystem\n' >$G/PaperPlane/sync/cards
say "bios-card $(held made; own_bios; held own; card 1234ABCD; held back; card none; held none)"
card 1234ABCD
printf 'last\t1234ABCD\nfolder\t1234ABCD\tall\nfolder\t1234ABCD\tsaves\nfolder\t1234ABCD\tbios\n' >$G/PaperPlane/sync/cards
own_bios
say "bios-before $(held first; card 1234ABCD; held after)"
cp /tmp/once $C
# ---- a configuration cut short: nothing starts
head -c 700 /tmp/once >$C
"$L/ppsync" follow
say "cut-short procs=$(procs syncthing) [$(st ppsync)] size=$(wc -c <$C)"
say "errs"
cat /r/run/paperplane/ppsync.err | tail -n 20
"""


class InContainer(unittest.TestCase):
    script = ""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pp-netapps-test-")
        t = os.path.join(cls.tmp, "t")
        bb = os.path.join(t, "bb")
        lib = os.path.join(t, "lib")
        programs = os.path.join(cls.tmp, "p")
        for d in (bb, lib, programs):
            os.makedirs(d)
        pins = PINS["rk3326"]["busybox"]
        blob = common.extract_deb_member(common.busybox_deb(ROOT, pins), pins["deb_member"])
        assert hashlib.sha256(blob).hexdigest() == pins["binary_sha256"]
        with open(os.path.join(bb, "busybox"), "wb") as fh:
            fh.write(blob)
        os.chmod(os.path.join(bb, "busybox"), 0o755)
        for applet in common.read_applets(blob):
            if "/" not in applet and applet != "busybox":
                os.symlink("busybox", os.path.join(bb, applet))
        for n in os.listdir(os.path.join(SYSTEM, "lib", "paperplane")):
            with open(os.path.join(SYSTEM, "lib", "paperplane", n)) as fh:
                text = fh.read()
            if n == "common.sh":  # sync(2) would wait for every other container's writes too
                text += 'sync() { [ $# -gt 0 ] || set -- -f "$GAMES_MNT"; "$BUSYBOX" sync "$@"; }\n'
            with open(os.path.join(lib, n), "w") as fh:
                fh.write(text.replace("#!/bin/sh\n", SH, 1))
            os.chmod(os.path.join(lib, n), 0o755)
        shutil.copytree(os.path.join(SYSTEM, "etc", "ppsync"), os.path.join(t, "etc", "ppsync"))
        with open(os.path.join(t, "facts"), "w") as fh:
            fh.write("PP_DEVICE='rg-sp'\n")
        with open(os.path.join(t, "wifi.conf"), "w") as fh:
            fh.write("PPWIFI_IFACE=wlan0\nPPWIFI_MODULES=fake_wifi\nPPWIFI_SLEEP_HOOK=1\n")
        # Wi-Fi's programs as ppwifi looks for them (a sleep with Wi-Fi off runs neither).
        os.makedirs(os.path.join(t, "wbin"))
        for n in ("wpa_supplicant", "wpa_cli"):
            with open(os.path.join(t, "wbin", n), "w") as fh:
                fh.write(SH + "exit 0\n")
            os.chmod(os.path.join(t, "wbin", n), 0o755)
        kernels = {"h1": {"page_size": 4096, "report": {"banner": "Linux version 7.2.0 x"}}}
        got = netapps_lib.read_binaries(netapps_lib.load_pins(PINS["h700"], "h700"), kernels, ROOT)
        for name, item in got.items():
            with open(os.path.join(programs, name), "wb") as fh:
                fh.write(item["data"])
            os.chmod(os.path.join(programs, name), 0o755)
        with open(os.path.join(cls.tmp, "run.sh"), "w") as fh:
            fh.write(SH + cls.script)
        # /r, its /run as on the device, and GAMES' image in memory: on the VM's disk each fsync waits for the other
        # containers' writes.
        r = subprocess.run(
            ["docker", "run", "--rm", "--pull=never", "--platform", "linux/arm64", "--network", "none", "--privileged",
             "--tmpfs", "/r", "--tmpfs", "/tmp", "-v", f"{t}:/t", "-v", f"{programs}:/p:ro",
             "-v", f"{cls.tmp}/run.sh:/run.sh:ro", IMAGE_TAG, "/t/bb/sh", "/run.sh"],
            capture_output=True, text=True, timeout=600)
        cls.out = r.stdout + r.stderr
        cls.lines = {}
        for line in r.stdout.splitlines():
            if line.startswith("@@ "):
                key, _, rest = line[3:].partition(" ")
                cls.lines[key] = rest

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def line(self, key):
        self.assertIn(key, self.lines, self.out[-6000:])
        return self.lines[key]

    def kv(self, key):
        return dict(w.split("=", 1) for w in self.line(key).replace("[", " ").replace("]", " ").split() if "=" in w)


@unittest.skipUnless(have_docker() and have_tarballs(), "needs Docker and the download cache's tarballs")
class SyncthingOnAnotherCard(InContainer):
    """A folder of another card's files, marker and all, would be read as a folder whose missing files were deleted."""
    script = SETUP + CARD_CHANGES + COMPUTER + CARD_CASES
    HELD = "paused=true marker=.stfolder-on-another-card"
    RUNS = "paused=false marker=.stfolder"
    PC = "New a.srm b.srm c.srm"  # New: Syncthing makes a paused folder's own, empty, on the card that is there

    def test_a_folder_does_not_run_on_another_card_whatever_marker_is_there(self):
        self.assertIn("pc=[a.srm b.srm ]", self.line("synced"))
        line = self.line("other-card")
        self.assertIn("marker_copied=1 ", line)
        self.assertIn(f"saves=[{self.HELD} ]", line)
        self.assertIn(f"music=[{self.RUNS} ]", line)
        self.assertIn("pc=[a.srm b.srm ] log=[1]", line)

    def test_nor_when_it_is_switched_on_there(self):
        self.assertEqual(self.line("switched-on"), f"rc=1 saves=[{self.HELD} ]")
        line = self.line("web-page")
        self.assertIn("saves=[paused=false marker=.stfolder-on-another-card ] pc=[a.srm b.srm ]", line)
        self.assertIn("marker missing", line)

    def test_it_runs_again_with_its_card_and_a_new_one_waits_for_its_own(self):
        self.assertEqual(self.line("back"), f"saves=[{self.RUNS} ] new=[{self.HELD} ] pc=[{self.PC} ]")
        self.assertEqual(self.line("third"), f"saves=[{self.HELD} ] new=[{self.HELD} ] pc=[{self.PC} ]")

    def test_one_made_again_belongs_to_the_card_it_was_made_on(self):
        self.assertEqual(self.line("made-again"), f"saves=[{self.RUNS} ] pc=[{self.PC} ]")
        self.assertEqual(self.line("made-again-system"), f"saves=[{self.HELD} ] pc=[{self.PC} ]")

    def test_an_unknown_card_holds_every_folder_that_changes_with_it(self):
        self.assertEqual(self.line("unknown"), f"saves=[{self.HELD} ] new=[{self.HELD} ] music=[{self.RUNS} ]")

    def test_without_the_guard_the_files_go_on_the_other_devices(self):
        self.assertEqual(self.line("without-the-guard"), "pc=[New a.srm ]")

    def test_which_paths_change_with_the_card(self):
        self.assertEqual(self.line("paths"), "rc=0 held=11 ids=[" + "".join(f"f{n} " for n in range(1, 12)) + "] left=5")
        self.assertEqual(self.line("twice"), "same")
        self.assertEqual(self.line("ports-ignores"), "[(?i)ports/.config|(?i)ports/.cache|PORTS/kept|] "
                         "conf=[                <line>(?i)ports/.config</line>]")
        self.assertEqual(self.line("kickstarts"), "[PSP/SYSTEM|mine|(?i)WHDLoad/Devs/Kickstarts|] roms=no "
                         "conf=[PSP/SYSTEM (?i)WHDLoad/Devs/Kickstarts ]")
        self.assertEqual(self.line("paths-back"), "held=0 paused=0 hold=0")

    def test_bios_is_the_cards_only_while_its_files_are_in_use(self):
        self.assertEqual(self.line("bios-system").split("] "), ["none=[", "card=[saves all ", "own=[saves bios all ", "back=[", ""])
        self.assertEqual(self.line("bios-card").split("] "), ["made=[", "own=[bios all ", "back=[", "none=[saves all ", ""])
        self.assertEqual(self.line("bios-before").split("] "), ["first=[", "after=[bios all ", ""])

    def test_a_shared_folder_s_path_follows_the_menu_s_rename(self):
        kept = "Roms/WS Saves/PS2 Saves Saves/PS"
        self.assertEqual(self.line("names-before"), f"Saves/PS States/PS/ Saves/GBA Roms/MD/Hacks {kept} ")
        self.assertEqual(self.line("names-after"), f"Saves/psx States/psx/ Saves/GBA Roms/megadrive/Hacks {kept} ")
        self.assertEqual(self.line("names-back"), f"Saves/PS States/psx/ Saves/GBA Roms/megadrive/Hacks {kept} ")

    def test_a_configuration_that_cannot_be_read_starts_nothing(self):
        self.assertRegex(self.line("cut-short"), r"^procs=0 \[enabled=1 state=failed error=card \] size=700$")


@unittest.skipUnless(have_docker() and have_tarballs(), "needs Docker and the download cache's tarballs")
class Services(InContainer):
    script = SETUP + SWITCHES + COMPUTER + SERVICES

    def test_off_by_default_and_nothing_runs(self):
        line = self.line("default")
        self.assertIn("ts=[enabled=0 state=off ]", line)
        self.assertIn("sync=[enabled=0 state=off ]", line)
        self.assertIn("net=[held=0 clock=0 pending= loopback=down ]", line)

    def test_on_saves_the_switch_but_waits_for_wifi_a_lease_and_the_clock(self):
        self.assertEqual(self.kv("on-no-wifi"), {"enabled": "1", "state": "off", "saved": "1", "procs": "0"})
        self.assertEqual(self.kv("no-clock")["procs"], "0")

    def test_a_game_holds_the_start_and_its_end_releases_it(self):
        held = self.kv("held")
        self.assertEqual((held["state"], held["procs"], held["pending"], held["clock"]), ("pending", "0", "sync", "1"))
        released = self.kv("released")
        self.assertEqual((released["state"], released["procs"], released["pending"]), ("on", "1", ""))

    def test_the_first_start_brings_the_loopback_up_and_the_rest_api_answers(self):
        # Syncthing's REST API is on 127.0.0.1; with the loopback down every call ran to its time limit.
        self.assertEqual(self.line("loopback-before"), "down")
        kv = self.kv("first-start")
        self.assertEqual((kv["loopback"], kv["rest"]), ("up", "yes"))
        self.assertLess(int(kv["ms"]), 15000)  # bound: the start's own limit (T_START), which a down loopback ran to

    def test_a_dead_frontend_s_hold_holds_nothing(self):
        self.assertEqual(self.kv("dead-hold")["state"], "on")

    def test_first_start_configuration(self):
        ones = ("name", "tls", "addr", "user", "hashed", "keep", "path", "global", "relays", "ur")
        self.assertEqual(self.kv("config"), {k: "1" for k in ones} | {"plain": "0", "left": "0"})
        # The default ignore patterns for new folders: each device's own settings and caches, copies in progress and
        # other systems' clutter. PSP states sync like any other.
        self.assertEqual(self.line("ignore-lines").strip("[]|").split("|"),
                         ["PSP/SYSTEM", "(?i)ports/.config", "(?i)ports/.cache", "(?i)WHDLoad/Devs/Kickstarts", "(?i)amiga/TEMP", "(?i)arqNDS SD card.img",
                          "(?i)Mupen64plus/shaders", "(?i)Mupen64plus/mupen64plus.ini", "(?d).pp-tmp-*", "(?d)*.srm.new",
                          "(?d)*.disks.new", "(?d)*.hdsaves.new", "(?d).DS_Store", "(?d)._*",
                          "(?d)Thumbs.db", "(?d)desktop.ini"])
        self.assertEqual(self.kv("keys"), {"cert": "1", "key": "1", "default_hash": "1"})

    def test_rest_and_the_web_page_login(self):
        self.assertIn('"ping":"pong"', self.line("ping"))
        self.assertEqual(self.kv("web"), {"good": "yes", "bad": "no", "noauth_rest": "no"})

    def test_database_on_fat32(self):
        self.assertGreaterEqual(int(self.line("dbfiles")), 1)

    def test_the_screens_file(self):
        kv = self.kv("screen")
        self.assertEqual((kv["me"], kv["name"], kv["user"], kv["default_password"], kv["status"], kv["pid"]),
                         ("1", "paperplane-rg-sp", "paperplane", "1", "uptodate", "1"))
        self.assertEqual(kv["offers"], "2")
        line = self.line("screen")
        self.assertIn("device=[1|pc]", line)  # connected, by the name this device gave it
        self.assertIn("folder=[1|Saves|Saves]", line)  # on, its path below GAMES, its label
        self.assertIn('roms=[Roms "GBA" <x>/y|pc]', line)  # the label unescaped, the offering device's name

    def test_a_changed_web_page_password_is_not_the_default(self):
        self.assertEqual(self.kv("password-changed"), {"hashed": "1", "user": "paperplane", "default_lines": "0"})

    def test_an_offer_accepted_goes_to_games_under_its_label(self):
        kv = self.kv("accept")
        self.assertEqual((kv["rc"], kv["keep"], kv["shared"], kv["got"]), ("0", "1", "1", "yes"))
        self.assertGreaterEqual(int(kv["ignores"]), 1)  # the default patterns: each device's own settings stay on it
        self.assertIn("path=[/r/mnt/games/Roms _GBA_ _x__y]", self.line("accept"))

    def test_a_copy_in_progress_stays_on_the_device(self):
        # Not in the device's index at all (so never offered), and not on the computer when the finished file is.
        self.assertEqual(self.kv("copying"),
                         {"indexed": "1", "indexed_tmp": "0", "done": "yes", "tmp_file": "no", "tmp_dir": "no"})

    def test_an_offer_declined_is_gone(self):
        kv = self.kv("decline")
        self.assertEqual((kv["rc"], kv["offers"]), ("0", "0"))
        self.assertIn('roms=[1|Roms _GBA_ _x__y|Roms "GBA" <x>/y]', self.line("decline"))

    def test_a_usual_folder_is_made_and_offered(self):
        kv = self.kv("usual")
        self.assertEqual((kv["rc"], kv["other_rc"], kv["pc_offered"]), ("0", "2", "1"))
        self.assertIn("folder=[1|States|States]", self.line("usual"))

    def test_a_folder_paused_and_run_again(self):
        self.assertIn("off_rc=0 paused=true on_rc=0 paused=false", self.line("pause"))

    def test_a_device_forgotten_asks_again_and_is_paired_with_the_folders_that_are_on(self):
        kv = self.kv("forget")
        self.assertEqual((kv["rc"], kv["status"], kv["devices"]), ("0", "nodevices", "0"))
        self.assertIn("asking=[MacBook]", self.line("forget"))
        kv = self.kv("pair")
        self.assertEqual((kv["rc"], kv["asking"], kv["saves_shared"], kv["log"]), ("0", "0", "1", "7"))
        self.assertIn("device=[1|MacBook]", self.line("pair"))

    def test_drain_waits_for_unsent_changes_only(self):
        self.assertEqual(self.line("paired"), "1")
        sent = self.kv("drain-sent")
        self.assertEqual((sent["pc_has"], sent["devices"], sent["waited"], sent["left"]), ("yes", "1", "1", "0"))
        idle = self.kv("drain-idle")
        self.assertEqual((idle["waited"], idle["left"]), ("0", "0"))  # no wait, by the drain's own count

    def test_rescan_sends_a_new_save_at_once(self):
        # The folder has no watcher and no timed rescan: only the scan can have sent it.
        self.assertEqual(self.kv("scan")["pc_has"], "yes")

    def test_a_frozen_service_stops_at_once_without_the_wait(self):
        kv = self.kv("frozen-stop")
        self.assertEqual((kv["procs"], kv["state"], kv["clock"], kv["why"], kv["killed"]),
                         ("0", "off", "0", "suspend", "1"))
        self.assertLess(int(kv["ms"]), 5000)  # bound: not the drain's wait (PPNET_DRAIN_TENTHS, 5 s)

    def test_restart_keeps_the_identity(self):
        self.assertEqual(self.kv("restart"), {"same_id": "yes", "configs_made": "1"})

    def test_a_sleep_sends_what_waits_then_stops_and_nothing_starts_while_asleep(self):
        kv = self.kv("suspend")
        self.assertEqual((kv["procs"], kv["pc_has"], kv["why"]), ("0", "yes", "suspend"))

    def test_wifi_off_stops_and_the_clock_s_attempt_starts_again(self):
        off = self.kv("wifi-off")
        self.assertEqual((off["procs"], off["clock"], off["why"], off["killed"]), ("0", "0", "wifi_off", "1"))
        self.assertLess(int(off["ms"]), 5000)  # bound: Wi-Fi's off waits for it, so no drain (5 s) there
        self.assertEqual(self.kv("pptime"), {"procs": "1", "clock": "1"})
        self.assertEqual(self.kv("off"), {"procs": "0", "saved": "0", "enabled": "0", "state": "off"})

    def test_a_power_off_with_nothing_to_send_is_quick(self):
        kv = self.kv("poweroff-connected")
        self.assertEqual((kv["procs"], kv["devices"], kv["waited"]), ("0", "1", "0"))
        self.assertLess(int(kv["total"]), 5000)  # bound: not the drain's wait (PPNET_DRAIN_TENTHS=50 there, 5 s)
        kv = self.kv("poweroff")
        self.assertEqual((kv["running"], kv["sync"], kv["ts"], kv["devices"], kv["waited"]),
                         ("1+1", "0", "0", "0", "0"))
        self.assertLess(int(kv["total"]), 5000)  # bound: not the drain's wait (PPNET_DRAIN_TENTHS=50 there, 5 s)

    def test_games_unmounts_after_a_power_off_with_both_services_on(self):
        kv = self.kv("poweroff")
        self.assertEqual((kv["open"], kv["umount"]), ("0", "ok"))

    def test_an_overtaken_start_leaves_the_newer_one_alone(self):
        kv = self.kv("overtaken")
        self.assertEqual((kv["rc"], kv["newer"], kv["failed"]), ("0", "kept", "0"))
        self.assertNotEqual(kv["state"], "failed")

    def test_a_service_that_lost_its_pid_file_is_still_stopped(self):
        kv = self.kv("lost-pid-file")
        self.assertEqual((kv["procs"], kv["swept"]), ("0", "1"))

    def test_a_stubborn_service_is_killed_after_its_limit(self):
        kv = self.kv("stubborn")
        self.assertEqual((kv["procs"], kv["killed"]), ("0", "1"))
        self.assertLess(int(kv["ms"]), 60000)  # hang guard: the KILL comes after T_STOP's counted looks

    def test_tailscale_starts_with_paperplane_s_preferences_and_files(self):
        on = self.kv("ts-on")
        self.assertEqual((on["state"], on["procs"], on["name"], on["backend"]),
                         ("on", "1", "paperplane-rg-sp", "NeedsLogin"))
        prefs = self.line("ts-prefs")
        for want in ("hostname paperplane-rg-sp", "accept-dns false", "accept-routes false", "ssh false",
                     "auto-update false", "webclient false"):
            self.assertIn(want, prefs)
        self.assertEqual(self.kv("ts-files"), {"state": "1", "var": "1", "logs": "1", "tun": "1"})

    def test_tailscale_freezes_continues_and_stops(self):
        self.assertEqual(self.kv("ts-frozen"), {"state": "T"})
        self.assertIn(self.kv("ts-continued")["state"], ("S", "R"))
        kv = self.kv("ts-stop")
        self.assertEqual((kv["procs"], kv["tun"], kv["state"]), ("0", "0", "off"))
        self.assertEqual(self.kv("ts-shutdown"), {"procs": "0"})

    def test_an_auth_key_that_does_not_sign_in_is_kept(self):
        kv = self.kv("ts-authkey")
        self.assertEqual(kv["kept"], "1")
        self.assertNotEqual(kv["backend"], "Running")

    def test_logs_hold_no_address_key_or_link(self):
        log = self.out.split("@@ logs", 1)[1].split("@@ errs", 1)[0]
        for secret in ("192.0.2.20", "tskey", "https://", "X-API-Key"):
            self.assertNotIn(secret, log)


if __name__ == "__main__":
    unittest.main()
