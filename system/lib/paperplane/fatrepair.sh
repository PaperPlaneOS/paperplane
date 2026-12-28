#!/bin/sh
# The start-up file system repair. common.sh's fat_marked_dirty (builtins only, every start) may say a partition
# could be dirty; only then this script decides exactly and repairs it with fsck.fat -a before anything mounts it.
# Whatever happens, the caller then mounts the partition as before. boot.sh runs it for GAMES before the frontend
# starts and logger.sh for BOOT before its first mount, once per boot each; the menu for the games card, FAT, exFAT
# or ext4, whenever it is about to use one that was not unmounted.
#
# fsck.fat -a (dosfstools 4.2) writes nothing until the check has finished, so a stop part way leaves the partition
# unchanged; lost cluster chains become FSCKnnnn.REC files in the root. Its exit code is 1 both for a repair and for
# giving up, so the flag, read again afterwards, says whether it was repaired. fsck.exfat -p (exfatprogs) writes as it
# goes, but the volume keeps its flag until it has finished, so a stop part way is repaired the next time. e2fsck -p
# (e2fsprogs) replays an ext4 journal and repairs safe faults; with force it runs -fp, since -p skips a card marked
# clean. Its exit codes 0 and 1 mean clean or repaired and 2 a repair after which a restart is advised, safe here
# since the card is unmounted.
#
# Usage: fatrepair.sh GAMES|BOOT       repair p3 or p1 of the card if its flag is set
#        fatrepair.sh SD2 DEVICE [force]   the same for a partition of the card in the second slot (/dev/mmcblk1*);
#                                      force: whatever its flag says (the kernel found damage while it was in use)
#        fatrepair.sh check FILE       exit 0 if FILE's flag is set (the exact rule; for tests)

LIB=${PAPERPLANE_LIB:-/lib/paperplane}
. "$LIB/common.sh"

FSCK=${PAPERPLANE_FSCK_FAT:-$PAPERPLANE_ROOT/usr/sbin/fsck.fat}
FSCK_EXFAT=${PAPERPLANE_FSCK_EXFAT:-$PAPERPLANE_ROOT/usr/sbin/fsck.exfat}
FSCK_EXT4=${PAPERPLANE_FSCK_EXT4:-$PAPERPLANE_ROOT/usr/sbin/e2fsck}
FSCK_OPT=-a
TOOL=fsck.fat
# The check is stopped after this many seconds. It reads both FATs and every folder: a 128 GB GAMES has
# two 16 MB FATs, about 41 MB read with 20,000 files (host test); a 2 TB card about 25 s at 24 MB/s. A
# card that stops answering must not hold the start for ever.
LIMIT_S=${PAPERPLANE_FAT_REPAIR_LIMIT_S:-60}
# What a stopped check gets to end (ticks of TICK s) before the start goes on without it.
KILL_WAIT_TICKS=40
TICK=0.05
# The line on the screen while GAMES is repaired.
REPAIR_TEXT='Checking card...'

# flag_set DEV: the kernel's rule exactly (fs/fat/inode.c fat_read_bpb, fat_fill_super; Linux 7.2):
# FAT32 when bytes 22-23 (16-bit sectors per FAT) are 0 and bytes 36-39 are not; the state byte is then
# 65 (fat32.state), else 37 (fat16.state); FAT_STATE_DIRTY is bit 0. Byte by byte: BusyBox's `read -n 1
# -d ''` takes exactly one byte, empty only for 0 (shell_common.c); the code of a non-0 state byte comes
# from printf "'c". False when DEV cannot be read to byte 65.
flag_set() {
    local IFS= i c f l s16 s32
    [ -r "$1" ] || return 1
    i=0; f=; l=; s16=; s32=
    while [ "$i" -lt 66 ]; do
        read -r -n 1 -d '' c || return 1
        case $i in
            22|23) f=$f$c ;;
            36|38|39) l=$l$c ;;
            37) l=$l$c; s16=$c ;;
            65) s32=$c ;;
        esac
        i=$(( i + 1 ))
    done <"$1"
    if [ -z "$f" ] && [ -n "$l" ]; then c=$s32; else c=$s16; fi
    [ -n "$c" ] || return 1
    printf '%d\n' "'$c" >"$RUN_DIR/fat_state" || return 1
    read_first_line "$RUN_DIR/fat_state"
    is_uint "$LINE" || return 1
    [ $(( LINE % 2 )) -eq 1 ]
}

# byte DEV OFFSET: BYTE.
byte() {
    set -- $(od -An -tu1 -j "$2" -N 1 "$1" 2>/dev/null)
    BYTE=${1:-0}
}

is_exfat() {
    [ "$(head -c 11 "$1" 2>/dev/null | tail -c 8)" = 'EXFAT   ' ]
}

# ext4: the superblock's magic 0xEF53 at byte 1080 (little-endian 53 EF) and a block size of 1024 << 0..6 at byte
# 1048.
is_ext4() {
    local dev=$1
    set -- $(od -An -tx1 -j 1080 -N 2 "$dev" 2>/dev/null)
    [ "${1:-}${2:-}" = 53ef ] || return 1
    set -- $(od -An -tu4 -j 1048 -N 4 "$dev" 2>/dev/null)
    [ -n "${1:-}" ] && [ "$1" -le 6 ]
}

# ext4_marked DEV: s_state at byte 1082 lacks EXT4_VALID_FS (bit 0), or has EXT4_ERROR_FS (bit 1) or EXT4_ORPHAN_FS
# (bit 2); or s_feature_incompat at byte 1120 has EXT4_FEATURE_INCOMPAT_RECOVER (bit 2, the journal needs recovery).
# Low byte of each little-endian field: one byte read each is enough.
ext4_marked() {
    local state incompat
    byte "$1" 1082
    state=$BYTE
    byte "$1" 1120
    incompat=$BYTE
    [ $(( state & 1 )) -eq 0 ] || [ $(( state & 6 )) -ne 0 ] || [ $(( incompat & 4 )) -ne 0 ]
}

# marked DEV: its volume was not unmounted. exFAT: VolumeDirty, bit 1 of the volume flags (fs/exfat/exfat_raw.h).
marked() {
    if is_exfat "$1"; then
        byte "$1" 106
        [ $(( BYTE & 2 )) -ne 0 ]
    elif is_ext4 "$1"; then
        ext4_marked "$1"
    else
        flag_set "$1"
    fi
}

if [ "${1:-}" = check ]; then
    marked "${2:-}"
    exit
fi

NAME=${1:-}
case $NAME in
    GAMES) card_partition 3 ;;
    BOOT) card_partition 1 ;;
    SD2)
        case ${2:-} in
            /dev/mmcblk1|/dev/mmcblk1p[0-9]) PART_DEV=$PAPERPLANE_ROOT$2 ;;
            *) echo "fatrepair.sh: not in the second slot: ${2:-}" >&2; exit 2 ;;
        esac ;;
    *) echo "usage: fatrepair.sh GAMES|BOOT|SD2 DEVICE [force]" >&2; exit 2 ;;
esac
DEVICE=$PART_DEV
exec </dev/null >/dev/null 2>>"$RUN_DIR/fat_repair.err"
# Cards come and go in the second slot: the menu decides how often.
[ "$NAME" = SD2 ] || mkdir "$RUN_DIR/fat_repair_$NAME.done" 2>/dev/null || exit 0
[ "$NAME${3:-}" = SD2force ] || marked "$DEVICE" || exit 0
if [ "$NAME" = SD2 ] && is_exfat "$DEVICE"; then
    FSCK=$FSCK_EXFAT
    FSCK_OPT=-p
    TOOL=fsck.exfat
elif is_ext4 "$DEVICE"; then
    FSCK=$FSCK_EXT4
    FSCK_OPT=-p
    [ "${3:-}" = force ] && FSCK_OPT=-fp
    TOOL=e2fsck
fi

LOG=$RUN_DIR/fat_repair_$NAME.log
RC_FILE=$RUN_DIR/fat_repair_$NAME.rc
PID_FILE=$RUN_DIR/fat_repair_$NAME.pid

now_ms() {
    uptime_now
    to_ms "$UPTIME_NOW"
    NOW_MS=${MS:-0}
}

# wait_rc TICKS: until the check's exit code is in RC_FILE, or TICKS ticks have gone by.
wait_rc() {
    local n
    n=0
    while [ ! -e "$RC_FILE" ] && [ "$n" -lt "$1" ]; do
        sleep "$TICK"
        n=$(( n + 1 ))
    done
    [ -e "$RC_FILE" ]
}

case $LIMIT_S in ''|0*|*[!0-9]*) LIMIT_S=60 ;; esac
if [ "$NAME" = GAMES ]; then
    printf 'fat-repair\n' >"$RUN_DIR/stage"
    printf '\033[0m\033[r\033[2J\033[H\n %s\n' "$REPAIR_TEXT" >>"$TTY"
fi
now_ms; T0=$NOW_MS
rc=
if [ ! -x "$FSCK" ]; then
    result=no_tool
else
    rm -f "$RC_FILE" "$RC_FILE.tmp" "$PID_FILE"
    # The subshell keeps the check's exit code; the PID file says what to stop.
    (
        "$FSCK" "$FSCK_OPT" "$DEVICE" </dev/null >"$RUN_DIR/fat_repair_$NAME.log" 2>&1 &
        printf '%s\n' "$!" >"$RUN_DIR/fat_repair_$NAME.pid"
        wait "$!"
        printf '%s\n' "$?" >"$RUN_DIR/fat_repair_$NAME.rc.tmp"
        mv -f "$RC_FILE.tmp" "$RC_FILE"
    ) &
    if wait_rc $(( LIMIT_S * 20 )); then
        result=done
    else
        result=stopped
        read_first_line "$PID_FILE"
        is_uint "$LINE" && kill -KILL "$LINE" 2>/dev/null
        wait_rc "$KILL_WAIT_TICKS" || note "fat repair ($NAME): $TOOL had not ended $KILL_WAIT_TICKS ticks after SIGKILL; the start goes on"
    fi
    read_first_line "$RC_FILE"
    rc=$LINE
fi
if [ "$result" = done ]; then
    if marked "$DEVICE"; then
        result=failed
    else
        case $rc in
            0|1) result=repaired ;;
            2) [ "$TOOL" = e2fsck ] && result=repaired || result=failed ;;
            *) result=failed ;;
        esac
    fi
fi
now_ms
ms=$(( NOW_MS - T0 ))
# The check's last line: "DEVICE: N files, used/total clusters", or why it gave up.
LAST=$(tail -n 1 "$LOG" 2>/dev/null)
printf 'name=%s device=%s result=%s rc=%s ms=%s limit_s=%s last=%s\n' \
    "$NAME" "$DEVICE" "$result" "${rc:-none}" "$ms" "$LIMIT_S" "$LAST" >>"$RUN_DIR/fat_repair"
# The boot record carries the notes: the result, then the check's own lines (the last 40).
note "fat repair ($NAME): $result in $ms ms ($TOOL rc=${rc:-none}, limit ${LIMIT_S} s)"
[ -r "$LOG" ] && tail -n 40 "$LOG" | while IFS= read -r line; do note "  $TOOL: $line"; done
kmsg "pp_fat: $NAME $result in $ms ms rc=${rc:-none}"
# The boot record is written on this boot, whatever the result (common.sh failure_mark).
failure_mark "fat-repair-$NAME-$result"
[ "$NAME" = GAMES ] && printf '\033[0m\033[r\033[2J\033[H' >>"$TTY"
case $result in repaired) exit 0 ;; *) exit 1 ;; esac
