#!/bin/sh
# Finds input devices by name and runs one blocking reader per event node. The
# readers feed one FIFO and outlive a menu restart, so a restart cannot leave
# duplicate readers behind.
#
# Each event costs one dd and one od. BusyBox od buffers stdout on a pipe and
# never flushes per block, so one long-lived od would hold events back. dd does
# a single read(fd, buf, 24), which evdev answers with exactly one event, and fd
# 3 stays open across events, so none are lost between reads.

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"

# All the input drivers in this image are built in and registered before the
# kernel mounts root, at 2.42 s or earlier in the evidence. The bounded rescan is
# only a defence against a device that shows up late.
SCAN_INTERVAL=${PAPERPLANE_SCAN_INTERVAL:-1}
SCAN_COUNT=${PAPERPLANE_SCAN_COUNT:-20}

exec 4<>"$INPUT_FIFO"
mkdir -p "$RUN_DIR/readers"

read_device() {
    if ! ( : <"$DEV/input/$1" ) 2>/dev/null; then
        printf 'F %s open_failed\n' "$1" >&4
        return 1
    fi
    exec 3<"$DEV/input/$1"
    while :; do
        # shellcheck disable=SC2046
        set -- "$1" "$2" $(dd bs=24 count=1 <&3 2>/dev/null | od -A n -v -t u1)
        rd_node=$1
        rd_name=$2
        shift 2
        if ! parse_event "$@"; then
            printf 'F %s read_ended\n' "$rd_node" >&4
            return 1
        fi
        # EV_SYN carries no information for this screen.
        if [ "$EV_TYPE" -ne 0 ]; then
            printf 'E %s %s %s %s %s %s %s\n' "$EV_SEC" "$EV_USEC" "$EV_TYPE" \
                "$EV_CODE" "$EV_VALUE" "$rd_node" "$rd_name" >&4
        fi
        set -- "$rd_node" "$rd_name"
    done
}

scan_devices() {
    local node name
    [ -r "$PROC/bus/input/devices" ] || return 1
    # Replaced in one step, so the menu never reads a half-written list.
    # Never use the shell's `read` on this file directly. BusyBox ash polls before
    # every byte, and the kernel's poll here reports ready only when the device
    # list has changed, so the second byte would block forever. `cat` does not poll.
    cat "$PROC/bus/input/devices" >"$RUN_DIR/input_devices.raw" || return 1
    parse_input_devices <"$RUN_DIR/input_devices.raw" >"$RUN_DIR/input_devices.new"
    mv -f "$RUN_DIR/input_devices.new" "$RUN_DIR/input_devices"
    while IFS="$TAB" read -r node name; do
        [ -e "$RUN_DIR/readers/$node" ] && continue
        [ -e "$DEV/input/$node" ] || continue
        printf '%s\n' "$name" >"$RUN_DIR/readers/$node"
        ( read_device "$node" "$name" ) </dev/null >/dev/null 2>>"$RUN_DIR/inputd.err" &
    done <"$RUN_DIR/input_devices"
}

scan_round=0
while [ "$scan_round" -lt "$SCAN_COUNT" ]; do
    scan_devices
    scan_round=$(( scan_round + 1 ))
    sleep "$SCAN_INTERVAL"
done
