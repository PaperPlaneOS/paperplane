#!/usr/bin/env python3
"""Tests of the shared Wi-Fi: ppwifi's state machine under the image's own BusyBox, and the builder's Wi-Fi staging.

    python3 -I tests/behaviour/test_wifi.py

PpwifiStateMachine runs system/lib/paperplane/ppwifi under the pinned aarch64 BusyBox in an arm64 container with no
network; stand-ins replace insmod, rmmod, ip, udhcpc, ping, sync, mount, wpa_supplicant and wpa_cli, and keep a fake
/proc/modules and /sys/class/net. A stuck rmmod is a fake /proc entry in state D. Skipped without Docker.
WirelessStaging checks what the builder stages from the device data's wireless section (some tests need the kernel
build's modules.tgz).
"""

import copy
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SYSTEM = os.path.join(ROOT, "system")
DEVICE = os.path.join(ROOT, "devices", "a10mini-v4")


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


builder = load("image.boot.rockchip", "image/boot/rockchip.py")
sys.path.insert(0, os.path.join(ROOT, "tests", "lib"))
import scratch_data  # noqa: E402  (the device data)
import lifeline  # noqa: E402  (a container that ends with this process)
import container_exec  # noqa: E402  (files and scripts into a container, no stdin)
common = sys.modules["image.common"]
games = sys.modules["image.games"]
wireless_lib = sys.modules["image.wireless"]
RK_FIRMWARE = "manifest/rk3326-firmware.json"   # the RK3326's firmware manifest (wireless.firmware_manifest)
PINS = builder.load_pins()
# The plain Debian 10 image the tests run the static BusyBox in (a test environment, local, never pulled here).
TEST_BASE_IMAGE = "mirror.gcr.io/library/debian@sha256:bb3dc79fddbca7e8903248ab916bb775c96ec61014b3d02b4f06043b604726dc"
IMAGE = TEST_BASE_IMAGE
KERNEL_DIR = os.path.join(ROOT, PINS["kernel"]["default_dir"])
KERNEL_BUILT = os.path.exists(os.path.join(KERNEL_DIR, *PINS["games"]["modules"]["g7"]["archive"].split("/")))
SH = "#!/t/bb/sh\n"

# ------------------------------------------------------------------ stand-ins
# Each logs to $TLOG. $PAPERPLANE_ROOT is the fake root; $FAKE is its stand-in state.

# With FAKE_RANGE (the saved names in reach, strongest first), wpa_supplicant and wpa_cli choose the network as
# wpa_supplicant 2.12 does: wpa_supplicant_pick_network (events.c) takes the enabled networks by
# priority group, highest first, and in a group the first in the scan's rank order; the selected or current network
# gets no preference. select_network disables every other network; enable_network re-enables and, unless the link is
# up, asks a scan (wpa_supplicant.c). Network ids stay as they are after a remove (a removed one is "-" in
# $FAKE/networks); $FAKE/prio.ID and $FAKE/disabled.ID hold the rest, and wpa_supplicant loads all three from the
# saved file at its start, as the real one does. fake_pick: COMPLETED on the network chosen (once), or SCANNING.
FAKE_PICK = r'''
fake_pick() {
    local n line best bprio brank bname p r x s1 s2
    best=; n=0
    [ -e "$FAKE/networks" ] && while IFS= read -r line; do
        if [ "$line" != - ] && [ ! -e "$FAKE/disabled.$n" ]; then
            r=0; x=
            for x in $FAKE_RANGE; do r=$((r+1)); [ "$x" = "$line" ] && break; done
            if [ "$x" = "$line" ]; then
                p=0; [ -e "$FAKE/prio.$n" ] && read -r p <"$FAKE/prio.$n"
                if [ -z "$best" ] || [ "$p" -gt "$bprio" ] || { [ "$p" -eq "$bprio" ] && [ "$r" -lt "$brank" ]; }; then
                    best=$n; bprio=$p; brank=$r; bname=$line
                fi
            fi
        fi
        n=$((n+1))
    done <"$FAKE/networks"
    if [ -z "$best" ]; then printf 'wpa_state=SCANNING\n' >"$FAKE/wpa_status"; return 0; fi
    s1=; s2=; { read -r s1; read -r s2; } <"$FAKE/wpa_status" 2>/dev/null
    [ "$s1" = wpa_state=COMPLETED ] && [ "$s2" = "id=$best" ] && return 0
    printf 'wpa_state=COMPLETED\nid=%s\nssid=%s\n' "$best" "$bname" >"$FAKE/wpa_status"
    echo >>"$FAKE/assoc"
}
'''

STUBS = {
    "insmod": r'''
# The module's name as the kernel gives it: the file's name with '-' as '_' (udc-core.ko is udc_core).
name=${1##*/}; name=${name%.ko}; shift
case $name in *-*) name=$(echo "$name" | tr - _) ;; esac
echo "insmod $name${*:+ $*}" >>"$TLOG"
while read -r m rest; do [ "$m" = "$name" ] && { echo "DOUBLE insmod $name" >>"$TLOG"; exit 1; }; done <"$PAPERPLANE_ROOT/proc/modules"
eval "d=\${FAKE_INSMOD_SLEEP_$name:-0}"; sleep "$d"
# FAKE_INSMOD_HOLD_<module>=N: held until a shutdown has seized ppwifi's lock and its off has waited N of its 0.1 s
# looks for this insmod (LOOK_CLOCK, through looked()): on any host, the off finds it still loading (a fixed 3 s
# ended before the off under load: no wait_ms). Builtins only: a fork would count as an insmod.
eval "h=\${FAKE_INSMOD_HOLD_$name:-}"
if [ -n "$h" ]; then
    seen=
    while [ -z "$seen" ]; do
        while IFS= read -r l; do case $l in *"lock seized"*) seen=1 ;; esac; done 2>/dev/null <"$PAPERPLANE_ROOT/run/paperplane/wifi.log"
        [ -n "$seen" ] || sleep 0.05
    done
    : >"$FAKE/insmod_looks"; : >"$FAKE/insmod_counting"
    x=
    while [ "${#x}" -lt "$h" ]; do sleep 0.02; x=; read -r x 2>/dev/null <"$FAKE/insmod_looks"; done
    rm -f "$FAKE/insmod_counting"
fi
# FAKE_INSMOD_GATE_<module>=1: held until the test makes $FAKE/insmod_gate (an event, not a time).
eval "g=\${FAKE_INSMOD_GATE_$name:-}"
if [ -n "$g" ]; then
    while [ ! -e "$FAKE/insmod_gate" ]; do sleep 0.05; done
fi
eval "f=\${FAKE_INSMOD_FAIL_$name:-}"; [ -n "$f" ] && exit 1
echo "$name 1000 0 - Live 0x0" >>"$PAPERPLANE_ROOT/proc/modules"
# Each name=value word as the loaded module shows it in /sys/module/<module>/parameters/<name>.
for w in "$@"; do
    mkdir -p "$PAPERPLANE_ROOT/sys/module/$name/parameters"
    echo "${w#*=}" >"$PAPERPLANE_ROOT/sys/module/$name/parameters/${w%%=*}"
done
case $name in
    dwc2) mkdir -p "$PAPERPLANE_ROOT/sys/bus/usb/devices/1-1"
          echo 0bda >"$PAPERPLANE_ROOT/sys/bus/usb/devices/1-1/idVendor"
          echo f179 >"$PAPERPLANE_ROOT/sys/bus/usb/devices/1-1/idProduct" ;;
    # The driver's probe runs in its insmod: the interface and, with an SDIO function there, the function bound.
    rtl8xxxu|rtw88_8821cs)
        if [ -z "${FAKE_NO_IFACE:-}" ]; then
            mkdir -p "$PAPERPLANE_ROOT/sys/class/net/wlan0"
            [ -d "$PAPERPLANE_ROOT/sys/bus/sdio/devices/mmc2:0001:1" ] && mkdir -p "$PAPERPLANE_ROOT/sys/bus/sdio/devices/mmc2:0001:1/driver"
        fi ;;
esac
exit 0
''',
    "rmmod": r'''
name=$1
echo "rmmod $name" >>"$TLOG"
eval "h=\${FAKE_RMMOD_HANG_$name:-}"; [ -n "$h" ] && while :; do sleep 1; done
eval "d=\${FAKE_RMMOD_SLEEP_$name:-0}"; sleep "$d"
# FAKE_RMMOD_GATE_<module>: the unload ends once the test makes that file.
eval "g=\${FAKE_RMMOD_GATE_$name:-}"; i=0
while [ -n "$g" ] && [ ! -e "$g" ] && [ $i -lt 1200 ]; do sleep 0.05; i=$((i + 1)); done
found=0
while read -r m rest; do [ "$m" = "$name" ] && found=1; done <"$PAPERPLANE_ROOT/proc/modules"
[ "$found" = 1 ] || { echo "NOTLOADED rmmod $name" >>"$TLOG"; exit 1; }
grep -v "^$name " "$PAPERPLANE_ROOT/proc/modules" >"$PAPERPLANE_ROOT/proc/modules.t"
mv "$PAPERPLANE_ROOT/proc/modules.t" "$PAPERPLANE_ROOT/proc/modules"
case $name in rtl8xxxu|rtw88_8821cs) rm -rf "$PAPERPLANE_ROOT/sys/bus/sdio/devices/mmc2:0001:1/driver" ;; esac
rm -rf "$PAPERPLANE_ROOT/sys/module/$name"
case $name in
    rtl8xxxu|rtw88_8821cs) rm -rf "$PAPERPLANE_ROOT/sys/class/net/wlan0" ;;
    dwc2) rm -rf "$PAPERPLANE_ROOT/sys/bus/usb/devices/1-1" ;;
esac
# FAKE_RMMOD_RELOAD_<module>=<other>: this rmmod loads <other> again, once (someone else's modprobe during an off).
eval "r=\${FAKE_RMMOD_RELOAD_$name:-}"
if [ -n "$r" ] && [ ! -e "$FAKE/reloaded" ]; then
    : >"$FAKE/reloaded"; echo "$r 1000 0 - Live 0x0" >>"$PAPERPLANE_ROOT/proc/modules"; echo "reload $r" >>"$TLOG"
fi
exit 0
''',
    "ip": r'''
echo "ip $*" >>"$TLOG"
exit 0
''',
    "ping": r'''
echo "ping $*" >>"$TLOG"
exit "${FAKE_PING_RC:-0}"
''',
    "sync": r'''
exit 0
''',
    "mount": r'''
echo "mount $*" >>"$TLOG"
exit 0
''',
    # The stand-ins' later steps (an association after a delay), as a program of its own name: a background subshell
    # of wpa_supplicant's or wpa_cli's stand-in kept their name, and ppwifi counts processes by name (an off under
    # load found two wpa_supplicant and logged killed=wpa_supplicant,wpa_supplicant).
    "fake-later": r'''
sleep "$1"
# FAKE_ASSOC_GATE: not before the test makes that file.
i=0; while [ -n "${FAKE_ASSOC_GATE:-}" ] && [ ! -e "$FAKE_ASSOC_GATE" ] && [ $i -lt 1200 ]; do sleep 0.05; i=$((i + 1)); done
case $2 in
    pick) fake_pick ;;
    assoc)
        # FAKE_FREQ (the switch tests): wpa_cli status also says the network's id and channel, as the real one does,
        # and association takes 0.7 s (ASSOCIATING, then COMPLETED), so the saved channel's look (a hit at
        # ASSOCIATING) always comes before CONNECTED: the round's order is then the same on every run.
        [ -n "${FAKE_FREQ:-}" ] && { printf 'wpa_state=ASSOCIATING\n' >"$FAKE/wpa_status"; sleep 0.7; }
        printf 'wpa_state=COMPLETED\nssid=saved\n%s' "${FAKE_FREQ:+id=0
freq=$FAKE_FREQ
}" >"$FAKE/wpa_status"
        echo >>"$FAKE/assoc" ;;
    connect)
        id=$3
        # The states after the first come one per wpa_cli status call (FAKE/wpa_next), so ppwifi's polls see each one,
        # however late they come.
        if [ -n "${FAKE_WRONG_PSK:-}" ]; then
            # The 4-way handshake that never ends, then WRONG_KEY's temporary disable.
            printf '4WAY_HANDSHAKE\nDISCONNECTED %s\n' "$id" >"$FAKE/wpa_next"
            printf 'wpa_state=ASSOCIATING\n' >"$FAKE/wpa_status"
        elif [ -n "${FAKE_REFUSE:-}" ]; then
            printf 'DISCONNECTED %s\n' "$id" >"$FAKE/wpa_next"
            printf 'wpa_state=ASSOCIATING\n' >"$FAKE/wpa_status"
        elif [ -z "${FAKE_NO_ASSOC:-}" ]; then
            printf 'wpa_state=COMPLETED\nid=%s\nssid=net\n' "$id" >"$FAKE/wpa_status"
            echo >>"$FAKE/assoc"
        fi ;;
esac
''',
    "udhcpc": r'''
ARGS=$*
script=; pidf=; iface=wlan0
while [ "$#" -gt 0 ]; do
    case $1 in -s) script=$2; shift ;; -p) pidf=$2; shift ;; -i) iface=$2; shift ;; esac
    shift
done
echo "udhcpc start $ARGS" >>"$TLOG"
echo "$$" >"$pidf"
traps_set() { [ -z "$pidf" ] || : >"$pidf.traps"; }
export interface=$iface ip=192.0.2.20 mask=24 router=192.0.2.1 dns=192.0.2.1 lease=3600
bound=0
if [ -n "${FAKE_UDHCPC_IGNORE_TERM:-}" ]; then
    trap 'echo "TERM udhcpc ignored" >>"$TLOG"' TERM
else
    trap 'echo "TERM udhcpc" >>"$TLOG"; "$script" deconfig; exit 0' TERM
fi
trap 'echo "USR1 udhcpc" >>"$TLOG"' USR1
traps_set
# Builtins only in the loop: grep is a NOEXEC applet, which runs in a fork still named udhcpc,
# and the tests count processes by name. FAKE_UDHCPC_DELAY: the offer that long after the start.
[ -n "${FAKE_UDHCPC_DELAY:-}" ] && sleep "$FAKE_UDHCPC_DELAY"
while :; do
    if [ "$bound" = 0 ]; then
        st=; read -r st <"$FAKE/wpa_status" 2>/dev/null
        if [ "$st" = wpa_state=COMPLETED ] && [ -z "${FAKE_NO_LEASE:-}" ]; then "$script" bound; bound=1; fi
    fi
    tick
done
''',
    "wpa_supplicant": r'''
echo "wpa_supplicant $*" >>"$TLOG"
[ -n "${FAKE_WPA_FAIL:-}" ] && exit 1
pidf=; conf=; iface=
while [ "$#" -gt 0 ]; do
    case $1 in -P) pidf=$2; shift ;; -c) conf=$2; shift ;; -i) iface=$2; shift ;; esac
    shift
done
ctrl=
while IFS='=' read -r k v; do [ "$k" = ctrl_interface ] && ctrl=$v; done <"$conf"
mkdir -p "$ctrl"
# FAKE_WPA_IGNORE_TERM: as on the device, where every connected off had to KILL it.
if [ -n "${FAKE_WPA_IGNORE_TERM:-}" ]; then
    ( trap 'echo "TERM wpa_supplicant ignored" >>"$TLOG"' TERM; while :; do tick; done ) </dev/null >/dev/null 2>&1 &
else
    ( trap 'echo "TERM wpa_supplicant" >>"$TLOG"; rm -f "$ctrl/$iface"; exit 0' TERM; while :; do tick; done ) </dev/null >/dev/null 2>&1 &
fi
echo "$!" >"$pidf"
# This run has made no association yet: wpa_cli's count starts from 0 with it. A line left by the last run read as
# new while this run's COMPLETED was written but its own line not yet: a second CONNECTED, as if it reassociated.
: >"$FAKE/assoc"
[ -n "${FAKE_WPA_NO_SOCKET:-}" ] || : >"$ctrl/$iface"
printf 'wpa_state=SCANNING\n' >"$FAKE/wpa_status"
if [ -n "${FAKE_RANGE:-}" ]; then
    rm -f "$FAKE"/prio.* "$FAKE"/disabled.*
    : >"$FAKE/networks"
    n=-1
    while IFS= read -r line; do
        line=${line#"${line%%[! 	]*}"}
        case $line in
            'network={') n=$((n+1)) ;;
            ssid=*) echo "${line#ssid=}" >>"$FAKE/networks" ;;
            priority=*) echo "${line#priority=}" >"$FAKE/prio.$n" ;;
            disabled=1) : >"$FAKE/disabled.$n" ;;
        esac
    done <"$conf"
    "$FAKE_LATER" "${FAKE_ASSOC_DELAY:-0.3}" pick </dev/null >/dev/null 2>&1 &
elif [ -s "$FAKE/networks" ]; then
    "$FAKE_LATER" "${FAKE_ASSOC_DELAY:-0.3}" assoc </dev/null >/dev/null 2>&1 &
fi
exit 0
''',
    "wpa_cli": r'''
args=; daemon=0; pidf=; ctrl=; iface=; action=
while [ "$#" -gt 0 ]; do
    case $1 in
        -p) ctrl=$2; shift ;;
        -i) iface=$2; shift ;;
        -P) pidf=$2; shift ;;
        -a) action=$2; shift ;;
        -B) daemon=1 ;;
        *) break ;;
    esac
    shift
done
if [ "$daemon" = 1 ]; then
    # TERM: DETACH, answered at once while wpa_supplicant runs; otherwise no answer, and the
    # real wpa_cli waits 10 s (wpa_ctrl_request), so this one waits for KILL.
    # The action script, as wpa_cli.c runs it and waits for it: CONNECTED for each new
    # association (a line in $FAKE/assoc while wpa_status says COMPLETED), DISCONNECTED when the
    # link leaves COMPLETED. Builtins only, so no fork of this stand-in counts as a wpa_cli.
    ( trap 'echo "TERM wpa_cli" >>"$TLOG"
            if [ -z "${FAKE_WPA_CLI_HANG:-}" ] && [ -e "$ctrl/$iface" ]; then exit 0; fi
            echo "wpa_cli waits for DETACH" >>"$TLOG"; trap "" TERM' TERM
      seen=0; c=0
      while :; do
          if [ -n "$action" ]; then
              n=0
              [ -e "$FAKE/assoc" ] && while read -r _; do n=$((n+1)); done <"$FAKE/assoc"
              st=; read -r st <"$FAKE/wpa_status" 2>/dev/null
              if [ "$n" != "$seen" ] && [ "$st" = wpa_state=COMPLETED ]; then
                  seen=$n
                  [ "$c" = 1 ] && "$action" "$iface" DISCONNECTED
                  c=1; echo "event CONNECTED" >>"$TLOG"; "$action" "$iface" CONNECTED
              elif [ "$c" = 1 ] && [ "$st" != wpa_state=COMPLETED ]; then
                  c=0; "$action" "$iface" DISCONNECTED
              fi
          fi
          tick
      done ) </dev/null >/dev/null 2>&1 &
    echo "$!" >"$pidf"
    echo "wpa_cli daemon" >>"$TLOG"
    exit 0
fi
cmd=$1; shift
case $cmd in set_network) [ "$2" = psk ] && echo "wpa_cli set_network $1 psk (hidden)" >>"$TLOG" || echo "wpa_cli $cmd $*" >>"$TLOG" ;;
    *) echo "wpa_cli $cmd $*" >>"$TLOG" ;; esac
touch "$FAKE/networks"
case $cmd in
    status)
        cat "$FAKE/wpa_status" 2>/dev/null || echo wpa_state=SCANNING
        # The next state, if one waits: "STATE [ID]", ID's network temporarily disabled with it.
        if [ -s "$FAKE/wpa_next" ]; then
            { read -r st dis; rest=$(cat); } <"$FAKE/wpa_next"
            if [ -n "$rest" ]; then printf '%s\n' "$rest" >"$FAKE/wpa_next.new"; mv "$FAKE/wpa_next.new" "$FAKE/wpa_next"
            else rm -f "$FAKE/wpa_next"; fi
            printf 'wpa_state=%s\n' "$st" >"$FAKE/wpa_status"
            [ -z "$dis" ] || : >"$FAKE/temp_disabled.$dis"
        fi ;;
    scan)
        # Its results go through the same choice, connected or not (events.c: own scan results, then
        # wpas_select_network_from_last_scan; another network block means a move to it).
        [ -n "${FAKE_RANGE:-}" ] && "$FAKE_LATER" 0.2 pick </dev/null >/dev/null 2>&1 &
        echo "${FAKE_SCAN_REPLY:-OK}" ;;
    scan_results)
        printf 'bssid / frequency / signal level / flags / ssid\n'
        printf '00:11:22:33:44:55\t2412\t-40\t[WPA2-PSK-CCMP][ESS]\thome\n'
        printf '00:11:22:33:44:66\t2437\t-70\t[ESS]\tcafe\n'
        printf '00:11:22:33:44:77\t2462\t-80\t[WPA2-PSK-CCMP][ESS]\tother\n' ;;
    list_networks)
        printf 'network id / ssid / bssid / flags\n'
        n=0
        while IFS= read -r line; do
            fl=; [ -e "$FAKE/temp_disabled.$n" ] && fl='[TEMP-DISABLED]'
            # A name that holds the flag's text must not count: the flags are the last field.
            [ "$line" = - ] || printf '%s\tx [TEMP-DISABLED] x\tany\t%s\n' "$n" "$fl"; n=$((n+1))
        done <"$FAKE/networks" ;;
    add_network)
        n=0; while IFS= read -r line; do n=$((n+1)); done <"$FAKE/networks"
        echo "" >>"$FAKE/networks"; echo "$n" ;;
    get_network)
        if [ "$2" = key_mgmt ]; then cat "$FAKE/km.$1" 2>/dev/null || echo "WPA-PSK WPA-EAP"; exit 0; fi
        n=0; while IFS= read -r line; do [ "$n" = "$1" ] && echo "$line"; n=$((n+1)); done <"$FAKE/networks" ;;
    save_config)
        # As wpa_supplicant writes the list: ssid="text" or ssid=hex (config.c).
        conf=$PAPERPLANE_ROOT/mnt/games/PaperPlane/wifi/wpa_supplicant.conf
        # priority and disabled only when not 0 (config_file.c write_int).
        { echo "ctrl_interface=$ctrl"; echo "update_config=1"
          n=0
          while IFS= read -r line; do
              if [ "$line" != - ]; then
                  printf 'network={\n\tssid=%s\n\tpsk="hidden"\n' "$line"
                  p=0; [ -e "$FAKE/prio.$n" ] && read -r p <"$FAKE/prio.$n"
                  [ "$p" = 0 ] || printf '\tpriority=%s\n' "$p"
                  [ -e "$FAKE/disabled.$n" ] && printf '\tdisabled=1\n'
                  printf '}\n'
              fi
              n=$((n+1))
          done <"$FAKE/networks"
        } >"$conf"
        echo OK ;;
    set_network)
        [ "$2" = key_mgmt ] && echo "$3" >"$FAKE/km.$1"
        [ "$2" = priority ] && echo "$3" >"$FAKE/prio.$1"
        if [ "$2" = ssid ]; then
            n=0; : >"$FAKE/networks.t"
            while IFS= read -r line; do if [ "$n" = "$1" ]; then echo "$3" >>"$FAKE/networks.t"; else echo "$line" >>"$FAKE/networks.t"; fi; n=$((n+1)); done <"$FAKE/networks"
            mv "$FAKE/networks.t" "$FAKE/networks"
        fi
        echo OK ;;
    remove_network)
        n=0; : >"$FAKE/networks.t"
        while IFS= read -r line; do
            if [ "$n" != "$1" ]; then echo "$line" >>"$FAKE/networks.t"
            elif [ -n "${FAKE_RANGE:-}" ]; then echo - >>"$FAKE/networks.t"; rm -f "$FAKE/prio.$n" "$FAKE/disabled.$n"; fi
            n=$((n+1))
        done <"$FAKE/networks"
        mv "$FAKE/networks.t" "$FAKE/networks"; echo OK ;;
    enable_network)
        if [ -n "${FAKE_RANGE:-}" ]; then
            if [ "$1" = all ]; then rm -f "$FAKE"/disabled.*; else rm -f "$FAKE/disabled.$1"; fi
            st=; read -r st <"$FAKE/wpa_status" 2>/dev/null
            [ "$st" = wpa_state=COMPLETED ] || "$FAKE_LATER" "${FAKE_ASSOC_DELAY:-0.3}" pick </dev/null >/dev/null 2>&1 &
        fi
        echo OK ;;
    select_network)
        if [ -n "${FAKE_RANGE:-}" ]; then
            n=0
            while IFS= read -r line; do
                if [ "$n" = "$1" ]; then rm -f "$FAKE/disabled.$n"; else : >"$FAKE/disabled.$n"; fi
                n=$((n+1))
            done <"$FAKE/networks"
            rm -f "$FAKE"/temp_disabled.*
            # Already on it: nothing; on another one: deauthenticated, then a scan.
            st=; s2=; { read -r st; read -r s2; } <"$FAKE/wpa_status" 2>/dev/null
            [ "$st" = wpa_state=COMPLETED ] && [ "$s2" = "id=$1" ] && { echo OK; exit 0; }
            printf 'wpa_state=SCANNING\n' >"$FAKE/wpa_status"
            "$FAKE_LATER" "${FAKE_ASSOC_DELAY:-0.3}" pick </dev/null >/dev/null 2>&1 &
            echo OK; exit 0
        fi
        rm -f "$FAKE"/temp_disabled.*
        printf 'wpa_state=SCANNING\n' >"$FAKE/wpa_status"
        id=$1
        "$FAKE_LATER" "${FAKE_ASSOC_DELAY:-0.3}" connect "$id" </dev/null >/dev/null 2>&1 &
        echo OK ;;
    disconnect)
        # FAKE_WPA_DISC: what the reply is (default OK); "hang": no reply until KILL (T_CMD bounds it).
        case ${FAKE_WPA_DISC:-OK} in
            hang) while :; do tick; done ;;
            *) echo "${FAKE_WPA_DISC:-OK}" ;;
        esac ;;
    *) echo OK ;;
esac
exit 0
''',
}
for _n in ("wpa_supplicant", "wpa_cli", "fake-later"):
    STUBS[_n] = FAKE_PICK + STUBS[_n]
# The stand-ins' polling waits without a fork: a fork of a stand-in shell (busybox's sleep) carries its name until it
# execs, so ppwifi's and pidof's counts by name caught it under load (two udhcpc; ran=exe,wpa_cli,...).
# read -t on $FAKE/tick, a FIFO nobody writes (setUp makes it in the container).
TICK = 'exec 9<>"$FAKE/tick"\ntick() { read -t 0.1 _ <&9; }\n'
for _n in ("wpa_supplicant", "wpa_cli", "udhcpc"):
    STUBS[_n] = TICK + STUBS[_n]

# The fixture of the shared ppwifi's tests: a USB chip whose driver is four modules, with one insmod parameter,
# written in device.conf's one-kernel form. ppwifi reads device.conf as shell variables, whatever wrote them; the 7.2
# records' files are WirelessStaging's (below). The V4's facts as its builder writes them (its Wi-Fi switches
# PP_WIFI_KEEP_LEASE and PP_WIFI_ASK_ADDRESS are 1, PP_WIFI_CHANNEL_FIRST 0).
V4_WIRELESS = {
    "chip": "RTL8188FU", "usb_id": "0bda:f179", "interface": "wlan0", "wpa_driver": "nl80211,wext",
    "modules": [{"name": "usbcore", "path": "kernel/drivers/usb/core/usbcore.ko"},
                {"name": "dwc2", "path": "kernel/drivers/usb/dwc2/dwc2.ko"},
                {"name": "cfg80211", "path": "kernel/net/wireless/cfg80211.ko"},
                {"name": "rtl8xxxu", "path": "kernel/drivers/net/wireless/realtek/rtl8xxxu/rtl8xxxu.ko"}],
    "module_parameters": {"rtl8xxxu": {"debug": 1}}}
V4_RELEASE = "7.2.0-pp1-g7"


def fixture_conf(record: dict, release: str, sleep_hook: bool) -> str:
    """device.conf for the fixture record: the chip, its USB ID, interface, driver, one module list and its files under
    /lib/modules/<release>/, each module's parameters, the sleep hook."""
    mods = record["modules"]
    lines = ["# The tests' fixture (tests/behaviour/test_wifi.py).", f"PPWIFI_CHIP={record['chip']}",
             f"PPWIFI_USB_ID={record['usb_id']}", f"PPWIFI_IFACE={record['interface']}",
             f"PPWIFI_DRIVER={record['wpa_driver']}",
             "PPWIFI_MODULES=\"" + " ".join(m["name"] for m in mods) + "\"",
             "PPWIFI_MODULE_FILES=\"" + " ".join(f"/lib/modules/{release}/{m['path']}" for m in mods) + "\""]
    lines += [f"PPWIFI_PARAMS_{m['name']}=\"" + " ".join(common.module_param_words(record, m["name"])) + "\""
              for m in mods]
    lines += [f"PPWIFI_SLEEP_HOOK={1 if sleep_hook else 0}"]
    return "\n".join(lines) + "\n"


FACTS = common.load_device_facts(DEVICE, PINS)
SWITCHES = ("PP_WIFI_KEEP_LEASE", "PP_WIFI_ASK_ADDRESS", "PP_WIFI_CHANNEL_FIRST")
# The RG SP's SDIO host keys (its wireless section, as image/wireless.py device_conf writes them).
SDIO_KEYS = "PPWIFI_SDIO_MATCH=v024CdC821\nPPWIFI_SDIO_DRIVER=rtw88_8821cs\nPPWIFI_SDIO_HOST=4021000.mmc\n"

# A held KILL on a stand-in clock counted in ppwifi's own looks: while a KILL is held, every "sleep 0.05" ppwifi
# makes adds one look to $FAKE/looks, and held_kill LOOKS PID NAME lets the KILL take effect once LOOKS have been
# made. ppwifi's waits after a KILL are counted in such looks (stop_named's 10, exit_wait's T_EXIT x 2), so where the
# process ends among them does not depend on the host's load (a 0.8 s hold in real time can end inside the 10-look
# KILL wait under load: slow_exit=none). The looks file keeps counting after the end until the held flag goes.
# The same for an insmod held until a shutdown's off has waited for it (FAKE_INSMOD_HOLD_<module>): its 0.1 s looks.
LOOK_CLOCK = r'''
sleep() {
    case $1 in
        0.05) [ -e "$FAKE/kill_held" ] && printf . >>"$FAKE/looks" ;;
        0.1) [ -e "$FAKE/insmod_counting" ] && printf . >>"$FAKE/insmod_looks" ;;
    esac
    command sleep "$@"
}
held_kill() {
    [ -e "$FAKE/kill_held" ] || { : >"$FAKE/looks"; : >"$FAKE/kill_held"; }
    [ "$1" = never ] && return 0
    ( while :; do
          x=; read -r x <"$FAKE/looks"
          [ "${#x}" -ge "$1" ] && break
          command sleep 0.02
      done
      echo "KILL $3 ends" >>"$TLOG"; command kill -KILL "$2"; rm -f "$FAKE/kill_held" ) </dev/null >/dev/null 2>&1 &
}
'''


def looks(seconds):
    """A hold in ppwifi's 0.05 s looks: what SECONDS are on an idle host."""
    return round(float(seconds) * 20)


FAST = {"PPWIFI_T_INSMOD": "20", "PPWIFI_T_IFACE": "20", "PPWIFI_T_CMD": "20", "PPWIFI_T_WPA": "20",
        "PPWIFI_T_STOP": "10", "PPWIFI_T_RMMOD": "20", "PPWIFI_T_SCAN": "40", "PPWIFI_T_ASSOC": "40",
        "PPWIFI_T_LEASE": "40", "PPWIFI_T_LOCK_USER": "300", "PPWIFI_T_LOCK_SLEEP": "20",
        "PPWIFI_SUSPEND_BUDGET": "60", "PPWIFI_SHUTDOWN_BUDGET": "50"}


def docker_ok():
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@unittest.skipUnless(docker_ok(), f"needs Docker and the arm64 image {IMAGE}")
class PpwifiStateMachine(unittest.TestCase):
    """ppwifi under BusyBox ash, with stand-ins for the kernel and the Wi-Fi programs."""

    @classmethod
    def setUpClass(cls):
        cls.top = tempfile.mkdtemp(prefix="wifitest-")
        bb_dir = os.path.join(cls.top, "bb")
        os.makedirs(bb_dir)
        pins = PINS["busybox"]
        blob = common.extract_deb_member(common.busybox_deb(ROOT, pins), pins["deb_member"])
        assert hashlib.sha256(blob).hexdigest() == pins["binary_sha256"]
        with open(os.path.join(bb_dir, "busybox"), "wb") as fh:
            fh.write(blob)
        os.chmod(os.path.join(bb_dir, "busybox"), 0o755)
        for applet in common.read_applets(blob):
            if "/" not in applet and applet != "busybox":
                os.symlink("busybox", os.path.join(bb_dir, applet))
        cls.container = f"a10cfw-wifitest-{os.getpid()}"
        # --init: an init that reaps orphans, as the device's PID 1 does (system/init).
        cls.life = lifeline.start(["--init", "--name", cls.container, "--pull=never", "--platform", "linux/arm64",
                                   "--network", "none", "-v", f"{cls.top}:/t", IMAGE], "/t/bb/sh")

    @classmethod
    def tearDownClass(cls):
        lifeline.stop(cls.life, cls.container)
        if os.environ.get("PPWIFI_TEST_KEEP") != "1":
            shutil.rmtree(cls.top, ignore_errors=True)

    @classmethod
    def sh(cls, script, env=None, timeout=60):
        cmd = ["docker", "exec"]
        for k, v in (env or {}).items():
            cmd += ["-e", f"{k}={v}"]
        cmd += [cls.container, "/t/bb/sh", "-c", script]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

    def setUp(self):
        self.sh("/t/bb/killall -KILL wpa_supplicant wpa_cli udhcpc rmmod insmod ppwifi 2>/dev/null; true")
        # A new folder at every set-up, also for a test that sets up again: the container sees the host's files
        # through Docker's file sharing, whose cache can show a folder removed and made again under the same name
        # as it was (with suites run at once: "can't open .../lib/ppwifi" just after it was written).
        type(self).cases = getattr(type(self), "cases", 0) + 1
        name = f"{self.id().split('.')[-1]}-{type(self).cases}"
        self.case = f"/t/{name}"
        host = os.path.join(self.top, name)
        self.host = host
        self.root = os.path.join(host, "root")
        for sub in ("proc", "sys/class/net", "sys/bus/usb/devices", "sys/class/power_supply/battery",
                    "sys/class/backlight/backlight", "run/paperplane", "mnt/games/PaperPlane", "etc/ppwifi",
                    "usr/sbin", "fake"):
            os.makedirs(os.path.join(self.root, sub))
        with open(os.path.join(self.root, "proc", "modules"), "w"):
            pass
        with open(os.path.join(self.root, "proc", "mounts"), "w") as fh:
            fh.write("/dev/mmcblk0p2 / ext4 ro 0 0\n/dev/mmcblk0p3 /mnt/games vfat rw,noatime 0 0\n")
        with open(os.path.join(self.root, "proc", "cmdline"), "w") as fh:
            fh.write("root=/dev/mmcblk0p2 frontend=paperplane\n")
        for f, v in (("current_now", "-412000"), ("voltage_now", "3900000"), ("capacity", "80"),
                     ("status", "Discharging")):
            with open(os.path.join(self.root, "sys/class/power_supply/battery", f), "w") as fh:
                fh.write(v + "\n")
        self.write_conf(1)
        common.stage_device_facts(self.root, FACTS)
        lib = os.path.join(host, "lib")
        os.makedirs(lib)
        if FACTS["hooks"]:
            with open(os.path.join(lib, "device-hooks.sh"), "w") as fh:
                fh.write(FACTS["hooks"]["text"])
        for n in os.listdir(os.path.join(SYSTEM, "lib", "paperplane")):
            with open(os.path.join(SYSTEM, "lib", "paperplane", n)) as fh:
                text = fh.read()
            text = text.replace("#!/bin/sh\n", SH, 1)
            with open(os.path.join(lib, n), "w") as fh:
                fh.write(text)
            os.chmod(os.path.join(lib, n), 0o755)
        stubs = os.path.join(host, "stubs")
        os.makedirs(stubs)
        for n, body in STUBS.items():
            target = os.path.join(self.root, "usr/sbin", n) if n.startswith("wpa_") else os.path.join(stubs, n)
            with open(target, "w") as fh:
                fh.write(SH + body)
            os.chmod(target, 0o755)
        self.env = {"PAPERPLANE_ROOT": f"{self.case}/root", "PAPERPLANE_LIB": f"{self.case}/lib",
                    "PAPERPLANE_PATH": f"{self.case}/stubs:/t/bb", "PPWIFI_SELF": f"{self.case}/lib/ppwifi",
                    "TLOG": f"{self.case}/commands.log", "FAKE": f"{self.case}/root/fake",
                    "FAKE_LATER": f"{self.case}/stubs/fake-later"}
        # BusyBox ash prefers its own applets to PATH, so the stand-ins go in by path.
        for n in ("insmod", "rmmod", "ip", "udhcpc", "ping"):
            self.env[f"PPWIFI_{n.upper()}"] = f"{self.case}/stubs/{n}"
        self.env.update(FAST)
        r = self.sh(f"/t/bb/mkfifo {self.case}/root/fake/tick")
        assert r.returncode == 0, r.stderr

    def tearDown(self):
        self.sh("/t/bb/killall -KILL wpa_supplicant wpa_cli udhcpc rmmod insmod 2>/dev/null; true")

    def remove(self, path):
        """Removes a file or folder of the fixture (a host path under self.host) from inside the container, after
        the scripts have seen it there: removed on the host, Docker's file sharing can still show it in the container
        for a while (with suites run at once: an on refused for a shutdown marker removed just before)."""
        rel = os.path.relpath(path, self.host)
        assert not rel.startswith(".."), path
        r = self.sh(f"/t/bb/rm -rf '{self.case}/{rel}'")
        assert r.returncode == 0 and not os.path.exists(path), (path, r.stderr)

    # Every file a test writes once its case has started is written in the container, for the same reason as remove():
    # a host-side rewrite was read late by the running case.
    def cpath(self, path):
        rel = os.path.relpath(path, self.host)
        assert not rel.startswith(".."), path
        return f"{self.case}/{rel}"

    def put(self, path, text="", append=False):
        """PATH (a host path under self.host) holds TEXT (or gets it at its end), written in the container."""
        r = container_exec.put(self.container, "/t/bb/sh", self.cpath(path), text, append=append)
        assert r.returncode == 0, (path, r.stderr)

    def append(self, path, text):
        self.put(path, text, append=True)

    def mkdir(self, path):
        r = self.sh(f"/t/bb/mkdir -p '{self.cpath(path)}'")
        assert r.returncode == 0, (path, r.stderr)

    def write_conf(self, hook, extra=""):
        self.put(os.path.join(self.root, "etc/ppwifi/device.conf"), fixture_conf(V4_WIRELESS, V4_RELEASE, bool(hook)) + extra)

    def set_facts(self, on=(), absent=False):
        """The V4's facts with the named Wi-Fi switches set to 1 and the others to 0; absent: no facts file at all."""
        path = os.path.join(self.root, common.DEVICE_FACTS_CONF)
        if absent:
            self.remove(path)
            return
        text = FACTS["text"]
        for key in SWITCHES:
            # The V4's own facts hold 1, 1 and 0; each line is set here whatever it holds.
            self.assertEqual(len(re.findall(rf"^{key}='[01]'\n", text, re.M)), 1, key)
            text = re.sub(rf"^{key}='[01]'\n", f"{key}='{1 if key in on else 0}'\n", text, flags=re.M)
        self.put(path, text)

    # -------------------------------------------------------------- helpers

    def ppwifi(self, *args, env=None, timeout=60):
        e = dict(self.env, **(env or {}))
        quoted = " ".join("'" + a.replace("'", "'\\''") + "'" for a in args)
        return self.sh(f"{self.env['PPWIFI_SELF']} {quoted}", e, timeout)

    def slow_kill(self, seconds, name="wpa_supplicant"):
        """A process that outlives KILL, as one inside a driver call does on the device: ppwifi
        runs through a wrapper (named ppwifi, so the tests still count its jobs) whose kill()
        holds back each KILL of NAME for SECONDS, or for ever ("never"): SECONDS counted in ppwifi's own
        0.05 s looks (LOOK_CLOCK). The rest is the real ppwifi, sourced. KILL lines in commands.log: when it
        was sent, and when it took effect."""
        self.looked(r'''
kill() {
    local p
    if [ "$1" != -KILL ]; then command kill "$@"; return; fi
    shift
    for p in "$@"; do
        comm_of "$p"
        if [ "$COMM" = "$FAKE_SLOW_KILL_NAME" ]; then
            echo "KILL $COMM sent" >>"$TLOG"
            held_kill "$FAKE_SLOW_KILL_LOOKS" "$p" "$COMM"
        else
            command kill -KILL "$p"
        fi
    done
    return 0
}
''')
        self.env.update({"FAKE_SLOW_KILL_LOOKS": "never" if seconds == "never" else str(looks(seconds)),
                         "FAKE_SLOW_KILL_NAME": name})

    def looked(self, extra=""):
        """ppwifi runs through a wrapper (named ppwifi, so the tests still count its jobs): LOOK_CLOCK's sleep(),
        EXTRA (functions), then the real ppwifi, sourced."""
        wrap = os.path.join(self.host, "wrap")
        os.makedirs(wrap, exist_ok=True)
        with open(os.path.join(wrap, "ppwifi"), "w") as fh:
            fh.write(SH + LOOK_CLOCK + extra + '. "$PPWIFI_REAL"\n')
        os.chmod(os.path.join(wrap, "ppwifi"), 0o755)
        self.env.update({"PPWIFI_SELF": f"{self.case}/wrap/ppwifi", "PPWIFI_REAL": f"{self.case}/lib/ppwifi"})

    def status(self, env=None):
        out = self.ppwifi("status", env=env).stdout
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    def jobs(self):
        """ppwifi's processes, a job's start included: spawn's fork runs setsid before the job itself
        (setsid "$SELF" __job ...), so a job is counted from the moment its command forks it."""
        return self.sh("/t/bb/pidof ppwifi setsid").stdout.split()

    def wait_settled(self, want=None, timeout=120):  # hang guard
        """Until no ppwifi job is left and the state is a resting one. A command forks its job before it returns, so
        once no job is left the state read after that look is the one the last job left."""
        end = time.time() + timeout
        while time.time() < end:
            st = self.status()
            if st.get("busy") == "0" and st.get("state") in ("on", "off", "stuck") and not self.jobs():
                st2 = self.status()
                if st2.get("busy") == "0" and st2.get("state") == st.get("state") and \
                        (want is None or st2.get("state") == want):
                    return st2
            time.sleep(0.2)
        ps = self.sh("/t/bb/ps -o pid,ppid,comm,args").stdout
        self.fail(f"not settled: {self.status()} jobs={self.jobs()} log:\n{self.log()}\n{self.cmds()}\n{ps}")

    def modules(self):
        with open(os.path.join(self.root, "proc", "modules")) as fh:
            return [line.split()[0] for line in fh if line.strip()]

    def procs(self):
        out = self.sh("/t/bb/pidof wpa_supplicant wpa_cli udhcpc").stdout.split()
        return out

    def log(self):
        p = os.path.join(self.root, "run", "paperplane", "wifi.log")
        return open(p).read() if os.path.exists(p) else ""

    def cmds(self):
        p = os.path.join(self.host, "commands.log")
        return open(p).read() if os.path.exists(p) else ""

    def assert_fully_off(self):
        self.assertEqual(self.modules(), [])
        self.assertEqual(self.procs(), [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "sys/class/net/wlan0")))
        self.assertNotIn("DOUBLE", self.cmds())
        self.assertNotIn("NOTLOADED", self.cmds())

    def pids(self, name):
        return self.sh(f"/t/bb/pidof {name}").stdout.split()

    def assert_stopped_for_power_off(self, since=0):
        """A power-off's off: no Wi-Fi process, the modules left loaded (no rmmod after the commands' line SINCE),
        state off."""
        self.assertEqual(self.procs(), [])
        self.assertFalse([c for c in self.cmds().splitlines()[since:] if c.startswith("rmmod ")], self.cmds())
        self.assertNotIn("DOUBLE", self.cmds())
        self.assertEqual(self.status()["state"], "off")

    def assert_on(self, dhcp=False):
        """On: the modules, wpa_supplicant and wpa_cli; udhcpc only once associated (dhcp)."""
        self.assertEqual(self.modules(), ["usbcore", "dwc2", "cfg80211", "rtl8xxxu"])
        end = time.time() + 60  # hang guard
        while True:
            got = [len(self.pids(n)) for n in ("wpa_supplicant", "wpa_cli", "udhcpc")]
            if got == [1, 1, 1 if dhcp else 0] or time.time() > end:
                break
            time.sleep(0.1)
        self.assertEqual(got, [1, 1, 1 if dhcp else 0], f"{self.log()}\n{self.cmds()}")

    def save_network(self):
        """A saved network in reach: wpa_supplicant (the stand-in) joins it 0.3 s after its start."""
        self.put(os.path.join(self.root, "fake/networks"), '"saved"\n')

    def wait_log(self, text, count=1, timeout=120):  # hang guard
        end = time.time() + timeout
        while time.time() < end:
            if self.log().count(text) >= count and not self.jobs():
                return self.log()
            time.sleep(0.1)
        self.fail(f"{text!r} x{count} never in the log:\n{self.log()}\n{self.cmds()}")

    def wait_text(self, read, text, timeout=120):  # hang guard: it ends when the text is there
        """Until read() holds text, jobs running or not."""
        end = time.time() + timeout
        while time.time() < end:
            if text in read():
                return
            time.sleep(0.05)
        self.fail(f"{text!r} never seen:\n{self.log()}\n{self.cmds()}")

    def wait_udhcpc_ready(self):
        """Until udhcpc's stand-in has set its traps (u.pid.traps: a TERM is then logged) and the clock ppwifi reads
        (/proc/uptime, 10 ms steps) has passed udhcpc's start (run/ppwifi/udhcpc_start): a CONNECTED from then on is
        newer than this udhcpc for dhcp_check."""
        run = f"{self.case}/root/run/ppwifi"
        r = self.sh(f"n=0; while [ $n -lt 1200 ]; do "  # hang guard: 60 s
                    f"s=; read -r s <{run}/udhcpc_start; read -r u _ </proc/uptime; u=${{u%.*}}${{u#*.}}0; "
                    f"[ -e {run}/udhcpc.pid.traps ] && [ -n \"$s\" ] && [ \"$u\" -gt \"$s\" ] && exit 0; "
                    "/t/bb/sleep 0.05; n=$((n + 1)); done; exit 1", timeout=120)
        self.assertEqual(r.returncode, 0, f"udhcpc never ready:\n{self.log()}\n{self.cmds()}")

    def reassociate(self):
        """The link drops and comes back (wpa_cli: DISCONNECTED, then CONNECTED)."""
        st = os.path.join(self.root, "fake/wpa_status")
        self.put(st, "wpa_state=DISCONNECTED\n")
        self.wait_summary(link="DISCONNECTED")
        self.put(st, "wpa_state=COMPLETED\nssid=saved\n")
        self.append(os.path.join(self.root, "fake/assoc"), "\n")

    def enabled_on_games(self):
        p = os.path.join(self.root, "mnt/games/PaperPlane/wifi/enabled")
        return open(p).read().strip() if os.path.exists(p) else None

    # ----------------------------------------------------------------- tests

    def test_unavailable_without_device_conf(self):
        self.remove(os.path.join(self.root, "etc/ppwifi/device.conf"))
        st = self.status()
        self.assertEqual(st["available"], "0")
        self.assertEqual(self.ppwifi("on").returncode, 2)
        for cmd in ("suspend", "resume", "shutdown", "boot", "off"):
            self.assertEqual(self.ppwifi(cmd).returncode, 0, cmd)
        self.assertEqual(self.cmds(), "")

    def test_on_then_off(self):
        self.assertEqual(self.ppwifi("on").returncode, 0)
        st = self.wait_settled("on")
        self.assert_on()
        self.assertEqual(st["want"], "on")
        self.assertEqual(st["enabled"], "1")
        self.assertEqual(self.enabled_on_games(), "1")
        self.assertIn("ctrl_interface=", open(os.path.join(self.root, "mnt/games/PaperPlane/wifi/wpa_supplicant.conf")).read())
        loads = [l.split()[1] for l in self.cmds().splitlines() if l.startswith("insmod ")]
        self.assertEqual(loads, ["usbcore", "dwc2", "cfg80211", "rtl8xxxu"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "run/ppwifi/active")))
        self.ppwifi("off")
        st = self.wait_settled("off")
        self.assert_fully_off()
        self.assertEqual(self.enabled_on_games(), "0")
        unloads = [l.split()[1] for l in self.cmds().splitlines() if l.startswith("rmmod ")]
        self.assertEqual(unloads, ["rtl8xxxu", "cfg80211", "dwc2", "usbcore"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppwifi/active")))
        self.assertRegex(self.log(), r"on done ms=\d+")
        self.assertRegex(self.log(), r"off done ms=\d+")

    def test_on_is_idempotent(self):
        self.ppwifi("on")
        self.wait_settled("on")
        self.ppwifi("on")
        self.ppwifi("on")
        self.wait_settled("on")
        self.assertEqual(self.cmds().count("insmod rtl8xxxu"), 1)
        self.assert_on()

    def test_off_when_off_does_nothing(self):
        self.ppwifi("off")
        self.wait_settled("off")
        self.assertNotIn("rmmod", self.cmds())
        self.assert_fully_off()

    def test_on_off_many_times(self):
        for _ in range(4):
            self.ppwifi("on")
            self.wait_settled("on")
            self.assert_on()
            self.ppwifi("off")
            self.wait_settled("off")
            self.assert_fully_off()
        self.assertEqual(self.cmds().count("insmod rtl8xxxu"), 4)
        self.assertEqual(self.cmds().count("rmmod rtl8xxxu"), 4)

    def test_rapid_requests_end_in_the_last_one(self):
        for word in ("on", "off", "on", "off", "on", "on", "off", "on"):
            self.ppwifi(word)
        self.wait_settled("on", timeout=60)
        self.assert_on()
        for word in ("off", "on", "off"):
            self.ppwifi(word)
        self.wait_settled("off", timeout=60)
        self.assert_fully_off()

    def test_off_during_a_slow_on(self):
        # The on holds the lock in its insmod until the test opens the gate: status answers busy=1 meanwhile, which
        # it could not if it waited for the lock (the on would have ended first).
        env = {"FAKE_INSMOD_GATE_rtl8xxxu": "1"}
        self.ppwifi("on", env=env)
        self.wait_text(self.cmds, "insmod rtl8xxxu")
        st = self.status()
        self.assertEqual(st["busy"], "1")
        self.ppwifi("off", env=env)
        self.put(os.path.join(self.root, "fake/insmod_gate"), "")
        self.wait_settled("off")
        self.assert_fully_off()
        self.assertEqual(self.enabled_on_games(), "0")

    def test_insmod_timeout_ends_fully_off(self):
        env = {"FAKE_INSMOD_SLEEP_rtl8xxxu": "30"}
        self.ppwifi("on", env=env)
        st = self.wait_settled(timeout=40)
        self.assertEqual(st["state"], "off")
        self.assertIn("insmod rtl8xxxu timed out", st.get("error", ""))
        self.assert_fully_off()
        self.assertIsNone(self.enabled_on_games())

    def test_insmod_failure_ends_fully_off(self):
        self.ppwifi("on", env={"FAKE_INSMOD_FAIL_cfg80211": "1"})
        st = self.wait_settled("off")
        self.assertIn("insmod cfg80211 failed", st.get("error", ""))
        self.assert_fully_off()

    def test_no_interface_ends_fully_off(self):
        self.ppwifi("on", env={"FAKE_NO_IFACE": "1"})
        st = self.wait_settled("off")
        self.assertIn("no wlan0", st.get("error", ""))
        self.assert_fully_off()

    def test_wpa_supplicant_failure_ends_fully_off(self):
        self.ppwifi("on", env={"FAKE_WPA_FAIL": "1"})
        st = self.wait_settled("off")
        self.assertIn("wpa_supplicant", st.get("error", ""))
        self.assert_fully_off()
        self.ppwifi("on", env={"FAKE_WPA_NO_SOCKET": "1"})
        st = self.wait_settled("off")
        self.assert_fully_off()

    def test_hung_rmmod_is_bounded_and_reported_stuck(self):
        self.ppwifi("on")
        self.wait_settled("on")
        env = {"FAKE_RMMOD_HANG_rtl8xxxu": "1"}
        t0 = time.time()
        r = self.ppwifi("suspend", env=env)
        took = time.time() - t0
        self.assertEqual(r.returncode, 1)
        self.assertLess(took, 8, "suspend must stay inside its budget")
        st = self.status()
        self.assertEqual(st["state"], "stuck")
        self.assertIn("rmmod rtl8xxxu did not end", st.get("error", ""))
        self.assertEqual(self.procs(), [], "the daemons go even when a module can't")
        # Nothing loads again until a reboot. A power-off unloads nothing, so the module that would not go does not
        # matter to it: off, no rmmod tried again.
        self.ppwifi("resume")
        self.ppwifi("on")
        self.wait_log("refused: stuck until reboot")
        self.assertEqual(self.cmds().count("insmod rtl8xxxu"), 1)
        tries = self.cmds().count("rmmod rtl8xxxu")
        t0 = time.time()
        r = self.ppwifi("shutdown", env=env)
        self.assertLess(time.time() - t0, 8)
        self.assertEqual(r.returncode, 0, self.log())
        self.assertEqual(self.cmds().count("rmmod rtl8xxxu"), tries)

    def test_run_bounded_leaves_a_task_stuck_in_the_kernel(self):
        # A task in state D survives KILL. alive() reads the state from /proc/PID/stat ...
        fake = os.path.join(self.host, "fakeproc")
        for pid, state in (("100", "D"), ("101", "Z"), ("102", "S")):
            os.makedirs(os.path.join(fake, pid))
            self.put(os.path.join(fake, pid, "stat"), f"{pid} (rmmod) {state} 1 1 1\n")
        src = dict(self.env, PPWIFI_SOURCE_ONLY="1")
        r = self.sh(f". {self.case}/lib/ppwifi; for p in 100 101 102 103; do alive $p && echo $p=alive || echo $p=gone; done",
                    dict(src, PPWIFI_PIDPROC=f"{self.case}/fakeproc"))
        self.assertEqual(r.stdout.split(), ["100=alive", "101=gone", "102=alive", "103=gone"], r.stderr)
        # ... and run_bounded, given a task that stays alive after KILL, returns at its limit
        # with the pid left behind, never waiting for it.
        t0 = time.time()
        r = self.sh(f". {self.case}/lib/ppwifi; alive() {{ return 0; }}; "
                    "run_bounded 5 /t/bb/sleep 30; echo rc=$? left=$LEFT timed_out=$TIMED_OUT", src)
        self.assertLess(time.time() - t0, 30, "back before the task it left could end")  # bound: the 30 s task it leaves running
        self.assertRegex(r.stdout, r"rc=125 left=\d+ timed_out=1", r.stderr)
        r = self.sh(f". {self.case}/lib/ppwifi; run_bounded 5 /t/bb/sleep 30; echo rc=$? timed_out=$TIMED_OUT", src)
        self.assertIn("rc=124 timed_out=1", r.stdout)
        r = self.sh(f". {self.case}/lib/ppwifi; run_bounded 50 /t/bb/sh -c 'exit 126'; echo rc=$? timed_out=$TIMED_OUT", src)
        self.assertIn("rc=126 timed_out=0", r.stdout, "a program's own status is not a timeout")

    def test_suspend_while_connecting_then_resume(self):
        env = {"FAKE_INSMOD_SLEEP_dwc2": "0.8", "FAKE_INSMOD_SLEEP_rtl8xxxu": "0.8"}
        self.ppwifi("on", env=env)
        self.wait_text(self.cmds, "insmod dwc2")  # the suspend comes during the on's slow insmod
        t0 = time.time()
        r = self.ppwifi("suspend", env=env)
        self.assertLess(time.time() - t0, 8)
        self.assertEqual(r.returncode, 0, self.log())
        self.assert_fully_off()
        st = self.status()
        self.assertEqual(st["resume_pending"], "1")
        self.assertEqual(st["asleep"], "1")
        self.assertIsNone(self.enabled_on_games(), "a sleep never changes the saved choice")
        # Nothing may load while asleep, even a late boot request with "on" saved.
        self.mkdir(os.path.join(self.root, "mnt/games/PaperPlane/wifi"))
        self.put(os.path.join(self.root, "mnt/games/PaperPlane/wifi/enabled"), "1\n")
        self.ppwifi("boot")
        self.wait_settled()
        self.assertEqual(self.modules(), [])
        self.ppwifi("resume")
        self.wait_settled("on")
        self.assert_on()
        st = self.status()
        self.assertEqual(st["resume_pending"], "0")
        self.assertNotIn("asleep", st)

    def test_suspend_when_on_and_resume(self):
        self.ppwifi("on")
        self.wait_settled("on")
        r = self.ppwifi("suspend")
        self.assertEqual(r.returncode, 0)
        self.assert_fully_off()
        self.assertEqual(self.enabled_on_games(), "1")
        self.ppwifi("resume")
        self.wait_settled("on")
        self.assert_on()
        self.assertRegex(self.log(), r"suspend ms=\d+ was=on result=off")

    def test_resume_when_it_was_off(self):
        r = self.ppwifi("suspend")
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("suspend ms=", self.log(), "nothing was on: it returns before any step")
        self.ppwifi("resume")
        st = self.wait_settled()
        self.assertEqual(st["state"], "off")
        self.assertEqual(st["resume_pending"], "0")
        self.assertEqual(self.cmds(), "")

    def test_shutdown_keeps_the_saved_choice(self):
        """A power-off: the processes stopped, the interface down, the modules left loaded (the power goes next), the
        saved choice kept; nothing starts again."""
        self.ppwifi("on")
        self.wait_settled("on")
        t0 = time.time()
        r = self.ppwifi("shutdown")
        self.assertLess(time.time() - t0, 6)
        self.assertEqual(r.returncode, 0)
        self.assert_stopped_for_power_off()
        self.assertEqual(self.modules(), ["usbcore", "dwc2", "cfg80211", "rtl8xxxu"])
        self.assertIn("ip link set wlan0 down", self.cmds())
        self.assertRegex(self.log(), r"off done ms=\d+ src=shutdown .* rmmod_ms=kept\n")
        self.assertEqual(self.enabled_on_games(), "1")
        self.assertEqual(self.ppwifi("on").returncode, 1, "no new start once shutting down")
        self.ppwifi("resume")
        self.wait_settled()
        self.assertEqual(self.cmds().count("insmod rtl8xxxu"), 1)

    def test_boot_starts_only_when_saved_on(self):
        self.assertEqual(self.ppwifi("boot").returncode, 0)
        self.wait_settled()
        self.assertEqual(self.cmds(), "")
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppwifi")))
        self.mkdir(os.path.join(self.root, "mnt/games/PaperPlane/wifi"))
        self.put(os.path.join(self.root, "mnt/games/PaperPlane/wifi/enabled"), "1\n")
        self.ppwifi("boot")
        self.wait_settled("on")
        self.assert_on()
        self.assertIn("src=boot", self.log())

    def test_boot_on_is_for_this_boot_only(self):
        # The reboot test's Wi-Fi cycle (reboottest): on now, the saved choice untouched.
        self.assertEqual(self.ppwifi("boot", "on").returncode, 0)
        st = self.wait_settled("on")
        self.assert_on()
        self.assertEqual(st["requested_by"], "reboottest")
        self.assertIsNone(self.enabled_on_games(), "nothing saved")
        self.assertIn("boot reboottest=on", self.log())
        self.assertIn("src=reboottest", self.log())
        self.ppwifi("shutdown")
        self.assertIsNone(self.enabled_on_games())

    def test_activity_shows_an_on_in_progress_and_shutdown_logs_it(self):
        r = self.ppwifi("activity")
        self.assertIn("state=off want=off", r.stdout)
        self.assertIn("lock=free", r.stdout)
        self.assertIn("modules=none", r.stdout)
        self.assertEqual(self.ppwifi("shutdown").returncode, 0)
        self.assertIn("shutdown ms=0 result=nothing_running", self.log())
        self.remove(os.path.join(self.root, "run/ppwifi/shutdown"))
        # An "on" caught in its insmod, as a quick reboot would catch it.
        self.looked()
        self.ppwifi("on", env={"FAKE_INSMOD_HOLD_dwc2": "2"})
        end = time.time() + 60  # hang guard
        out = ""
        while time.time() < end:
            out = self.ppwifi("activity").stdout
            # dwc2's (the slow one here); under load a look can also catch usbcore's, the one before it.
            if re.search(r"process=insmod pid=\d+ args=dwc2\.ko", out):
                break
            time.sleep(0.1)
        self.assertRegex(out, r"process=insmod pid=\d+ args=dwc2\.ko")
        self.assertRegex(out, r"lock=held pid=\d+")
        self.assertIn("state=starting want=on requested_by=user", out)
        self.assertIn("modules=usbcore", out)
        self.assertIn("interface=absent", out)
        self.assertEqual(self.ppwifi("shutdown").returncode, 0)
        # The insmods and rmmods running then, one or more (under load usbcore's can still be ending beside dwc2's).
        self.assertRegex(self.log(), r"shutdown start state=(starting|stopping) modules=usbcore[^\n]* insmod_rmmod=\d+(?: \d+)* "
                                     r"lock=held:\d+")
        self.assertRegex(self.log(), r"off done ms=\d+ src=shutdown wait_ms=\d+")
        self.assert_stopped_for_power_off()

    def wifi_step(self, env=None):
        """boot.sh's Wi-Fi step (wifi_timer, about 2 s after the first frame), with the image's files."""
        script = (f". {self.case}/lib/common.sh; "
                  f"eval \"$(/t/bb/sed -n '/^wifi_after_first_frame()/,/^}}/p;/^wifi_timer()/,/^}}/p' {self.case}/lib/boot.sh)\"; "
                  "wifi_timer; echo rc=$?")
        return self.sh(script, dict(self.env, **(env or {})))

    def test_shutdown_during_the_boot_wifi_start(self):
        # Saved on; a reboot asked for while the boot's start is in its insmod (a quick reboot
        # from the menu about 2 s after the first frame).
        self.mkdir(os.path.join(self.root, "mnt/games/PaperPlane/wifi"))
        self.put(os.path.join(self.root, "mnt/games/PaperPlane/wifi/enabled"), "1\n")
        env = {"FAKE_INSMOD_HOLD_dwc2": "2"}
        self.looked()
        self.assertIn("rc=0", self.wifi_step(env).stdout)
        self.assertTrue(os.path.exists(os.path.join(self.root, "run/paperplane/t_wifi_timer")))
        end = time.time() + 60  # hang guard
        while time.time() < end and "insmod dwc2" not in self.cmds():
            time.sleep(0.05)
        self.assertIn("insmod dwc2", self.cmds())
        t0 = time.time()
        # The seized lock and the off are what this checks; the 5 s budget is test_wifi_timing's (alone). Beside an
        # image build the lock's 10 looks alone took 15 s of the container's clock, past the budget, so the off was
        # cut short: a budget of 60 s here.
        self.assertEqual(self.ppwifi("shutdown", env=dict(env, PPWIFI_SHUTDOWN_BUDGET="600")).returncode, 0, self.log())
        # The host's clock only catches a hang.
        self.assertLess(time.time() - t0, 120)  # hang guard: far past the steps it waits for
        log = self.log()
        self.assertIn("boot saved=on", log)
        self.assertRegex(log, r"shutdown start state=starting modules=usbcore[^\n]* insmod_rmmod=\d+(?: \d+)* lock=held:\d+")
        self.assertRegex(log, r"lock seized from=\d+")
        self.assertRegex(log, r"off done ms=\d+ src=shutdown wait_ms=\d+ ")
        self.assertIn("shutdown ms=", log)
        self.assertEqual(self.jobs(), [], "the boot's job is gone")
        # Nothing the boot's job started can still change a module.
        end = time.time() + 60  # hang guard
        while self.pids("insmod rmmod") and time.time() < end:
            time.sleep(0.05)
        self.assert_stopped_for_power_off()
        self.assertNotIn("insmod cfg80211", self.cmds(), "the start went no further")
        self.assertEqual(self.enabled_on_games(), "1", "the saved choice stays")
        # A step that comes after the shutdown started starts nothing.
        self.put(os.path.join(self.root, "run/paperplane/shutting_down"), "reboot\n")
        self.remove(os.path.join(self.root, "run/paperplane/t_wifi_timer"))
        before = self.cmds()
        self.assertIn("rc=0", self.wifi_step().stdout)
        self.wait_settled()
        self.assertEqual(self.cmds(), before)
        # And a "boot" that slips in just after ppwifi shutdown is refused by ppwifi itself.
        self.remove(os.path.join(self.root, "run/paperplane/shutting_down"))
        self.ppwifi("boot")
        self.wait_log("on refused src=boot why=shutdown")
        self.assertEqual(self.cmds(), before)
        self.assertIn("on refused src=boot why=shutdown", self.log())

    def test_boot_timer_does_no_work_when_off(self):
        # boot.sh's wifi_after_first_frame, with the image's files: builtins only.
        script = (f". {self.case}/lib/common.sh; "
                  f"eval \"$(/t/bb/sed -n '/^wifi_after_first_frame()/,/^}}/p' {self.case}/lib/boot.sh)\"; "
                  "wifi_after_first_frame; echo rc=$?")
        r = self.sh(script, self.env)
        self.assertIn("rc=0", r.stdout)
        self.assertEqual(self.cmds(), "")
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppwifi")))

    def test_frontend_without_sleep_hook_refuses_on(self):
        self.write_conf(0)
        self.ppwifi("on")
        st = self.wait_settled("off")
        self.assertIn("does not call ppwifi suspend", st.get("error", ""))
        self.assertEqual(st["sleep_hook"], "0")
        self.assertNotIn("insmod", self.cmds())

    def test_stale_lock_is_broken(self):
        self.mkdir(os.path.join(self.root, "run/ppwifi/lock"))
        self.put(os.path.join(self.root, "run/ppwifi/lock/pid"), "999999\n")
        self.ppwifi("on")
        self.wait_settled("on")
        self.assertIn("lock stale holder=999999 broken", self.log())

    def test_scan_connect_list_forget(self):
        self.ppwifi("on")
        self.wait_settled("on")
        self.ppwifi("scan")
        end = time.time() + 60  # hang guard
        while time.time() < end and not self.status().get("scan", "").startswith("done"):
            time.sleep(0.2)
        self.assertTrue(self.status()["scan"].startswith("done count=3"), self.status())
        lines = self.ppwifi("scan_results").stdout.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0].split("\t")[4], "home")
        self.ppwifi("connect", "home net", "pass word 1")
        end = time.time() + 60  # hang guard
        while time.time() < end and not self.status().get("connect", "").startswith("ok"):
            time.sleep(0.2)
        st = self.status()
        self.assertTrue(st["connect"].startswith("ok"), st)
        end = time.time() + 60  # hang guard
        while time.time() < end and "ip" not in self.status():
            time.sleep(0.2)
        self.assertEqual(self.status().get("ip"), "192.0.2.20/24")
        self.assertIn("nameserver 192.0.2.1", open(os.path.join(self.root, "run/ppwifi/resolv.conf")).read())
        self.assertIn("ip -4 route add default via 192.0.2.1 dev wlan0", self.cmds())
        self.assertIn(f"set_network 0 ssid {b'home net'.hex()}", self.cmds())
        self.assertNotIn("pass word", self.cmds() + self.log() + self.status_text())
        self.assertIn("save_config", self.cmds())
        self.ppwifi("forget", "home net")
        self.wait_log("forget id=")
        self.assertIn("remove_network 0", self.cmds())
        self.ppwifi("off")
        self.wait_settled("off")
        self.assert_fully_off()

    def status_text(self):
        return self.ppwifi("status").stdout

    def test_connect_refuses_bad_input(self):
        self.ppwifi("on")
        self.wait_settled("on")
        # Each refusal's own line, counted, then the status it left.
        self.ppwifi("connect", "x" * 33, "password")
        self.wait_log("connect failed reason=bad_ssid")
        self.assertIn("reason=bad_ssid", self.status()["connect"])
        self.ppwifi("connect", "home", "short")
        self.wait_log("connect failed reason=bad_password")
        self.assertIn("reason=bad_password", self.status()["connect"])
        self.assertIn("8 to 63", self.log())
        n = 1
        for bad in ("", "abc", "ABCD", "zz", "00" * 33):
            self.ppwifi("connect_hex", bad, "password1")
            if bad:  # an empty name is the command's usage error: no job, no line
                n += 1
                self.wait_log("connect failed reason=bad_ssid", count=n)
            self.assertIn("reason=bad_ssid", self.status().get("connect", "") + "reason=bad_ssid" * (bad == ""), bad)
        self.ppwifi("connect_hex", "686f6d65", "")
        self.wait_log("connect failed reason=bad_password", count=2)
        self.assertIn("reason=bad_password", self.status()["connect"])
        self.ppwifi("off")
        self.wait_settled("off")

    def test_list_reads_the_saved_file_while_off(self):
        self.mkdir(os.path.join(self.root, "mnt/games/PaperPlane/wifi"))
        self.put(os.path.join(self.root, "mnt/games/PaperPlane/wifi/wpa_supplicant.conf"), 'ctrl_interface=/run/ppwifi/wpa\nnetwork={\n\tssid="home"\n\tpsk="secret12"\n}\n')
        out = self.ppwifi("list").stdout
        self.assertEqual(out.strip(), 'ssid="home"')

    def test_conf_gets_our_control_socket(self):
        self.mkdir(os.path.join(self.root, "mnt/games/PaperPlane/wifi"))
        path = os.path.join(self.root, "mnt/games/PaperPlane/wifi/wpa_supplicant.conf")
        self.put(path, 'ctrl_interface=/var/run/wpa_supplicant\nupdate_config=1\nnetwork={\n\tssid="home"\n}\n')
        self.ppwifi("on")
        self.wait_settled("on")
        text = open(path).read()
        self.assertTrue(text.startswith(f"ctrl_interface={self.case}/root/run/ppwifi/wpa\n"), text)
        self.assertNotIn("/var/run/wpa_supplicant", text)
        self.assertIn('ssid="home"', text)
        self.ppwifi("off")
        self.wait_settled("off")

    def test_selftest_runs_and_retires_the_password(self):
        test_file = os.path.join(self.root, "mnt/games/PaperPlane/wifi-test.txt")
        with open(test_file, "w") as fh:
            fh.write("ssid=home\r\npsk=secret123\r\ncycles=3\r\nleave=on\r\nsamples=1\r\n")
        self.ppwifi("boot")
        end = time.time() + 90
        while time.time() < end and "selftest result=" not in self.log():
            time.sleep(0.5)
        log = self.log()
        self.assertIn("selftest result=pass cycles_ok=3 cycles_failed=0 of=3 leave=on", log, log + self.cmds())
        for phase in ("off_before", "on_connected", "off_after"):
            self.assertIn(f"selftest sample phase={phase} n=0 current_ua=-412000", log)
        self.assertIn("selftest scan ssids=3", log)
        self.assertRegex(log, r"selftest lease ms=\d+ gateway=set")
        self.assertNotIn("192.0.2.", log)
        self.assertIn("selftest ping gateway rc=0", log)
        self.assertEqual(log.count("selftest verify off=yes"), 4)
        self.assertFalse(os.path.exists(test_file))
        done = open(os.path.join(self.root, "mnt/games/PaperPlane/wifi-test-done.txt")).read()
        self.assertIn("psk=(removed after reading)", done)
        self.assertNotIn("secret123", done + log + self.cmds())
        st = self.wait_settled("on")
        self.assertEqual(st["enabled"], "1")
        self.assert_on(dhcp=True)

    def test_selftest_is_cancelled_by_a_sleep(self):
        test_file = os.path.join(self.root, "mnt/games/PaperPlane/wifi-test.txt")
        with open(test_file, "w") as fh:
            fh.write("ssid=home\npsk=secret123\ncycles=10\nsamples=2\n")
        self.ppwifi("boot")
        end = time.time() + 60  # hang guard
        while time.time() < end and "selftest sample phase=on_connected" not in self.log():
            time.sleep(0.2)
        t0 = time.time()
        r = self.ppwifi("suspend")
        self.assertLess(time.time() - t0, 8)
        self.assertEqual(r.returncode, 0)
        self.assert_fully_off()
        end = time.time() + 60  # hang guard
        while time.time() < end and "selftest result=" not in self.log():
            time.sleep(0.2)
        self.assertIn("selftest result=cancelled", self.log())
        self.ppwifi("resume")
        self.wait_settled()
        self.assert_fully_off()

    def test_dhcp_script(self):
        env = dict(self.env, interface="wlan0", ip="198.51.100.3", subnet="255.255.255.0", router="198.51.100.1 198.51.100.2",
                   dns="203.0.113.53 203.0.113.54", domain="lan", lease="600")
        self.mkdir(os.path.join(self.root, "run/ppwifi"))
        r = self.sh(f"{self.case}/lib/ppwifi-dhcp.sh bound", env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ip -4 addr add 198.51.100.3/24 dev wlan0", self.cmds())
        self.assertIn("ip -4 route add default via 198.51.100.1 dev wlan0", self.cmds())
        self.assertEqual(open(os.path.join(self.root, "run/ppwifi/resolv.conf")).read(),
                         "search lan\nnameserver 203.0.113.53\nnameserver 203.0.113.54\n")
        self.assertIn("dhcp bound ip=set prefix=24 router=set", self.log())
        self.sh(f"{self.case}/lib/ppwifi-dhcp.sh deconfig", env)
        self.assertEqual(open(os.path.join(self.root, "run/ppwifi/resolv.conf")).read(), "")
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppwifi/lease")))

    def off_line(self):
        lines = [l for l in self.log().splitlines() if " off done " in l or " off STUCK " in l]
        self.assertTrue(lines, self.log())
        return lines[-1]

    def test_off_stops_wpa_cli_and_udhcpc_before_wpa_supplicant(self):
        # With the V4's own facts (PP_WIFI_KEEP_LEASE 1) a person's off KILLs udhcpc first (dhcp_keep: no release),
        # then stops wpa_cli, then wpa_supplicant. With the switch off (also the path a release takes) wpa_cli and
        # udhcpc get TERM before wpa_supplicant.
        for keep in (True, False):
            with self.subTest(keep_lease=keep):
                if not keep:
                    self.tearDown()
                    self.setUp()
                    self.set_facts(on=("PP_WIFI_ASK_ADDRESS", "PP_WIFI_CHANNEL_FIRST"))
                self.save_network()
                self.ppwifi("on")
                self.wait_log("dhcp start")
                self.assert_on(dhcp=True)
                self.ppwifi("off")
                self.wait_settled("off")
                self.assert_fully_off()
                cmds = self.cmds()
                for name in ("wpa_cli", "udhcpc") if not keep else ("wpa_cli",):
                    self.assertLess(cmds.index(f"TERM {name}"), cmds.index("TERM wpa_supplicant"), cmds)
                self.assertNotIn("wpa_cli waits for DETACH", cmds)
                line = self.off_line()
                self.assertRegex(line, r" off done ms=\d+ src=user ran=\S+ killed=none helpers_ms=\d+ "
                                       r"disc=\S+ wpa_ms=\d+ slow_exit=none ip_ms=\d+ rmmod_ms=rtl8xxxu:\d+,cfg80211:\d+,dwc2:\d+,usbcore:\d+$")
                ran = re.search(r"ran=(\S+)", line).group(1).split(",")
                if keep:
                    self.assertNotIn("TERM udhcpc", cmds)
                    self.assertIn("dhcp_keep lease=", self.log())
                    self.assertLess(self.log().index("dhcp_keep lease="), self.log().index(" off done "))
                    self.assertEqual(sorted(ran), ["wpa_cli", "wpa_supplicant"])
                else:
                    self.assertNotIn("dhcp_keep", self.log())
                    self.assertEqual(sorted(ran), ["udhcpc", "wpa_cli", "wpa_supplicant"])
                # No wait for a KILL: killed=none above, and no helper got one.
                self.assertNotIn("KILL wpa_cli", cmds)

    def test_dhcp_keep_waits_for_the_killed_udhcpc(self):
        """dhcp_keep waits for the udhcpc it KILLed, so the helpers' stop does not find it still exiting and the off
        line's ran= does not name it. Here udhcpc outlives its KILL for 5 of dhcp_keep's own 0.01 s looks, counted in
        ppwifi's process: with the wait, it is gone before the helpers' stop; without it, that stop finds it
        (ran=udhcpc,...), and the held KILL never ends."""
        self.looked(r'''
kill() {
    local p
    if [ "$1" != -KILL ]; then command kill "$@"; return; fi
    shift
    for p in "$@"; do
        comm_of "$p"
        if [ "$COMM" = udhcpc ] && [ ! -e "$FAKE/udhcpc_kill" ] && [ ! -e "$FAKE/udhcpc_done" ]; then
            echo "KILL udhcpc sent" >>"$TLOG"; echo "$p" >"$FAKE/udhcpc_kill"; : >"$FAKE/udhcpc_looks"
        else
            command kill -KILL "$p"
        fi
    done
    return 0
}
sleep() {
    local x p
    if [ "$1" = 0.01 ] && [ -e "$FAKE/udhcpc_kill" ]; then
        printf . >>"$FAKE/udhcpc_looks"; x=; read -r x <"$FAKE/udhcpc_looks"
        if [ "${#x}" -ge 5 ]; then
            read -r p <"$FAKE/udhcpc_kill"; : >"$FAKE/udhcpc_done"; rm -f "$FAKE/udhcpc_kill"
            echo "KILL udhcpc ends" >>"$TLOG"; command kill -KILL "$p"
        fi
    fi
    command sleep "$@"
}
''')
        self.save_network()
        self.ppwifi("on")
        self.wait_log("dhcp start")
        self.assert_on(dhcp=True)
        self.ppwifi("off")
        self.wait_settled("off")
        cmds = self.cmds()
        self.assertIn("KILL udhcpc sent", cmds)
        self.assertIn("KILL udhcpc ends", cmds, self.log())
        self.assertLess(cmds.index("KILL udhcpc ends"), cmds.index("TERM wpa_cli"), cmds)
        line = self.off_line()
        self.assertEqual(sorted(re.search(r"ran=(\S+)", line).group(1).split(",")), ["wpa_cli", "wpa_supplicant"], line)
        self.assert_fully_off()

    def test_shutdown_with_every_step_hung_ends_within_its_budget(self):
        """The power-off's worst case, with the device's own limits: ppwifi's lock held by a live
        job (seize_lock), an insmod still running, udhcpc and wpa_supplicant ignoring TERM and wpa_supplicant outliving
        its KILL; an rmmod that would hang is never run (a power-off unloads nothing). The shutdown ends within its
        budget and shutdown.sh's RADIO_SLACK (0.5 s), on the
        container's clock. A timing job (test_wifi_timing, alone)."""
        self.slow_kill("never")
        dev = {k: "" for k in ("PPWIFI_T_INSMOD", "PPWIFI_T_STOP", "PPWIFI_T_STOP_HELPERS", "PPWIFI_T_RMMOD",
                               "PPWIFI_T_CMD")}
        env = dict(dev, FAKE_WPA_IGNORE_TERM="1", FAKE_UDHCPC_IGNORE_TERM="1")
        self.save_network()
        self.ppwifi("on", env=env)
        self.wait_log("dhcp start")
        self.assert_on(dhcp=True)
        r = self.sh(f"/t/bb/mkdir {self.case}/root/run/ppwifi/lock && "
                    f"{{ /t/bb/sleep 600 </dev/null >/dev/null 2>&1 & echo $! >{self.case}/root/run/ppwifi/lock/pid; }} && "
                    f"{{ FAKE_INSMOD_SLEEP_dummy=600 {self.case}/stubs/insmod {self.case}/dummy.ko </dev/null >/dev/null 2>&1 & }}",
                    self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        budget = 30
        e = dict(self.env, **env, FAKE_RMMOD_HANG_rtl8xxxu="1", PPWIFI_SHUTDOWN_BUDGET=str(budget))
        r = self.sh(f"a=$(/t/bb/cut -d' ' -f1 /proc/uptime); {self.env['PPWIFI_SELF']} shutdown; rc=$?; "
                    "b=$(/t/bb/cut -d' ' -f1 /proc/uptime); echo \"$a $b $rc\"", e, timeout=120)
        a, b, rc = r.stdout.split()
        took = float(b) - float(a)
        log = self.log()
        self.sh("/t/bb/killall -KILL sleep insmod 2>/dev/null; true")
        self.assertEqual(rc, "1", log)
        self.assertIn("lock seized", log)
        self.assertRegex(log, r"off STUCK .* src=shutdown ")
        self.assertLess(took, budget / 10 + 0.5, log)

    def test_shutdown_s_lock_waits_are_within_its_budget(self):
        """seize_lock's two waits: for the holder's lock, then, after its KILL, for a lock taken again
        by someone else, both within the shutdown's budget. Counted, not timed: a stand-in mkdir answers "held" at
        every try for ppwifi's lock once the seize removed it (the holder's successor), and each try is counted. With a
        0.3 s budget there are a few at most; the uncapped waits made 11 each."""
        self.looked(r'''
mkdir() {
    if [ "$1" = "$LOCK" ]; then
        echo "lock try" >>"$TLOG"
        if [ ! -d "$LOCK" ]; then echo "lock retaken" >>"$TLOG"; return 1; fi
    fi
    command mkdir "$@"
}
''')
        r = self.sh(f"/t/bb/mkdir -p {self.case}/root/run/ppwifi && /t/bb/mkdir {self.case}/root/run/ppwifi/lock && "
                    f"{{ /t/bb/sleep 600 </dev/null >/dev/null 2>&1 & echo $! >{self.case}/root/run/ppwifi/lock/pid; }}",
                    self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.ppwifi("shutdown", env={"PPWIFI_SHUTDOWN_BUDGET": "3"})
        self.sh("/t/bb/killall -KILL sleep 2>/dev/null; true")
        cmds = self.cmds()
        self.assertIn("lock seized", self.log())
        self.assertIn("lock retaken", cmds)
        self.assertLessEqual(cmds.count("lock try"), 5, cmds)

    def test_a_sleep_whose_budget_a_slow_step_spent_still_ends_off(self):
        """Suspend's budget is for steps that hang. Once a slow step has spent it (here a wpa_supplicant that ignores
        TERM, KILLed after T_STOP, with a 0.1 s budget), each step after it still gets its try (T_TRY; 2 s here for
        the stand-ins on a busy host), so the off ends off, not stuck, with every module unloaded. rtl8xxxu's rmmod takes
        0.3 s: more than run_bounded's first looks (0.1 s), so a step left no time once the budget is spent (no try)
        would be KILLed and end stuck."""
        env = {"FAKE_WPA_IGNORE_TERM": "1"}
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        r = self.ppwifi("suspend", env=dict(env, FAKE_RMMOD_SLEEP_rtl8xxxu="0.3", PPWIFI_SUSPEND_BUDGET="1", PPWIFI_T_TRY="20"))
        self.assertEqual(r.returncode, 0, self.log())
        self.assertRegex(self.off_line(), r" off done ms=\d+ src=suspend .*killed=\S*wpa_supplicant.* "
                                         r"rmmod_ms=rtl8xxxu:\d+,cfg80211:\d+,dwc2:\d+,usbcore:\d+$")
        self.assertNotIn("no time left", self.log())
        self.assertRegex(self.log(), r"suspend ms=\d+ was=on result=off")
        self.assert_fully_off()

    def test_a_module_loaded_again_during_a_sleep_s_off_gets_one_more_pass(self):
        """A Wi-Fi module loaded again by someone else after its unload in a sleep's off: one more
        pass, logged reloaded=, and the off ends off. The rmmod of dwc2 loads cfg80211 again."""
        self.ppwifi("on")
        self.wait_settled("on")
        r = self.ppwifi("suspend", env={"FAKE_RMMOD_RELOAD_dwc2": "cfg80211"})
        self.assertEqual(r.returncode, 0, self.log())
        self.assertIn("reload cfg80211", self.cmds())
        self.assertRegex(self.off_line(), r" off done ms=\d+ src=suspend .* "
                                         r"rmmod_ms=rtl8xxxu:\d+,cfg80211:\d+,dwc2:\d+,usbcore:\d+,cfg80211:\d+ "
                                         r"reloaded=cfg80211$")
        self.assert_fully_off()

    def test_a_sleep_whose_rmmod_hangs_ends_stuck_within_its_budget_and_try(self):
        """At a sleep a hung rmmod with the device's T_RMMOD (5 s) is KILLed at suspend's budget (2 s
        here), and its KILL wait is its try (T_TRY, 0.5 s): stuck within the budget, the try and 0.5 s, on the
        container's clock. A timing job (test_wifi_timing, alone)."""
        self.ppwifi("on")
        self.wait_settled("on")
        budget = 20
        e = dict(self.env, FAKE_RMMOD_HANG_rtl8xxxu="1", PPWIFI_T_RMMOD="", PPWIFI_SUSPEND_BUDGET=str(budget))
        r = self.sh(f"a=$(/t/bb/cut -d' ' -f1 /proc/uptime); {self.env['PPWIFI_SELF']} suspend; rc=$?; "
                    "b=$(/t/bb/cut -d' ' -f1 /proc/uptime); echo \"$a $b $rc\"", e, timeout=120)
        a, b, rc = r.stdout.split()
        log = self.log()
        self.assertEqual(rc, "1", log)
        self.assertRegex(self.off_line(), r" off STUCK .* src=suspend .*why=rmmod rtl8xxxu did not end")
        self.assertLess(float(b) - float(a), budget / 10 + 0.5 + 0.5, log)

    def test_off_kills_a_wpa_cli_that_waits_and_logs_it(self):
        # What the old order did: wpa_cli waiting for a DETACH reply that never comes.
        env = {"FAKE_WPA_CLI_HANG": "1"}
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        t0 = time.time()
        self.ppwifi("off", env=env)
        self.wait_settled("off")
        took = time.time() - t0
        self.assert_fully_off()
        self.assertIn("wpa_cli waits for DETACH", self.cmds())
        line = self.off_line()
        self.assertIn("killed=wpa_cli ", line)
        self.assertGreaterEqual(int(re.search(r"helpers_ms=(\d+)", line).group(1)), 900)
        # Bounded by T_STOP_HELPERS, in ppwifi's own looks (stop_named); the host's clock only catches a hang.
        self.assertLess(took, 30)  # hang guard: bounded by T_STOP_HELPERS in ppwifi's own looks

    def test_off_gives_wpa_supplicant_0_3_s_then_kills_it(self):
        # The device's case (runs 2 to 4): wpa_supplicant outlives TERM. The default T_STOP.
        env = {"FAKE_WPA_IGNORE_TERM": "1", "PPWIFI_T_STOP": ""}
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        self.assert_on()
        r = self.ppwifi("suspend", env=env)
        self.assertEqual(r.returncode, 0, self.log())
        self.assert_fully_off()
        cmds = self.cmds()
        self.assertIn("TERM wpa_supplicant ignored", cmds)
        line = self.off_line()
        self.assertRegex(line, r" off done ms=\d+ src=suspend ran=\S+ killed=wpa_supplicant helpers_ms=\d+ "
                               r"disc=\S+ wpa_ms=\d+ slow_exit=none ip_ms=\d+ rmmod_ms=rtl8xxxu:\d+,cfg80211:\d+,dwc2:\d+,usbcore:\d+$")
        wpa_ms = int(re.search(r"wpa_ms=(\d+)", line).group(1))
        self.assertGreaterEqual(wpa_ms, 300, "TERM, then 0.3 s")
        self.assertLess(wpa_ms, 1000, "not the old 1.5 s")
        # The KILL came after the TERM, and the modules went only after both.
        self.assertLess(cmds.index("TERM wpa_supplicant ignored"), cmds.index("rmmod rtl8xxxu"))
        self.assertRegex(self.log(), r"suspend ms=\d+ was=on result=off")

    def test_t_stop_is_0_3_s(self):
        text = open(os.path.join(SYSTEM, "lib", "paperplane", "ppwifi")).read()
        self.assertIn("\nT_STOP=${PPWIFI_T_STOP:-3}\n", text)
        self.assertIn("\nT_STOP_HELPERS=${PPWIFI_T_STOP_HELPERS:-10}\n", text)
        self.assertIn('stop_named "$T_STOP" wpa_supplicant', text)
        # The same 0.3 s during a scan, and no separate abort_scan: the disconnect before the TERM stops a running
        # scan.
        self.assertNotIn("T_STOP_SCAN", text)
        self.assertNotIn(" abort_scan\n", text)
        self.assertIn("\nT_EXIT=${PPWIFI_T_EXIT:-15}\n", text)
        self.assertIn("\nT_RESERVE=${PPWIFI_T_RESERVE:-15}\n", text)

    def test_off_kills_udhcpc_that_ignores_term(self):
        # With the V4's own facts (PP_WIFI_KEEP_LEASE 1) a sleep KILLs udhcpc before the stop (dhcp_keep), so it
        # never gets the TERM it would ignore. With the switch off (also the path a release takes) the stop's TERM is
        # ignored and the KILL after T_STOP_HELPERS ends it.
        env = {"FAKE_UDHCPC_IGNORE_TERM": "1", "PPWIFI_T_STOP_HELPERS": "5"}
        for keep in (True, False):
            with self.subTest(keep_lease=keep):
                if not keep:
                    self.tearDown()
                    self.setUp()
                    self.set_facts(on=("PP_WIFI_ASK_ADDRESS", "PP_WIFI_CHANNEL_FIRST"))
                self.save_network()
                self.ppwifi("on", env=env)
                self.wait_log("dhcp start")
                self.assert_on(dhcp=True)
                r = self.ppwifi("suspend", env=env)
                self.assertEqual(r.returncode, 0, self.log())
                self.assert_fully_off()
                if keep:
                    self.assertNotIn("TERM udhcpc", self.cmds())
                    self.assertIn("dhcp_keep lease=", self.log())
                    self.assertIn("killed=none ", self.off_line())
                else:
                    self.assertIn("TERM udhcpc ignored", self.cmds())
                    self.assertIn("killed=udhcpc ", self.off_line())

    def test_off_disconnects_before_the_term_and_logs_the_reply(self):
        """An off during a scan: wpa_supplicant's disconnect (which stops a scan, then deauthenticates)
        before its TERM, after the helpers' stop; the reply in the off line."""
        self.ppwifi("on")
        self.wait_settled("on")
        self.ppwifi("off")
        self.wait_settled("off")
        self.assert_fully_off()
        cmds = self.cmds()
        self.assertIn("wpa_cli disconnect ", cmds)
        self.assertLess(cmds.index("TERM wpa_cli"), cmds.index("wpa_cli disconnect "), cmds)
        self.assertLess(cmds.index("wpa_cli disconnect "), cmds.index("TERM wpa_supplicant"), cmds)
        self.assertIn(" disc=OK wpa_ms=", self.off_line())

    def test_a_failed_or_silent_disconnect_still_ends_off(self):
        for reply, word in (("FAIL", "FAIL"), ("UNKNOWN COMMAND", "other"), ("hang", "timeout")):
            with self.subTest(reply=reply):
                env = {"FAKE_WPA_DISC": reply, "PPWIFI_T_CMD": "5"}
                self.ppwifi("on", env=env)
                self.wait_settled("on")
                self.ppwifi("off", env=env)
                self.wait_settled("off")
                self.assert_fully_off()
                self.assertIn(f" disc={word} wpa_ms=", self.off_line())

    def test_off_with_no_daemons_logs_the_steps(self):
        self.ppwifi("on", env={"FAKE_WPA_FAIL": "1"})
        self.wait_settled("off")
        self.assertRegex(self.off_line(), r"ran=none killed=none helpers_ms=0 disc=none wpa_ms=0 "
                                          r"slow_exit=none ip_ms=\d+ "
                                          r"rmmod_ms=rtl8xxxu:\d+,cfg80211:\d+,dwc2:\d+,usbcore:\d+")

    # ------------------------- a process that outlives KILL, and the off during a scan
    # On the device, an off while the driver scanned KILLed wpa_supplicant, which was still
    # there 0.5 s later and ended soon after; the off was called stuck. These tests hold a KILL
    # back with slow_kill.

    def ms(self, key, line):
        return int(re.search(rf"\b{key}=(\d+)", line).group(1))

    def test_a_process_that_outlives_kill_for_0_8_s_is_a_normal_off(self):
        env = {"FAKE_WPA_IGNORE_TERM": "1", "PPWIFI_T_STOP": ""}
        self.slow_kill(0.8)
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        self.ppwifi("off", env=env)
        st = self.wait_settled("off")
        self.assert_fully_off()
        self.assertNotIn("error", st)
        line = self.off_line()
        self.assertIn(" off done ", line)
        self.assertRegex(line, r" killed=wpa_supplicant .* disc=\S+ wpa_ms=\d+ "
                               r"slow_exit=wpa_supplicant:\d+ ip_ms=")
        slow = int(re.search(r"slow_exit=wpa_supplicant:(\d+)", line).group(1))
        # At least TERM's 6 looks and the 16 of the hold, 0.05 s or more each. The waits are ppwifi's own counts
        # (looks), so no upper bound by the host's clock: that the wait ends at once is shown by test_stop_named_waits_
        # for_a_late_exit, by count.
        self.assertGreaterEqual(slow, 1000, "TERM, 0.3 s, KILL, then 0.8 s")
        self.assertGreaterEqual(self.ms("wpa_ms", line), slow)
        # The interface and the modules only once it had gone.
        cmds = self.cmds()
        self.assertLess(cmds.index("KILL wpa_supplicant sent"), cmds.index("KILL wpa_supplicant ends"))
        self.assertLess(cmds.index("KILL wpa_supplicant ends"), cmds.index("ip addr flush"))
        self.assertLess(cmds.index("KILL wpa_supplicant ends"), cmds.index("rmmod rtl8xxxu"))
        # Not stuck: on again, and off again.
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        self.assertEqual(cmds.count("insmod rtl8xxxu"), 1)
        self.assertEqual(self.cmds().count("insmod rtl8xxxu"), 2)
        self.ppwifi("off", env=env)
        self.wait_settled("off")
        self.assert_fully_off()

    def test_a_process_that_never_exits_after_kill_is_stuck(self):
        env = {"FAKE_WPA_IGNORE_TERM": "1", "PPWIFI_T_STOP": ""}
        self.slow_kill("never")
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        pid = self.pids("wpa_supplicant")
        self.ppwifi("off", env=env)
        st = self.wait_settled("stuck")
        self.assertEqual(st["error"], f"off: processes left: {pid[0]}")
        line = self.off_line()
        self.assertIn(" off STUCK ", line)
        self.assertIn("slow_exit=none ", line)
        self.assertTrue(line.endswith(f" why=processes left: {pid[0]}"), line)
        wpa_ms = self.ms("wpa_ms", line)
        self.assertGreaterEqual(wpa_ms, 2300, "0.3 s, KILL, 0.5 s, then T_EXIT 1.5 s")
        # "And no longer": by count in test_stop_named_waits_for_a_late_exit (the host's clock is not the script's).
        # The modules still went (as before), and nothing loads again until a restart.
        self.assertEqual(self.modules(), [])
        self.ppwifi("on", env=env)
        self.wait_log("refused: stuck until reboot")
        self.assertEqual(self.cmds().count("insmod rtl8xxxu"), 1)

    def test_a_late_exit_after_kill_is_a_normal_off(self):
        # As in the device's log: wpa_supplicant KILLed, still there after 0.5 s.
        env = {"FAKE_WPA_IGNORE_TERM": "1", "PPWIFI_T_STOP": ""}
        self.slow_kill(0.8)
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        self.ppwifi("off", env=env)
        st = self.wait_settled("off")
        self.assert_fully_off()
        self.assertNotIn("error", st)
        line = self.off_line()
        self.assertRegex(line, r" off done .* killed=wpa_supplicant .* disc=\S+ wpa_ms=\d+ "
                               r"slow_exit=wpa_supplicant:\d+ ")
        slow = int(re.search(r"slow_exit=wpa_supplicant:(\d+)", line).group(1))
        self.assertGreaterEqual(slow, 1000, "TERM, 0.3 s, KILL, then 0.8 s")

    def test_suspend_and_shutdown_keep_t_stop_and_their_budget(self):
        env = {"FAKE_WPA_IGNORE_TERM": "1", "PPWIFI_T_STOP": "", "PPWIFI_SHUTDOWN_BUDGET": ""}
        self.slow_kill(0.8)
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        r = self.ppwifi("suspend", env=env)
        self.assertEqual(r.returncode, 0, self.log())
        self.assert_fully_off()
        line = self.off_line()
        self.assertRegex(line, r" src=suspend .* disc=\S+ wpa_ms=\d+ slow_exit=wpa_supplicant:\d+ ")
        slow = int(re.search(r"slow_exit=wpa_supplicant:(\d+)", line).group(1))
        self.assertLess(slow, 1800, "KILL after T_STOP")
        self.assertNotIn("abort_scan", self.cmds())
        self.assertRegex(self.log(), r"suspend ms=\d+ was=on result=off")
        # Shutdown with one that never ends: stuck, inside the 5 s budget; a power-off unloads nothing.
        self.slow_kill("never")
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        t0 = time.time()
        r = self.ppwifi("shutdown", env=env)
        took = time.time() - t0
        self.assertEqual(r.returncode, 1, self.log())
        self.assertLess(took, 5.5, "SHUTDOWN_BUDGET")
        line = self.off_line()
        self.assertIn(" off STUCK ", line)
        self.assertIn(" src=shutdown ", line)
        self.assertEqual(self.modules(), ["usbcore", "dwc2", "cfg80211", "rtl8xxxu"], "a power-off unloads nothing")
        self.assertLess(self.ms("ms", line), 5000)

    def test_stop_named_returns_at_the_first_look_after_the_exit(self):
        # stop_named looks whether each TERMed process has ended (alive_of) at every 0.05 s look and returns at the
        # first look after the exit, never waiting out its limit. Counted, not timed: the stand-in sleep() holds the
        # first look until the process is gone (an event), then the looks are counted.
        src = dict(self.env, PPWIFI_SOURCE_ONLY="1")
        prog = (f". {self.case}/lib/ppwifi; load_device; DEADLINE=0; L=0; "
                "sleep() { if [ \"$1\" = 0.05 ]; then L=$((L + 1)); [ $L = 1 ] && gone; fi; command sleep \"$@\"; }; "
                f"gone() {{ read -r P <{self.case}/u.pid; n=0; while alive $P && [ $n -lt 3000 ]; do command sleep 0.02; "
                "n=$((n + 1)); done; }; "
                f"rm -f {self.case}/u.pid.traps; "
                f"setsid {self.case}/stubs/udhcpc -f -i wlan0 -s /t/bb/true -p {self.case}/u.pid </dev/null >/dev/null 2>&1 & "
                f"while [ ! -e {self.case}/u.pid.traps ]; do command sleep 0.02; done; "
                "stop_named 10 udhcpc; echo \"looks=$L killed=$STOP_KILLED left=$STOP_LEFT\"")
        r = self.sh(prog, src)
        self.assertRegex(r.stdout, r"^looks=1 killed= left=$", r.stdout + r.stderr)

    def test_stop_named_waits_for_a_late_exit(self):
        # The same wait for every stop: dhcp_check restarts udhcpc only when STOP_LEFT is empty. The KILL is held on
        # the look clock (LOOK_CLOCK); udhcpc's stand-in says when its traps are set (u.pid.traps), so TERM finds
        # them (a fixed 0.3 s was the wait before).
        src = dict(self.env, PPWIFI_SOURCE_ONLY="1", FAKE_UDHCPC_IGNORE_TERM="1")
        prog = (LOOK_CLOCK + f". {self.case}/lib/ppwifi; load_device; DEADLINE=0; "
                "kill() { if [ \"$1\" = -KILL ]; then shift; held_kill $LOOKS \"$1\" udhcpc; return 0; fi; command kill \"$@\"; }; "
                f"rm -f {self.case}/u.pid.traps; "
                f"setsid {self.case}/stubs/udhcpc -f -i wlan0 -s /t/bb/true -p {self.case}/u.pid </dev/null >/dev/null 2>&1 & "
                f"while [ ! -e {self.case}/u.pid.traps ]; do command sleep 0.02; done; "
                "stop_named 5 udhcpc; echo \"slow=$STOP_SLOW left=$STOP_LEFT killed=$STOP_KILLED ms=$STOP_MS\"; "
                "x=; read -r x <\"$FAKE/looks\"; echo \"looks=${#x}\"")
        r = self.sh(prog.replace("$LOOKS", str(looks(0.8))), src)
        self.assertRegex(r.stdout, r"slow=udhcpc:\d+ left= killed=udhcpc ms=\d+", r.stderr)
        self.assertEqual(self.pids("udhcpc"), [])
        # Never let go: the waits after the KILL are exactly its 10 looks and exit_wait's T_EXIT x 2, and no more.
        self.remove(os.path.join(self.root, "fake", "kill_held"))
        r = self.sh(prog.replace("$LOOKS", "never"), src)
        self.assertRegex(r.stdout, r"slow= left=\d+:udhcpc:\d+ killed=udhcpc ms=(\d+)", r.stderr)
        t_exit = int(src.get("PPWIFI_T_EXIT", "15"))
        self.assertIn(f"looks={10 + 2 * t_exit}\n", r.stdout, "0.5 s after the KILL, then T_EXIT, no longer")

    # ------------------------------ what the next device run needs about an address after a wake

    def test_dhcp_script_logs_ms_packets_and_link(self):
        run = os.path.join(self.root, "run/ppwifi")
        self.mkdir(run)
        stats = os.path.join(self.root, "sys/class/net/wlan0/statistics")
        os.makedirs(stats)
        for f, v in (("rx_packets", "12"), ("tx_packets", "34")):
            self.put(os.path.join(stats, f), v + "\n")
        self.put(os.path.join(run, "udhcpc_start"), "1000\n")
        self.put(os.path.join(run, "udhcpc_tx"), "30\n")
        self.put(os.path.join(run, "link"), "wpa_state=COMPLETED\nssid=x\n")
        env = dict(self.env, interface="wlan0", ip="198.51.100.3", mask="24", router="198.51.100.1", lease="600")
        self.assertEqual(self.sh(f"{self.case}/lib/ppwifi-dhcp.sh leasefail", env).returncode, 0)
        self.assertEqual(self.sh(f"{self.case}/lib/ppwifi-dhcp.sh bound", env).returncode, 0)
        lines = self.log().splitlines()
        self.assertRegex(lines[0], r"^\d+ dhcp leasefail ms=\d+ rx=12 tx=34 tx_dhcp=4 link=COMPLETED$")
        self.assertRegex(lines[1], r"^\d+ dhcp bound ip=set prefix=24 router=set lease_s=600 ms=\d+ rx=12 tx=34 tx_dhcp=4$")
        # Without the files: still one line each, with what is known.
        self.remove(stats)
        self.remove(os.path.join(run, "udhcpc_start"))
        self.assertEqual(self.sh(f"{self.case}/lib/ppwifi-dhcp.sh nak", env).returncode, 0)
        self.assertRegex(self.log().splitlines()[2], r"^\d+ dhcp nak rx=\? tx=\? link=COMPLETED$")

    def test_udhcpc_start_records_the_frames_sent_before_it(self):
        stats = os.path.join(self.root, "sys/class/net/wlan0/statistics")
        os.makedirs(stats)
        self.put(os.path.join(stats, "tx_packets"), "7\n")
        self.mkdir(os.path.join(self.root, "run/ppwifi"))
        src = dict(self.env, PPWIFI_SOURCE_ONLY="1", FAKE_NO_LEASE="1")
        r = self.sh(f". {self.case}/lib/ppwifi; load_device; start_udhcpc; cat {self.case}/root/run/ppwifi/udhcpc_tx", src)
        self.assertEqual(r.stdout.strip(), "7", r.stderr)
        self.sh("/t/bb/killall -KILL udhcpc; true")

    def test_scan_logs_what_wpa_supplicant_answered(self):
        self.ppwifi("on")
        self.wait_settled("on")
        self.ppwifi("scan")
        self.wait_log("scan done")
        self.assertRegex(self.log(), r"scan done count=3 ms=\d+ trigger=OK\n")
        self.ppwifi("scan", env={"FAKE_SCAN_REPLY": "FAIL-BUSY"})
        self.wait_log("trigger=FAIL-BUSY")
        self.ppwifi("off")
        self.wait_settled("off")

    def test_udhcpc_retries_in_long_rounds(self):
        self.save_network()
        self.ppwifi("on")
        self.wait_log("dhcp start")
        start = [l for l in self.cmds().splitlines() if l.startswith("udhcpc start ")]
        self.assertEqual(len(start), 1)
        self.assertRegex(start[0], r" -f -R -i wlan0 .* -t 6 -T 1 -A 1$")
        self.ppwifi("off")
        self.wait_settled("off")

    def test_insmod_gets_the_device_s_parameters_only(self):
        # device.conf names every module's parameters, so the environment can't add one.
        env = {"PPWIFI_PARAMS_usbcore": "evil=1"}
        self.ppwifi("on", env=env)
        self.wait_settled("on")
        loads = [l for l in self.cmds().splitlines() if l.startswith("insmod ")]
        self.assertEqual(loads, ["insmod usbcore", "insmod dwc2", "insmod cfg80211",
                                 "insmod rtl8xxxu debug=1"])
        self.assertRegex(self.log(), r"insmod rtl8xxxu rc=0 ms=\d+ params=debug=1\n")
        self.assertRegex(self.log(), r"insmod usbcore rc=0 ms=\d+\n")
        self.assertNotIn(" params ", self.log(), "the read-back line is for test boots only")
        self.ppwifi("off")
        self.wait_settled("off")

    def readback(self):
        """The log's read-back lines (param_readback), without their times."""
        return [l.split(" ", 1)[1] for l in self.log().splitlines() if l.split(" ", 2)[1:2] == ["params"]]

    def test_a_test_boot_reads_the_parameters_back(self):
        # pp_testlog=1: one line per module loaded with parameters, with the value the module shows in sysfs.
        self.put(os.path.join(self.root, "proc", "cmdline"), "root=/dev/mmcblk0p2 frontend=paperplane pp_testlog=1\n")
        self.ppwifi("on")
        self.wait_settled("on")
        self.assertEqual(self.readback(), ["params rtl8xxxu debug=1"])
        self.ppwifi("off")
        self.wait_settled("off")

    def usb_ids(self):
        return [l.split(" ", 1)[1] for l in self.log().splitlines() if l.split(" ", 2)[1:2] == ["usb"]]

    def test_a_test_boot_logs_the_usb_ids_also_when_no_interface_comes(self):
        # A chip the device data does not name: no interface, and its id is still in the log.
        self.put(os.path.join(self.root, "proc", "cmdline"), "root=/dev/mmcblk0p2 frontend=paperplane pp_testlog=1\n")
        self.ppwifi("on", env={"FAKE_NO_IFACE": "1"})
        self.wait_settled("off")
        self.assertEqual(self.usb_ids(), ["usb ids=1-1=0bda:f179"])
        self.ppwifi("on")
        self.wait_settled("on")
        self.assertEqual(self.usb_ids(), ["usb ids=1-1=0bda:f179"] * 2)
        self.ppwifi("off")
        self.wait_settled("off")

    def test_a_plain_boot_logs_no_usb_ids(self):
        self.ppwifi("on")
        self.wait_settled("on")
        self.assertEqual(self.usb_ids(), [])
        self.ppwifi("off")
        self.wait_settled("off")

    def chip_on(self, device):
        """ppwifi's on on a test boot with the device.conf the device's builder writes (its wireless section, one
        kernel). Returns the record and the insmod command lines."""
        record = scratch_data.data(device)["wireless"]
        release = "7.2.0-pp-test"
        trees = {release: {"sets": {"wifi": {"order": [m["path"] for m in record["modules"]]}}}}
        self.put(os.path.join(self.root, "etc/ppwifi/device.conf"), wireless_lib.device_conf(record, trees, True))
        os.makedirs(os.path.join(self.root, "proc", "sys", "kernel"), exist_ok=True)
        self.put(os.path.join(self.root, "proc", "sys", "kernel", "osrelease"), release + "\n")
        self.put(os.path.join(self.root, "proc", "cmdline"), "root=/dev/mmcblk0p2 pp_testlog=1\n")
        self.ppwifi("on")
        self.wait_settled("on")
        loads = [l for l in self.cmds().splitlines() if l.startswith("insmod ")]
        self.ppwifi("off")
        self.wait_settled("off")
        return record, loads

    def test_the_h700_loads_rtw88_core_without_deep_power_save(self):
        """The RG SP's device.conf (the H700's chip-wide wireless section): rtw88_core is loaded with
        disable_lps_deep=y, every other module with nothing, and a test boot reads the value back."""
        record, loads = self.chip_on("rg-sp")
        self.assertEqual(loads, [f"insmod {m['name']}" + (" disable_lps_deep=y" if m["name"] == "rtw88_core" else "")
                                 for m in record["modules"]])
        self.assertIn("insmod rtw88_core disable_lps_deep=y", loads)
        self.assertEqual(self.readback(), ["params rtw88_core disable_lps_deep=y"])

    def test_the_rk3326_loads_its_modules_with_no_parameter(self):
        """The A10 Mini V4's device.conf (RTL8188F, rtl8xxxu): every module is loaded with no parameter, so a test
        boot has no read-back line."""
        record, loads = self.chip_on("a10mini-v4")
        self.assertEqual(loads, [f"insmod {m['name']}" for m in record["modules"]])
        self.assertEqual(self.readback(), [])

    def test_run_bounded_returns_soon_after_a_quick_step(self):
        # By the waits it makes, not the host's clock (500 ms once for five steps under load): each step looks
        # every 0.02 s at first, so a quick step ends within one such look; a 0.1 s look comes only after five.
        src = dict(self.env, PPWIFI_SOURCE_ONLY="1")
        r = self.sh(f". {self.case}/lib/ppwifi; sleep() {{ echo \"sleep $1\"; command sleep \"$@\"; }}; "
                    "for i in 1 2 3 4 5; do echo step; run_bounded 50 /t/bb/true; done", src)
        steps = r.stdout.split("step\n")[1:]
        self.assertEqual(len(steps), 5, r.stdout + r.stderr)
        for step in steps:
            looks = step.split()[1::2]
            self.assertEqual(looks[:5], ["0.02"] * min(5, len(looks)), "five 0.02 s looks before any 0.1 s one")

    # ------------------------------------- connect by hex, the reasons, saved names

    def wait_connect(self, timeout=120, env=None):  # a hang guard: it ends at the outcome
        end = time.time() + timeout
        while time.time() < end:
            sm = self.summary() or {}
            if sm.get("connect") in ("ok", "failed") and not self.jobs():
                return sm
            time.sleep(0.15)
        self.fail(f"connect never ended: {self.summary()}\n{self.log()}\n{self.cmds()}")

    def saved(self):
        p = os.path.join(self.root, "run/ppwifi/saved")
        with open(p) as fh:
            return fh.read().split()

    def on(self):
        self.ppwifi("on")
        self.wait_settled("on")

    NAME = "Caf\u00e9\tnet \"x\"\n\u4f60"  # any bytes: non-ASCII, a tab, quotes, a newline

    def test_connect_hex_any_name_then_saved_and_marked(self):
        self.on()
        hexname = self.NAME.encode().hex()
        self.ppwifi("connect_hex", hexname, "pass word 1")
        sm = self.wait_connect()
        self.assertEqual((sm["connect"], sm["connect_ssid_hex"], sm["connect_reason"]), ("ok", hexname, ""))
        self.assertIn(f"set_network 0 ssid {hexname}", self.cmds())
        self.assertIn("set_network 0 key_mgmt WPA-PSK", self.cmds())
        self.assertIn("save_config", self.cmds())
        self.assertEqual(self.saved(), [hexname])
        self.assertRegex(self.log(), r"connect associated ms=\d+ id=0")
        self.assertRegex(self.log(), r"connect ok lease_ms=\d+ ssid=set\n")
        # No network name and no address in the log: the stand-ins' name, lease and router.
        for detail in (hexname, bytes.fromhex(hexname).decode(), "192.0.2.20", "192.0.2.1"):
            self.assertNotIn(detail, self.log())
        self.assertRegex(self.status()["connect"], rf"^ok ms=\d+ lease_ms=\d+ ssid_hex={hexname}$")
        self.assertNotIn("pass word", self.cmds() + self.log() + self.status_text() + str(self.summary()))
        # Again with no password: as saved, nothing about the key is touched.
        mark = len(self.cmds())
        self.ppwifi("connect_hex", hexname)
        sm = self.wait_connect()
        self.assertEqual(sm["connect"], "ok")
        later = self.cmds()[mark:]
        self.assertNotIn("key_mgmt", later.replace("get_network 0 key_mgmt", ""))
        self.assertNotIn("psk", later)
        self.assertIn("select_network 0", later)
        # Forget by hex.
        self.ppwifi("forget_hex", hexname)
        end = time.time() + 60  # hang guard
        while time.time() < end and (self.jobs() or self.saved()):
            time.sleep(0.2)
        self.assertEqual(self.saved(), [])
        self.assertIn("remove_network 0", self.cmds())
        self.assertIn("forget id=0 ssid=set", self.log())

    def test_saved_names_from_the_list_on_games(self):
        self.mkdir(os.path.join(self.root, "mnt/games/PaperPlane/wifi"))
        with open(os.path.join(self.root, "mnt/games/PaperPlane/wifi/wpa_supplicant.conf"), "w") as fh:
            fh.write('ctrl_interface=/run/ppwifi/wpa\nupdate_config=1\nnetwork={\n\tssid="home net"\n\tpsk="x"\n}\n'
                     'network={\n  ssid=e4bda0e5a5bd\n\tkey_mgmt=NONE\n}\nnetwork={\n\tssid=P"odd"\n}\n')
        self.on()
        self.assertEqual(self.saved(), [b"home net".hex(), "e4bda0e5a5bd"])

    def test_wrong_password_is_reported_and_not_kept(self):
        self.on()
        hexname = b"cafe".hex()
        self.ppwifi("connect_hex", hexname, "wrongpass1", env={"FAKE_WRONG_PSK": "1"})
        sm = self.wait_connect()
        self.assertEqual((sm["connect"], sm["connect_reason"], sm["connect_ssid_hex"]),
                         ("failed", "wrong_password", hexname))
        self.assertIn("remove_network 0", self.cmds())
        self.assertNotIn("save_config", self.cmds())
        self.assertEqual(self.saved(), [])
        self.assertRegex(self.log(), r"connect failed reason=wrong_password ssid=set ms=\d+")
        self.assertNotIn("wrongpass1", self.cmds() + self.log() + self.status_text())
        # Right password next: connects, and only then saved.
        self.ppwifi("connect_hex", hexname, "rightpass1")
        sm = self.wait_connect()
        self.assertEqual(sm["connect"], "ok")
        self.assertEqual(self.saved(), [hexname])

    def test_refused_without_a_handshake_is_not_a_wrong_password(self):
        self.on()
        self.ppwifi("connect_hex", b"cafe".hex(), "password1", env={"FAKE_REFUSE": "1"})
        sm = self.wait_connect()
        self.assertEqual((sm["connect"], sm["connect_reason"]), ("failed", "refused"))

    def test_not_found(self):
        self.on()
        self.ppwifi("connect_hex", b"gone".hex(), env={"FAKE_NO_ASSOC": "1", "PPWIFI_T_NOTFOUND": "15"})
        sm = self.wait_connect()
        self.assertEqual((sm["connect"], sm["connect_reason"]), ("failed", "not_found"))
        self.assertIn("set_network 0 key_mgmt NONE", self.cmds(), "a new network with no password is open")
        self.assertIn("remove_network 0", self.cmds())

    def test_no_address(self):
        self.env["FAKE_NO_LEASE"] = "1"  # for udhcpc, which on starts
        self.on()
        hexname = b"cafe".hex()
        self.ppwifi("connect_hex", hexname, env={"FAKE_NO_LEASE": "1", "PPWIFI_T_LEASE": "15"})
        sm = self.wait_connect()
        self.assertEqual((sm["connect"], sm["connect_reason"]), ("failed", "no_address"))
        self.assertEqual(self.saved(), [hexname], "it connected: it stays saved")

    def test_a_newer_connect_replaces_a_running_one(self):
        self.on()
        a, b = b"first".hex(), b"second".hex()
        # The older one never associates (its stand-in waits 1000 s): the newer must not wait for its time limit.
        self.ppwifi("connect_hex", a, "password1", env={"FAKE_ASSOC_DELAY": "1000"})
        self.wait_text(self.log, "ssid=set psk=set")
        self.ppwifi("connect_hex", b, "password2")
        sm = self.wait_connect()
        self.assertEqual((sm["connect"], sm["connect_ssid_hex"]), ("ok", b))
        log = self.log()
        self.assertIn("connect replaced ssid=set", log)
        self.assertNotIn("connect failed reason=timeout", log)
        self.assertLess(log.index("connect replaced ssid=set"), log.index("connect ok "))
        self.assertNotIn(a, log)
        self.assertNotIn(b, log)
        self.assertEqual(self.saved(), [b])

    def test_switching_networks_restarts_dhcp(self):
        self.on()
        self.ppwifi("connect_hex", b"first".hex(), "password1")
        self.assertEqual(self.wait_connect()["connect"], "ok")
        self.assertEqual(self.cmds().count("udhcpc start"), 1)
        self.ppwifi("connect_hex", b"second".hex(), "password2")
        self.assertEqual(self.wait_connect()["connect"], "ok")
        self.assertIn("TERM udhcpc", self.cmds())
        self.assertEqual(self.cmds().count("udhcpc start"), 2)
        self.assert_on(dhcp=True)
        # The second udhcpc came with the new network's CONNECTED, not at select_network.
        cmds = self.cmds()
        second = cmds.index("udhcpc start", cmds.index("TERM udhcpc"))
        self.assertLess(cmds.index("event CONNECTED", cmds.index("select_network 1")), second)

    # -------------------- choosing among saved networks: wpa_supplicant's own choice (FAKE_RANGE, FAKE_PICK)

    NET_A, NET_B = b"NetA".hex(), b"NetB".hex()

    def joined(self, hexname, timeout=120):  # hang guard
        """The link is up on HEXNAME, with an address."""
        return self.wait_summary(timeout=timeout, connected="1", ssid_hex=hexname)

    def conf_text(self):
        with open(os.path.join(self.root, "mnt/games/PaperPlane/wifi/wpa_supplicant.conf")) as fh:
            return fh.read()

    def test_choosing_another_saved_network_joins_it(self):
        a, b = self.NET_A, self.NET_B
        # NetA is the stronger: wpa_supplicant's pick, among networks of one priority.
        self.env["FAKE_RANGE"] = f"{a} {b}"
        self.on()
        self.ppwifi("connect_hex", a, "password1")
        self.assertEqual(self.wait_connect()["connect"], "ok")
        self.joined(a)
        # A reported case: NetB chosen while on NetA joined NetA again.
        self.ppwifi("connect_hex", b, "password2")
        sm = self.wait_connect()
        self.assertEqual((sm["connect"], sm["connect_ssid_hex"]), ("ok", b))
        self.joined(b)
        self.assertEqual(self.saved(), [a, b], "the first network stays saved")
        self.assertNotIn("disabled=1", self.conf_text(), "every saved network stays able to join")
        # Back to NetA, as saved, then NetB again.
        self.ppwifi("connect_hex", a)
        self.assertEqual(self.wait_connect()["connect"], "ok")
        self.joined(a)
        self.ppwifi("connect_hex", b)
        self.assertEqual(self.wait_connect()["connect"], "ok")
        self.joined(b)
        # A scan while on NetB keeps NetB.
        self.ppwifi("scan")
        self.wait_settled("on")
        self.joined(b)
        # Off and on: the network chosen last joins first, though NetA is the stronger.
        self.ppwifi("off")
        self.wait_settled("off")
        self.on()
        self.joined(b)
        # NetB out of reach: the other saved network joins.
        self.ppwifi("off")
        self.wait_settled("off")
        self.env["FAKE_RANGE"] = a
        self.on()
        self.joined(a)
        # Forget NetA: NetB still connects.
        self.env["FAKE_RANGE"] = f"{a} {b}"
        self.ppwifi("forget_hex", a)
        end = time.time() + 60  # hang guard
        while time.time() < end and (self.jobs() or self.saved() != [b]):
            time.sleep(0.2)
        self.assertEqual(self.saved(), [b])
        self.ppwifi("connect_hex", b)
        self.assertEqual(self.wait_connect()["connect"], "ok")
        self.joined(b)

    def test_a_failed_connect_leaves_the_saved_networks_as_they_were(self):
        a, b = self.NET_A, self.NET_B
        self.env["FAKE_RANGE"] = a
        self.on()
        self.ppwifi("connect_hex", a, "password1")
        self.assertEqual(self.wait_connect()["connect"], "ok")
        self.joined(a)
        # NetB is not in reach: the connect fails, NetB is not kept, and NetA joins again.
        self.ppwifi("connect_hex", b, "password2", env={"PPWIFI_T_NOTFOUND": "15"})
        sm = self.wait_connect()
        self.assertEqual((sm["connect"], sm["connect_reason"]), ("failed", "not_found"))
        self.assertEqual(self.saved(), [a])
        self.joined(a)

    # ------------------------------------------- DHCP at association

    def test_dhcp_starts_at_connected_not_at_on(self):
        self.save_network()
        gate = os.path.join(self.root, "fake", "assoc_go")
        self.ppwifi("on", env={"FAKE_ASSOC_GATE": self.cpath(gate)})
        self.wait_settled("on")
        self.assertNotIn("udhcpc start", self.cmds(), "nothing at on")
        self.assertEqual(self.pids("udhcpc"), [])
        self.assertEqual(len(self.pids("wpa_cli")), 1)
        self.put(gate)
        log = self.wait_log("dhcp start")
        self.assertLess(log.index("on done"), log.index(" connected "))
        self.assertLess(log.index(" connected "), log.index(" dhcp start"))
        cmds = self.cmds()
        self.assertLess(cmds.index("event CONNECTED"), cmds.index("udhcpc start"))
        self.assertEqual(cmds.count("udhcpc start"), 1)
        sm = self.wait_summary(connected="1")
        self.assertEqual((sm["wifi"], sm["link"], sm["ip"]), ("on", "COMPLETED", "192.0.2.20/24"))
        self.assert_on(dhcp=True)
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppwifi/dhcp_due")))

    def test_dhcp_restarts_on_connected_without_a_lease(self):
        # Still in its first negotiation: SIGUSR1 would do nothing (BusyBox 1.37), so a new one.
        env = {"FAKE_NO_LEASE": "1"}
        self.save_network()
        self.ppwifi("on", env=env)
        self.wait_log("dhcp start")
        self.assert_on(dhcp=True)
        self.wait_udhcpc_ready()
        self.reassociate()
        log = self.wait_log("dhcp restart")
        self.assertRegex(log, r"\d+ dhcp restart stop_ms=\d+\n")
        cmds = self.cmds()
        self.assertEqual(cmds.count("udhcpc start"), 2)
        self.assertIn("TERM udhcpc", cmds)
        self.assertNotIn("USR1 udhcpc", cmds)
        self.assert_on(dhcp=True)
        self.ppwifi("off")
        self.wait_settled("off")
        self.assert_fully_off()

    def test_dhcp_renews_on_reconnect_with_a_lease(self):
        self.save_network()
        self.ppwifi("on")
        self.wait_log("dhcp start")
        self.wait_summary(connected="1")
        self.reassociate()
        self.wait_log("dhcp renew")
        cmds = self.cmds()
        self.assertEqual(cmds.count("udhcpc start"), 1)
        self.assertNotIn("TERM udhcpc", cmds)
        end = time.time() + 60  # hang guard
        while time.time() < end and "USR1 udhcpc" not in self.cmds():
            time.sleep(0.1)
        self.assertIn("USR1 udhcpc", self.cmds())
        self.assert_on(dhcp=True)
        self.assertEqual(self.wait_summary(connected="1")["ip"], "192.0.2.20/24")

    def test_dhcp_check_guards(self):
        # Sourced: dhcp_check acts only when Wi-Fi is on and wanted on, and not asleep or shutting
        # down; a udhcpc that started after the CONNECTED is left alone.
        src = dict(self.env, PPWIFI_SOURCE_ONLY="1", FAKE_NO_LEASE="1")
        run = f"{self.case}/root/run/ppwifi"
        self.mkdir(os.path.join(self.root, "run/ppwifi"))
        with open(os.path.join(self.host, "guard.sh"), "w") as fh:
            fh.write(f""". {self.case}/lib/ppwifi
load_device; DEADLINE=0; R={run}
put $R/dhcp_due 1000; put $R/want "on 1.1 user"; put $R/state on
case $1 in
    starting) put $R/state starting ;;
    off) put $R/state off ;;
    want_off) put $R/want "off 1.2 user" ;;
    asleep) : >$R/asleep ;;
    shutdown) : >$R/shutdown ;;
esac
dhcp_check
[ -e $R/dhcp_due ] && echo due=kept || echo due=gone
pids_named udhcpc; echo udhcpc=${{PIDS:+yes}}
rm -f $R/asleep $R/shutdown
""")
        with open(os.path.join(self.host, "fresh.sh"), "w") as fh:
            fh.write(f""". {self.case}/lib/ppwifi
load_device; DEADLINE=0; R={run}
read_first_line $R/udhcpc_start; put $R/dhcp_due $(( LINE + $1 )); dhcp_check
""")
        for k, due, udhcpc in (("starting", "kept", ""), ("off", "gone", ""), ("want_off", "gone", ""),
                               ("asleep", "gone", ""), ("shutdown", "gone", ""), ("on", "gone", "yes")):
            r = self.sh(f"/t/bb/sh {self.case}/guard.sh {k}", src)
            self.assertIn(f"due={due}\nudhcpc={udhcpc}\n", r.stdout, (k, r.stdout, r.stderr))
        # udhcpc runs now, without a lease. A CONNECTED from before its start: left alone.
        before = self.pids("udhcpc")
        self.assertEqual(len(before), 1)
        r = self.sh(f"/t/bb/sh {self.case}/fresh.sh -500", src)
        self.assertEqual(self.pids("udhcpc"), before, r.stdout + r.stderr)
        self.assertNotIn("TERM udhcpc", self.cmds())
        # One from after its start: a new udhcpc.
        r = self.sh(f"/t/bb/sh {self.case}/fresh.sh 500", src)
        self.assertIn("TERM udhcpc", self.cmds())
        after = self.pids("udhcpc")
        self.assertEqual(len(after), 1, r.stdout + r.stderr)
        self.assertNotEqual(after, before)
        self.assertRegex(self.log(), r"dhcp restart stop_ms=\d+")
        self.sh("/t/bb/killall -KILL udhcpc 2>/dev/null; true")

    def test_connected_during_or_after_an_off_starts_nothing(self):
        self.save_network()
        self.ppwifi("on")
        self.wait_log("dhcp start")
        self.assert_on(dhcp=True)
        gate = os.path.join(self.root, "fake", "rmmod_go")
        self.ppwifi("off", env={"FAKE_RMMOD_GATE_rtl8xxxu": self.cpath(gate)})
        end = time.time() + 60  # hang guard
        while time.time() < end and "rmmod rtl8xxxu" not in self.cmds():
            time.sleep(0.05)
        self.assertEqual(self.status()["state"], "stopping")
        # During: the off holds the lock, so the CONNECTED is only marked ...
        self.event("CONNECTED")
        self.assertTrue(os.path.exists(os.path.join(self.root, "run/ppwifi/dhcp_due")))
        self.put(gate)
        self.wait_settled("off")
        # ... and the off's own drop_lock drops it.
        self.assert_fully_off()
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppwifi/dhcp_due")))
        self.assertEqual(self.cmds().count("udhcpc start"), 1)
        # After: nothing either.
        self.event("CONNECTED")
        self.wait_settled()
        self.assert_fully_off()
        self.assertEqual(self.cmds().count("udhcpc start"), 1)
        self.assertEqual(self.log().count("dhcp start"), 1)
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppwifi/dhcp_due")))

    def test_no_udhcpc_left_after_off_suspend_or_shutdown(self):
        self.save_network()
        for n, cmd in enumerate(("off", "suspend", "shutdown"), 1):
            self.ppwifi("on")
            self.wait_log("dhcp start", count=n)
            self.assert_on(dhcp=True)
            start = len(self.cmds().splitlines())
            r = self.ppwifi(cmd)
            self.assertEqual(r.returncode, 0, self.log())
            self.wait_settled("off")
            if cmd == "shutdown":
                self.assert_stopped_for_power_off(start)
            else:
                self.assert_fully_off()
            time.sleep(0.5)
            self.assertEqual(self.pids("udhcpc"), [], cmd)
            self.assertEqual(self.cmds().count("udhcpc start"), n)
            if cmd == "shutdown":
                break

    # ------------------------------------------- the frontends' summary

    def summary(self):
        p = os.path.join(self.root, "run/ppwifi/summary")
        if not os.path.exists(p):
            return None
        with open(p) as fh:
            return dict(line.rstrip("\n").split("=", 1) for line in fh if "=" in line)

    def wait_summary(self, timeout=120, **want):  # hang guard
        end = time.time() + timeout
        while time.time() < end:
            sm = self.summary() or {}
            if all(sm.get(k) == v for k, v in want.items()):
                return sm
            time.sleep(0.1)
        self.fail(f"summary never had {want}: {self.summary()}\n{self.log()}")

    def event(self, name, env=None):
        r = self.sh(f"{self.case}/lib/ppwifi-event.sh wlan0 {name}", dict(self.env, **(env or {})))
        self.assertEqual(r.returncode, 0, r.stderr)

    def dhcp(self, ev):
        env = dict(self.env, interface="wlan0", ip="192.0.2.30", mask="24", router="192.0.2.1", dns="192.0.2.1",
                   lease="600")
        r = self.sh(f"{self.case}/lib/ppwifi-dhcp.sh {ev}", env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_summary_follows_on_scan_link_lease_and_off(self):
        self.assertIsNone(self.summary(), "nothing is written before Wi-Fi is used")
        # The lease comes only from this test's own dhcp("bound") below: without FAKE_NO_LEASE
        # the udhcpc stand-in binds 192.0.2.20 within 0.1 s of wpa_status COMPLETED, and the
        # "no address yet" check then raced it (it failed on most runs on a loaded host).
        self.ppwifi("on", env={"FAKE_NO_LEASE": "1"})
        sm = self.wait_summary(wifi="on")
        self.assertEqual((sm["link"], sm["connected"], sm["ip"], sm["ssid_hex"]), ("SCANNING", "0", "", ""))
        self.assertEqual((sm["scan"], sm["connect"]), ("idle", "idle"))
        self.assertRegex(sm["gen"], r"^\d+$")
        self.ppwifi("scan")
        self.wait_summary(scan="done", scan_count="3")
        # wpa_cli's CONNECTED: the name in hex, from the saved network (here a quoted name).
        self.put(os.path.join(self.root, "fake/networks"), '"Caf\u00e9 net"\n')
        self.put(os.path.join(self.root, "fake/wpa_status"), "wpa_state=COMPLETED\nid=0\nssid=Caf\\xc3\\xa9 net\nbssid=02:00:00:00:00:01\n")
        self.event("CONNECTED", env={"FAKE_NO_LEASE": "1"})
        sm = self.wait_summary(link="COMPLETED")
        self.assertEqual(sm["ssid_hex"], "Caf\u00e9 net".encode().hex())
        self.assertEqual(sm["connected"], "0", "associated, but no address yet")
        self.dhcp("bound")
        sm = self.wait_summary(connected="1")
        self.assertEqual(sm["ip"], "192.0.2.30/24")
        self.event("DISCONNECTED")
        sm = self.wait_summary(link="DISCONNECTED")
        self.assertEqual(sm["connected"], "0")
        self.ppwifi("off")
        self.wait_settled("off")
        sm = self.wait_summary(wifi="off")
        self.assertEqual((sm["link"], sm["ip"], sm["ssid_hex"], sm["connected"]), ("DOWN", "", "", "0"))
        with open(os.path.join(self.root, "run/ppwifi/summary")) as fh:
            for line in fh.read().splitlines():
                self.assertRegex(line, r"^[a-z_]+=[0-9a-zA-Z_./]*$")

    def test_summary_hex_name_and_a_lease_while_off(self):
        self.ppwifi("on")
        self.wait_settled("on")
        with open(os.path.join(self.root, "fake/networks"), "w") as fh:
            fh.write("e4bda0e5a5bd0a41\n")  # a name with a newline in it, saved as hex
        self.put(os.path.join(self.root, "fake/wpa_status"), "wpa_state=COMPLETED\nid=0\nssid=x\n")
        self.event("CONNECTED")
        self.assertEqual(self.wait_summary(link="COMPLETED")["ssid_hex"], "e4bda0e5a5bd0a41")
        self.ppwifi("off")
        self.wait_settled("off")
        # A late lease script while off must not make it look connected.
        self.dhcp("bound")
        sm = self.summary()
        self.assertEqual((sm["wifi"], sm["connected"], sm["ip"]), ("off", "0", ""))

    def test_connected_logs_the_access_point_by_number_not_address(self):
        # Two access points of one network: the log numbers them by first sight this boot.
        self.ppwifi("on", env={"FAKE_NO_LEASE": "1"})
        self.wait_settled("on")
        status = os.path.join(self.root, "fake/wpa_status")
        for bssid in ("02:00:00:00:00:01", "02:00:00:00:00:02", "02:00:00:00:00:01"):
            self.put(status, f"wpa_state=COMPLETED\nid=0\nssid=x\nbssid={bssid}\n")
            self.event("CONNECTED", env={"FAKE_NO_LEASE": "1"})
            self.event("DISCONNECTED")
        self.put(status, "wpa_state=COMPLETED\nid=0\nssid=x\n")
        self.event("CONNECTED", env={"FAKE_NO_LEASE": "1"})
        log = self.log()
        self.assertEqual(re.findall(r"(?m)^\d+ connected id=\S+ ap=(\d+)$", log), ["1", "2", "1", "0"], log)
        self.assertNotRegex(log, r"(?i)([0-9a-f]{2}:){5}[0-9a-f]{2}")
        self.assertNotIn("bssid", log)
        # The address stays for status, in tmpfs only.
        with open(os.path.join(self.root, "run/ppwifi/link")) as fh:
            self.assertIn("bssid=\n", fh.read())

    def test_summary_only_with_wifi_in_the_image(self):
        self.remove(os.path.join(self.root, "etc/ppwifi/device.conf"))
        self.ppwifi("__summary")
        self.ppwifi("status")
        self.assertIsNone(self.summary())

    def test_a_stale_summary_lock_is_broken(self):
        self.mkdir(os.path.join(self.root, "run/ppwifi/summary.lock"))
        self.ppwifi("__summary")
        self.assertEqual(self.summary()["wifi"], "off")
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppwifi/summary.lock")))

    def test_status_is_key_value_only(self):
        self.ppwifi("on")
        self.wait_settled("on")
        for line in self.status_text().splitlines():
            self.assertRegex(line, r"^[a-z_]+=")
        self.ppwifi("off")
        self.wait_settled("off")


    # ------------------- one ppwifi for both devices: the switches and the SDIO host

    KSH = r'''
v=$4; f=$5
echo "sysfs $v > ${f#$PAPERPLANE_ROOT}" >>"$TLOG"
printf '%s\n' "$v" >"$f"
dev=$PAPERPLANE_ROOT/sys/bus/platform/devices/$v
case $f in
    */bus/sdio/drivers/*) ;;
    */unbind) rm -f "$dev/driver"; rm -rf "$PAPERPLANE_ROOT/sys/bus/sdio/devices/mmc2:0001:1" ;;
    */bind) ln -s ../../drivers/sunxi-mmc "$dev/driver"
            mkdir -p "$PAPERPLANE_ROOT/sys/bus/sdio/devices/mmc2:0001:1"
            echo sdio:c07v024CdC821 >"$PAPERPLANE_ROOT/sys/bus/sdio/devices/mmc2:0001:1/modalias" ;;
esac
exit 0
'''

    def sdio_host(self):
        """A bound SDIO Wi-Fi host as sysfs shows it (the RG SP's names), and a stand-in for the shell that writes its
        bind and unbind files (PPWIFI_SH): it logs each write as 'sysfs VALUE > FILE' and plays the kernel."""
        drv = os.path.join(self.root, "sys/bus/platform/drivers/sunxi-mmc")
        os.makedirs(drv)
        for f in ("bind", "unbind"):
            self.put(os.path.join(drv, f))
        dev = os.path.join(self.root, "sys/bus/platform/devices/4021000.mmc")
        self.mkdir(dev)
        os.symlink("../../drivers/sunxi-mmc", os.path.join(dev, "driver"))
        fn = os.path.join(self.root, "sys/bus/sdio/devices/mmc2:0001:1")
        self.mkdir(fn)
        self.put(os.path.join(fn, "modalias"), "sdio:c07v024CdC821\n")
        with open(os.path.join(self.host, "stubs", "ksh"), "w") as fh:
            fh.write(SH + self.KSH)
        os.chmod(os.path.join(self.host, "stubs", "ksh"), 0o755)
        self.env["PPWIFI_SH"] = f"{self.case}/stubs/ksh"

    def sys_tree(self):
        out = []
        for d, dirs, names in os.walk(os.path.join(self.root, "sys/bus")):
            dirs.sort()
            for n in sorted(names) + sorted(x for x in dirs if os.path.islink(os.path.join(d, x))):
                p = os.path.join(d, n)
                rel = os.path.relpath(p, self.root)
                out.append(f"{rel} -> {os.readlink(p)}" if os.path.islink(p) else f"{rel}: {open(p).read()!r}")
        return out

    def switch_round(self, env=None):
        """On with a saved network to its lease, a person's off, on again, a sleep and wake, a power-off; then a power
        cycle (run/ppwifi gone, GAMES kept: Wi-Fi saved on) and the boot's start to its lease, and a person's off.
        Returns the record: the stand-ins' commands, wifi.log's lines and GAMES/PaperPlane/wifi's files."""
        e = dict({"FAKE_FREQ": "2437", "FAKE_UDHCPC_DELAY": "0.8"}, **(env or {}))
        self.save_network()
        # The network saved on GAMES too, as wpa_supplicant writes it, so it is in run/ppwifi/saved (its channel and
        # address are then used at the next start).
        self.mkdir(os.path.join(self.root, "mnt/games/PaperPlane/wifi"))
        with open(os.path.join(self.root, "mnt/games/PaperPlane/wifi/wpa_supplicant.conf"), "w") as fh:
            fh.write(f"ctrl_interface={self.case}/root/run/ppwifi/wpa\nupdate_config=1\n"
                     'network={\n\tssid="saved"\n\tpsk="made-up"\n}\n')

        def lease(n):
            self.wait_log("dhcp bound", n)
            self.wait_settled("on")
        self.ppwifi("on", env=e)
        lease(1)
        self.ppwifi("off", env=e)
        self.wait_settled("off")
        self.ppwifi("on", env=e)
        lease(2)
        self.assertEqual(self.ppwifi("suspend", env=e).returncode, 0, self.log())
        self.wait_settled("off")
        self.ppwifi("resume", env=e)
        lease(3)
        self.assertEqual(self.ppwifi("shutdown", env=e).returncode, 0, self.log())
        self.wait_settled("off")
        self.sh("/t/bb/killall -KILL wpa_supplicant wpa_cli udhcpc 2>/dev/null; true")
        self.remove(os.path.join(self.root, "run/ppwifi"))
        # The kernel starts again without the modules the power-off left loaded, and without their interface.
        self.sh(f": >'{self.case}/root/proc/modules'")
        self.remove(os.path.join(self.root, "sys/class/net/wlan0"))
        for f in ("wpa_status", "assoc"):
            if os.path.exists(os.path.join(self.root, "fake", f)):
                self.remove(os.path.join(self.root, "fake", f))
        self.assertEqual(self.ppwifi("boot", env=e).returncode, 0)
        lease(4)
        self.ppwifi("off", env=e)
        self.wait_settled("off")
        return self.round_record()

    def round_record(self):
        """Commands, log lines and GAMES files with times and the case's path normalised. Consecutive wpa_cli status
        polls count once; an off TERMs wpa_cli and udhcpc together, so each run of their trap lines (and udhcpc's
        deconfig, which runs ip) is sorted: their order is the scheduler's."""
        folded = []
        for c in self.cmds().replace(self.case, "<case>").splitlines():
            if not (folded and folded[-1] == c and c.startswith("wpa_cli status")):
                folded.append(c)
        cmds, block = [], []
        for c in folded + [None]:
            if c is not None and re.match(r"(TERM wpa_cli|TERM udhcpc|ip -4 )", c):
                block.append(c)
                continue
            cmds += sorted(block)
            block = []
            if c is not None:
                cmds.append(c)
        events = []
        for line in self.log().replace(self.case, "<case>").splitlines():
            line = line.split(" ", 1)[1]
            line = re.sub(r"(rmmod_ms=)(\S+)", lambda m: m.group(1) + re.sub(r":\d+", ":N", m.group(2)), line)
            line = re.sub(r"\b(daemons=)[\d ]+( insmod_rmmod=)", r"\1N\2", line)
            # A stand-in's subshell caught by name between its fork and its sleep counts twice: once is the fact.
            # The names come in /proc's order of their pids: sorted here.
            line = re.sub(r"\b(ran|killed)=(\S+)", lambda m: m.group(1) + "=" + ",".join(sorted(set(m.group(2).split(",")))), line)
            line = re.sub(r"\b(held:|pid=)\d+", r"\1N", line)
            events.append(re.sub(r"\b(\w*ms|gen)=\d+(?!\w)", r"\1=N", line))
        games = []
        wifi = os.path.join(self.root, "mnt/games/PaperPlane/wifi")
        for name in sorted(os.listdir(wifi)):
            with open(os.path.join(wifi, name)) as fh:
                games.append(f"{name}: " + fh.read().replace(self.case, "<case>"))
        return {"commands": cmds, "log": events, "games": games}

    def switches_seen(self, got):
        """Which switches a round's commands and log show: (keep lease, ask address, channel first), each True/False,
        and the TERMs udhcpc got (a release at each of the round's four offs unless the lease is kept)."""
        cmds, log = "\n".join(got["commands"]), "\n".join(got["log"])
        return ("dhcp_keep lease=yes" in log, " -r 192.0.2.20" in cmds,
                " -I <case>/root/run/ppwifi/wpa_hint.conf" in cmds and "wpa_cli set initial_freq_list 0" in cmds,
                cmds.count("TERM udhcpc"))

    def test_switches_on_give_the_rg_sp_s_commands(self):
        """All three on (the RG SP's facts): the lease kept at every off (no TERM), the address asked, the saved channel
        first; the channels and addrs files on GAMES; no udhcpc left."""
        self.set_facts(on=SWITCHES)
        got = self.switch_round()
        self.assertEqual(self.switches_seen(got), (True, True, True, 0))
        self.assertEqual(sorted(g.split(":")[0] for g in got["games"]),
                         ["addrs", "channels", "enabled", "wpa_supplicant.conf"])
        self.assertEqual(self.pids("udhcpc"), [])

    def test_no_facts_file_is_all_off(self):
        """No /etc/paperplane-device: all three off, even with the three names set to 1 in the
        environment (a kernel command-line word would put them there): ppwifi clears them before reading the facts."""
        self.set_facts(absent=True)
        env = {key: "1" for key in SWITCHES}
        self.env.update(env)
        got = self.switch_round(env)
        # All three off: a release at every off (udhcpc TERM), no address asked (no -r), a full scan (no -I, no
        # initial_freq_list), no channels or addrs file on GAMES and none of the switches' files in run/ppwifi.
        self.assertEqual(self.switches_seen(got), (False, False, False, 4))
        self.assertEqual([g.split(":")[0] for g in got["games"]], ["enabled", "wpa_supplicant.conf"])
        self.assertFalse({"addrs", "chan_on", "dhcp_ask", "wpa_hint.conf", "chan_miss"}
                         & set(os.listdir(os.path.join(self.root, "run/ppwifi"))))

    def test_each_switch_alone(self):
        """Each switch acts alone: its own lines and files, none of the other two's."""
        marks = {"PP_WIFI_KEEP_LEASE": ("dhcp_keep ",), "PP_WIFI_ASK_ADDRESS": ("dhcp_ask ",),
                 "PP_WIFI_CHANNEL_FIRST": ("channel_first ", "channel_saved ")}
        for key in SWITCHES:
            with self.subTest(switch=key):
                if key != SWITCHES[0]:
                    self.setUp()
                self.set_facts(on=(key,))
                got = self.switch_round()
                cmds, log = "\n".join(got["commands"]), "\n".join(got["log"])
                for other, words in marks.items():
                    for w in words:
                        (self.assertIn if other == key else self.assertNotIn)(w, log, (key, w))
                names = [g.split(":")[0] for g in got["games"]]
                self.assertEqual("addrs" in names, key == "PP_WIFI_ASK_ADDRESS", names)
                self.assertEqual("channels" in names, key == "PP_WIFI_CHANNEL_FIRST", names)
                self.assertEqual(" -r 192.0.2.20" in cmds, key == "PP_WIFI_ASK_ADDRESS")
                self.assertEqual(" -I <case>/root/run/ppwifi/wpa_hint.conf" in cmds, key == "PP_WIFI_CHANNEL_FIRST")
                self.assertEqual("wpa_cli set initial_freq_list 0" in cmds, key == "PP_WIFI_CHANNEL_FIRST")
                # A release (udhcpc's TERM) at each of the four offs, unless the lease is kept: then none.
                self.assertEqual(cmds.count("TERM udhcpc"), 0 if key == "PP_WIFI_KEEP_LEASE" else 4)
                if key == "PP_WIFI_KEEP_LEASE":
                    self.assertEqual([l for l in got["log"] if l.startswith("dhcp_keep ")],
                                     ["dhcp_keep lease=yes at=off", "dhcp_keep lease=yes at=sleep",
                                      "dhcp_keep lease=yes at=power_off", "dhcp_keep lease=yes at=off"])
                    self.assertEqual(self.pids("udhcpc"), [])
                self.tearDown()

    def test_sdio_keys_empty_touch_no_host(self):
        """The V4's device.conf has no PPWIFI_SDIO_* keys: on, a person's off, a boot with Wi-Fi saved off ('boot
        host_off', which boot.sh never sends on the V4) and on again run no host step: the stand-in shell is never
        called, nothing under /sys/bus changes and no host_ or probe_retry line is logged, even with the keys in the
        environment (load_device clears them before it sources device.conf)."""
        self.sdio_host()
        self.env.update({"PPWIFI_SDIO_HOST": "4021000.mmc", "PPWIFI_SDIO_MATCH": "v024CdC821",
                         "PPWIFI_SDIO_DRIVER": "rtw88_8821cs"})
        before = self.sys_tree()
        self.ppwifi("on")
        self.wait_settled("on")
        self.ppwifi("off")
        self.wait_settled("off")
        self.put(os.path.join(self.root, "mnt/games/PaperPlane/wifi/enabled"), "0\n")
        self.assertEqual(self.ppwifi("boot", "host_off").returncode, 0)
        self.wait_settled("off")
        self.ppwifi("on", env={"FAKE_NO_IFACE": "1"})
        self.wait_settled("off")
        self.assertNotIn("sysfs", self.cmds())
        self.assertEqual(self.sys_tree(), before)
        self.assertNotRegex(self.log(), r"host_|probe_retry")

    def sdio_round(self):
        """With the RG SP's SDIO keys in device.conf: on (the host bound), a person's off, on, off, on, a sleep, a boot
        with Wi-Fi saved off ('boot host_off'), and an on whose interface never comes (the probe retry)."""
        self.sdio_host()
        self.write_conf(1, SDIO_KEYS)
        self.mkdir(os.path.join(self.root, "sys/bus/sdio/drivers/rtw88_8821cs"))
        self.put(os.path.join(self.root, "sys/bus/sdio/drivers/rtw88_8821cs/bind"))
        for cmd, state in (("on", "on"), ("off", "off"), ("on", "on"), ("off", "off"), ("on", "on"),
                           ("suspend", "off")):
            self.ppwifi(cmd)
            self.wait_settled(state)
        # A power cycle with Wi-Fi saved off (run/ppwifi gone; the host bound again by the kernel, as the sleep left
        # it): boot.sh's "boot host_off" about 2 s after the first frame.
        self.sh("/t/bb/killall -KILL wpa_supplicant wpa_cli udhcpc 2>/dev/null; true")
        self.remove(os.path.join(self.root, "run/ppwifi"))
        self.put(os.path.join(self.root, "mnt/games/PaperPlane/wifi/enabled"), "0\n")
        self.assertEqual(self.ppwifi("boot", "host_off").returncode, 0)
        self.wait_settled("off")
        self.ppwifi("on", env={"FAKE_NO_IFACE": "1"})
        self.wait_settled("off")
        return self.round_record()

    def test_sdio_keys_set_unbind_and_bind(self):
        """With the RG SP's SDIO keys: a person's off unbinds the host (after the modules), the next on binds it first,
        a sleep leaves it, a boot with Wi-Fi saved off unbinds it in a job, and an on whose probe fails binds the SDIO
        function again at once twice (the probes fail here too), then once more after the interface's wait (the probe
        retry): the host's unbind and bind in that order. The chip lock is held through each on's power-up only."""
        self.set_facts(on=SWITCHES)
        got = self.sdio_round()
        unbind = "sysfs 4021000.mmc > /sys/bus/platform/drivers/sunxi-mmc/unbind"
        bind = "sysfs 4021000.mmc > /sys/bus/platform/drivers/sunxi-mmc/bind"
        rebind = "sysfs mmc2:0001:1 > /sys/bus/sdio/drivers/rtw88_8821cs/bind"
        self.assertEqual([c for c in got["commands"] if c.startswith("sysfs")],
                         [unbind, bind, unbind, bind, unbind, bind, rebind, rebind])
        rebound = "probe_rebind dev=mmc2:0001:1 driver=rtw88_8821cs tries=2 rc=0 ms=N bound=no"
        retry = "probe_retry dev=mmc2:0001:1 driver=rtw88_8821cs rc=0 ms=N iface=no"
        self.assertLess(got["log"].index(rebound), got["log"].index(retry))
        log = "\n".join(got["log"])
        self.assertEqual(log.count("probe_rebind"), 1, "the ons whose probe worked: nothing")
        self.assertNotIn("chip_lock", log)
        self.assertFalse(os.path.exists(os.path.join(self.root, "run/ppwifi/chip")))

    # ------------------- the V4's own facts: lease kept, address asked, channel first off

    def test_the_v4_s_own_facts_keep_the_lease_and_leave_nothing(self):
        """The V4's facts as its builder writes them (no set_facts: PP_WIFI_KEEP_LEASE and PP_WIFI_ASK_ADDRESS 1,
        PP_WIFI_CHANNEL_FIRST 0). A person's off, a sleep and a power-off each KILL udhcpc
        (dhcp_keep, no TERM: no release), and what the KILLed udhcpc leaves is gone after the off as after a release: no
        udhcpc, no pid file, lease, start or frame-count file, dhcp_due, an empty resolv.conf, the address flushed and
        wlan0 down before the unloads, a summary with no address. The next on starts one udhcpc that asks for the kept
        address (-r) and scans every channel (no -I); no channel line, and no channels file on GAMES."""
        e = {"FAKE_FREQ": "2437", "FAKE_UDHCPC_DELAY": "0.8"}
        self.save_network()
        self.mkdir(os.path.join(self.root, "mnt/games/PaperPlane/wifi"))
        with open(os.path.join(self.root, "mnt/games/PaperPlane/wifi/wpa_supplicant.conf"), "w") as fh:
            fh.write(f"ctrl_interface={self.case}/root/run/ppwifi/wpa\nupdate_config=1\n"
                     'network={\n\tssid="saved"\n\tpsk="made-up"\n}\n')
        run = os.path.join(self.root, "run/ppwifi")
        self.ppwifi("on", env=e)
        self.wait_log("dhcp bound", 1)
        self.wait_settled("on")
        n = 1
        for cmd, back, at in (("off", "on", "off"), ("suspend", "resume", "sleep"), ("shutdown", None, "power_off")):
            with self.subTest(off=cmd):
                start = len(self.cmds().splitlines())
                self.assertEqual(self.ppwifi(cmd, env=e).returncode, 0, self.log())
                self.wait_settled("off")
                after = self.cmds().splitlines()[start:]
                self.assertNotIn("TERM udhcpc", after, f"{cmd}: a release was sent")
                self.assertIn("TERM wpa_cli", after)
                self.assertEqual(self.log().count(f"dhcp_keep lease=yes at={at}"), 1, self.log())
                self.assertEqual(self.pids("udhcpc"), [])
                for name in ("udhcpc.pid", "lease", "udhcpc_start", "udhcpc_tx", "dhcp_due"):
                    self.assertFalse(os.path.exists(os.path.join(run, name)), f"{cmd}: run/ppwifi/{name} left")
                self.assertEqual(open(os.path.join(run, "resolv.conf")).read(), "")
                summary = open(os.path.join(run, "summary")).read()
                self.assertIn("\nip=\nconnected=0\n", summary)
                if cmd == "shutdown":
                    self.assertIn("ip link set wlan0 down", after)
                    self.assert_stopped_for_power_off(start)
                else:
                    self.assertLess(after.index("ip addr flush dev wlan0"), after.index("rmmod rtl8xxxu"))
                    self.assertLess(after.index("ip link set wlan0 down"), after.index("rmmod rtl8xxxu"))
                    self.assert_fully_off()
                if back:
                    start = len(self.cmds().splitlines())
                    self.ppwifi(back, env=e)
                    n += 1
                    self.wait_log("dhcp bound", n)
                    self.wait_settled("on")
                    again = self.cmds().splitlines()[start:]
                    starts = [c for c in again if c.startswith("udhcpc start ")]
                    self.assertEqual(len(starts), 1, again)
                    self.assertTrue(starts[0].endswith(" -r 192.0.2.20"), starts[0])
                    self.assertFalse(any(" -I " in c for c in again if c.startswith("wpa_supplicant ")), again)
                    self.assertEqual(len(self.pids("udhcpc")), 1)
        games = os.path.join(self.root, "mnt/games/PaperPlane/wifi")
        self.assertFalse(os.path.exists(os.path.join(games, "channels")))
        self.assertNotIn("channel_", self.log())
        self.assertNotIn("initial_freq_list", self.cmds())
        self.assertEqual(open(os.path.join(games, "addrs")).read(), "7361766564 192.0.2.20\n")

    def test_an_odd_freq_saves_no_channel_and_costs_no_wait(self):
        """wpa_cli status with a junk freq= (all three switches on, as on the RG SP), through two whole rounds: the
        connection's channel_saved line says freq=? saved=-, nothing is written to GAMES, and the next on has no
        channel list: no -I, no channel_first wait, no initial_freq_list request. No freq= line, freq=0 and one out of
        range take the same check (chan_freq_ok): test_an_odd_freq_is_not_saved."""
        self.set_facts(on=SWITCHES)
        e = {"FAKE_UDHCPC_DELAY": "0.5", "FAKE_FREQ": "2437x"}
        self.save_network()
        for n in (1, 2):
            self.ppwifi("on", env=e)
            self.wait_log("dhcp bound", n)
            self.wait_log("channel_saved ", n)
            self.wait_settled("on")
            self.ppwifi("off", env=e)
            self.wait_settled("off")
        saved = [l.split(" ", 1)[1] for l in self.log().splitlines() if " channel_saved " in l]
        self.assertEqual(len(saved), 2, self.log())
        for line in saved:
            self.assertRegex(line, r"^channel_saved path=(full|-) ms=(\d+|-) freq=\? saved=-$")
        self.assertFalse(os.path.exists(os.path.join(self.root, "mnt/games/PaperPlane/wifi/channels")))
        self.assertNotIn("channel_first", self.log())
        self.assertNotIn(" -I ", self.cmds())
        self.assertNotIn("initial_freq_list", self.cmds())

    ODD_FREQ_SCRIPT = r"""
. "$PAPERPLANE_LIB/ppwifi"
load_device
mkdir -p "$R" "$RUN_DIR"
printf '7361766564\n' >"$R/saved"
printf 'wpa_state=COMPLETED\nssid_hex=7361766564\n' >"$R/link"
mkdir -p "$CTRL"; : >"$CTRL/wlan0"
for f in none 0 2437x 99999 2437; do
    if [ "$f" = none ]; then printf 'wpa_state=COMPLETED\nid=0\n' >"$FAKE/wpa_status"
    else printf 'wpa_state=COMPLETED\nid=0\nfreq=%s\n' "$f" >"$FAKE/wpa_status"; fi
    [ "$f" = 2437 ] || { chan_saved; HINT=; chan_hint; echo "$f hint=${HINT:-none} channels=$([ -e "$CHANNELS" ] && echo yes || echo no)"; }
done
chan_saved; echo "2437 channels=$([ -e "$CHANNELS" ] && echo yes || echo no)"
"""

    def test_an_odd_freq_is_not_saved(self):
        """chan_saved (sourced, as the connect path calls it) with no freq= line, freq=0, a junk value and one out of
        range: freq=? saved=- each, no channels file, no channel list for the next on; then 2437, on the same root,
        is saved (the network and GAMES were fine: only the value kept it out)."""
        self.set_facts(on=SWITCHES)
        r = self.sh(self.ODD_FREQ_SCRIPT, dict(self.env, PPWIFI_SOURCE_ONLY="1"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines(), [f"{f} hint=none channels=no" for f in ("none", "0", "2437x", "99999")]
                         + ["2437 channels=yes"])
        saved = [re.sub(r"path=\S+ ms=\S+ ", "", l.split(" ", 1)[1]) for l in self.log().splitlines()
                 if " channel_saved " in l]
        self.assertEqual(saved, ["channel_saved freq=? saved=-"] * 4 + ["channel_saved freq=2437 saved=new"],
                         self.log())

    CARD_SCRIPT = r"""
. "$PAPERPLANE_LIB/ppwifi"
load_device
mkdir -p "$R" "$RUN_DIR"
printf '7361766564\n' >"$R/saved"
printf 'wpa_state=COMPLETED\nssid_hex=7361766564\n' >"$R/link"
printf 'wpa_state=COMPLETED\nid=0\nfreq=2437\n' >"$FAKE/wpa_status"
mkdir -p "$CTRL"; : >"$CTRL/wlan0"
addr_card_read 7361766564; echo "before rc=$? read=$CARD_ADDR"
HINT=; chan_hint; echo "before hint=${HINT:-none}"
addr_card_save 7361766564 192.0.2.20; echo "rc=$? addr=$CARD_SAVED"
chan_saved; echo "rc=$?"
addr_card_read 7361766564; echo "rc=$? read=$CARD_ADDR"
HINT=; chan_hint; echo "hint=${HINT:-none}"
"""

    def card_case(self, prepare):
        """CARD_SCRIPT (ppwifi's card-file functions, sourced as the connect path calls them) on a root that prepare()
        set up; its lines and the wifi.log lines without their times."""
        prepare(os.path.join(self.root, "mnt/games"))
        r = self.sh(self.CARD_SCRIPT, dict(self.env, PPWIFI_SOURCE_ONLY="1"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout.splitlines(), [l.split(" ", 1)[1] for l in self.log().splitlines()]

    def test_the_card_files_with_no_folder_a_blocked_one_or_no_games(self):
        """GAMES/PaperPlane/wifi/channels and addrs (the functions themselves, as the connect path calls them when
        the switches are on): with the folder missing it is
        made and both files written; where it cannot be made (a file in its place: as on a read-only or broken card,
        every write fails) both writes fail and say so, and nothing is read; with GAMES not mounted nothing is written.
        Exit 0 each: the connect path never stops on them (they hold no wait: no sleep, no lock)."""
        def no_folder(games):
            shutil.rmtree(os.path.join(games, "PaperPlane"))
        out, log = self.card_case(no_folder)
        self.assertEqual(out, ["before rc=1 read=", "before hint=none", "rc=0 addr=new", "rc=0", "rc=0 read=192.0.2.20",
                               "hint=2437"])
        self.assertRegex("\n".join(log), r"(?m)^channel_saved path=\S+ ms=\S+ freq=2437 saved=new$")
        for name, text in (("channels", "7361766564 2437\n"), ("addrs", "7361766564 192.0.2.20\n")):
            self.assertEqual(open(os.path.join(self.root, "mnt/games/PaperPlane/wifi", name)).read(), text)

        self.setUp()

        def blocked(games):
            shutil.rmtree(os.path.join(games, "PaperPlane"))
            self.put(os.path.join(games, "PaperPlane"), "not a folder\n")
        out, log = self.card_case(blocked)
        self.assertEqual(out, ["before rc=1 read=", "before hint=none", "rc=0 addr=failed", "rc=0", "rc=1 read=",
                               "hint=none"])
        self.assertRegex("\n".join(log), r"(?m)^channel_saved path=\S+ ms=\S+ freq=2437 saved=failed$")
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "mnt/games"))), ["PaperPlane"])

        self.setUp()

        def no_games(games):
            self.put(os.path.join(self.root, "proc", "mounts"), "/dev/mmcblk0p2 / ext4 ro 0 0\n")
        out, log = self.card_case(no_games)
        self.assertEqual(out, ["before rc=1 read=", "before hint=none", "rc=0 addr=no_games", "rc=0", "rc=1 read=",
                               "hint=none"])
        self.assertRegex("\n".join(log), r"(?m)^channel_saved path=\S+ ms=\S+ freq=2437 saved=no_games$")
        self.assertFalse(os.path.exists(os.path.join(self.root, "mnt/games/PaperPlane/wifi")))

    def test_corrupt_card_files_count_only_their_good_lines(self):
        """A channels or addrs file a cut write or a computer left damaged: control bytes, CRLF line ends, names that
        are not hex, a channel out of range, a 3000-byte line. Only well-formed lines are read (the channel list gets
        2462, the address 192.0.2.21), and the next write keeps only well-formed lines."""
        def corrupt(games):
            d = os.path.join(games, "PaperPlane", "wifi")
            self.mkdir(d)
            with open(os.path.join(d, "channels"), "wb") as fh:
                fh.write(b"\x00\x01\x02 junk\nzz 2437\n" + b"x" * 3000 + b"\n7361766564 99999\n7361766564 2412\r\n"
                         b"7361766564 2462\n")
            with open(os.path.join(d, "addrs"), "wb") as fh:
                fh.write(b"\x00\x01 junk\nzz 192.0.2.22\n" + b"y" * 3000 + b"\n7361766564 192.0.2.21\n")
        out, log = self.card_case(corrupt)
        self.assertEqual(out, ["before rc=0 read=192.0.2.21", "before hint=2462", "rc=0 addr=changed", "rc=0",
                               "rc=0 read=192.0.2.20", "hint=2437"])
        self.assertRegex("\n".join(log), r"(?m)^channel_saved path=\S+ ms=\S+ freq=2437 saved=changed$")
        d = os.path.join(self.root, "mnt/games/PaperPlane/wifi")
        self.assertEqual(open(os.path.join(d, "addrs")).read(), "7361766564 192.0.2.20\n")
        self.assertEqual(open(os.path.join(d, "channels")).read(), "7361766564 2437\n")

# The devices without Wi-Fi or Bluetooth (device.json "wireless": null).
NO_WIFI = {"rg28xx"}


class WifiParametersByChip(unittest.TestCase):
    """Every device's Wi-Fi load parameters as its builder writes them into device.conf: on each H700 device (RTL8821CS,
    rtw88) rtw88_core gets disable_lps_deep=y and no other module gets anything; on each RK3326 device (RTL8188F,
    rtl8xxxu) no module gets a parameter."""

    def conf_params(self, record):
        text = wireless_lib.device_conf(record, {}, False)
        return {m: v for m, v in re.findall(r'(?m)^PPWIFI_PARAMS_([a-z0-9_]+)="(.*)"$', text)}

    def test_every_device(self):
        chips = {}
        for device in sorted(os.listdir(os.path.join(ROOT, "devices"))):
            if not os.path.exists(os.path.join(ROOT, "devices", device, "device.json")):
                continue
            data = scratch_data.data(device)
            with open(os.path.join(ROOT, "devices", device, "device.json")) as fh:
                chip = json.load(fh)["chip"]
            chips.setdefault(chip, []).append(device)
            with self.subTest(device=device):
                if device in NO_WIFI:  # no wireless section, nothing to load
                    self.assertNotIn("wireless", data)
                    continue
                record = data["wireless"]
                params = self.conf_params(record)
                self.assertEqual(sorted(params), sorted(m["name"] for m in record["modules"]))
                if chip == "h700":
                    self.assertEqual(record["modules"][-1]["name"], "rtw88_8821cs")
                    self.assertEqual(params, dict({m["name"]: "" for m in record["modules"]},
                                                  rtw88_core="disable_lps_deep=y"))
                else:
                    self.assertEqual(chip, "rk3326")
                    self.assertEqual(record["modules"][-1]["name"], "rtl8xxxu")
                    self.assertEqual(set(params.values()), {""})
        self.assertEqual(sorted(chips), ["h700", "rk3326"])


class WirelessStaging(unittest.TestCase):
    """The builder and the RK3326 devices' Linux 7.2 wireless section (the chip's defaults, chips/rk3326/chip.json,
    with each device.json's chip, USB ID and firmware)."""

    def device_dir(self, record=None):
        """A scratch copy of the V4's data whose wireless section is record (None: none: no Wi-Fi), with the pins."""
        folder = scratch_data.scratch_device(self, "a10mini-v4", {"wireless": record or scratch_data.DELETE},
                                             {"wireless": scratch_data.DELETE})
        return folder, copy.deepcopy(PINS)

    def v4_record(self):
        return copy.deepcopy(scratch_data.data("a10mini-v4")["wireless"])

    def test_v4_record_loads(self):
        wireless = wireless_lib.load_record(DEVICE, PINS, RK_FIRMWARE)
        rec = wireless["record"]
        self.assertEqual(wireless["where"], "devices/a10mini-v4/device.json wireless")
        self.assertEqual((rec["usb_id"], rec["driver"], rec["wpa_driver"]), ("0bda:f179", "rtl8xxxu", "nl80211"))
        self.assertIs(rec["bluetooth"], False)
        self.assertEqual([m["name"] for m in rec["modules"]],
                         ["rfkill", "cfg80211", "libarc4", "mac80211", "usbcore", "udc_core", "dwc2", "rtl8xxxu"])
        self.assertEqual(sorted(m["path"] for m in rec["modules"]), sorted(PINS["wireless"]["modules"]["g7"]))
        self.assertEqual(rec["firmware_files"], ["rtlwifi/rtl8188fufw.bin"])
        self.assertEqual(rec["module_parameters"], {})

    def test_the_v4_s_wifi_switches(self):
        """PP_WIFI_KEEP_LEASE and PP_WIFI_ASK_ADDRESS are 1 in the facts the V4's builder writes; PP_WIFI_CHANNEL_FIRST
        is 0."""
        for key, value in zip(SWITCHES, ("1", "1", "0")):
            self.assertEqual(FACTS["facts"][key], value, key)
            self.assertIn(f"\n{key}='{value}'\n", FACTS["text"])

    def test_no_record_means_no_wifi(self):
        tmp, pins = self.device_dir()
        self.assertIsNone(wireless_lib.load_record(tmp, pins, RK_FIRMWARE))

    def test_values_that_reach_the_shell_file_are_checked(self):
        bad = [("interface", "wlan0; reboot"), ("usb_id", "0bda:f179 x"), ("wpa_driver", "nl80211 -x"),
               ("bluetooth", True), ("format", 1), ("kernel_release", "6.1.0"), ("host", "ff300000.usb x"),
               ("usb_path", "1-1;x"), ("driver", "nosuchdrv"), ("firmware_files", "x.bin"),
               ("module_parameters", {"rtl8xxxu": "debug=1"}),
               ("module_parameters", ["debug=1"]),
               ("module_parameters", {"nosuchmod": {"debug": 1}}),
               ("module_parameters", {"rtl8xxxu": {}}),
               ("module_parameters", {"rtl8xxxu": {"de bug": 1}}),
               ("module_parameters", {"rtl8xxxu": {"debug": True}}),
               ("module_parameters", {"rtl8xxxu": {"debug": "$(reboot)"}})]
        for key, value in bad:
            record = self.v4_record()
            record[key] = value
            with self.assertRaises(builder.BuildError, msg=key):
                wireless_lib.load_record(*self.device_dir(record), RK_FIRMWARE)
            # The builder's own check, without the schema's before it.
            data = copy.deepcopy(builder.common.device_data(ROOT, "a10mini-v4"))
            data["data"]["wireless"] = record
            with unittest.mock.patch.object(builder.common, "device_data", return_value=data), \
                    self.assertRaises(builder.BuildError, msg=key):
                wireless_lib.load_record(DEVICE, PINS, RK_FIRMWARE)
        for entry in ({"name": "dwc2; x", "path": "kernel/a/dwc2.ko"},
                      {"name": "dwc2", "path": "kernel/../dwc2.ko"},
                      {"name": "dwc2", "path": "kernel/drivers/usb/dwc2/usbcore.ko"},
                      {"name": "dwc2", "path": "kernel/drivers/usb/dwc2/dwc2.ko", "why": "w"}):
            record = self.v4_record()
            record["modules"][6] = entry
            with self.assertRaises(builder.BuildError, msg=str(entry)):
                wireless_lib.load_record(*self.device_dir(record), RK_FIRMWARE)

    def test_a_record_on_the_other_bus_is_refused(self):
        """Each chip names its Wi-Fi bus (chips/<chip>/chip.json wireless.bus: usb on the RK3326, sdio on the H700):
        the H700's SDIO record on an RK3326 device, or the V4's USB record on an H700 device, is refused, and so is a
        chip part without the bus."""
        h700 = load("image.boot.extlinux", "image/boot/extlinux.py")
        h700_pins = h700.load_pins()
        self.assertEqual((PINS["wireless"]["bus"], h700_pins["wireless"]["bus"]), ("usb", "sdio"))
        cases = (("a10mini-v4", DEVICE, PINS, scratch_data.data("rg-sp")["wireless"], "bus sdio, but this chip's Wi-Fi "
                  "is on usb (chips/rk3326/chip.json wireless.bus)"),
                 ("rg-sp", os.path.join(ROOT, "devices", "rg-sp"), h700_pins, self.v4_record(), "bus usb, but this "
                  "chip's Wi-Fi is on sdio (chips/h700/chip.json wireless.bus)"))
        for device, folder, pins, record, why in cases:
            data = copy.deepcopy(builder.common.device_data(ROOT, device))
            data["data"]["wireless"] = copy.deepcopy(record)
            with self.subTest(device=device), \
                    unittest.mock.patch.object(builder.common, "device_data", return_value=data), \
                    self.assertRaises(builder.BuildError) as caught:
                wireless_lib.load_record(folder, pins, wireless_lib.firmware_manifest(pins))
            self.assertIn(why, str(caught.exception))
        pins = copy.deepcopy(PINS)
        del pins["wireless"]["bus"]
        with self.assertRaises(builder.BuildError) as caught:
            wireless_lib.load_record(DEVICE, pins, RK_FIRMWARE)
        self.assertIn("chips/rk3326/chip.json: wireless.bus must be one of sdio, usb", str(caught.exception))

    def test_device_conf(self):
        wireless = wireless_lib.load_record(DEVICE, PINS, RK_FIRMWARE)
        text = wireless_lib.wifi_device_conf(wireless, PINS, True)
        self.assertIn("PPWIFI_CHIP=RTL8188FU\nPPWIFI_USB_ID=0bda:f179\n", text.replace(
            "# The chip's USB ID (vendor:product): ppwifi's log times its appearance (usb_ms) by it.\n", ""))
        self.assertIn("    7.2.0-pp1-g7)\n", text)
        self.assertIn('PPWIFI_MODULES="rfkill cfg80211 libarc4 mac80211 usbcore udc_core dwc2 rtl8xxxu"\n', text)
        self.assertIn("/lib/modules/7.2.0-pp1-g7/kernel/drivers/net/wireless/realtek/rtl8xxxu/rtl8xxxu.ko\"", text)
        self.assertIn("PPWIFI_SLEEP_HOOK=1\n", text)
        self.assertIn("PPWIFI_SLEEP_HOOK=0\n", wireless_lib.wifi_device_conf(wireless, PINS, False))
        self.assertNotIn("SDIO", text.replace("PPWIFI_SDIO", ""))
        for m in wireless["record"]["modules"]:
            self.assertIn(f'PPWIFI_PARAMS_{m["name"]}=""\n', text)
        for line in text.splitlines():
            self.assertRegex(line, r'^(#.*|\s+\S+\)|\s+;;|esac|case \$PPWIFI_RELEASE in|read -r .*'
                                   r'|\s*PPWIFI_[A-Z_]+=("[a-z0-9_ ./-]+"|[A-Za-z0-9_.:,-]*)'
                                   r'|PPWIFI_PARAMS_[a-z0-9_]+="([a-z0-9_]+=[A-Za-z0-9_.,:-]+( [a-z0-9_]+=[A-Za-z0-9_.,:-]+)*)?")$', line)

    def test_tools_are_static_and_pinned(self):
        pins = PINS["wireless"]["tools"]["binaries"]
        for name in common.WIFI_TOOLS + common.TIME_TOOLS + common.XFER_TOOLS:
            pin = pins[name]
            with open(common.pinned_file(ROOT, pin), "rb") as fh:  # the build cache's, or the file the pin names
                data = fh.read()
            self.assertEqual(hashlib.sha256(data).hexdigest(), pin["sha256"])
            info = common.elf_deps.parse_elf(data)
            self.assertEqual(info["machine"], "AArch64")
            self.assertIsNone(info["interp"])
            self.assertEqual(info["needed"], [])
        self.assertEqual(pins["ppsntp"], PINS["time_sync"]["binaries"]["ppsntp"])
        self.assertEqual(pins["ppxferd"], PINS["file_transfer"]["binaries"]["ppxferd"])
        # Built from source into the build cache (packages/wpa-supplicant, ppsntp, ppxferd).
        for name in common.WIFI_TOOLS:
            self.assertEqual((pins[name]["package"], pins[name]["output"]), ("wpa-supplicant", name))
        for name in common.TIME_TOOLS + common.XFER_TOOLS:
            self.assertEqual((pins[name]["package"], pins[name]["output"]), (name, name))
        with open(os.path.join(ROOT, "THIRD_PARTY.md")) as fh:
            third = fh.read()
        for word in ("wpa_supplicant", "libnl", "musl"):
            self.assertIn(word, third)

    def staged(self, record=None):
        """The Wi-Fi files of the V4's root as the builder stages them: the module tree (Wi-Fi's set only) and
        wireless.stage_wireless."""
        stage = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, stage)
        os.makedirs(os.path.join(stage, "etc"))
        w = wireless_lib.load_record(DEVICE, PINS, RK_FIRMWARE)
        if record is not None:
            w["record"] = record
        kernel = builder.load_kernel(PINS, KERNEL_DIR)
        trees = games.load_module_trees(KERNEL_DIR, kernel["kernels"], games.load_games_pins(PINS), PINS, gpu=False,
                                        wifi={"order": w["record"]["modules"], "modules": PINS["wireless"]["modules"],
                                              "closure_of_all": True})
        wireless_lib.check_wifi_module_parameters(w["record"], trees)
        firmware = wireless_lib.load_firmware(w["record"]["firmware_files"], w["where"], RK_FIRMWARE)
        tools = {n: wireless_lib.read_static_tool(n, PINS["wireless"]["tools"]["binaries"][n])
                 for n in wireless_lib.WIFI_TOOL_NAMES}
        games.stage_games(stage, None, None, trees)
        report = wireless_lib.stage_wireless(stage, w, trees, tools, firmware, PINS["wireless"]["ca_bundle"], True,
                                             "test", ROOT)
        return stage, w, trees, report

    @unittest.skipUnless(KERNEL_BUILT, "needs the 7.2 kernel build (tools/build_kernel.sh rk3326 g7)")
    def test_stage_puts_only_the_record_s_files_in_the_root(self):
        stage, w, trees, report = self.staged()
        found = sorted(os.path.relpath(os.path.join(b, n), stage) for b, _d, ns in os.walk(stage) for n in ns)
        rel = "lib/modules/7.2.0-pp1-g7/"
        self.assertEqual(found, sorted([
            "etc/ppwifi/device.conf", "etc/resolv.conf", "etc/ssl/certs/ca-certificates.crt", rel + "modules.dep",
            "usr/sbin/ppsntp", "usr/sbin/ppxferd", "usr/sbin/wpa_cli", "usr/sbin/wpa_supplicant",
            # SSH goes with the network: the server, its key tool, scp and sftp-server.
            "usr/sbin/dropbear", "usr/sbin/dropbearkey", "usr/sbin/scp", "usr/sbin/sftp-server",
            # The firmware rtl8xxxu loads (request_firmware) and Realtek's terms beside it.
            "lib/firmware/rtlwifi/rtl8188fufw.bin", "lib/firmware/rtlwifi/LICENCE.rtlwifi_firmware.txt"] +
            [rel + m["path"] for m in w["record"]["modules"]]))
        self.assertEqual(os.readlink(os.path.join(stage, "etc/resolv.conf")), "/run/ppwifi/resolv.conf")
        # The TLS roots go with the network.
        self.assertEqual(report["ca_bundle"]["sha256"], PINS["tls"]["ca_bundle"]["sha256"])
        dep = open(os.path.join(stage, rel, "modules.dep")).read()
        self.assertIn("kernel/drivers/usb/dwc2/dwc2.ko: kernel/drivers/usb/gadget/udc/udc-core.ko "
                      "kernel/drivers/usb/core/usbcore.ko\n", dep)
        with open(os.path.join(stage, "etc/ppwifi/device.conf")) as fh:
            self.assertEqual(fh.read(), wireless_lib.wifi_device_conf(w, PINS, True))
        self.assertIs(report["load_at_boot"], False)

    @unittest.skipUnless(KERNEL_BUILT, "needs the 7.2 kernel build (tools/build_kernel.sh rk3326 g7)")
    def test_parameters_are_checked_against_the_module(self):
        record = self.v4_record()
        record["module_parameters"] = {"dwc2": {"rtw_drv_log_level": 3}}
        with self.assertRaisesRegex(builder.BuildError, "dwc2.ko has no parameter"):
            self.staged(record)

    @unittest.skipUnless(KERNEL_BUILT, "needs the 7.2 kernel build (tools/build_kernel.sh rk3326 g7)")
    def test_wrong_order_is_refused(self):
        record = self.v4_record()
        record["modules"] = [record["modules"][i] for i in (1, 0, 2, 3, 4, 5, 6, 7)]
        with self.assertRaisesRegex(builder.BuildError, "cfg80211 needs"):
            self.staged(record)

    def test_nothing_loads_before_the_menu(self):
        self.assertEqual(games.MODULES_BEFORE_FRAME, ())

    def test_text_menu_and_logger_use_the_sleep_free_path(self):
        menu = open(os.path.join(SYSTEM, "lib", "paperplane", "menu.sh")).read()
        self.assertIn('"$LIB/ppwifi" on', menu)
        self.assertNotIn("power/state", menu)
        boot = open(os.path.join(SYSTEM, "lib", "paperplane", "boot.sh")).read()
        start = boot.index("start_services() {")
        self.assertIn("services_timer </dev/null", boot[start:boot.index("\n}", start)])
        start = boot.index("services_timer() {")
        self.assertIn("\n    wifi_timer\n", boot[start:boot.index("\n}", start)])
        start = boot.index("wifi_timer() {")
        self.assertIn("wifi_after_first_frame", boot[start:boot.index("\n}", start)])
        shutdown = open(os.path.join(SYSTEM, "lib", "paperplane", "shutdown.sh")).read()
        self.assertLess(shutdown.index("\nstop_wifi\n"), shutdown.index("\nunmount_games\n"))


if __name__ == "__main__":
    unittest.main()
