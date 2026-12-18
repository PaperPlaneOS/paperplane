#!/bin/busybox-boot sh
# Early setup, then the frontend named by frontend= on the kernel command line,
# then the text menu (or, without it, the failure screen) if there is no frontend
# or it cannot run. Runs as the only
# child of PID 1, so a shell error here ends this script and not the system.
# Orphans reparent to PID 1, whose foreground wait reaps every child (ash waitproc
# uses waitpid(-1)).

# Start-up stamps in the kernel log, on a test boot only (as in init).
if [ "${pp_testlog:-}" = 1 ]; then
    stamp() { printf '<6>pp_start: %s\n' "$1" 2>/dev/null >>"${PAPERPLANE_ROOT:-}/dev/kmsg"; }
else
    stamp() { :; }
fi
stamp boot
LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"

MENU=${PAPERPLANE_TEXT_MENU:-$LIB/menu.sh}
INPUTD=${PAPERPLANE_INPUTD:-$LIB/inputd.sh}
MENU_MAX_FAILS=5
MENU_STABLE_SECS=60
RESTART_DELAY=${PAPERPLANE_RESTART_DELAY:-1}
FRONTEND_MAX_FAILS=3
FRONTEND_STABLE_SECS=30
# The text menu's "Back to <frontend>" (menu.sh): the frontend it may return to, written only
# when that frontend asked for the text menu itself, and what the menu asked for as it exited.
FRONTEND_BACK=$RUN_DIR/frontend_back
MENU_REQUEST=$RUN_DIR/menu_request

BACKLIGHT_NAME=backlight

set_stage() {
    printf '%s\n' "$1" >"$RUN_DIR/stage" 2>/dev/null
}

idle_forever() {
    while :; do
        sleep 3600 || read -r -t 10 _ <"$TTY"
    done
}

# The failure screen; LOGS_LINE, when set, names where the boot record is (failure_stop).
show_failure() {
    read_first_line "$BUILD_ID_FILE"
    printf '\033[0m\033[r\033[2J\033[H\n PaperPlane could not start\n Build: %s\n\n %s\n\n%s It is safe to turn the device off.\n' \
        "$LINE" "$1" "${LOGS_LINE:-}" >>"$TTY" 2>/dev/null
    if [ -r "$RUN_DIR/menu.err" ]; then
        printf '\n Last menu errors:\n' >>"$TTY" 2>/dev/null
        tail -n 8 "$RUN_DIR/menu.err" >>"$TTY" 2>/dev/null
    fi
}

# failure_stop TEXT WHAT: the failure screen first, then the boot record (any boot: common.sh record_failure), in the
# background; up to 5 s (looks 0.1 s apart) for it to be written (logger.sh RECORD_WHERE), then the screen again with
# where it is: GAMES, or BOOT when GAMES could not be written; as it was if none was written. Then idle.
failure_stop() {
    local n
    rm -f "$RUN_DIR/record_where"
    LOGS_LINE=
    show_failure "$1"
    record_failure "$2"
    n=0
    while [ ! -e "$RUN_DIR/record_where" ] && [ "$n" -lt 50 ]; do
        sleep 0.1
        n=$(( n + 1 ))
    done
    read_first_line "$RUN_DIR/record_where"
    case $LINE in
        games\ *) LOGS_LINE=' Logs: GAMES, PaperPlane/logs
' ;;
        boot\ *) LOGS_LINE=' Logs: BOOT, logs
' ;;
    esac
    [ -z "$LOGS_LINE" ] || show_failure "$1"
    idle_forever
}

fatal() {
    note "FATAL: $*"
    printf '%s\n' "$*" >"$RUN_DIR/fatal" 2>/dev/null
    failure_stop "$*" fatal
}

# Kernel messages stop reaching tty0 from here on, so nothing is left on the console
# for SDL to reveal when it exits. console=tty0 stays, because a boot that never gets
# here, such as "Waiting for root device", needs it. Panics and oopses raise the level
# themselves (console_verbose), and dmesg reads the ring buffer, which keeps everything.
quiet_kernel_console() {
    [ -w "$PROC/sys/kernel/printk" ] && printf '1 4 1 7\n' 2>/dev/null >"$PROC/sys/kernel/printk"
}

mount_early() {
    # /run first: everything else records its result there. A read-only root
    # stays read-only: nothing here touches it.
    is_mounted /run || mount -t tmpfs -o mode=0755,nosuid,nodev tmpfs "$PAPERPLANE_ROOT/run"
    mount_rc=$?
    mkdir -p "$RUN_DIR" "$PAPERPLANE_ROOT/run/user/0" 2>/dev/null
    stamp mount_run
    if [ ! -d "$RUN_DIR" ]; then
        # No boot record here: the logger builds it in /run, which is not there.
        show_failure "tmpfs on /run failed (mount rc=$mount_rc)"
        idle_forever
    fi

    printf '%s\n' "${PAPERPLANE_T2:-}" >"$RUN_DIR/t2"
    set_stage mounts
    [ "$mount_rc" -eq 0 ] || note "mount /run rc=$mount_rc"

    is_mounted /tmp || mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs "$PAPERPLANE_ROOT/tmp" \
        || note "mount /tmp failed"
    stamp mount_tmp
    is_mounted /sys || mount -t sysfs sysfs "$SYS" || note "mount /sys failed"
    stamp mount_sys

    # The kernel mounts devtmpfs itself: "devtmpfs: mounted" in the evidence.
    if is_mounted /dev; then
        note "devtmpfs: already mounted by the kernel"
    else
        mount -t devtmpfs devtmpfs "$DEV" || note "mount /dev failed"
        note "devtmpfs: not mounted by the kernel, mounted by boot.sh"
    fi

    # glibc's shm_open needs a tmpfs at /dev/shm; nothing else mounts one.
    mkdir -p "$DEV/shm" && mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs "$DEV/shm" \
        || note "mount /dev/shm failed"
    stamp mount_shm
}

open_console() {
    set_stage console
    # Tested in a subshell because a failed `exec` redirection ends the shell.
    if ( : <"$TTY" ) 2>/dev/null; then
        exec <"$TTY" >>"$TTY" 2>&1
        # KEY_POWER goes through the kbd handler and arrives on tty1 as the
        # K_DO string ESC [ 2 9 ~ (defkeymap). Without this it would echo.
        stty -echo 2>/dev/null || note "stty -echo failed"
    else
        note "cannot open $TTY; output stays on the kernel console"
    fi
}

# A black screen must not be a backlight mistake. Never lowers the level, and
# records what the kernel left in place so the log shows whether this was needed.
setup_backlight() {
    local bl bl_cur bl_max bl_pwr bl_target
    set_stage backlight
    bl=$SYS/class/backlight/$BACKLIGHT_NAME
    if [ ! -d "$bl" ]; then
        for bl in "$SYS"/class/backlight/*; do
            [ -d "$bl" ] && break
        done
    fi
    if [ ! -d "$bl" ]; then
        printf 'no backlight device\n' >"$RUN_DIR/backlight"
        return 1
    fi

    read_first_line "$bl/brightness"; bl_cur=$LINE
    read_first_line "$bl/max_brightness"; bl_max=$LINE
    read_first_line "$bl/bl_power"; bl_pwr=$LINE
    printf 'path=%s found: brightness=%s max=%s bl_power=%s\n' \
        "$bl" "$bl_cur" "$bl_max" "$bl_pwr" >"$RUN_DIR/backlight"

    if [ -n "$bl_pwr" ] && [ "$bl_pwr" != 0 ]; then
        printf '0\n' >"$bl/bl_power"
        printf 'wrote bl_power=0 rc=%s\n' "$?" >>"$RUN_DIR/backlight"
    fi
    # Left at 0: the device's level (its facts, read only here before a first frame). No fork.
    if is_uint "$bl_cur" && [ "$bl_cur" -eq 0 ] && device_facts && is_uint "${PP_BACKLIGHT_FALLBACK:-}"; then
        bl_target=$PP_BACKLIGHT_FALLBACK
        if is_uint "$bl_max" && [ "$bl_max" -lt "$bl_target" ]; then
            bl_target=$bl_max
        fi
        printf '%s\n' "$bl_target" >"$bl/brightness"
        printf 'wrote brightness=%s rc=%s\n' "$bl_target" "$?" >>"$RUN_DIR/backlight"
    fi
    return 0
}

# Modules named in /etc/paperplane-modules, in order. Each line in run/paperplane/modules
# is: uptime before, uptime after, insmod rc, path. No udev: a built-in bus driver
# binds a module's driver as soon as it registers.
load_modules() {
    local m m_before m_rc
    [ -r "$MODULES_LIST" ] || return 0
    while IFS= read -r m; do
        [ -n "$m" ] || continue
        uptime_now
        m_before=$UPTIME_NOW
        insmod "$PAPERPLANE_ROOT$m" 2>>"$RUN_DIR/modules.err"
        m_rc=$?
        uptime_now
        printf '%s %s %s %s\n' "$m_before" "$UPTIME_NOW" "$m_rc" "$m" >>"$RUN_DIR/modules"
    done <"$MODULES_LIST"
}

# GAMES is made on the first boot (gamessetup.sh). On every boot this is one
# read of p3's size in sysfs and no fork: no p3 (and the card's own size readable) runs the setup;
# an odd size is the setup's unfinished marker (the finished p3 is even) and runs its resume,
# which proves the state is its own before it changes anything. Before services and the frontend,
# so nothing else has p3 open or mounted.
games_setup_check() {
    local name
    card_partition 3
    name=${PART_DEV##*/}
    read_first_line "$SYS/class/block/$name/size"
    case $LINE in
        '')
            [ -r "$SYS/class/block/${name%p3}/size" ] || return 0
            set_stage games-setup
            "$LIB/gamessetup.sh" setup </dev/null >/dev/null 2>>"$RUN_DIR/games_setup.err"
            ;;
        *[13579])
            set_stage games-setup
            "$LIB/gamessetup.sh" resume </dev/null >/dev/null 2>>"$RUN_DIR/games_setup.err"
            ;;
    esac
    return 0
}

# Wi-Fi after the first frame, from the services timer below: never on the path to the first
# frame. Builtins only until there is something to do: with no saved "on" and no test file on
# GAMES (or no GAMES mounted, or no Wi-Fi in this image) nothing runs at all.
wifi_after_first_frame() {
    [ -r "$WIFI_DEVICE_CONF" ] || return 0
    if [ ! -e "$GAMES_MNT/PaperPlane/wifi-test.txt" ]; then
        read_first_line "$GAMES_MNT/PaperPlane/wifi/enabled"
        # Not saved on: with Wi-Fi host control (the facts, after the first frame) ppwifi unbinds the host.
        if [ "$LINE" != 1 ]; then
            device_facts
            [ "${PP_CAP_WIFI_HOST:-0}" = 1 ] && "$LIB/ppwifi" boot host_off
            return 0
        fi
    fi
    "$LIB/ppwifi" boot
}

# Bluetooth left on at the last power-off: on again, at the timer's Wi-Fi step, before Wi-Fi's.
# Builtins only until there is something to do: no Bluetooth in this image (no /etc/ppbt/device.conf), or no saved
# "on" on GAMES, runs nothing. "ppbt boot" returns at once; the on is a detached job.
bt_after_first_frame() {
    [ -r "$PAPERPLANE_ROOT/etc/ppbt/device.conf" ] || return 0
    read_first_line "$GAMES_MNT/PaperPlane/bluetooth/enabled"
    [ "$LINE" = 1 ] || return 0
    "$LIB/ppbt" boot </dev/null >/dev/null 2>>"$RUN_DIR/ppbt.err"
}

# The timer's Wi-Fi step, about 2 s after the first frame; in the reboot test the test decides
# at the settled timer (wifi_deferred). Nothing starts once a power-off or reboot is under way.
wifi_timer() {
    mark t_wifi_timer
    if reboot_test_here; then
        : >"$RUN_DIR/wifi_deferred"
        return 0
    fi
    if [ -e "$RUN_DIR/shutting_down" ]; then
        uptime_now
        note "Wi-Fi timer at uptime $UPTIME_NOW: a power-off or reboot was under way; Wi-Fi not started"
        return 0
    fi
    bt_after_first_frame
    wifi_after_first_frame
}

# The reboot test (only on a test kit's image), from the same timer: half a
# second in its reboot_after_s timing starts; at 10 s it decides Wi-Fi (exit 0), or the usual start runs.
reboot_test_here() { [ -x "$LIB/reboottest" ] && [ -e "$GAMES_MNT/PaperPlane/reboot-test.txt" ]; }

reboot_test_early() {
    reboot_test_here || return 0
    "$LIB/reboottest" early &
}

reboot_test_after_first_frame() {
    reboot_test_here || return 1
    "$LIB/reboottest" boot
}

# The services timer's times: Wi-Fi WIFI_AFTER_FRAME_MS after the first frame (T3, the frontend's
# start, plus FIRST_FRAME_AFTER_T3_MS); the settled record SETTLED_MS after the timer started.
REBOOT_TEST_EARLY_SECS=0.5
FIRST_FRAME_AFTER_T3_MS=40
WIFI_AFTER_FRAME_MS=2000
SETTLED_MS=10000

# sleep_until MS FALLBACK: one sleep until uptime MS (in ms), none if that has passed; FALLBACK
# seconds instead when the clock or MS is unknown.
sleep_until() {
    local left s f
    uptime_now
    to_ms "$UPTIME_NOW"
    if [ -z "$1" ] || [ -z "$MS" ]; then
        sleep "$2"
        return 0
    fi
    left=$(( $1 - MS ))
    [ "$left" -gt 0 ] || return 0
    s=$(( left / 1000 ))
    f=$(( left % 1000 ))
    case ${#f} in 1) f=00$f ;; 2) f=0$f ;; esac
    sleep "$s.$f"
}

# The boot control record: on a start ppslot gave pp_bc= (a trial or a fallback), ppbootctl writes its result once
# the menu has drawn; once per boot, from the timer's steps below. Nothing on a normal start. A trial marked good
# then removes the update file that installed this system (ppupdate done).
bootctl_step() {
    [ -e "$RUN_DIR/menu_first_draw" ] && [ ! -e "$RUN_DIR/bootctl" ] || return 0
    read_first_line "$PROC/cmdline"
    case " $LINE " in *" pp_bc="*) ;; *) return 0 ;; esac
    # A trial or fallback start is in the boot record (common.sh failure_mark: the record is due from then on).
    case " $LINE " in *" pp_bc=fallback "*) failure_mark update-fallback ;; *) failure_mark update-trial ;; esac
    { "$PAPERPLANE_ROOT/usr/sbin/ppbootctl" boot "$PROC/cmdline" 2>&1; echo "exit $?"; } >"$RUN_DIR/bootctl.tmp"
    mv -f "$RUN_DIR/bootctl.tmp" "$RUN_DIR/bootctl"
    read_first_line "$RUN_DIR/bootctl"
    case $LINE in "result=ok action=good "*)
        "$PAPERPLANE_ROOT/usr/sbin/ppupdate" done "$GAMES_MNT" >"$RUN_DIR/update_done" 2>&1 ;; esac
}

# Runs in the one subshell start_services forks. Builtins and its own sleeps only until half a
# second in, after the first frame (T3 is about 0.9 s on the device, the first frame 0.04 s later).
services_timer() {
    local start due
    uptime_now
    to_ms "$UPTIME_NOW"
    start=$MS
    sleep "$REBOOT_TEST_EARLY_SECS"
    reboot_test_early
    # Wi-Fi: from T3, or from now if no frontend or menu has started yet.
    read_first_line "$RUN_DIR/t3"
    to_ms "$LINE"
    if [ -z "$MS" ]; then
        uptime_now
        to_ms "$UPTIME_NOW"
    fi
    due=
    [ -n "$MS" ] && due=$(( MS + FIRST_FRAME_AFTER_T3_MS + WIFI_AFTER_FRAME_MS ))
    sleep_until "$due" 2
    bootctl_step
    # After a panel swap (Volume Down held at power-on) its file now, not at the settled record.
    panel_swap_due && { start_logger_once; wake_logger panel-swap; }
    wifi_timer
    # The settled record. t_settled says when it fired, for the record of a reboot or power-off
    # that came close to it; and a note if one was already under way.
    due=
    [ -n "$start" ] && due=$(( start + SETTLED_MS ))
    sleep_until "$due" 7.5
    mark t_settled
    bootctl_step
    [ -e "$RUN_DIR/shutting_down" ] && note "settled timer at uptime $UPTIME_NOW: a power-off or reboot was under way"
    start_logger_once
    wake_logger settled
    # The reboot test decides Wi-Fi for its boots here; the usual start runs if it doesn't.
    reboot_test_after_first_frame || { [ -e "$RUN_DIR/wifi_deferred" ] && wifi_after_first_frame; }
    mark t_settled_done
}

start_services() {
    set_stage services
    mkfifo "$INPUT_FIFO" "$LOG_FIFO" || fatal "mkfifo failed under $RUN_DIR"
    # If nothing draws a first frame the record must still be written. The same timer starts
    # Wi-Fi and the reboot test: nothing new runs before the first frame.
    services_timer </dev/null >/dev/null 2>&1 &
}

# ----------------------------------------------------------------- frontend

# Sets FRONTEND_DIR, or returns 1. A problem goes to the menu's status line.
find_frontend() {
    FRONTEND_DIR=
    case $FRONTEND in
        ''|diag) return 1 ;;
        *[!a-z0-9_-]*)
            frontend_status "Frontend name '$FRONTEND' is not valid. Showing this menu."
            # Noted only: the record follows at the logger's start, after the menu's first frame.
            failure_mark frontend-not-valid
            return 1
            ;;
    esac
    if [ ! -x "$FRONTEND_ROOT/$FRONTEND/start.sh" ]; then
        frontend_status "Frontend '$FRONTEND' not found in this image. Showing this menu."
        failure_mark frontend-not-found
        return 1
    fi
    FRONTEND_DIR=$FRONTEND_ROOT/$FRONTEND
    return 0
}

# frontend_status TEXT [logs]: the text menu's status line; with logs, the menu ends it with where the boot record is
# (menu.sh logs_hint).
frontend_status() {
    note "$1"
    printf '%s\n' "$1" >"$RUN_DIR/frontend_status" 2>/dev/null
    printf '%s\n' "${2:-}" >"$RUN_DIR/frontend_status_logs" 2>/dev/null
}

# The frontend gets its own session, so everything it started can be signalled as
# one group. BusyBox setsid execs without forking here because it is not a group
# leader (ash has no job control when not interactive), so $! is the session id.
run_frontend_once() {
    rm -f "$REQUEST_FILE" "$FRONTEND_REASON"
    export PAPERPLANE_FRONTEND="$FRONTEND" PAPERPLANE_FRONTEND_FOLDER="$FRONTEND_DIR"
    export PAPERPLANE_REQUEST="$REQUEST_FILE" PAPERPLANE_GAMES="$GAMES_MNT" PAPERPLANE_RUN="$RUN_DIR"
    export PAPERPLANE_LIB="$LIB" PAPERPLANE_BUILD_ID="$BUILD_ID"
    export HOME="$PAPERPLANE_ROOT/run/user/0" XDG_RUNTIME_DIR="$PAPERPLANE_ROOT/run/user/0"
    export TMPDIR="$PAPERPLANE_ROOT/tmp"
    # The gamepad's SDL mapping, on an image with Ports (image/ports.py GAMEPAD_DB).
    PAD_DB=$PAPERPLANE_ROOT/usr/share/paperplane/gamecontrollerdb.txt
    [ ! -f "$PAD_DB" ] || export SDL_GAMECONTROLLERCONFIG_FILE="$PAD_DB"
    stamp frontend_exec
    setsid "$FRONTEND_DIR/start.sh" </dev/null >>"$FRONTEND_LOG" 2>&1 &
    frontend_pid=$!
    printf '%s\n' "$frontend_pid" >"$FRONTEND_PID_FILE"
    wait "$frontend_pid"
    frontend_rc=$?
    # Anything it left running goes too, or input readers would stay on the devices.
    kill -KILL "-$frontend_pid" 2>/dev/null
    rm -f "$FRONTEND_PID_FILE"
}

# Returns when the menu should take over. The first frontend frame is T4 on video. Only the
# menu request leaves FRONTEND_BACK behind: after a failure, or a frontend that can't start,
# the menu offers no way back, so Back can never loop into a frontend that does not run.
supervise_frontend() {
    local fails
    fails=0
    rm -f "$FRONTEND_BACK"
    printf '%s\n' "$FRONTEND" >"$RUN_DIR/frontend"
    while :; do
        set_stage frontend
        mark t3
        uptime_now
        frontend_started=${UPTIME_NOW%%.*}
        # Blank, except at the boot's first start (it keeps the logo), so only black shows when SDL gives the panel back.
        [ -n "$fe_began" ] && printf '\033[0m\033[r\033[2J\033[H'
        fe_began=1
        note "starting frontend $FRONTEND (build $BUILD_ID) at uptime $UPTIME_NOW"

        run_frontend_once

        # shutdown.sh stopped it, as when the kernel asks at low battery. No restart.
        [ -e "$RUN_DIR/shutting_down" ] && idle_forever

        uptime_now
        frontend_ended=${UPTIME_NOW%%.*}
        printf '%s %s\n' "$UPTIME_NOW" "$frontend_rc" >>"$RUN_DIR/frontend_exits"
        start_logger_once
        wake_logger frontend-exit

        read_first_line "$REQUEST_FILE"
        case $LINE in
            poweroff|reboot)
                set_stage "$LINE"
                # A failure is recorded by shutdown.sh itself, as for every caller.
                "$LIB/shutdown.sh" "$LINE"
                frontend_status "$LINE failed (rc=$?)." logs
                return 0
                ;;
            menu)
                set_stage menu-requested
                [ -x "$MENU" ] || { frontend_status "Frontend '$FRONTEND' asked for the text menu, which this image does not have."; return 0; }
                # It ran and asked for the menu itself: the menu may offer the way back.
                printf '%s\n' "$FRONTEND" >"$FRONTEND_BACK"
                frontend_status "Opened from frontend '$FRONTEND'."
                return 0
                ;;
        esac

        if [ "$frontend_rc" -eq "$FRONTEND_CANNOT_START" ]; then
            read_first_line "$FRONTEND_REASON"
            frontend_status "Frontend '$FRONTEND' could not start: ${LINE:-no reason given}"
            record_failure frontend-cannot-start
            return 0
        fi

        if is_uint "$frontend_started" && is_uint "$frontend_ended" \
            && [ $(( frontend_ended - frontend_started )) -ge "$FRONTEND_STABLE_SECS" ]; then
            fails=0
        fi
        fails=$(( fails + 1 ))
        note "frontend $FRONTEND exited rc=$frontend_rc at uptime $UPTIME_NOW (failure $fails of $FRONTEND_MAX_FAILS)"
        if [ "$fails" -ge "$FRONTEND_MAX_FAILS" ]; then
            frontend_status "Frontend '$FRONTEND' failed $fails times, last rc=$frontend_rc." logs
            record_failure frontend-failed
            return 0
        fi
        printf '\033[0m\033[r\033[2J\033[H\n PaperPlane: %s exited (rc=%s). Restart %s of %s...\n' \
            "$FRONTEND" "$frontend_rc" "$fails" "$FRONTEND_MAX_FAILS"
        record_failure frontend-exit
        sleep "$RESTART_DELAY"
    done
}

# --------------------------------------------------------------------- menu

# The menu's input readers run in inputd's own session (setsid execs without forking here, as
# for the frontend), so inputd, every reader it started and their dd can be ended as one group.
start_inputd() {
    rm -rf "$RUN_DIR/readers"
    setsid "$INPUTD" </dev/null >/dev/null 2>>"$RUN_DIR/inputd.err" &
    inputd_sid=$!
}

# Before the frontend comes back: no reader may stay on the input devices, or feed a FIFO that
# nobody reads. KILL to the group, inputd itself reaped, then up to 1 s for the rest to go.
stop_inputd() {
    local n
    is_uint "${inputd_sid:-}" || return 0
    kill -KILL "-$inputd_sid" 2>/dev/null
    kill -KILL "$inputd_sid" 2>/dev/null
    wait "$inputd_sid" 2>/dev/null
    n=0
    while [ "$n" -lt 20 ] && kill -0 "-$inputd_sid" 2>/dev/null; do
        sleep 0.05
        n=$(( n + 1 ))
    done
    rm -rf "$RUN_DIR/readers"
    inputd_sid=
}

# "Back to <frontend>" in the text menu: allowed only when a frontend was found in this image,
# ran, and asked for the menu itself (FRONTEND_BACK). Wi-Fi is left as it is.
back_allowed() {
    [ -n "${FRONTEND_DIR:-}" ] || return 1
    [ -e "$RUN_DIR/shutting_down" ] && return 1
    read_first_line "$FRONTEND_BACK"
    [ -n "$LINE" ] && [ "$LINE" = "$FRONTEND" ]
}

# The hand-over: the menu has exited; its readers go, the record says so, and the frontend
# starts through the same supervisor as at boot, with its own restart count (which also
# blanks tty1, as before every start). Returns when the frontend gives the screen back.
back_to_frontend() {
    uptime_now
    note "text menu: back to frontend $FRONTEND at uptime $UPTIME_NOW"
    printf '%s %s\n' "$UPTIME_NOW" "$FRONTEND" >>"$RUN_DIR/menu_back"
    rm -f "$FRONTEND_BACK" "$RUN_DIR/frontend_status"
    stop_inputd
    start_logger_once
    wake_logger menu-back
    supervise_frontend
    start_inputd
}

supervise_menu() {
    local menu_fails
    # No text menu (only the diagnostic image and some test kits have it): the failure screen, with its reason.
    if [ ! -x "$MENU" ]; then
        set_stage no-text-menu
        read_first_line "$RUN_DIR/frontend_status"
        LINE=${LINE% Showing this menu.}
        failure_stop "${LINE:-No frontend set.}" no-text-menu
    fi
    start_inputd
    menu_fails=0
    while :; do
        set_stage menu
        mark t3
        uptime_now
        menu_started=${UPTIME_NOW%%.*}

        rm -f "$MENU_REQUEST"
        stamp menu_exec
        "$MENU"
        menu_rc=$?

        # The one normal exit: "Back to <frontend>", when it is allowed.
        read_first_line "$MENU_REQUEST"
        rm -f "$MENU_REQUEST"
        if [ "$LINE" = frontend ] && back_allowed; then
            back_to_frontend
            menu_fails=0
            continue
        fi

        # Any other return is a failure.
        uptime_now
        menu_ended=${UPTIME_NOW%%.*}
        if is_uint "$menu_started" && is_uint "$menu_ended" \
            && [ $(( menu_ended - menu_started )) -ge "$MENU_STABLE_SECS" ]; then
            menu_fails=0
        fi
        menu_fails=$(( menu_fails + 1 ))
        note "menu exited rc=$menu_rc at uptime $UPTIME_NOW (failure $menu_fails of $MENU_MAX_FAILS)"
        printf '%s %s\n' "$UPTIME_NOW" "$menu_rc" >>"$RUN_DIR/menu_exits"
        start_logger_once
        wake_logger menu-exit

        if [ "$menu_fails" -ge "$MENU_MAX_FAILS" ]; then
            set_stage menu-failed
            fatal "Menu failed $menu_fails times in a row, last rc=$menu_rc. Not restarting."
        fi
        printf '\033[0m\033[r\033[2J\033[H\n PaperPlane: menu exited (rc=%s). Restart %s of %s...\n' \
            "$menu_rc" "$menu_fails" "$MENU_MAX_FAILS"
        record_failure menu-exit
        sleep "$RESTART_DELAY"
    done
}

quiet_kernel_console

read_first_line "$BUILD_ID_FILE"
BUILD_ID=${LINE:-unknown}

mount_early
open_console
stamp console
setup_backlight || note "backlight setup found no device"
games_setup_check
# A dirty GAMES is repaired before the frontend mounts it.
fat_marked_dirty 3 && "$LIB/fatrepair.sh" GAMES
start_services
stamp services

frontend_from_cmdline
if find_frontend; then
    # Blocking on purpose: a frontend that lists /dev/input once at start would miss a later
    # gpio_keys and leave the volume keys dead. Timed in run/paperplane/modules.
    load_modules
    stamp modules_done
    supervise_frontend
    # The menu's input readers see the devices that are loaded by now.
else
    # The input scan repeats for 20 s, so the menu sees these keys when they arrive.
    load_modules </dev/null >/dev/null 2>&1 &
fi
supervise_menu
