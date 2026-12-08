#!/bin/sh
# GAMES on the first boot. The image has BOOT, SYSTEM-A and the SYSTEM-B entry (p4); this adds
# p3 from the first 4 MiB boundary after SYSTEM-B to the end of the card, formats it FAT32
# "GAMES" and copies the skeleton (README.txt and the frontend's folders) from the root.
#
# boot.sh runs this only when its one-read check says so: no p3 (setup), or a p3 of odd size
# (resume: maybe this setup, cut short). The MBR entry is the marker: type 0xDA and an odd size
# while unfinished, 0x0C and an even size once finished (ppgrow). A finished GAMES, or anything
# this can't prove is its own unfinished setup, is never formatted. Every step is logged with
# its time in run/paperplane/games_setup, which the boot record carries.
#
# Usage: gamessetup.sh setup|resume

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"

PPGROW=${PAPERPLANE_PPGROW:-$PAPERPLANE_ROOT/usr/sbin/ppgrow}
LAYOUT_FILE=${PAPERPLANE_GAMES_LAYOUT:-$PAPERPLANE_ROOT/etc/paperplane-games}
SKEL=${PAPERPLANE_GAMES_SKEL:-$PAPERPLANE_ROOT/usr/share/paperplane/games}
SETUP_MNT=$PAPERPLANE_ROOT/run/paperplane-games-setup
# The same options as mount_games (common.sh).
SETUP_MOUNT_OPTS=rw,noatime,utf8,iocharset=ascii

glog() {
    printf '%s\n' "$*" >>"$RUN_DIR/games_setup" 2>/dev/null
}

# refuse WHY: nothing was changed, or nothing more will be; the boot goes on.
refuse() {
    glog "result=not_done reason=$1"
    note "games setup ($MODE): not done: $1"
    kmsg "pp_games: not done: $1"
    exit 0
}

# fail STEP RC: a step went wrong part way. The card is left as it is, and the next boot's
# resume finishes it (or leaves it, if it can't prove the state is its own).
fail() {
    glog "result=failed step=$1 rc=$2"
    note "games setup ($MODE): failed at $1, rc=$2; the next boot tries again"
    kmsg "pp_games: failed at $1 rc=$2"
    # Steps run in a subshell (step), so whether p3 is mounted here is read from the kernel.
    grep -q " $SETUP_MNT " "$PROC/mounts" 2>/dev/null && umount "$SETUP_MNT" 2>/dev/null
    exit 1
}

now_ms() {
    uptime_now
    to_ms "$UPTIME_NOW"
    NOW_MS=${MS:-0}
}

# step NAME COMMAND...: runs it, logs "NAME rc= ms= " and its output. STEP_OUT, STEP_RC.
step() {
    local name t0
    name=$1
    shift
    now_ms; t0=$NOW_MS
    STEP_OUT=$("$@" 2>&1)
    STEP_RC=$?
    now_ms
    glog "step=$name rc=$STEP_RC ms=$(( NOW_MS - t0 )) $(printf '%s' "$STEP_OUT" | tr '\n' ' ')"
    # Host tests only (tests/behaviour/test_games_setup.py): a power cut right after this step.
    if [ -n "${PAPERPLANE_GAMES_STOP:-}" ] && [ "$PAPERPLANE_GAMES_STOP" = "$name" ]; then
        glog "test stop after $name"
        exit 99
    fi
}

# word KEY TEXT: sets WORD to the value of KEY=value in TEXT.
word() {
    local w
    WORD=
    for w in $2; do
        case $w in "$1"=*) WORD=${w#*=} ;; esac
    done
}

read_layout() {
    local key value
    P1_START= P1_SECTORS= P2_START= P2_SECTORS= P4_START= P4_SECTORS= P3_START=
    [ -r "$LAYOUT_FILE" ] || refuse "no layout file $LAYOUT_FILE"
    while IFS='=' read -r key value; do
        case $key in
            P1_START|P1_SECTORS|P2_START|P2_SECTORS|P4_START|P4_SECTORS|P3_START)
                is_uint "$value" || refuse "bad $key in $LAYOUT_FILE"
                eval "$key=\$value"
                ;;
        esac
    done <"$LAYOUT_FILE"
    for key in "$P1_START" "$P1_SECTORS" "$P2_START" "$P2_SECTORS" "$P4_START" "$P4_SECTORS" "$P3_START"; do
        is_uint "$key" || refuse "incomplete $LAYOUT_FILE"
    done
}

show_message() {
    printf '\033[0m\033[r\033[2J\033[H\n Preparing card...\n' >>"$TTY" 2>/dev/null
}

# devtmpfs makes p3's node before BLKPG returns (drivers/base/devtmpfs.c waits for it), so this
# is a fallback: up to 0.5 s, then the node from sysfs.
wait_for_node() {
    local n dev
    n=0
    while [ ! -b "$PART" ] && [ "$n" -lt 10 ]; do
        sleep 0.05
        n=$(( n + 1 ))
    done
    [ -b "$PART" ] && return 0
    read_first_line "$SYS/class/block/${PART##*/}/dev"
    dev=$LINE
    case $dev in [0-9]*:[0-9]*) ;; *) return 1 ;; esac
    mknod "$PART" b "${dev%%:*}" "${dev#*:}"
}

ppgrow_layout() {
    "$PPGROW" "$1" "$DISK" "$P1_START" "$P1_SECTORS" "$P2_START" "$P2_SECTORS" "$P4_START" "$P4_SECTORS" \
        "$P3_START"
}

mount_p3() {
    mkdir -p "$SETUP_MNT" || return 1
    mount -t vfat -o "$SETUP_MOUNT_OPTS" "$PART" "$SETUP_MNT"
}

unmount_p3() {
    sync
    umount "$SETUP_MNT"
}

# Every path on p3 is one the skeleton has: nothing but this setup's own work is there.
only_skeleton() {
    local p
    ( cd "$SKEL" && find . ) >"$RUN_DIR/games_skel.list" || return 2
    ( cd "$SETUP_MNT" && find . ) >"$RUN_DIR/games_p3.list" || return 2
    while IFS= read -r p; do
        grep -qxF -- "$p" "$RUN_DIR/games_skel.list" || return 1
    done <"$RUN_DIR/games_p3.list"
    return 0
}

# The skeleton is all there: every path of it is on p3.
skeleton_complete() {
    local p
    ( cd "$SKEL" && find . ) >"$RUN_DIR/games_skel.list" || return 1
    while IFS= read -r p; do
        [ -e "$SETUP_MNT/$p" ] || return 1
    done <"$RUN_DIR/games_skel.list"
}

copy_skeleton() {
    cp -R "$SKEL/." "$SETUP_MNT/" && skeleton_complete
}

# Only what is missing; nothing on p3 is overwritten. (BusyBox cp -n skips a whole folder that
# exists, so it can't merge.)
copy_missing() {
    ( cd "$SKEL" && find . ) | while IFS= read -r p; do
        [ "$p" = . ] && continue
        if [ -d "$SKEL/$p" ]; then
            mkdir -p "$SETUP_MNT/$p" || exit 1
        elif [ ! -e "$SETUP_MNT/$p" ]; then
            cp "$SKEL/$p" "$SETUP_MNT/$p" || exit 1
        fi
    done && skeleton_complete
}

do_format() {
    step format "$PPGROW" format "$PART" "$FINAL" "$P3_START"
    [ "$STEP_RC" -eq 0 ] || fail format "$STEP_RC"
}

do_skeleton() {
    step mount mount_p3
    [ "$STEP_RC" -eq 0 ] || fail mount "$STEP_RC"
    step skeleton copy_skeleton
    [ "$STEP_RC" -eq 0 ] || fail skeleton "$STEP_RC"
    step unmount unmount_p3
    [ "$STEP_RC" -eq 0 ] || fail unmount "$STEP_RC"
}

do_finish() {
    step finish ppgrow_layout finish
    [ "$STEP_RC" -eq 0 ] || fail finish "$STEP_RC"
    now_ms
    glog "result=done total_ms=$(( NOW_MS - T0 ))"
    note "games setup ($MODE): done in $(( NOW_MS - T0 )) ms"
    kmsg "pp_games: done in $(( NOW_MS - T0 )) ms"
}

setup() {
    show_message
    step create ppgrow_layout create
    [ "$STEP_RC" -eq 0 ] || fail create "$STEP_RC"
    step node wait_for_node
    [ "$STEP_RC" -eq 0 ] || fail node "$STEP_RC"
    do_format
    do_skeleton
    do_finish
}

resume() {
    local fs
    step node wait_for_node
    [ "$STEP_RC" -eq 0 ] || refuse "no device node for $PART"
    step probe "$PPGROW" probe "$PART" "$FINAL"
    [ "$STEP_RC" -eq 0 ] || refuse "probe of $PART failed, rc=$STEP_RC"
    word p3fs "$STEP_OUT"
    fs=$WORD
    case $fs in
        zero)
            # Cut before the format finished: nothing but zeros where a boot sector goes.
            show_message
            do_format
            do_skeleton
            do_finish
            ;;
        ours)
            show_message
            step mount mount_p3
            [ "$STEP_RC" -eq 0 ] || fail mount "$STEP_RC"
            step only_skeleton only_skeleton
            case $STEP_RC in
                0)
                    # Cut while copying the skeleton, or before the finish: ours, start again.
                    step unmount unmount_p3
                    [ "$STEP_RC" -eq 0 ] || fail unmount "$STEP_RC"
                    do_format
                    do_skeleton
                    ;;
                1)
                    # Something else is there (written from a computer?): never formatted.
                    glog "p3 holds files that are not the skeleton: no format, missing skeleton files only"
                    step skeleton copy_missing
                    [ "$STEP_RC" -eq 0 ] || fail skeleton "$STEP_RC"
                    step unmount unmount_p3
                    [ "$STEP_RC" -eq 0 ] || fail unmount "$STEP_RC"
                    ;;
                *) fail only_skeleton "$STEP_RC" ;;
            esac
            do_finish
            ;;
        *) refuse "p3 is type 0xDA of the setup's size but holds something else ($fs): left as it is" ;;
    esac
}

MODE=${1:-}
case $MODE in setup|resume) ;; *) echo "usage: gamessetup.sh setup|resume" >&2; exit 2 ;; esac
now_ms; T0=$NOW_MS
printf 'mode=%s start_uptime=%s\n' "$MODE" "$UPTIME_NOW" >"$RUN_DIR/games_setup" 2>/dev/null
read_layout
card_partition 3
PART=$PART_DEV
DISK=${PART%p3}
[ "$DISK" != "$PART" ] || refuse "card device not found from root= ($PART)"
[ -x "$PPGROW" ] || refuse "no $PPGROW"
step check ppgrow_layout check
[ "$STEP_RC" -eq 0 ] || refuse "card not as the image made it: $STEP_OUT"
word p3 "$STEP_OUT"; P3=$WORD
word final "$STEP_OUT"; FINAL=$WORD
is_uint "$FINAL" || refuse "no size from ppgrow check"

case $MODE:$P3 in
    setup:none) setup ;;
    resume:setup) resume ;;
    setup:setup) refuse "the MBR has the setup's p3 but the kernel has no p3" ;;
    resume:*) refuse "p3 of odd size is not this setup's (p3=$P3)" ;;
    *) refuse "p3=$P3 in the MBR, but the kernel has no p3" ;;
esac
exit 0
