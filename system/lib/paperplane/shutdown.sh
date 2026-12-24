#!/bin/sh
# Power-off and reboot, for the menu, the frontend supervisor and the kernel's /sbin/poweroff helper.
#
# Order: tell the frontend to stop, flush and unmount the game partition, write the boot record (the logger mounts
# GAMES again for it), power off. Root is read-only and never touched. A
# hang in any step ends at the watchdog, whose -f action still syncs. A reboot on an image with the SD power cut
# (/etc/paperplane-sd-powercut) ends in powercut.sh, run from a tmpfs copy.
#
# Usage: shutdown.sh poweroff|reboot

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"
# The device's facts and hooks: the restart word, the SD hosts to record, the test-mode registers.
device_facts

SHUTDOWN_WATCHDOG_SECS=${PAPERPLANE_SHUTDOWN_WATCHDOG:-15}
# Waits for the frontend's session after SIGTERM, in steps of 0.1 s: 2 s, or 5 s while a
# game runs in it (a process named in GAME_COMMS), so that the game can write its save
# and any auto save state. Both end as soon as the session is gone. 5 s is the custom
# menu's own wait for RetroArch (KILL_AFTER_MS). Well inside the 15 s watchdog.
STOP_TRIES=${PAPERPLANE_STOP_TRIES:-20}
GAME_STOP_TRIES=${PAPERPLANE_GAME_STOP_TRIES:-50}
GAME_COMMS=${PAPERPLANE_GAME_COMMS:-retroarch}
# The state captures before the record: a background job, looked at every 0.05 s for up to
# 2 s, so a sysfs read that never returns can't keep the record from being written.
CAPTURE_TRIES=${PAPERPLANE_CAPTURE_TRIES:-40}
# The card check before -f: about 2 s in all, in looks 0.05 s apart (card_guard).
GUARD_STEPS=${PAPERPLANE_GUARD_STEPS:-40}
# Looks 0.1 s apart for a record in flight before GAMES is unmounted (lock_records).
RECORD_WAIT_TRIES=${PAPERPLANE_RECORD_WAIT_TRIES:-30}
# The sum of the steps' own limits is longer than the watchdog: after its start, a game's 5 s save wait (5.1 s), the
# file transfer 1.25 s and SSH 1.1 s, the network services' wait and stops (stop_netapps, at most 8.5 s), then
# Bluetooth's 6 s and Wi-Fi's 5 s side by side (21.95 s), then GAMES 2 s and its syncs, the captures
# 2 s (4 s in the reboot test), the record, BOOT 2 s and the card check 2 s. So the radios' stops get only the time
# left until GAMES_BY_MS after the watchdog's start (their own limits stay the most they get, 1 s the least), and each
# ends within its budget and RADIO_SLACK: ppbt and ppwifi wait for nothing once their budget is spent. Every step
# before the radios at its limit: 7.45 s, then both radios 3 + 0.5 s, so GAMES's unmount starts by about 11 s and has
# its 2 s and its syncs before the watchdog at 15 s. The network services' wait gets nothing then;
# their stops at their limits (3.5 s) move GAMES's unmount to about 12.5 s. The record after it may then be cut
# short; the watchdog's -f syncs.
GAMES_BY_MS=$(( (SHUTDOWN_WATCHDOG_SECS - 4) * 1000 ))
# The most a radio's stop may run past its budget, in tenths: its last look and its own work once the budget is spent.
RADIO_SLACK=5
# What the network services' wait leaves, in tenths: their own stops (at most Syncthing's KILL 0.5 s, Tailscale 1.5 s and
# a left-over process 0.5 s, usually well under 0.5 s in all), then Bluetooth's and Wi-Fi's least with their slack
# (counted one after the other: a margin, as they run side by side).
NET_RESERVE=55

case ${1:-} in
    reboot) action=reboot; word=${PP_RESTART_WORD:-} ;;
    *) action=poweroff; word='Powering off' ;;
esac

# game_in_group PGID: true if a process in that process group has a name in GAME_COMMS.
# Reads /proc/<pid>/stat only, with no fork: "pid (comm) state ppid pgrp ...". The name
# is between the first "(" and the last ")".
game_in_group() {
    local want stat line comm game
    want=$1
    for stat in "$PROC"/[0-9]*/stat; do
        line=
        IFS= read -r line <"$stat" 2>/dev/null || [ -n "$line" ] || continue
        comm=${line#*(}
        comm=${comm%)*}
        set -- ${line##*) }
        [ "${3:-}" = "$want" ] || continue
        for game in $GAME_COMMS; do
            [ "$comm" = "$game" ] && return 0
        done
    done
    return 1
}

# Only when something else asked while a frontend runs, such as the kernel at low
# battery. A frontend that asks by itself has already exited by this point.
stop_frontend() {
    local pid tries limit game killed
    read_first_line "$FRONTEND_PID_FILE"
    pid=$LINE
    is_uint "$pid" || return 0
    game=0
    limit=$STOP_TRIES
    if game_in_group "$pid"; then
        game=1
        limit=$GAME_STOP_TRIES
    fi
    kill -TERM "-$pid" 2>/dev/null || return 0
    tries=0
    while [ "$tries" -lt "$limit" ] && kill -0 "-$pid" 2>/dev/null; do
        sleep 0.1
        tries=$(( tries + 1 ))
    done
    if kill -0 "-$pid" 2>/dev/null; then
        kill -KILL "-$pid" 2>/dev/null
        killed=1
    else
        killed=0
    fi
    printf 'game=%s waited_tries=%s of %s killed=%s\n' "$game" "$tries" "$limit" "$killed" \
        >"$RUN_DIR/frontend_stop" 2>/dev/null
    sleep 0.1
}

# The file transfer first: TERM lets ppxferd remove what an upload under way had
# written; KILL after 1 s. Nothing runs when it never started.
stop_xfer() {
    [ -e "$PAPERPLANE_ROOT/run/ppxfer/pid" ] || return 0
    "$LIB/ppxfer" stop shutdown </dev/null >/dev/null 2>>"$RUN_DIR/ppxfer.err"
}

# The SSH server and its sessions, before GAMES is unmounted: ppwifi's shutdown stops
# it too, this is for the case where Wi-Fi's stop does not run. Nothing runs when it never started.
stop_ssh() {
    [ -e "$PAPERPLANE_ROOT/run/ppssh/pid" ] || return 0
    "$LIB/ppssh" stop shutdown </dev/null >/dev/null 2>>"$RUN_DIR/ppssh.err"
}

# The network services (Tailscale, Syncthing), before Bluetooth, Wi-Fi and GAMES: Syncthing first waits for unsent
# changes, here at most what is left before GAMES_BY_MS but NET_RESERVE (the services' own stops, Bluetooth's and
# Wi-Fi's least), and never more than 5 s. ppwifi's shutdown stops them too; this is for the case where it does not
# run. Nothing runs on a boot where neither was switched or started (no run folder): ppnet also stops a process that
# lost its pid file, so the pid files alone do not decide.
stop_netapps() {
    local b
    [ -d "$PAPERPLANE_ROOT/run/ppts" ] || [ -d "$PAPERPLANE_ROOT/run/ppsync" ] || return 0
    left_tenths
    b=$(( LEFT - NET_RESERVE ))
    [ "$b" -gt 50 ] && b=50
    [ "$b" -lt 0 ] && b=0
    PPNET_DRAIN_TENTHS=$b "$LIB/ppnet" stop shutdown </dev/null >/dev/null 2>>"$RUN_DIR/ppnet.err"
    printf 'drain_tenths=%s\n' "$b" >"$RUN_DIR/netapps_stop" 2>/dev/null
}

# left_tenths: LEFT, the tenths of a second from now until GAMES_BY_MS after the watchdog's start (0 when past it).
# No fork.
left_tenths() {
    local start
    to_ms "$WATCHDOG_UP"; start=$MS
    uptime_now; to_ms "$UPTIME_NOW"
    LEFT=0
    [ -n "$start" ] && [ -n "$MS" ] || { LEFT=$(( GAMES_BY_MS / 100 )); return 0; }
    LEFT=$(( (start + GAMES_BY_MS - MS) / 100 ))
    [ "$LEFT" -gt 0 ] || LEFT=0
}

# Bluetooth's processes stopped and its pairings saved before the power goes, beside Wi-Fi's stop: at a power-off
# neither unloads its modules or releases the Wi-Fi host that the chip's Bluetooth side shares, so neither waits for
# the other. ppbt bounds itself (SHUTDOWN_BUDGET, 6 s): here to what is left before GAMES_BY_MS but its slack, at least
# 1 s. The saved choice is kept. Nothing runs without Bluetooth in this image or when ppbt never ran this boot.
stop_bt() {
    local rc b
    [ -r "$PAPERPLANE_ROOT/etc/ppbt/device.conf" ] && [ -d "$PAPERPLANE_ROOT/run/ppbt" ] || return 0
    left_tenths
    b=$(( LEFT - RADIO_SLACK ))
    [ "$b" -gt 60 ] && b=60
    [ "$b" -lt 10 ] && b=10
    PPBT_SHUTDOWN_BUDGET=$b "$LIB/ppbt" shutdown </dev/null >/dev/null 2>>"$RUN_DIR/ppbt.err"
    rc=$?
    printf 'rc=%s budget_tenths=%s\n' "$rc" "$b" >"$RUN_DIR/bt_stop" 2>/dev/null
}

# Wi-Fi's processes stopped before the power goes (its modules stay loaded). ppwifi bounds itself (SHUTDOWN_BUDGET,
# 5 s): here to what is left before GAMES_BY_MS but its slack, at least 1 s. The saved choice is kept.
stop_wifi() {
    local rc b
    [ -r "$WIFI_DEVICE_CONF" ] || return 0
    left_tenths
    b=$(( LEFT - RADIO_SLACK ))
    [ "$b" -gt 50 ] && b=50
    [ "$b" -lt 10 ] && b=10
    PPWIFI_SHUTDOWN_BUDGET=$b "$LIB/ppwifi" shutdown </dev/null >/dev/null 2>>"$RUN_DIR/ppwifi.err"
    rc=$?
    printf 'rc=%s budget_tenths=%s\n' "$rc" "$b" >"$RUN_DIR/wifi_stop" 2>/dev/null
}

# The driver a platform device is bound to, from the driver's own link: no fork. DRIVER.
platform_driver() {
    local d
    DRIVER=none
    for d in "$SYS"/bus/platform/drivers/*/"${1##*/}"; do
        [ -e "$d" ] || continue
        d=${d%/*}
        DRIVER=${d##*/}
    done
}

# What the hardware was set to just before the record, for a hang after a warm reboot.
# Only what this kernel has: no debugfs here
# (CONFIG_DEBUG_FS is not set), so no mmc ios; the SD side is the tuning record, the card,
# the mmc lines of the kernel log and the SD regulators. Shell reads, plus od, dmesg, grep and
# tail. Its own time is the last line.
prereboot_state() {
    local t0 d c f r name state uv users v p mmc
    uptime_now; t0=$UPTIME_NOW
    printf 'action=%s uptime=%s\n' "$action" "$t0"
    powercut_plan
    printf -- '-- at the request\n'
    if [ -r "$RUN_DIR/prereboot.start" ]; then cat "$RUN_DIR/prereboot.start"; else cat "$RUN_DIR/prereboot.start.tmp" 2>/dev/null; fi
    read_first_line "$RUN_DIR/t_settled"
    printf 'settled_timer_now=%s (%s)\n' "${LINE:-not_yet}" "$SETTLED_WHEN"
    settled_state; printf 'settled_subshell_now=%s\n' "$SETTLED_STATE"
    printf -- '-- sd host and card (no debugfs: CONFIG_DEBUG_FS is not set)\n'
    # The device's SD hosts (PP_RECORD_MMC_GLOB, such as *.dwmmc; none without one), and their
    # word in the kernel log lines kept below (dwmmc).
    mmc=${PP_RECORD_MMC_GLOB:-}
    for d in ${mmc:+"$SYS"/devices/platform/}$mmc; do
        [ -d "$d" ] || continue
        platform_driver "$d"
        read_first_line "$d/power/runtime_status"
        printf '%s driver=%s runtime=%s\n' "${d##*/}" "$DRIVER" "${LINE:-?}"
        # patch 0012's record: u16 phase (degrees) at 4, u16 card clock (MHz) at 6.
        if [ -r "$d/pp_sdtune" ]; then
            set -- $(od -A n -v -t u2 -j 4 -N 4 "$d/pp_sdtune" 2>/dev/null)
            printf '  pp_sdtune last tuning: phase=%s clock_mhz=%s\n' "${1:-?}" "${2:-?}"
        fi
        for c in "$d"/mmc_host/mmc*/mmc*:*; do
            [ -d "$c" ] || continue
            printf '  card %s' "${c##*/}"
            for f in type name manfid oemid date; do
                read_first_line "$c/$f"
                printf ' %s=%s' "$f" "${LINE:-?}"
            done
            read_first_line "$c/power/runtime_status"
            printf ' runtime=%s\n' "${LINE:-?}"
        done
    done
    for c in "$SYS"/bus/mmc/devices/mmc*:*; do
        [ -e "$c" ] || continue
        read_first_line "$c/power/runtime_status"
        printf 'bus/mmc %s runtime=%s\n' "${c##*/}" "${LINE:-?}"
    done
    dmesg >"$RUN_DIR/prereboot.dmesg" 2>/dev/null
    mmc=${mmc##*.}
    grep -E "mmc[0-9]+:|${mmc:+$mmc|}pp_sdtune" "$RUN_DIR/prereboot.dmesg" 2>/dev/null | tail -n 8
    printf -- '-- regulators (name state microvolts users min max)\n'
    for r in "$SYS"/class/regulator/regulator.*; do
        [ -d "$r" ] || continue
        read_first_line "$r/name"; name=$LINE
        read_first_line "$r/state"; state=$LINE
        read_first_line "$r/microvolts"; uv=$LINE
        read_first_line "$r/num_users"; users=$LINE
        read_first_line "$r/min_microvolts"; v=$LINE
        read_first_line "$r/max_microvolts"; p=$LINE
        printf '%s %s %s %s %s %s %s\n' "${r##*/}" "${name:-?}" "${state:--}" "${uv:--}" "${users:-?}" "${v:--}" "${p:--}"
    done
    printf -- '-- usb (dwc2, usb2 phy, devices, udc)\n'
    if [ -d "$SYS/bus/platform/drivers/dwc2" ]; then printf 'driver dwc2=registered\n'; else printf 'driver dwc2=absent\n'; fi
    for d in "$SYS"/bus/platform/devices/*.usb "$SYS"/bus/platform/devices/*usb2-phy*; do
        [ -e "$d" ] || continue
        platform_driver "$d"
        read_first_line "$d/power/runtime_status"
        printf '%s driver=%s runtime=%s\n' "${d##*/}" "$DRIVER" "${LINE:-?}"
    done
    for d in "$SYS"/bus/usb/devices/*; do
        [ -e "$d" ] || continue
        read_first_line "$d/idVendor"; v=$LINE
        read_first_line "$d/idProduct"; p=$LINE
        printf 'usb %s id=%s:%s\n' "${d##*/}" "${v:-?}" "${p:-?}"
    done
    for d in "$SYS"/class/udc/*; do
        [ -e "$d" ] || continue
        read_first_line "$d/state"
        printf 'udc %s state=%s\n' "${d##*/}" "${LINE:-?}"
    done
    printf -- '-- /proc/modules\n'
    if [ -r "$PROC/modules" ]; then
        while IFS= read -r v; do printf '%s\n' "$v"; done <"$PROC/modules"
    fi
    printf -- '-- kernel log, last 20 lines\n'
    tail -n 20 "$RUN_DIR/prereboot.dmesg" 2>/dev/null
    rm -f "$RUN_DIR/prereboot.dmesg"
    uptime_now
    to_ms "$t0"; t0=$MS
    to_ms "$UPTIME_NOW"
    [ -n "$t0" ] && [ -n "$MS" ] && printf 'capture_ms=%s\n' "$(( MS - t0 ))"
}

# boot.sh's services-timer subshell, at its settled step: sleeping (not fired yet; the Wi-Fi
# step, about 2 s after the first frame, is in wifi_timer=), running (fired, its work not
# returned) or finished. SETTLED_STATE.
settled_state() {
    if [ ! -e "$RUN_DIR/t_settled" ]; then SETTLED_STATE=sleeping
    elif [ ! -e "$RUN_DIR/t_settled_done" ]; then SETTLED_STATE=running
    else SETTLED_STATE=finished; fi
}

# What was running when the power-off or reboot was asked for, before anything is stopped:
# how far the boot had got (T3, the settled timer), the frontend's processes, and ppwifi's own
# picture (an "on" in progress: insmod running, no interface yet, DHCP pending).
request_state() {
    local f line comm pg list
    printf 'requested_at_uptime=%s stage=%s\n' "$REQUEST_UP" "$REQUEST_STAGE"
    read_first_line "$RUN_DIR/t3"; printf 't3_frontend_start=%s\n' "${LINE:-none}"
    read_first_line "$RUN_DIR/t_wifi_timer"; printf 'wifi_timer=%s\n' "${LINE:-not_yet}"
    read_first_line "$RUN_DIR/t_settled"; printf 'settled_timer=%s\n' "${LINE:-not_yet}"
    read_first_line "$RUN_DIR/t_settled_done"; printf 'settled_timer_done=%s\n' "${LINE:-not_yet}"
    settled_state; printf 'settled_subshell=%s\n' "$SETTLED_STATE"
    read_first_line "$FRONTEND_PID_FILE"
    pg=$LINE
    if is_uint "$pg"; then
        list=
        for f in "$PROC"/[0-9]*/stat; do
            line=
            IFS= read -r line <"$f" 2>/dev/null || [ -n "$line" ] || continue
            comm=${line#*(}
            comm=${comm%)*}
            set -- ${line##*) }
            [ "${3:-}" = "$pg" ] && list="$list ${line%% *}:$comm"
        done
        printf 'frontend=%s processes=%s\n' "$pg" "${list# }"
    else
        printf 'frontend=none running\n'
    fi
    if [ -r "$WIFI_DEVICE_CONF" ]; then
        printf -- '-- wifi (ppwifi activity)\n'
        "$LIB/ppwifi" activity </dev/null 2>&1
    fi
}

# The same bound as the captures: 1 s, looked at every 0.02 s; the shutdown waits for it so the
# picture is taken before the frontend or Wi-Fi is stopped.
capture_request() {
    local n
    rm -f "$RUN_DIR/prereboot.start" "$RUN_DIR/prereboot.start.tmp"
    ( request_state >"$RUN_DIR/prereboot.start.tmp" 2>&1
      mv -f "$RUN_DIR/prereboot.start.tmp" "$RUN_DIR/prereboot.start" ) </dev/null >/dev/null 2>&1 &
    n=0
    while [ ! -e "$RUN_DIR/prereboot.start" ] && [ "$n" -lt 50 ]; do
        sleep 0.02
        n=$(( n + 1 ))
    done
    [ -e "$RUN_DIR/prereboot.start" ] || printf '[still running after 1 s]\n' >>"$RUN_DIR/prereboot.start.tmp"
}

# Test mode only (reboottest running): the device's register reads, a hook (devices/<name>/hooks.sh
# pp_dev_test_registers: on the V4 the RK817's debug file and SoC registers by devmem), or none.
test_registers() {
    if command -v pp_dev_test_registers >/dev/null 2>&1; then
        pp_dev_test_registers
    else
        printf 'none on this device: no register reads\n'
    fi
}

capture_prereboot() {
    local n
    rm -f "$RUN_DIR/prereboot" "$RUN_DIR/prereboot.tmp"
    ( prereboot_state >"$RUN_DIR/prereboot.tmp" 2>&1; mv -f "$RUN_DIR/prereboot.tmp" "$RUN_DIR/prereboot" ) \
        </dev/null >/dev/null 2>&1 &
    n=0
    while [ ! -e "$RUN_DIR/prereboot" ] && [ "$n" -lt "$CAPTURE_TRIES" ]; do
        sleep 0.05
        n=$(( n + 1 ))
    done
    if [ ! -e "$RUN_DIR/prereboot" ]; then
        { cat "$RUN_DIR/prereboot.tmp" 2>/dev/null
          printf '[capture still running after %s looks 0.05 s apart: the rest is missing]\n' "$n"
        } >"$RUN_DIR/prereboot.part" && mv -f "$RUN_DIR/prereboot.part" "$RUN_DIR/prereboot"
    fi
    [ -e "$RUN_DIR/reboottest.active" ] || return 0
    rm -f "$RUN_DIR/prereboot.regs.out" "$RUN_DIR/prereboot.regs.tmp"
    ( test_registers >"$RUN_DIR/prereboot.regs.tmp" 2>&1; mv -f "$RUN_DIR/prereboot.regs.tmp" "$RUN_DIR/prereboot.regs.out" ) \
        </dev/null >/dev/null 2>&1 &
    n=0
    while [ ! -e "$RUN_DIR/prereboot.regs.out" ] && [ "$n" -lt "$CAPTURE_TRIES" ]; do
        sleep 0.05
        n=$(( n + 1 ))
    done
    { printf -- '-- registers (reboot test)\n'
      if [ -e "$RUN_DIR/prereboot.regs.out" ]; then cat "$RUN_DIR/prereboot.regs.out"
      else cat "$RUN_DIR/prereboot.regs.tmp" 2>/dev/null; printf '[register reads still running after %s looks]\n' "$n"; fi
    } >>"$RUN_DIR/prereboot"
}

# The SD power cut, for a reboot only, on a device whose image has it (sdcut.sh): the device's
# length, or in test mode the one reboottest asked for this cycle (0: a control reboot, no cut).
# BusyBox and powercut.sh go to tmpfs while the card is still there; the
# watchdog and the last steps run from that copy. Anything wrong: a kernel log line, and the
# reboot goes ahead without the cut.
powercut_prepare() {
    local ms
    POWERCUT_MS=
    RUN_BB=
    [ "$action" = reboot ] || return 0
    [ -r "$LIB/sdcut.sh" ] || return 0
    . "$LIB/sdcut.sh"
    if ! sdcut_conf; then
        [ -n "$SDCUT_BAD" ] && kmsg "pp_shutdown: no power cut: $SDCUT_CONF not used ($SDCUT_BAD)"
        return 0
    fi
    ms=$SDCUT_MS
    if [ -e "$RUN_DIR/reboottest.active" ] && [ -r "$RUN_DIR/reboottest.powercut" ]; then
        read_first_line "$RUN_DIR/reboottest.powercut"
        if [ "$LINE" = 0 ]; then
            kmsg "pp_shutdown: no power cut: a reboot test control reboot"
            return 0
        fi
        if sdcut_ms_ok "$LINE"; then ms=$LINE
        else kmsg "pp_shutdown: reboot test cut '$LINE' not used; the device's $ms ms"; fi
    fi
    mkdir -p "$RUN_DIR/bb" \
        && cp "$BUSYBOX" "$RUN_DIR/bb/busybox" && cp "$LIB/powercut.sh" "$RUN_DIR/bb/powercut.sh" \
        && chmod 755 "$RUN_DIR/bb/busybox" "$RUN_DIR/bb/powercut.sh" || {
        kmsg "pp_shutdown: no power cut: copy to tmpfs failed"
        return 0
    }
    RUN_BB=$RUN_DIR/bb/busybox
    POWERCUT_MS=$ms
}

# For the record, before the cut: whether the card's regulator (the SD cut file's regulator=, V4
# vcc_sd) will really go off (users 1: this host alone; 2 with a card in the second slot, whose host is unbound too).
powercut_plan() {
    local r n st us reg
    [ -n "$POWERCUT_MS" ] || return 0
    reg=${SDCUT_REGULATOR:-regulator}
    for r in "$SYS"/class/regulator/regulator.*; do
        read_first_line "$r/name"; n=$LINE
        [ -n "${SDCUT_REGULATOR:-}" ] && [ "$n" = "$SDCUT_REGULATOR" ] || continue
        read_first_line "$r/state"; st=$LINE
        read_first_line "$r/num_users"; us=$LINE
        printf 'sd power cut planned: ms=%s %s state=%s users=%s\n' "$POWERCUT_MS" "$reg" "${st:-?}" "${us:-?}"
        [ "$us" = 1 ] || { [ "$us" = 2 ] && [ -n "${SDCUT_SECOND:-}" ]; } || printf 'sd power cut: %s users=%s, not 1: the card may keep its power; going ahead anyway\n' "$reg" "${us:-?}"
        return 0
    done
    printf 'sd power cut planned: ms=%s, %s not found\n' "$POWERCUT_MS" "$reg"
}

# opt_has OPTIONS WORD: true if WORD is one whole option of a /proc/mounts option list, so
# errors=remount-ro never counts as ro, nor dirsync as sync.
opt_has() {
    case ",$1," in *",$2,"*) return 0 ;; esac
    return 1
}

# bounded STEPS COMMAND...: runs it in the background and waits up to STEPS looks 0.05 s apart.
# BOUNDED_RC: its exit code, or timeout; BOUNDED_USED: the looks it took.
bounded() {
    local max
    max=$1
    shift
    rm -f "$RUN_DIR/bounded.rc"
    ( "$@" </dev/null >/dev/null 2>&1; printf '%s\n' "$?" >"$RUN_DIR/bounded.rc" ) </dev/null >/dev/null 2>&1 &
    BOUNDED_USED=0
    while [ ! -s "$RUN_DIR/bounded.rc" ] && [ "$BOUNDED_USED" -lt "$max" ]; do
        sleep 0.05
        BOUNDED_USED=$(( BOUNDED_USED + 1 ))
    done
    BOUNDED_RC=timeout
    if [ -s "$RUN_DIR/bounded.rc" ]; then read_first_line "$RUN_DIR/bounded.rc"; BOUNDED_RC=$LINE; fi
}

# unmount_fat MOUNTPOINT [STEPS]: UNMOUNT_RESULT clean, or, when the unmount fails (busy), read-only
# first and then the lazy unmount. A lazy unmount takes the mount out of /proc/mounts while it is
# still in use, so the check before -f could no longer see it; read-only first marks the FAT
# clean (fs/fat/inode.c fat_remount: fat_set_state(sb, 0, 0)) whatever the lazy one leaves.
# umount's complaint stays off the screen (the console): the result is logged.
unmount_fat() {
    local r
    if umount "$1" 2>/dev/null; then
        UNMOUNT_RESULT=clean
        return 0
    fi
    bounded "${2:-40}" mount -o remount,ro "$1"
    r=$BOUNDED_RC
    umount -l "$1"
    UNMOUNT_RESULT="busy, remount,ro rc=$r, lazy unmount rc=$?"
}

# The games card (the menu's src/features/gamescard.h): mounted here, and its folders over GAMES's own.
GAMES_CARD_MNT=/run/paperplane-gamescard

# GAMES_CARD_DEV: the partition mounted there, or empty. No fork.
games_card_device() {
    local dev path rest
    GAMES_CARD_DEV=
    [ -r "$PROC/mounts" ] || return 0
    while read -r dev path rest; do
        [ "$path" = "$GAMES_CARD_MNT" ] && GAMES_CARD_DEV=$dev
    done <"$PROC/mounts"
}

# The mounts a frontend's ports left on GAMES (PortMaster's Godot and mono runtimes: a squashfs on a loop device, bind
# mounts; the custom menu's src/features/port_mounts.h) and the games card's folders, before GAMES is unmounted, or GAMES stays busy and ends read-only and lazily unmounted: every
# mount below GAMES, every other mount of GAMES's own partition (a bind) and every mount of a loop device whose file is
# on GAMES, newest first (/proc/mounts lists them in mount order), each lazily when busy; then every loop device
# whose file is on GAMES is freed (losetup -d: at its last close if still open). The custom menu does the same at its
# exit (port_mounts.c), so after it this finds nothing; it covers any frontend and a frontend stopped here. One line
# in run/paperplane/games_mounts and the kernel log. Builtins only when there is nothing to do.
loop_on_games() {
    read_first_line "$SYS/block/${1##*/}/loop/backing_file"
    case $LINE in /mnt/games/*) return 0 ;; esac
    return 1
}

unmount_port_mounts() {
    local dev path rest list games m p n lazy failed loops l
    is_mounted /mnt/games || return 0
    card_partition 3
    games=${PART_DEV#"$PAPERPLANE_ROOT"}
    games_card_device
    list=
    while read -r dev path rest; do
        case $path in /mnt/games|"$GAMES_CARD_MNT") continue ;; esac
        case $path in
            /mnt/games/*) ;;
            *) case $dev in
                   "$games"|"${GAMES_CARD_DEV:-$games}") ;;
                   /dev/loop[0-9]*) loop_on_games "$dev" || continue ;;
                   *) continue ;;
               esac ;;
        esac
        list="$path
$list"
    done <"$PROC/mounts"
    n=0 lazy=0 failed=0 loops=0
    while IFS= read -r m; do
        [ -n "$m" ] || continue
        n=$(( n + 1 ))
        # /proc/mounts escapes a space, tab, newline and backslash as \ooo.
        case $m in *\\*) m=$(printf '%b' "$m") ;; esac
        p=$PAPERPLANE_ROOT$m
        umount "$p" 2>/dev/null && continue
        if umount -l "$p" 2>/dev/null; then lazy=$(( lazy + 1 )); else failed=$(( failed + 1 )); fi
    done <<EOF
$list
EOF
    for l in "$SYS"/block/loop[0-9]*; do
        [ -e "$l/loop/backing_file" ] || continue
        loop_on_games "$l" || continue
        "$BUSYBOX" losetup -d "$PAPERPLANE_ROOT/dev/${l##*/}" 2>/dev/null && loops=$(( loops + 1 ))
    done
    [ "$n" -gt 0 ] || [ "$loops" -gt 0 ] || return 0
    printf 'left=%s lazy=%s failed=%s loops=%s\n' "$n" "$lazy" "$failed" "$loops" >"$RUN_DIR/games_mounts" 2>/dev/null
    kmsg "pp_shutdown: GAMES mounts: left=$n lazy=$lazy failed=$failed loops=$loops"
}

# A record the logger started earlier may still be writing to /mnt/games. Holding the log lock over the unmount waits
# for it, and any record started later finds GAMES unmounted and mounts it itself.
lock_records() {
    local n
    n=0
    while ! mkdir "$LOG_LOCK" 2>/dev/null; do
        [ "$n" = 0 ] && kmsg "pp_shutdown: waiting for a record in flight"
        n=$(( n + 1 ))
        if [ "$n" -ge "$RECORD_WAIT_TRIES" ]; then
            kmsg "pp_shutdown: record still in flight after $n looks, unmounting anyway"
            return 1
        fi
        sleep 0.1
    done
    [ "$n" = 0 ] || kmsg "pp_shutdown: record in flight done after $n looks"
}

# With a games card, each of the two gets half of the time a busy one may take.
unmount_games() {
    local steps below
    steps=40
    if is_mounted "$GAMES_CARD_MNT"; then
        steps=20
        sync
        unmount_fat "$PAPERPLANE_ROOT$GAMES_CARD_MNT" "$steps"
        kmsg "pp_shutdown: games card unmount: $UNMOUNT_RESULT"
        # Below it, when the card was taken out and put back in a game: the mount it had before, of a disk that is gone.
        for below in 1 2 3; do
            is_mounted "$GAMES_CARD_MNT" || break
            umount -l "$PAPERPLANE_ROOT$GAMES_CARD_MNT" 2>/dev/null
        done
    fi
    is_mounted /mnt/games || return 0
    sync
    unmount_fat "$GAMES_MNT" "$steps"
    sync
    printf '%s\n' "$UNMOUNT_RESULT" >"$RUN_DIR/games_unmount" 2>/dev/null
    kmsg "pp_shutdown: game partition unmount: $UNMOUNT_RESULT"
}

# CARD_LEFT: the boot card's partitions and the games card still mounted, as dev:mountpoint:rw|ro words, but not the
# read-only root (/dev/root at /, which is never touched; a writable root is listed as :root).
card_left() {
    local prefix dev path fs opts rest st
    CARD_LEFT=
    card_partition 1
    prefix=${PART_DEV#"$PAPERPLANE_ROOT"}
    prefix=${prefix%1}
    [ -r "$PROC/mounts" ] || return 0
    while read -r dev path fs opts rest; do
        case $dev in "$prefix"[0-9]*|"${GAMES_CARD_DEV:-/dev/root}"|/dev/root) ;; *) continue ;; esac
        if opt_has "$opts" rw; then st=rw; elif opt_has "$opts" ro; then st=ro; else st=rw; fi
        if [ "$path" = / ]; then
            [ "$st" = rw ] && CARD_LEFT="$CARD_LEFT $dev:$path:rw:root"
            continue
        fi
        CARD_LEFT="$CARD_LEFT $dev:$path:$st"
    done <"$PROC/mounts"
    CARD_LEFT=${CARD_LEFT# }
}

# Last look before poweroff -f or reboot -f (and before the SD power cut): nothing of the card
# may be left writable, or its FAT keeps the dirty bit. A writable partition is made read-only,
# then sync, then a second look; about 2 s in all (GUARD_STEPS looks 0.05 s apart). Every
# outcome goes to the kernel log, for the next boot's pstore. The power-off or reboot goes ahead
# whatever happens: a stuck one is worse.
card_guard() {
    local w dev path left
    card_left
    if [ -z "$CARD_LEFT" ]; then
        kmsg "pp_shutdown: card check: nothing mounted but the read-only root"
        return 0
    fi
    kmsg "pp_shutdown: card check: still mounted: $CARD_LEFT"
    left=$GUARD_STEPS
    for w in $CARD_LEFT; do
        dev=${w%%:*}
        path=${w#*:}
        path=${path%%:*}
        case $w in
            *:root) kmsg "pp_shutdown: card check: the root is writable, not touched"; continue ;;
            *:ro) continue ;;
        esac
        if [ "$left" -le 0 ]; then kmsg "pp_shutdown: card check: no time left for $path"; continue; fi
        bounded "$left" mount -o remount,ro "$PAPERPLANE_ROOT$path"
        left=$(( left - BOUNDED_USED ))
        kmsg "pp_shutdown: card check: remount,ro $dev $path rc=$BOUNDED_RC"
    done
    if [ "$left" -gt 0 ]; then
        bounded "$left" "$BUSYBOX" sync
        kmsg "pp_shutdown: card check: sync rc=$BOUNDED_RC"
    fi
    card_left
    kmsg "pp_shutdown: card check: after: ${CARD_LEFT:-nothing mounted but the read-only root}"
}

cd "${PAPERPLANE_ROOT:-/}" 2>/dev/null
games_card_device

printf '%s\n' "$action" >"$RUN_DIR/shutting_down" 2>/dev/null
uptime_now
REQUEST_UP=$UPTIME_NOW
read_first_line "$RUN_DIR/stage"; REQUEST_STAGE=${LINE:-?}
if [ -e "$RUN_DIR/t_settled" ]; then settled_at_start=1; else settled_at_start=0; fi
kmsg "pp_shutdown: $action start uptime=$UPTIME_NOW settled=$([ "$settled_at_start" = 1 ] && echo before || echo not_yet)"
# The captures are read only for the boot record: on a test boot, after a failure or with Diagnostic logs on (record_on).
record_on && capture_request
# The step's word; a test boot (pp_testlog=1) adds what to do if the screen stays.
printf '\033[0m\033[r\033[2J\033[H\n %s...\n' "$word" >>"$TTY" 2>/dev/null
testlog_on && printf '\n If nothing changes within 20 seconds this step failed.\n Please film the screen, then hold POWER or wait for the battery.\n' \
    >>"$TTY" 2>/dev/null

powercut_prepare
# The radios' time is counted from here: the watchdog's start.
uptime_now
WATCHDOG_UP=$UPTIME_NOW
if [ -n "$POWERCUT_MS" ]; then
    # From the tmpfs copy, so it still works once the card is gone.
    "$RUN_BB" sh -c '"$0" sleep "$1"; exec "$0" reboot -f' "$RUN_BB" "$SHUTDOWN_WATCHDOG_SECS" </dev/null >/dev/null 2>&1 &
else
    ( sleep "$SHUTDOWN_WATCHDOG_SECS"; "$BUSYBOX" "$action" -f ) </dev/null >/dev/null 2>&1 &
fi

stop_frontend
stop_xfer
stop_ssh
stop_netapps
stop_bt &
bt_stop=$!
stop_wifi
wait "$bt_stop"
# A power-off ends the reboot test; one shell test otherwise.
if [ "$action" = poweroff ] && [ -e "$RUN_DIR/reboottest.active" ]; then
    "$LIB/reboottest" poweroff </dev/null >/dev/null 2>>"$RUN_DIR/reboottest.err"
fi
unmount_port_mounts
lock_records
locked=$?
unmount_games
[ "$locked" != 0 ] || rmdir "$LOG_LOCK" 2>/dev/null
# Whether boot.sh's settled timer (10 s: logger, the reboot test's Wi-Fi) fired before or during this.
if [ "$settled_at_start" = 1 ]; then SETTLED_WHEN=before
elif [ -e "$RUN_DIR/t_settled" ]; then SETTLED_WHEN=during
else SETTLED_WHEN=not_yet; fi
record_on && capture_prereboot

# The record on a test boot, after a failure or with Diagnostic logs on (record_on); otherwise only the device's own step
# (logger.sh write_record): the SD tuning cache, if this boot has not saved it yet, the panel swap file, if
# this boot swapped the panel and has not written it yet, or a test image's sequence step.
if record_on || sdtune_pending || panel_swap_due || { [ "${PP_CAP_SEQUENCE:-0}" = 1 ] && sequence_card; }; then
    "$LIB/logger.sh" once "shutdown-$action" </dev/null >/dev/null 2>>"$RUN_DIR/logger.err"
fi
uptime_now
record_end=$UPTIME_NOW

"$BUSYBOX" sync
# BOOT is mounted only while the logger writes; its own unmount result is in boot_unmount.
if is_mounted /run/paperplane-boot; then
    unmount_fat "$BOOT_MNT"
    kmsg "pp_shutdown: boot partition unmount: $UNMOUNT_RESULT"
else
    read_first_line "$RUN_DIR/boot_unmount"
    kmsg "pp_shutdown: boot partition unmount: ${LINE:-not mounted} (logger)"
fi
card_guard
# The last line before the action, for a warm reboot's pstore: how long since the record.
if [ "$settled_at_start" = 0 ] && [ -e "$RUN_DIR/t_settled" ]; then SETTLED_WHEN=during; fi
read_first_line "$RUN_DIR/record_where"
record=${LINE#* }
case $LINE in games\ *|boot\ *) ;; *) record= ;; esac
uptime_now
to_ms "$record_end"; record_ms=$MS
to_ms "$UPTIME_NOW"
kmsg "pp_shutdown: $action -f now uptime=$UPTIME_NOW record_end=$record_end record_to_now_ms=$(( ${MS:-0} - ${record_ms:-0} )) settled=$SETTLED_WHEN record=${record:-none}${POWERCUT_MS:+ powercut_ms=$POWERCUT_MS}"
# The cut: from here only the tmpfs copy runs (powercut.sh unbinds the SD host, waits, reboots).
[ -n "$POWERCUT_MS" ] && exec "$RUN_BB" sh "$RUN_DIR/bb/powercut.sh" "$RUN_BB" "$POWERCUT_MS" "$SYS" "$KMSG" "$RUN_DIR" \
    "$SDCUT_HOST" "$SDCUT_DRIVER" "${SDCUT_REGULATOR:-}" "${SDCUT_SECOND:-}"
"$BUSYBOX" "$action" -f
rc=$?

printf '\n %s failed, rc=%s. It is safe to remove power.\n' "$word" "$rc" >>"$TTY" 2>/dev/null
rm -f "$RUN_DIR/shutting_down"
# A failure: the boot record on any boot (common.sh failure_mark), written after the text above. A -f
# that works never returns; one whose reboot call fails returns non-zero. Only a host test's stand-in
# returns 0 here, and it stands for a power-off that happened.
if [ "$rc" != 0 ]; then
    failure_mark "$action-failed"
    "$LIB/logger.sh" once "$action-failed" </dev/null >/dev/null 2>>"$RUN_DIR/logger.err"
fi
exit "$rc"
