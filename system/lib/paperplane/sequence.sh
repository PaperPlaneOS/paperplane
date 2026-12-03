#!/bin/sh
# Test images: the boot sequence, on a device with PP_CAP_SEQUENCE=1. BOOT's sequence folder (DIR, the facts'
# PP_SEQ_DIR) holds one <conf>.<entry> per entry, <conf> (PP_SEQ_CONF: what the loader starts), sequence.txt
# ("<entry> <boots>" per line, in order) and sequence.state ("<entry> <good> <tries> <status>" per line), written by
# image/boot/extlinux.py with image/testkit.py. Only files in that folder are touched.
#
# A boot counts when the menu drew its first frame, except the boot that set up GAMES. An entry with its boots is
# done; one with MAX_TRIES clean shutdowns and no first frame is failed; then the next pending entry's file is copied
# over <conf>. Pending entries before the one that ran (pp_entry=) were skipped by hand. After the last entry the
# card stays on it.
#
# A power cut anywhere leaves a bootable <conf>: the state is written first, then <conf>, each as a synced temporary
# file renamed over the old one (on vfat a rename reuses the name's directory entry, so <conf> never goes missing).
#
# Usage: sequence.sh step DIR ENTRY DRAWN SETUP    logger.sh at a power-off or reboot record; DRAWN, SETUP: 1 or 0
#        sequence.sh show DIR ENTRY                at other records
# Prints one line for the boot record. Exit 0, or 1 when <conf> was left alone.

. "${PAPERPLANE_LIB:-/lib/paperplane}/common.sh"
device_facts

MAX_TRIES=3
DIR=${2:-}
ENTRY=${3:-}
CONF_NAME=${PP_SEQ_CONF:-}
LIST=$DIR/sequence.txt
STATE=$DIR/sequence.state
CONF=$DIR/$CONF_NAME

alone() {
    printf 'left alone: %s; %s not changed\n' "$1" "$CONF_NAME"
    exit 1
}

# Host tests only (tests/behaviour/test_h700_sequence.py): a power cut right after this point.
cut_point() {
    [ "${PAPERPLANE_SEQ_STOP:-}" != "$1" ] || { printf 'test stop after %s\n' "$1"; exit 99; }
}

is_name() {
    case $1 in ''|-*|*[!a-z0-9-]*) return 1 ;; esac
    [ "${#1}" -le 24 ]
}

# Digits, no leading zero (ash reads those as octal).
is_num() {
    case $1 in 0) return 0 ;; ''|0*|*[!0-9]*) return 1 ;; esac
    [ "${#1}" -le 4 ]
}

read_list() {
    local name boots rest
    N=0
    [ -f "$LIST" ] || return 1
    while read -r name boots rest; do
        case $name in ''|'#'*) continue ;; esac
        is_name "$name" && is_num "$boots" && [ "$boots" -ge 1 ] && [ -z "$rest" ] || return 1
        index_of "$name" && return 1
        N=$(( N + 1 ))
        eval "NAME_$N=\$name BOOTS_$N=\$boots"
    done <"$LIST"
    [ "$N" -ge 1 ] && [ "$N" -le 16 ]
}

read_state() {
    local name good tries st rest i want
    [ -f "$STATE" ] || return 1
    i=0
    while read -r name good tries st rest; do
        case $name in ''|'#'*) continue ;; esac
        i=$(( i + 1 ))
        [ "$i" -le "$N" ] || return 1
        eval "want=\$NAME_$i"
        [ "$name" = "$want" ] && is_num "$good" && is_num "$tries" && [ -z "$rest" ] || return 1
        case $st in pending|done|failed|skipped) ;; *) return 1 ;; esac
        eval "GOOD_$i=\$good TRIES_$i=\$tries ST_$i=\$st"
    done <"$STATE"
    [ "$i" -eq "$N" ]
}

# index_of NAME: IDX, the entry's place in the list (1..N).
index_of() {
    local i n
    i=1
    while [ "$i" -le "$N" ]; do
        eval "n=\$NAME_$i"
        [ "$n" = "$1" ] && { IDX=$i; return 0; }
        i=$(( i + 1 ))
    done
    return 1
}

# The device's sequence facts: all there, or no sequence at all.
sequence_facts() {
    [ "${PP_CAP_SEQUENCE:-0}" = 1 ] && [ -n "$CONF_NAME" ] && [ -n "${PP_SEQ_LABEL:-}" ] \
        && is_num "${PP_SEQ_ENTRY_MAX:-}" && [ "$PP_SEQ_ENTRY_MAX" -ge 16 ]
}

# load [clean]: the list, the state and the entry that ran. clean: first remove the temporary
# files a power cut left (step only; show reads and writes nothing).
load() {
    sequence_facts || { printf 'none on this device\n'; exit 1; }
    [ "${1:-}" = clean ] && rm -f "$STATE.tmp" "$CONF.tmp"
    [ -e "$LIST" ] || [ -e "$STATE" ] || { printf 'none on this card\n'; exit 1; }
    read_list || alone "sequence.txt unreadable"
    [ -e "$STATE" ] || alone "no sequence.state"
    read_state || alone "sequence.state unreadable"
    [ -n "$ENTRY" ] || alone "no pp_entry on the kernel command line"
    index_of "$ENTRY" || alone "pp_entry=$ENTRY is not in sequence.txt"
    RAN=$IDX
}

state_text() {
    local i
    i=1
    while [ "$i" -le "$N" ]; do
        eval "printf '%s %s %s %s\n' \"\$NAME_$i\" \"\$GOOD_$i\" \"\$TRIES_$i\" \"\$ST_$i\""
        i=$(( i + 1 ))
    done
}

write_state() {
    local text
    text=$(state_text)
    [ "$text" = "$(cat "$STATE")" ] && return 0
    printf '%s\n' "$text" >"$STATE.tmp" || return 1
    sync
    cut_point state-tmp
    [ "$(cat "$STATE.tmp")" = "$text" ] || return 1
    mv -f "$STATE.tmp" "$STATE" || return 1
    sync
    cut_point state
}

# switch_to NAME: <conf>.NAME over <conf>. The source must be one small file (at most PP_SEQ_ENTRY_MAX
# bytes: on the RG SP one sector, so U-Boot reads it from its first cluster alone) that starts with its
# own PP_SEQ_LABEL line.
switch_to() {
    local name src first size
    name=$1
    src=$CONF.$name
    [ -f "$src" ] || { WHY="no $CONF_NAME.$name"; return 1; }
    first=
    IFS= read -r first <"$src"
    set -- $(wc -c <"$src")
    size=${1:-0}
    if [ "$first" != "$PP_SEQ_LABEL $name" ] || [ "$size" -lt 16 ] || [ "$size" -gt "$PP_SEQ_ENTRY_MAX" ]; then
        WHY="$CONF_NAME.$name is not an entry file"
        return 1
    fi
    WHY="cannot write $CONF_NAME"
    cp "$src" "$CONF.tmp" || return 1
    sync
    cut_point conf-tmp
    cmp -s "$src" "$CONF.tmp" || return 1
    mv -f "$CONF.tmp" "$CONF" || return 1
    sync
    cut_point conf
    cmp -s "$src" "$CONF"
}

where() {
    local good boots
    eval "good=\$GOOD_$RAN boots=\$BOOTS_$RAN"
    printf 'position=%s/%s entry=%s boots=%s/%s' "$RAN" "$N" "$ENTRY" "$good" "$boots"
}

step() {
    local drawn setup i st good tries boots count skipped target name
    drawn=$4
    setup=$5
    load clean
    # Still pending before the one that ran: moved past by hand (README.txt on BOOT).
    skipped=
    i=1
    while [ "$i" -lt "$RAN" ]; do
        eval "st=\$ST_$i"
        if [ "$st" = pending ]; then
            eval "ST_$i=skipped; name=\$NAME_$i"
            skipped="$skipped,$name"
        fi
        i=$(( i + 1 ))
    done
    eval "st=\$ST_$RAN good=\$GOOD_$RAN tries=\$TRIES_$RAN boots=\$BOOTS_$RAN"
    if [ "$setup" = 1 ]; then
        count='counted=no (card setup boot)'
    elif [ "$st" != pending ]; then
        count="counted=no (entry $st)"
    elif [ "$drawn" = 1 ]; then
        good=$(( good + 1 ))
        count='counted=yes'
        [ "$good" -ge "$boots" ] && st=done
    else
        tries=$(( tries + 1 ))
        count="counted=no (no first frame, try $tries of $MAX_TRIES)"
        [ "$tries" -ge "$MAX_TRIES" ] && { st=failed; count="$count failed"; }
    fi
    eval "ST_$RAN=\$st GOOD_$RAN=\$good TRIES_$RAN=\$tries"
    # The next entry: this one while pending, else the first pending one after it.
    target=0
    i=$RAN
    while [ "$i" -le "$N" ]; do
        eval "st=\$ST_$i"
        [ "$st" = pending ] && { target=$i; break; }
        i=$(( i + 1 ))
    done
    write_state || alone "$(where) $count; cannot write sequence.state"
    skipped=${skipped#,}
    count="$count${skipped:+ skipped=$skipped}"
    if [ "$target" = 0 ]; then
        printf '%s %s next=%s sequence finished\n' "$(where)" "$count" "$ENTRY"
        return 0
    fi
    eval "name=\$NAME_$target"
    if [ "$target" = "$RAN" ]; then
        printf '%s %s next=%s\n' "$(where)" "$count" "$name"
        return 0
    fi
    switch_to "$name" || alone "$(where) $count next=$name: $WHY"
    printf '%s %s next=%s switched=yes\n' "$(where)" "$count" "$name"
}

show() {
    local st
    load
    eval "st=\$ST_$RAN"
    printf '%s status=%s (counted at power-off)\n' "$(where)" "$st"
}

case ${1:-} in
    step) step "$@" ;;
    show) show ;;
    *) echo "usage: sequence.sh step DIR ENTRY DRAWN SETUP | show DIR ENTRY" >&2; exit 2 ;;
esac
