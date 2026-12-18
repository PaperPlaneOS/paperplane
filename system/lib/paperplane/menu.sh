#!/bin/sh
# The diagnostic menu: text on tty1, drawn by fbcon (90x33, rotated by the kernel
# through fbcon=rotate:2). Blocks in `read` on the input FIFO, so a key is handled
# as soon as it arrives; the one-second timeout only refreshes the uptime.
#
# The power key alone can drive every screen; a short press never powers off.

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"

exec 2>>"$RUN_DIR/menu.err"
# Before the first frame (the title is on it): one small read, no fork.
device_facts

ESC=$(printf '\033')
RST="$ESC[0m"
BOLD="$ESC[1m"
BAR="$ESC[1;37;44m"
HILITE="$ESC[1;30;47m"
WARN="$ESC[1;31m"
OK="$ESC[1;32m"
ACCENT="$ESC[1;33m"

KEY_POWER=116
POWER_HOLD_MS=1000
EV_KEY=1
ITEM_COUNT=5
FIRST_ITEM_ROW=9
INPUT_TOP=7
INPUT_BOTTOM=32
STUCK_TICK_LIMIT=5

read_first_line "$BUILD_ID_FILE"
BUILD_ID=${LINE:-unknown}

# "Back to <frontend>": boot.sh writes the name only when that frontend asked for this menu
# itself (supervise_frontend); it is then the first item, selected. Choosing it writes "frontend"
# to menu_request and exits; boot.sh starts the frontend again. A bad name is ignored.
BACK_TO=
read_first_line "$RUN_DIR/frontend_back"
case $LINE in
    ''|diag|*[!a-z0-9_-]*) ;;
    *) BACK_TO=$LINE; ITEM_COUNT=$(( ITEM_COUNT + 1 )) ;;
esac

SCREEN=main
SEL=0
CONFIRM_ACTION=
MESSAGE=
F=
POWER_DOWN_MS=
HELD_SELECT=0
HELD_START=0
LAST_KEY='none yet'
JOY_NODE=
PWR_NODE=
LAST_TICK=
STUCK_TICKS=0

# Appends one fully cleared row to the frame. Keep text under 90 columns.
row() {
    F="$F$ESC[$1;1H$ESC[K$2"
}

flush_frame() {
    printf '%s' "$F"
    F=
}

marker() {
    read_first_line "$RUN_DIR/$1"
    MARKER=${LINE:--}
}

refresh_inputs() {
    local node name
    JOY_NODE=
    PWR_NODE=
    [ -r "$RUN_DIR/input_devices" ] || return 0
    while IFS="$TAB" read -r node name; do
        case $name in
            '') ;;
            "${PP_INPUT_JOYPAD:-}") JOY_NODE=$node ;;
            "${PP_INPUT_POWER:-}") PWR_NODE=$node ;;
        esac
    done <"$RUN_DIR/input_devices"
}

timing_row() {
    local t2 t3 draw
    marker t2; t2=$MARKER
    marker t3; t3=$MARKER
    marker menu_first_draw; draw=$MARKER
    uptime_now
    row 4 " T2 init ${BOLD}$t2${RST}   T3 menu start ${BOLD}$t3${RST}   first draw ${BOLD}$draw${RST}   uptime ${BOLD}${UPTIME_NOW%%.*} s${RST}"
}

# logs_hint: LOGS_HINT, the end of a failure's text naming where the boot record went (logger.sh RECORD_WHERE):
# GAMES, or BOOT when GAMES could not be written; empty before a record is written.
logs_hint() {
    read_first_line "$RUN_DIR/record_where"
    case $LINE in
        games\ *) LOGS_HINT=' See PaperPlane/logs on GAMES.' ;;
        boot\ *) LOGS_HINT=' See logs on BOOT.' ;;
        *) LOGS_HINT= ;;
    esac
}

status_rows() {
    local joy pwr st
    refresh_inputs
    if [ -n "$JOY_NODE" ]; then joy="${OK}$JOY_NODE${RST}"; else joy="${WARN}NOT FOUND${RST}"; fi
    if [ -n "$PWR_NODE" ]; then pwr="${OK}$PWR_NODE${RST}"; else pwr="${WARN}NOT FOUND${RST}"; fi
    # The first frame can come before the first scan has finished.
    if [ ! -r "$RUN_DIR/input_devices" ]; then
        joy=searching
        pwr=searching
    fi
    row 5 " Joypad: $joy   Power key: $pwr"
    read_first_line "$RUN_DIR/log_status"
    row 6 " Card log: ${LINE:-pending}"
    read_first_line "$RUN_DIR/frontend_status"
    if [ -n "$LINE" ]; then
        st=$LINE
        LOGS_HINT=
        read_first_line "$RUN_DIR/frontend_status_logs"
        [ -z "$LINE" ] || logs_hint
        row 7 " ${WARN}$st$LOGS_HINT${RST}"
    fi
    # The reboot test's countdown and result (reboottest), refreshed with the uptime.
    read_first_line "$RUN_DIR/reboot_test_status"
    if [ -n "$LINE" ]; then
        row 8 " ${ACCENT}$LINE${RST}"
    fi
}

# item_word INDEX: sets ITEM, the action of that row. With BACK_TO, row 0 is "back" and the
# rest move down one.
item_word() {
    local i
    i=$1
    if [ -n "$BACK_TO" ]; then
        if [ "$i" -eq 0 ]; then ITEM=back; return 0; fi
        i=$(( i - 1 ))
    fi
    case $i in
        0) ITEM=input ;;
        1) ITEM=info ;;
        2) ITEM=reboot ;;
        3) ITEM=poweroff ;;
        *) ITEM=wifi ;;
    esac
}

items_rows() {
    local i label r
    i=0
    while [ "$i" -lt "$ITEM_COUNT" ]; do
        item_word "$i"
        case $ITEM in
            back) label="Back to $BACK_TO" ;;
            input) label='Input test' ;;
            info) label='System info' ;;
            reboot) label='Reboot' ;;
            poweroff) label='Power off' ;;
            wifi) label='Wi-Fi' ;;
        esac
        r=$(( FIRST_ITEM_ROW + i ))
        if [ "$i" -eq "$SEL" ]; then
            row "$r" "  ${HILITE} > $label ${RST}"
        else
            row "$r" "    $label"
        fi
        i=$(( i + 1 ))
    done
}

last_key_rows() {
    row 20 " Last key: ${ACCENT}$LAST_KEY${RST}"
    row 21 " ${ACCENT}$MESSAGE${RST}"
}

draw_main() {
    F="$RST$ESC[r$ESC[2J"
    row 1 "$BAR  ${PP_TITLE:+$PP_TITLE }DIAGNOSTIC IMAGE  $ESC[K$RST"
    row 2 "$BAR  BUILD: $BUILD_ID  $ESC[K$RST"
    timing_row
    status_rows
    items_rows
    row 14 " ${BOLD}How to use this menu${RST}"
    row 15 "   D-pad: move     A or START: select     B: back"
    row 16 "   If those do nothing, use POWER alone:"
    row 17 "     tap POWER = next item"
    row 18 "     hold POWER for over 1 second, then release = select or back"
    last_key_rows
    row 23 " A tap of POWER never turns the device off."
    flush_frame
}

draw_input_screen() {
    refresh_inputs
    F="$RST$ESC[r$ESC[2J"
    row 1 "$BAR  INPUT TEST   BUILD: $BUILD_ID  $ESC[K$RST"
    row 2 " Press every button. Every event is listed below."
    row 3 " ${ACCENT}Exit: hold POWER for over 1 second and release, or press SELECT + START together${RST}"
    row 4 " Joypad: ${JOY_NODE:-NOT FOUND}   Power key: ${PWR_NODE:-NOT FOUND}"
    row 5 " uptime   node     type code label      value device"
    row 6 " -------- -------- ---- ---- ---------- ----- ----------------------"
    F="$F$ESC[$INPUT_TOP;${INPUT_BOTTOM}r"
    flush_frame
}

# The scroll region set in draw_input_screen keeps the header in place.
input_screen_event() {
    uptime_now
    key_name "$4"
    printf '%s[%s;1H\n %8s %-8s %4s %4s %-10s %5s %s' "$ESC" "$INPUT_BOTTOM" \
        "$UPTIME_NOW" "$1" "$3" "$4" "$KEY_NAME" "$5" "$2"
}

draw_info_screen() {
    F="$RST$ESC[r$ESC[2J"
    row 1 "$BAR  SYSTEM INFO   BUILD: $BUILD_ID  $ESC[K$RST"
    flush_frame
    printf '%s[3;1H' "$ESC"
    printf ' Kernel:  '
    uname -r -v
    read_first_line "$PAPERPLANE_ROOT/proc/device-tree/model"
    printf ' Model:   %s\n' "$LINE"
    read_first_line "$PROC/cmdline"
    printf ' Cmdline: %s\n\n' "$LINE"
    printf ' Mounts:\n'
    while read -r m_dev m_path m_type m_opts m_rest; do
        printf '   %-16s %-18s %-9s %.40s\n' "$m_dev" "$m_path" "$m_type" "$m_opts"
    done <"$PROC/mounts"
    printf '\n Battery: '
    read_first_line "$SYS/class/power_supply/battery/capacity"; printf '%s%% ' "${LINE:-?}"
    read_first_line "$SYS/class/power_supply/battery/status"; printf '%s ' "${LINE:-?}"
    read_first_of "$SYS/class/power_supply/battery" voltage_avg voltage_now; printf '%s uV\n' "${LINE:-?}"
    read_first_line "$SYS/class/backlight/backlight/brightness"; printf ' Backlight: %s' "${LINE:-?}"
    read_first_line "$SYS/class/backlight/backlight/max_brightness"; printf ' of %s\n' "${LINE:-?}"
    read_first_line "$RUN_DIR/log_status"; printf ' Card log: %s\n' "${LINE:-pending}"
    printf '\n %sPress any button to go back.%s\n' "$ACCENT" "$RST"
}

# Wi-Fi: what ppwifi status says, refreshed every second, and one switch. ppwifi returns at
# once; the work runs detached, so the screen never waits for the radio.
wifi_status_rows() {
    local r k v
    r=4
    if [ ! -r "$WIFI_DEVICE_CONF" ]; then
        row 4 " ${WARN}No Wi-Fi in this image.${RST}"
        return 0
    fi
    "$LIB/ppwifi" status >"$RUN_DIR/menu-wifi" 2>/dev/null
    while IFS='=' read -r k v; do
        [ "$r" -le 20 ] || break
        row "$r" "   $(printf '%-16s' "$k") ${BOLD}$v${RST}"
        r=$(( r + 1 ))
    done <"$RUN_DIR/menu-wifi"
    while [ "$r" -le 20 ]; do
        row "$r" ""
        r=$(( r + 1 ))
    done
}

draw_wifi_screen() {
    F="$RST$ESC[r$ESC[2J"
    row 1 "$BAR  WI-FI   BUILD: $BUILD_ID  $ESC[K$RST"
    row 2 " ${ACCENT}A, START or a tap of POWER: turn Wi-Fi on or off.   B, or hold POWER: back${RST}"
    wifi_status_rows
    row 22 " The choice is kept on GAMES (PaperPlane/wifi/). Results also go to the card log."
    flush_frame
}

wifi_toggle() {
    local k v want
    [ -r "$WIFI_DEVICE_CONF" ] || return 0
    want=off
    "$LIB/ppwifi" status >"$RUN_DIR/menu-wifi" 2>/dev/null
    while IFS='=' read -r k v; do
        [ "$k" = want ] && want=$v
    done <"$RUN_DIR/menu-wifi"
    if [ "$want" = on ]; then
        "$LIB/ppwifi" off >/dev/null 2>&1
    else
        "$LIB/ppwifi" on >/dev/null 2>&1
    fi
}

draw_confirm_screen() {
    local what
    case $CONFIRM_ACTION in
        reboot) what='REBOOT' ;;
        *) what='POWER OFF' ;;
    esac
    F="$RST$ESC[r$ESC[2J"
    row 1 "$BAR  CONFIRM $what   BUILD: $BUILD_ID  $ESC[K$RST"
    row 4 " ${WARN}$what the device?${RST}"
    row 6 "   Confirm: press A or START, or hold POWER for over 1 second and release"
    row 7 "   Cancel:  any other button, or a tap of POWER"
    flush_frame
}

# Back to the frontend: boot.sh hands over once this menu exits. Wi-Fi is left as it is.
back_to_frontend() {
    F="$RST$ESC[r$ESC[2J"
    row 4 " ${ACCENT}Back to $BACK_TO...${RST}"
    flush_frame
    printf 'frontend\n' >"$RUN_DIR/menu_request"
    exit 0
}

# Runs the action. Returns only if it failed, and then the menu keeps working.
run_shutdown() {
    local rc
    "$LIB/shutdown.sh" "$1"
    rc=$?
    logs_hint
    MESSAGE="$1 failed (rc=$rc).$LOGS_HINT"
    SCREEN=main
    draw_main
}

# ------------------------------------------------------------- key handling

# Everything reduces to an action word, so all screens share the same inputs.
# Reads EV_CODE style arguments: code, value.
action_for_key() {
    ACTION=
    [ "$2" -eq 1 ] || return 0
    case $1 in
        544|546) ACTION=up ;;
        545|547) ACTION=down ;;
        305|"${PP_KEY_START:-}") ACTION=select ;;
        304) ACTION=back ;;
        *) ACTION=other ;;
    esac
}

main_action() {
    case $1 in
        up)
            SEL=$(( (SEL + ITEM_COUNT - 1) % ITEM_COUNT ))
            items_rows
            ;;
        down|power_tap)
            SEL=$(( (SEL + 1) % ITEM_COUNT ))
            items_rows
            ;;
        select|power_hold)
            item_word "$SEL"
            case $ITEM in
                back) back_to_frontend ;;
                input) SCREEN=input; HELD_SELECT=0; HELD_START=0; draw_input_screen ;;
                info) SCREEN=info; draw_info_screen ;;
                reboot) SCREEN=confirm; CONFIRM_ACTION=reboot; draw_confirm_screen ;;
                poweroff) SCREEN=confirm; CONFIRM_ACTION=poweroff; draw_confirm_screen ;;
                wifi) SCREEN=wifi; draw_wifi_screen ;;
            esac
            ;;
        back|other)
            MESSAGE='That key does nothing on this screen.'
            ;;
    esac
}

confirm_action() {
    case $1 in
        select|power_hold) run_shutdown "$CONFIRM_ACTION" ;;
        *)
            MESSAGE='Cancelled.'
            SCREEN=main
            draw_main
            ;;
    esac
}

screen_action() {
    case $SCREEN in
        main)
            main_action "$1"
            if [ "$SCREEN" = main ]; then
                last_key_rows
                flush_frame
            fi
            ;;
        info)
            SCREEN=main
            MESSAGE=
            draw_main
            ;;
        confirm) confirm_action "$1" ;;
        wifi)
            case $1 in
                select|power_tap) wifi_toggle; draw_wifi_screen ;;
                back|power_hold) SCREEN=main; MESSAGE=; draw_main ;;
            esac
            ;;
        input)
            if [ "$1" = power_hold ]; then
                SCREEN=main
                MESSAGE='Left the input test.'
                draw_main
            fi
            ;;
    esac
}

# The first press of any key. Releases do not count: a button that was already
# held can report a release as soon as the reader opens the device.
first_input_seen() {
    [ -e "$RUN_DIR/first_input" ] && return 0
    mark first_input
    printf '%s %s %s\n' "$1" "$2" "$3" >"$RUN_DIR/first_input_key"
    wake_logger first-input
    [ "$SCREEN" = main ] && timing_row
}

# on_event SEC USEC TYPE CODE VALUE NODE NAME
on_event() {
    local ev_ms held
    is_uint "$1" && is_uint "$2" && is_uint "$3" && is_uint "$4" || return 0
    case $5 in
        ''|*[!0-9-]*) return 0 ;;
    esac

    if [ "$3" -eq "$EV_KEY" ] && [ "$5" = 1 ]; then
        first_input_seen "$6" "$4" "$5"
    fi
    key_name "$4"
    LAST_KEY="$6 ($7) code $4 $KEY_NAME value $5"
    # A release keeps the message that its press produced.
    [ "$5" = 0 ] || MESSAGE=

    if [ "$SCREEN" = input ]; then
        input_screen_event "$6" "$7" "$3" "$4" "$5"
        case $4 in
            "${PP_KEY_SELECT:-}") HELD_SELECT=$5 ;;
            "${PP_KEY_START:-}") HELD_START=$5 ;;
        esac
        if [ "$HELD_SELECT" -ne 0 ] && [ "$HELD_START" -ne 0 ]; then
            SCREEN=main
            MESSAGE='Left the input test.'
            draw_main
            return 0
        fi
    fi

    if [ "$3" -ne "$EV_KEY" ]; then
        if [ "$SCREEN" = main ]; then
            last_key_rows
            flush_frame
        fi
        return 0
    fi

    if [ "$4" -eq "$KEY_POWER" ]; then
        ev_ms=$(( $1 * 1000 + $2 / 1000 ))
        if [ "$5" -eq 1 ]; then
            POWER_DOWN_MS=$ev_ms
            if [ "$SCREEN" = main ]; then
                MESSAGE='POWER is down. Release now = next. Keep holding over 1 s = select.'
                last_key_rows
                flush_frame
            fi
        elif [ "$5" -eq 0 ]; then
            held=0
            if is_uint "$POWER_DOWN_MS"; then
                held=$(( ev_ms - POWER_DOWN_MS ))
            fi
            POWER_DOWN_MS=
            MESSAGE=
            if [ "$held" -ge "$POWER_HOLD_MS" ]; then
                screen_action power_hold
            else
                screen_action power_tap
            fi
        fi
        return 0
    fi

    action_for_key "$4" "$5"
    if [ -n "$ACTION" ]; then
        screen_action "$ACTION"
    elif [ "$SCREEN" = main ]; then
        last_key_rows
        flush_frame
    fi
}

on_tick() {
    # A timed-out read takes a full second. Many ticks within the same second
    # mean that read is failing at once, so stop and let the supervisor report it.
    uptime_now
    if [ "${UPTIME_NOW%%.*}" = "$LAST_TICK" ]; then
        STUCK_TICKS=$(( STUCK_TICKS + 1 ))
        if [ "$STUCK_TICKS" -ge "$STUCK_TICK_LIMIT" ]; then
            printf 'input read is failing, tick limit reached\n' >&2
            exit 3
        fi
    else
        STUCK_TICKS=0
    fi
    LAST_TICK=${UPTIME_NOW%%.*}

    [ -e "$RUN_DIR/shutting_down" ] && return 0
    case $SCREEN in
        main)
            timing_row
            status_rows
            flush_frame
            ;;
        input)
            printf '%s[4;60Huptime %s s%s[K' "$ESC" "${UPTIME_NOW%%.*}" "$ESC"
            ;;
        wifi)
            wifi_status_rows
            flush_frame
            ;;
    esac
}

# ----------------------------------------------------------------- main

# First frame comes before any card log write and does no blocking work.
draw_main
mark menu_first_draw
timing_row
flush_frame
start_logger_once

exec 4<>"$INPUT_FIFO"

while :; do
    if read -r -t 1 ev_kind ev_a ev_b ev_c ev_d ev_e ev_f ev_g <&4; then
        case $ev_kind in
            E) on_event "$ev_a" "$ev_b" "$ev_c" "$ev_d" "$ev_e" "$ev_f" "$ev_g" ;;
            F)
                MESSAGE="Input reader for $ev_a stopped: $ev_b"
                if [ "$SCREEN" = main ]; then
                    last_key_rows
                    flush_frame
                fi
                printf 'reader %s stopped: %s\n' "$ev_a" "$ev_b" >&2
                ;;
        esac
    else
        on_tick
    fi
done
