#!/bin/sh
# The SD power cut before a warm reboot, the last step of "shutdown.sh reboot" on an image with
# /etc/paperplane-sd-powercut. Without it the A10 Mini V4 with a 128 GB Lexar card can hang on a warm reboot.
#
#   busybox sh powercut.sh BUSYBOX MS SYS KMSG RUN_DIR HOST DRIVER [REGULATOR [SECOND]]
#
# shutdown.sh runs it from a tmpfs copy, with BusyBox, once the card is unmounted: the root is on the card that goes
# away here, so nothing below may read it. Unbinding the SD host runs mmc_remove_host, whose power-off drops vcc_sd
# (V4: LDO6, not always-on) when the host was its last user; vccio_sd (LDO5, always-on, not writable from sysfs)
# stays at 1.8 V. Results go to the kernel log only. Every wait is bounded, and a failed or stuck unbind still
# reboots. REGULATOR is only read, for the log lines. SECOND is the other slot's host: with a card in it, it is a user
# of vcc_sd too, so it is unbound first.

BB=$1
MS=$2
SYS=$3
KMSG=$4
RUN_DIR=$5
HOST=$6
DRIVER=$7
REG=${8:-}
SECOND=${9:-}
UNBIND=$SYS/bus/platform/drivers/$DRIVER/unbind

k() {
    printf 'pp_powercut: %s\n' "$*" >>"$KMSG" 2>/dev/null
}

# VCC: the card regulator's state, microvolts and users, found by name (regulator numbers are not
# fixed).
regulator_state() {
    local r n st uv us
    VCC='not found'
    [ -n "$REG" ] || return 0
    for r in "$SYS"/class/regulator/regulator.*; do
        n=
        read -r n <"$r/name" 2>/dev/null
        [ "$n" = "$REG" ] || continue
        st=; uv=; us=
        read -r st <"$r/state" 2>/dev/null
        read -r uv <"$r/microvolts" 2>/dev/null
        read -r us <"$r/num_users" 2>/dev/null
        VCC="state=${st:-?} microvolts=${uv:-?} users=${us:-?}"
        return 0
    done
}

case $MS in ''|0*|*[!0-9]*) MS=0 ;; esac
[ "${#MS}" -le 4 ] || MS=0
case $HOST in ''|.*|*[!A-Za-z0-9._:-]*) HOST= ;; esac
case $DRIVER in ''|.*|*[!A-Za-z0-9._-]*) DRIVER= ;; esac
case $REG in .*|*[!A-Za-z0-9._-]*) REG= ;; esac
case $SECOND in .*|*[!A-Za-z0-9._:-]*) SECOND= ;; esac

# unbind_host HOST: sets rc, and n, the looks 0.05 s apart it took.
unbind_host() {
    n=0
    if [ -z "$1" ] || [ -z "$DRIVER" ]; then rc=no_host; return; fi
    if [ ! -e "$SYS/bus/platform/drivers/$DRIVER/$1" ]; then rc=not_bound; return; fi
    rm -f "$RUN_DIR/powercut.rc"
    ( printf '%s\n' "$1" >"$UNBIND"; printf '%s\n' "$?" >"$RUN_DIR/powercut.rc" ) </dev/null >/dev/null 2>&1 &
    # -s, not -e: the redirect makes the file before printf writes its line (under load a reader can find it empty).
    while [ ! -s "$RUN_DIR/powercut.rc" ] && [ "$n" -lt 60 ]; do
        "$BB" sleep 0.05
        n=$(( n + 1 ))
    done
    rc=timeout
    [ -s "$RUN_DIR/powercut.rc" ] && read -r rc <"$RUN_DIR/powercut.rc"
}

regulator_state
k "before unbind ms=$MS ${REG:-regulator} $VCC"
if [ -n "$SECOND" ]; then
    unbind_host "$SECOND"
    k "second slot $SECOND rc=$rc waited_ms=$(( n * 50 ))"
fi
unbind_host "$HOST"
regulator_state
k "unbind rc=$rc waited_ms=$(( n * 50 )) ${REG:-regulator} $VCC"

if [ "$MS" -gt 0 ]; then
    f=$(( MS % 1000 ))
    case ${#f} in 1) f=00$f ;; 2) f=0$f ;; esac
    "$BB" sleep "$(( MS / 1000 )).$f"
fi
regulator_state
k "after ms=$MS ${REG:-regulator} $VCC; reboot -f now"
exec "$BB" reboot -f
